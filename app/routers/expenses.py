"""Gastos › gastos de oficina de cada sede (útiles, servicios, limpieza, movilidad…) y su reporte.

- Cada usuario ve y registra los gastos de la tienda con la que trabaja; el administrador ve todas.
- Un gasto no se borra: se anula con motivo (queda en el reporte como anulado, sin sumar).
- Pantalla 61 «Gastos de oficina»: ver, registrar (add), editar y anular (delete); las categorías piden «editar».
- Rendición mensual: a fin de mes la sede envía sus gastos al gerente (quien tiene acceso a Administración); desde
  ese momento el mes queda bloqueado. El gerente la observa (vuelve a abrirse para corregir) o registra el reembolso
  y la cierra.
- La sede que trabaja con caja chica (routers/petty_cash.py) no rinde: sus gastos salen del fondo.
"""

from collections import defaultdict
import calendar
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.database import SessionLocal, get_db
from app.listing import Listing, Number, Sort, Table, Text
from app.models import Employee, Expense, ExpenseCategory, ExpensePeriod, Store
from app.permissions import ADMIN_SCREENS, user_perms
from app.petty_cash import CAJA, REEMBOLSO, check_balance, get_box, mode_for
from app.realtime import realtime
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.store_scope import check_store, scope_info, scoped, store_scope

router = APIRouter(tags=["gastos"])

DEFAULT_CATEGORIES = ["Útiles de oficina", "Servicios (luz, agua, internet, teléfono)", "Limpieza", "Movilidad",
                      "Mantenimiento", "Otros"]
VoucherType = Literal["BOLETA", "FACTURA", "RECIBO", "TICKET", "SIN"]
PayMethod = Literal["EFECTIVO", "TRANSFERENCIA", "YAPE/PLIN", "TARJETA"]
Mode = Literal["REEMBOLSO", "CAJA"]


def ensure_default_categories() -> None:
    """Base SQLite local sin categorías: crea las de siempre (en MySQL las crea sql/2026-12-17_gastos.sql)."""
    with SessionLocal() as db:
        if db.scalar(select(ExpenseCategory.id).limit(1)) is None:
            db.add_all([ExpenseCategory(name=n, position=i + 1) for i, n in enumerate(DEFAULT_CATEGORIES)])
            db.commit()


def _clean(v: str | None) -> str | None:
    v = " ".join((v or "").split())
    return v or None


# ---------- categorías ----------
class CategoryOut(BaseModel):
    id: int
    name: str
    active: bool
    position: int


class CategoryIn(BaseModel):
    id: int | None = None  # sin id: nueva
    name: str = Field(min_length=1, max_length=64)
    active: bool = True

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = _clean(v) or ""
        if not v:
            raise ValueError("Escribe el nombre")
        return v


@router.get("/expense-categories", response_model=ApiList[CategoryOut])
def list_categories(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    rows = db.scalars(select(ExpenseCategory).order_by(ExpenseCategory.position, ExpenseCategory.id)).all()
    return ApiList(data=[CategoryOut(id=c.id, name=c.name, active=c.active, position=c.position) for c in rows], total=len(rows))


@router.put("/expense-categories", response_model=ApiList[CategoryOut])
def save_categories(body: list[CategoryIn], db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    """Guarda la lista completa en su orden. Las que ya tienen gastos no se borran: se desactivan."""
    names = [c.name.lower() for c in body]
    if len(set(names)) != len(names):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Hay categorías con el mismo nombre")
    current = {c.id: c for c in db.scalars(select(ExpenseCategory))}
    kept: set[int] = set()
    for pos, c in enumerate(body, start=1):
        row = current.get(c.id) if c.id else None
        if row is None:
            row = ExpenseCategory()
            db.add(row)
        row.name, row.active, row.position = c.name, c.active, pos
        if c.id:
            kept.add(c.id)
    used = set(db.scalars(select(Expense.category_id).distinct()))
    for cid, row in current.items():
        if cid not in kept:
            if cid in used:
                row.active = False
            else:
                db.delete(row)
    db.commit()
    return list_categories(db)


# ---------- gastos ----------
class ExpenseIn(BaseModel):
    store_id: int
    category_id: int
    date: date
    description: str = Field(min_length=1, max_length=255)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    voucher_type: VoucherType = "SIN"
    voucher_number: str | None = Field(default=None, max_length=32)
    payee: str | None = Field(default=None, max_length=128)
    payee_doc: str | None = Field(default=None, max_length=16)
    payment_method: PayMethod = "EFECTIVO"
    note: str | None = Field(default=None, max_length=255)

    @field_validator("description", "voucher_number", "payee", "payee_doc", "note")
    @classmethod
    def _txt(cls, v: str | None) -> str | None:
        return _clean(v)

    @field_validator("payee_doc")
    @classmethod
    def _doc(cls, v: str | None) -> str | None:
        if v and not (v.isdigit() and len(v) in (8, 11)):
            raise ValueError("El RUC tiene 11 dígitos y el DNI 8")
        return v


class ExpenseOut(BaseModel):
    id: int
    store_id: int
    store_name: str
    category_id: int
    category: str
    date: date
    description: str
    amount: Decimal
    voucher_type: str
    voucher_number: str | None
    payee: str | None
    payee_doc: str | None
    payment_method: str
    note: str | None
    add_by: str | None
    add_time: datetime
    upd_by: str | None
    upd_time: datetime | None
    voided: bool
    void_reason: str | None
    void_by: str | None
    void_time: datetime | None
    mode: str  # REEMBOLSO o CAJA
    move_id: int | None  # reposición o cierre de caja que lo incluye: ya no se cambia


class ExpenseList(ApiList[ExpenseOut]):
    amount: Decimal  # suma de los gastos no anulados que cumplen los filtros


class VoidIn(BaseModel):
    reason: str = Field(min_length=3, max_length=255)


def _out(e: Expense, store: str, cat: str) -> ExpenseOut:
    return ExpenseOut(id=e.id, store_id=e.store_id, store_name=store, category_id=e.category_id, category=cat, date=e.date,
                      description=e.description, amount=e.amount, voucher_type=e.voucher_type, voucher_number=e.voucher_number,
                      payee=e.payee, payee_doc=e.payee_doc, payment_method=e.payment_method, note=e.note, add_by=e.add_by,
                      add_time=e.add_time, upd_by=e.upd_by, upd_time=e.upd_time, voided=e.voided, void_reason=e.void_reason,
                      void_by=e.void_by, void_time=e.void_time, mode=e.mode, move_id=e.move_id)


def _base(store_id, category_id, date_from, date_to, q, voided: bool | None, mode: str | None = None):
    stmt = (select(Expense, Store.name, ExpenseCategory.name)
            .join(Store, Store.id == Expense.store_id).join(ExpenseCategory, ExpenseCategory.id == Expense.category_id))
    if store_id is not None:
        stmt = stmt.where(Expense.store_id == store_id)
    if category_id is not None:
        stmt = stmt.where(Expense.category_id == category_id)
    if date_from:
        stmt = stmt.where(Expense.date >= date_from)
    if date_to:
        stmt = stmt.where(Expense.date <= date_to)
    if voided is not None:
        stmt = stmt.where(Expense.voided.is_(voided))
    if mode:
        stmt = stmt.where(Expense.mode == mode)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Expense.description.ilike(like), Expense.payee.ilike(like), Expense.voucher_number.ilike(like),
                              Expense.payee_doc.ilike(like)))
    return stmt


EXPENSES = Table([Expense.date.desc(), Expense.id.desc()], Expense.id, date=Sort(Expense.date), description=Text(Expense.description), store=Sort(Store.name),
                 category=Sort(ExpenseCategory.name), voucher=Text(Expense.voucher_number), payee=Text(Expense.payee), amount=Number(Expense.amount),
                 add_by=Text(Expense.add_by))


@router.get("/expenses", response_model=ExpenseList)
def list_expenses(
    t: Listing = Depends(EXPENSES),
    store_id: int | None = None,
    category_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = None,
    voided: bool | None = Query(False, description="False: vigentes (por defecto); True: anulados; sin valor: todos"),
    mode: Mode | None = None,
    voucher_type: VoucherType | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(50, ge=1, le=500),
    scope: int | None = Depends(store_scope),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    store_id = scoped(store_id, scope)
    base = t.where(_base(store_id, category_id, date_from, date_to, q, voided, mode))
    if voucher_type:
        base = base.where(Expense.voucher_type == voucher_type)
    sub = base.with_only_columns(Expense.id, Expense.amount, Expense.voided).subquery()
    # el total suma solo los vigentes (aunque se muestren también los anulados)
    total, amount = db.execute(select(func.count(), func.coalesce(func.sum(
        case((sub.c.voided.is_(False), sub.c.amount), else_=0)), 0)).select_from(sub)).one()
    rows = db.execute(t.order(base).offset((page - 1) * take).limit(take)).all()
    return ExpenseList(data=[_out(e, s, c) for e, s, c in rows], total=total, amount=Decimal(amount))


def _get(db: Session, expense_id: int, scope: int | None) -> Expense:
    e = db.get(Expense, expense_id)
    if e is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gasto no encontrado")
    check_store(e.store_id, scope, "gasto")
    return e


def _check(db: Session, body: ExpenseIn, user: Employee) -> None:
    info = scope_info(db, user)
    if body.store_id not in {s.id for s in info.stores}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No puedes registrar gastos de esa sede")
    if info.active is not None and body.store_id != info.active:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "El gasto debe ser de la tienda con la que trabajas")
    cat = db.get(ExpenseCategory, body.category_id)
    if cat is None or not cat.active:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Elige una categoría")
    if body.date > date.today():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La fecha del gasto no puede ser futura")


MONTHS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
          "noviembre", "diciembre"]
LOCKED = ("ENVIADA", "CERRADA")


def _month_name(year: int, month: int) -> str:
    return f"{MONTHS[month - 1]} {year}"


def _check_open(db: Session, store_id: int, d: date) -> None:
    """400 si el mes de esa fecha ya se envió al gerente o se cerró en esa sede."""
    st = db.scalar(select(ExpensePeriod.status).where(ExpensePeriod.store_id == store_id, ExpensePeriod.year == d.year,
                                                      ExpensePeriod.month == d.month))
    if st in LOCKED:
        what = "se envió al gerente" if st == "ENVIADA" else "está cerrado"
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"La rendición de {_month_name(d.year, d.month)} de esta sede {what}: sus gastos ya no se pueden cambiar")


def _lock(db: Session, e: Expense):
    """Bloquea la caja de la sede y el gasto, y los relee: nadie puede pedir la reposición mientras se cambia."""
    box = get_box(db, e.store_id, lock=True)
    db.refresh(e, with_for_update=True)
    return box


def _check_changeable(db: Session, e: Expense) -> None:
    """400 si el gasto ya está en una rendición enviada o en una reposición de caja."""
    if e.mode != CAJA:
        _check_open(db, e.store_id, e.date)
    elif e.move_id is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Este gasto ya está incluido en una reposición o cierre de caja: no se puede cambiar")


def _one(db: Session, e: Expense) -> ExpenseOut:
    return _out(e, db.scalar(select(Store.name).where(Store.id == e.store_id)) or "",
                db.scalar(select(ExpenseCategory.name).where(ExpenseCategory.id == e.category_id)) or "")


@router.post("/expenses", response_model=ApiResponse[ExpenseOut], status_code=201)
def create_expense(body: ExpenseIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    _check(db, body, user)
    mode = mode_for(get_box(db, body.store_id, lock=True), body.date)
    if mode == CAJA:
        check_balance(db, body.store_id, body.amount)
    else:
        _check_open(db, body.store_id, body.date)
    e = Expense(**body.model_dump(), mode=mode, add_by=user.fullname, add_time=datetime.now())
    db.add(e)
    db.commit()
    return ApiResponse(data=_one(db, e))


@router.put("/expenses/{expense_id}", response_model=ApiResponse[ExpenseOut])
def update_expense(expense_id: int, body: ExpenseIn, scope: int | None = Depends(store_scope),
                   db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    e = _get(db, expense_id, scope)
    box = _lock(db, e)
    if e.voided:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "El gasto está anulado")
    _check(db, body, user)
    _check_changeable(db, e)
    mode = e.mode  # el gasto conserva su forma, salvo que pase a otra sede
    if body.store_id != e.store_id:
        mode = mode_for(get_box(db, body.store_id, lock=True), body.date)
    elif mode == CAJA and box is not None and body.date < box.opened_on:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La caja chica se abrió después de esa fecha")
    if mode == CAJA:
        check_balance(db, body.store_id, body.amount, without=e.id)
    else:
        _check_open(db, body.store_id, body.date)
    e.mode = mode
    for k, v in body.model_dump().items():
        setattr(e, k, v)
    e.upd_by, e.upd_time = user.fullname, datetime.now()
    db.commit()
    return ApiResponse(data=_one(db, e))


@router.post("/expenses/{expense_id}/void", response_model=ApiResponse[ExpenseOut])
def void_expense(expense_id: int, body: VoidIn, scope: int | None = Depends(store_scope),
                 db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    e = _get(db, expense_id, scope)
    _lock(db, e)
    if e.voided:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "El gasto ya está anulado")
    _check_changeable(db, e)
    e.voided, e.void_reason, e.void_by, e.void_time = True, _clean(body.reason), user.fullname, datetime.now()
    db.commit()
    return ApiResponse(data=_one(db, e))


# ---------- reporte ----------
class ReportGroup(BaseModel):
    name: str
    amount: Decimal
    count: int


class StoreBlock(BaseModel):
    store_id: int
    store_name: str
    amount: Decimal
    count: int
    categories: list[ReportGroup]
    items: list[ExpenseOut]


class ExpenseReport(BaseModel):
    date_from: date
    date_to: date
    store_name: str | None  # None: todas las sedes
    amount: Decimal
    count: int
    voided_count: int
    by_category: list[ReportGroup]
    stores: list[StoreBlock]
    period: "PeriodOut | None" = None  # rendición, si el reporte es de un mes completo de una sede


@router.get("/expenses/report", response_model=ApiResponse[ExpenseReport])
def expense_report(
    date_from: date,
    date_to: date,
    store_id: int | None = None,
    category_id: int | None = None,
    mode: Mode | None = None,
    scope: int | None = Depends(store_scope),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Total del periodo por categoría y por sede, con el detalle de cada sede (sin los anulados)."""
    if date_to < date_from:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La fecha final es anterior a la inicial")
    store_id = scoped(store_id, scope)
    rows = db.execute(_base(store_id, category_id, date_from, date_to, None, False, mode)
                      .order_by(Store.name, Expense.date, Expense.id)).all()
    voided_count = db.scalar(_base(store_id, category_id, date_from, date_to, None, True, mode)
                             .with_only_columns(func.count(Expense.id))) or 0
    cats: dict[str, list] = defaultdict(lambda: [Decimal(0), 0])
    blocks: dict[int, StoreBlock] = {}
    per_store_cat: dict[int, dict[str, list]] = defaultdict(lambda: defaultdict(lambda: [Decimal(0), 0]))
    order = {c.name: (c.position, c.id) for c in db.scalars(select(ExpenseCategory))}
    for e, s, c in rows:
        cats[c][0] += e.amount
        cats[c][1] += 1
        b = blocks.setdefault(e.store_id, StoreBlock(store_id=e.store_id, store_name=s, amount=Decimal(0), count=0, categories=[], items=[]))
        b.amount += e.amount
        b.count += 1
        b.items.append(_out(e, s, c))
        per_store_cat[e.store_id][c][0] += e.amount
        per_store_cat[e.store_id][c][1] += 1
    groups = lambda d: [ReportGroup(name=k, amount=v[0], count=v[1]) for k, v in sorted(d.items(), key=lambda kv: order.get(kv[0], (999, 0)))]  # noqa: E731
    for sid, b in blocks.items():
        b.categories = groups(per_store_cat[sid])
    store_name = db.scalar(select(Store.name).where(Store.id == store_id)) if store_id is not None else None
    period = None
    # con gastos de caja en la hoja el total no es el rendido: no lleva los datos ni el sello del reembolso
    if (all(e.mode == REEMBOLSO for e, _s, _c in rows) and mode != CAJA
            and store_id is not None and category_id is None and date_from.day == 1 and (date_from.year, date_from.month) == (date_to.year, date_to.month)
            and date_to.day == calendar.monthrange(date_to.year, date_to.month)[1]):
        p = db.scalar(select(ExpensePeriod).where(ExpensePeriod.store_id == store_id, ExpensePeriod.year == date_from.year,
                                                  ExpensePeriod.month == date_from.month))
        t = _month_totals(db, store_id, date_from.year, date_from.month).get((store_id, date_from.month), (Decimal(0), 0))
        period = _period_out(p, store_id, store_name or "", date_from.year, date_from.month, t)
    return ApiResponse(data=ExpenseReport(
        date_from=date_from, date_to=date_to, store_name=store_name, amount=sum((b.amount for b in blocks.values()), Decimal(0)),
        count=len(rows), voided_count=voided_count, by_category=groups(cats), stores=list(blocks.values()), period=period))


# ---------- rendición mensual ----------
class PeriodOut(BaseModel):
    id: int | None  # None: mes abierto que nunca se envió
    store_id: int
    store_name: str
    year: int
    month: int
    status: str  # ABIERTA, ENVIADA, OBSERVADA, CERRADA
    amount: Decimal  # total actual de gastos vigentes del mes
    count: int
    sent_amount: Decimal | None  # total que se rindió al enviar
    sent_by: str | None
    sent_time: datetime | None
    observation: str | None
    observed_by: str | None
    observed_time: datetime | None
    reimbursed_amount: Decimal | None
    reimbursed_date: date | None
    reimbursed_method: str | None
    reimbursed_ref: str | None
    closed_by: str | None
    closed_time: datetime | None
    note: str | None


class PeriodList(ApiList[PeriodOut]):
    is_manager: bool  # puede observar y reembolsar


class SendIn(BaseModel):
    store_id: int
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)
    note: str | None = Field(default=None, max_length=500)


class ObserveIn(BaseModel):
    observation: str = Field(min_length=3, max_length=500)


class ReimburseIn(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    date: date
    method: PayMethod = "EFECTIVO"
    reference: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=500)


def _is_manager(db: Session, user: Employee) -> bool:
    """Gerente = quien tiene acceso a Administración (o es Administrador)."""
    return user_perms(db, user.id).allows(ADMIN_SCREENS, "view")


def _month_totals(db: Session, store_id: int | None, year: int, month: int | None) -> dict[tuple[int, int], tuple[Decimal, int]]:
    """(sede, mes) → (total de gastos vigentes por reembolsar, cantidad)."""
    start = date(year, month or 1, 1)
    end = date(year, month or 12, calendar.monthrange(year, month or 12)[1])
    stmt = select(Expense.store_id, Expense.date, Expense.amount).where(Expense.voided.is_(False), Expense.mode == REEMBOLSO, Expense.date >= start,
                                                                       Expense.date <= end)
    if store_id is not None:
        stmt = stmt.where(Expense.store_id == store_id)
    out: dict[tuple[int, int], list] = defaultdict(lambda: [Decimal(0), 0])
    for sid, d, amt in db.execute(stmt):
        out[(sid, d.month)][0] += amt
        out[(sid, d.month)][1] += 1
    return {k: (v[0], v[1]) for k, v in out.items()}


def _period_out(p: ExpensePeriod | None, store_id: int, store_name: str, year: int, month: int,
                totals: tuple[Decimal, int]) -> PeriodOut:
    g = (lambda k: getattr(p, k)) if p else (lambda k: None)  # noqa: E731
    return PeriodOut(
        id=g("id"), store_id=store_id, store_name=store_name, year=year, month=month,
        status=p.status if p else "ABIERTA", amount=totals[0], count=totals[1], sent_amount=g("amount"),
        sent_by=g("sent_by"), sent_time=g("sent_time"), observation=g("observation"), observed_by=g("observed_by"),
        observed_time=g("observed_time"), reimbursed_amount=g("reimbursed_amount"), reimbursed_date=g("reimbursed_date"),
        reimbursed_method=g("reimbursed_method"), reimbursed_ref=g("reimbursed_ref"), closed_by=g("closed_by"),
        closed_time=g("closed_time"), note=g("note"))


@router.get("/expense-periods", response_model=PeriodList)
def list_periods(
    year: int = Query(..., ge=2000, le=2100),
    store_id: int | None = None,
    status_: str | None = Query(None, alias="status"),
    scope: int | None = Depends(store_scope),
    db: Session = Depends(get_db),
    user: Employee = Depends(get_current_user),
):
    """Rendiciones del año por sede y mes: las que tienen gastos o ya se enviaron (las más recientes primero)."""
    store_id = scoped(store_id, scope)
    totals = _month_totals(db, store_id, year, None)
    stmt = select(ExpensePeriod).where(ExpensePeriod.year == year)
    if store_id is not None:
        stmt = stmt.where(ExpensePeriod.store_id == store_id)
    periods = {(p.store_id, p.month): p for p in db.scalars(stmt)}
    keys = set(totals) | set(periods)
    names = dict(db.execute(select(Store.id, Store.name).where(Store.id.in_({k[0] for k in keys} or {0}))).all())
    rows = [_period_out(periods.get(k), k[0], names.get(k[0], ""), year, k[1], totals.get(k, (Decimal(0), 0))) for k in keys]
    if status_:
        rows = [r for r in rows if r.status == status_]
    rows.sort(key=lambda r: (-r.month, r.store_name))
    return PeriodList(data=rows, total=len(rows), is_manager=_is_manager(db, user))


def _period(db: Session, period_id: int, scope: int | None) -> ExpensePeriod:
    p = db.get(ExpensePeriod, period_id)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rendición no encontrada")
    check_store(p.store_id, scope, "rendición")
    return p


def _period_response(db: Session, p: ExpensePeriod) -> ApiResponse[PeriodOut]:
    t = _month_totals(db, p.store_id, p.year, p.month).get((p.store_id, p.month), (Decimal(0), 0))
    return ApiResponse(data=_period_out(p, p.store_id, db.scalar(select(Store.name).where(Store.id == p.store_id)) or "",
                                        p.year, p.month, t))


@router.post("/expense-periods/send", response_model=ApiResponse[PeriodOut])
def send_period(body: SendIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """El encargado envía al gerente la rendición del mes de su sede; los gastos de ese mes quedan bloqueados."""
    info = scope_info(db, user)
    if body.store_id not in {s.id for s in info.stores} or (info.active is not None and body.store_id != info.active):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No puedes enviar la rendición de esa sede")
    today = date.today()
    if (body.year, body.month) > (today.year, today.month):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ese mes todavía no empieza")
    p = db.scalar(select(ExpensePeriod).where(ExpensePeriod.store_id == body.store_id, ExpensePeriod.year == body.year,
                                              ExpensePeriod.month == body.month).with_for_update())
    if p is not None and p.status in LOCKED:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Esta rendición ya se envió" if p.status == "ENVIADA" else "Este mes ya está cerrado")
    amount, count = _month_totals(db, body.store_id, body.year, body.month).get((body.store_id, body.month), (Decimal(0), 0))
    if count == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No hay gastos por reembolsar en ese mes")
    if p is None:
        p = ExpensePeriod(store_id=body.store_id, year=body.year, month=body.month)
        db.add(p)
    p.status, p.amount, p.count = "ENVIADA", amount, count
    p.sent_by, p.sent_by_id, p.sent_time, p.note = user.fullname, user.id, datetime.now(), _clean(body.note)
    db.commit()
    store = db.scalar(select(Store.name).where(Store.id == p.store_id)) or ""
    realtime.notify("Rendición de gastos por revisar",
                    f"{user.fullname} envió los gastos de {_month_name(p.year, p.month)} de {store}: S/ {amount:,.2f} ({count} gastos)",
                    screens=ADMIN_SCREENS, exclude=[user.id], link="/gastos/rendiciones")
    return _period_response(db, p)


def _manager_only(db: Session, user: Employee) -> None:
    if not _is_manager(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo el gerente (acceso a Administración) puede hacer esto")


@router.post("/expense-periods/{period_id}/observe", response_model=ApiResponse[PeriodOut])
def observe_period(period_id: int, body: ObserveIn, scope: int | None = Depends(store_scope),
                   db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """El gerente devuelve la rendición con un comentario: el mes vuelve a abrirse para corregir y reenviar."""
    _manager_only(db, user)
    p = _period(db, period_id, scope)
    if p.status != "ENVIADA":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Solo se observa una rendición enviada")
    p.status, p.observation, p.observed_by, p.observed_time = "OBSERVADA", _clean(body.observation), user.fullname, datetime.now()
    db.commit()
    if p.sent_by_id:
        realtime.notify("Rendición observada", f"{user.fullname} observó los gastos de {_month_name(p.year, p.month)}: «{p.observation}»",
                        users=[p.sent_by_id], exclude=[user.id], link="/gastos/rendiciones", tone="bad")
    return _period_response(db, p)


@router.post("/expense-periods/{period_id}/reimburse", response_model=ApiResponse[PeriodOut])
def reimburse_period(period_id: int, body: ReimburseIn, scope: int | None = Depends(store_scope),
                     db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """El gerente registra el reembolso del gasto rendido y cierra el mes."""
    _manager_only(db, user)
    p = _period(db, period_id, scope)
    if p.status != "ENVIADA":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Solo se reembolsa una rendición enviada")
    if body.date > date.today():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La fecha del reembolso no puede ser futura")
    p.status = "CERRADA"
    p.reimbursed_amount, p.reimbursed_date, p.reimbursed_method = body.amount, body.date, body.method
    p.reimbursed_ref, p.closed_by, p.closed_time = _clean(body.reference), user.fullname, datetime.now()
    if body.note:
        p.note = _clean(f"{p.note or ''}\nGerente: {body.note}")
    db.commit()
    if p.sent_by_id:
        realtime.notify("Gastos reembolsados", f"{user.fullname} reembolsó S/ {body.amount:,.2f} de los gastos de "
                        f"{_month_name(p.year, p.month)}; el mes quedó cerrado", users=[p.sent_by_id], exclude=[user.id],
                        link="/gastos/rendiciones", tone="ok")
    return _period_response(db, p)


ExpenseReport.model_rebuild()
