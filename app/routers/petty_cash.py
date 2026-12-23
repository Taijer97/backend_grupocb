"""Gastos › Caja chica: forma de trabajo de cada sede (reembolso o caja chica) y movimientos de su fondo.

- El gerente (acceso a Administración) abre la caja con un fondo, lo cambia, entrega reposiciones y la cierra.
- La sede pide la reposición de lo gastado: esos gastos quedan bloqueados. El gerente entrega el dinero (el saldo
  vuelve a subir) o la observa, y entonces los gastos se liberan para corregirlos y volver a pedirla.
- Arqueo: la sede o el gerente cuentan el dinero. Si no coincide con el saldo, el gerente decide: ajustar el saldo y
  el fondo a lo contado, o mantenerlos para que la sede reponga o aclare la diferencia.
- Al cerrar, la sede devuelve el saldo y vuelve a trabajar con reembolso.
"""

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Access, Employee, Expense, ExpenseCategory, PettyCash, PettyCashCount, PettyCashMove, Store
from app.permissions import ADMIN_SCREENS, UI, user_perms
from app.petty_cash import CAJA, REEMBOLSO, balance, get_box
from app.realtime import realtime
from app.routers.expenses import ExpenseOut, PayMethod, _clean, _is_manager, _manager_only, _out
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.store_scope import check_store, scope_info, scoped, store_scope

router = APIRouter(tags=["caja chica"])
LINK = "/gastos/caja-chica"
COINS = ("200", "100", "50", "20", "10", "5", "2", "1", "0.50", "0.20", "0.10")  # billetes y monedas en soles


class MoveOut(BaseModel):
    id: int
    store_id: int
    store_name: str
    type: str  # APERTURA, AUMENTO, REDUCCION, REPOSICION, CIERRE
    status: str  # PENDIENTE, HECHO, OBSERVADO
    amount: Decimal
    date: date | None
    method: str | None
    reference: str | None
    note: str | None
    observation: str | None
    add_by: str | None
    add_time: datetime
    decided_by: str | None
    decided_time: datetime | None


class MoveDetail(MoveOut):
    expenses: list[ExpenseOut]


class CountOut(BaseModel):
    id: int
    store_id: int
    status: str  # CUADRADO, PENDIENTE, AJUSTADO, MANTENIDO, REEMPLAZADO
    expected: Decimal
    counted: Decimal
    difference: Decimal  # positivo sobra, negativo falta
    digital: Decimal
    detail: dict[str, int]
    note: str | None
    add_by: str | None
    add_time: datetime
    decision_note: str | None
    decided_by: str | None
    decided_time: datetime | None


class CountIn(BaseModel):
    detail: dict[str, int] = Field(default_factory=dict)  # billete o moneda → cantidad
    digital: Decimal = Field(default=Decimal(0), ge=0, max_digits=12, decimal_places=2)
    expected: Decimal  # saldo que se veía al contar
    note: str | None = Field(default=None, max_length=500)

    @field_validator("detail")
    @classmethod
    def _detail(cls, v: dict[str, int]) -> dict[str, int]:
        if any(k not in COINS or not 0 <= n <= 100_000 for k, n in v.items()):
            raise ValueError("Revisa las cantidades de billetes y monedas")
        return {k: v[k] for k in COINS if v.get(k)}


class ResolveIn(BaseModel):
    action: Literal["AJUSTAR", "MANTENER"]
    note: str | None = Field(default=None, max_length=500)


class BoxOut(BaseModel):
    store_id: int
    store_name: str
    mode: Literal["REEMBOLSO", "CAJA"]
    fund: Decimal
    opened_on: date | None
    balance: Decimal
    to_replenish: Decimal  # gastado que todavía no se incluyó en una reposición
    to_replenish_count: int
    pending: MoveOut | None  # reposición que espera al gerente
    count: CountOut | None  # último arqueo
    observed: MoveOut | None  # última reposición, si el gerente la observó y no se volvió a pedir


class BoxList(ApiList[BoxOut]):
    is_manager: bool


class KardexRow(BaseModel):
    kind: Literal["MOVIMIENTO", "GASTO"]
    id: int
    at: datetime
    date: date | None
    type: str
    detail: str
    by: str | None
    amount: Decimal  # con signo
    balance: Decimal


class HandIn(BaseModel):
    """Datos de una entrega de dinero."""
    date: date
    method: PayMethod = "EFECTIVO"
    reference: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=500)


class FundIn(HandIn):
    fund: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class RequestIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class ObserveIn(BaseModel):
    observation: str = Field(min_length=3, max_length=500)


def _move_out(m: PettyCashMove, store: str) -> MoveOut:
    return MoveOut(store_name=store, **{k: getattr(m, k) for k in MoveOut.model_fields if k != "store_name"})


def _count_out(c: PettyCashCount) -> CountOut:
    return CountOut(detail=json.loads(c.detail or "{}"),
                    **{k: getattr(c, k) for k in CountOut.model_fields if k != "detail"})


def _store_name(db: Session, store_id: int) -> str:
    return db.scalar(select(Store.name).where(Store.id == store_id)) or ""


def _boxes(db: Session, stores: dict[int, str]) -> list[BoxOut]:
    ids = list(stores) or [0]
    boxes = {b.store_id: b for b in db.scalars(select(PettyCash).where(PettyCash.store_id.in_(ids)))}
    if boxes:
        having = list(boxes)
        moved = dict(db.execute(select(PettyCashMove.store_id, func.sum(PettyCashMove.amount)).where(
            PettyCashMove.store_id.in_(having), PettyCashMove.status == "HECHO").group_by(PettyCashMove.store_id)).all())
        cash = (Expense.store_id.in_(having), Expense.mode == CAJA, Expense.voided.is_(False))
        spent = dict(db.execute(select(Expense.store_id, func.sum(Expense.amount)).where(*cash).group_by(Expense.store_id)).all())
        free = {s: (a, n) for s, a, n in db.execute(select(Expense.store_id, func.sum(Expense.amount), func.count()).where(
            *cash, Expense.move_id.is_(None)).group_by(Expense.store_id))}
        # la última reposición de cada sede dice si hay una esperando u observada
        last_ids = select(func.max(PettyCashMove.id)).where(
            PettyCashMove.store_id.in_(having), PettyCashMove.type == "REPOSICION").group_by(PettyCashMove.store_id)
        last = {m.store_id: m for m in db.scalars(select(PettyCashMove).where(PettyCashMove.id.in_(last_ids)))}
        # un arqueo anterior a la última apertura es de otra caja: ya no cuenta
        opened = dict(db.execute(select(PettyCashMove.store_id, func.max(PettyCashMove.add_time)).where(
            PettyCashMove.store_id.in_(having), PettyCashMove.type == "APERTURA").group_by(PettyCashMove.store_id)).all())
        last_counts = select(func.max(PettyCashCount.id)).where(PettyCashCount.store_id.in_(having)).group_by(PettyCashCount.store_id)
        counts = {c.store_id: c for c in db.scalars(select(PettyCashCount).where(PettyCashCount.id.in_(last_counts)))}
    out = []
    for sid, name in stores.items():
        b = boxes.get(sid)
        if b is None or not b.active:
            out.append(BoxOut(store_id=sid, store_name=name, mode=REEMBOLSO, fund=0, opened_on=None, balance=0,
                              to_replenish=0, to_replenish_count=0, pending=None, observed=None, count=None))
            continue
        m, f = last.get(sid), free.get(sid, (Decimal(0), 0))
        out.append(BoxOut(
            store_id=sid, store_name=name, mode=CAJA, fund=b.fund, opened_on=b.opened_on,
            balance=Decimal(moved.get(sid) or 0) - Decimal(spent.get(sid) or 0), to_replenish=f[0], to_replenish_count=f[1],
            pending=_move_out(m, name) if m and m.status == "PENDIENTE" else None,
            observed=_move_out(m, name) if m and m.status == "OBSERVADO" else None,
            count=_count_out(counts[sid]) if sid in counts and counts[sid].add_time >= opened[sid] else None))
    return out


@router.get("/petty-cash", response_model=BoxList)
def list_boxes(store_id: int | None = None, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
               user: Employee = Depends(get_current_user)):
    """Forma de trabajo de cada sede y, si es caja chica, su saldo."""
    only = scoped(store_id, scope)
    stores = {s.id: s.name for s in scope_info(db, user).stores if only is None or s.id == only}
    rows = _boxes(db, stores)
    return BoxList(data=rows, total=len(rows), is_manager=_is_manager(db, user))


@router.get("/petty-cash/{store_id}/kardex", response_model=ApiList[KardexRow])
def kardex(store_id: int, take: int = Query(100, ge=1, le=1000), scope: int | None = Depends(store_scope),
           db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Entradas y gastos de la caja en el orden en que se registraron, con el saldo que quedó (lo último primero)."""
    _my_store(db, user, store_id, scope)
    rows: list[KardexRow] = []
    for m in db.scalars(select(PettyCashMove).where(PettyCashMove.store_id == store_id, PettyCashMove.status == "HECHO")):
        rows.append(KardexRow(kind="MOVIMIENTO", id=m.id, at=m.decided_time or m.add_time, date=m.date, type=m.type,
                              detail=" · ".join(x for x in (m.method, m.reference, m.note) if x), by=m.decided_by or m.add_by,
                              amount=m.amount, balance=0))
    for e, cat in db.execute(select(Expense, ExpenseCategory.name).join(ExpenseCategory, ExpenseCategory.id == Expense.category_id)
                             .where(Expense.store_id == store_id, Expense.mode == CAJA, Expense.voided.is_(False))):
        rows.append(KardexRow(kind="GASTO", id=e.id, at=e.add_time, date=e.date, type=cat, detail=e.description, by=e.add_by,
                              amount=-e.amount, balance=0))
    rows.sort(key=lambda r: (r.at, r.kind == "GASTO", r.id))
    total = Decimal(0)
    for r in rows:
        total += r.amount
        r.balance = total
    return ApiList(data=rows[::-1][:take], total=len(rows))


def _my_store(db: Session, user: Employee, store_id: int, scope: int | None) -> None:
    check_store(store_id, scope, "caja")
    if store_id not in {s.id for s in scope_info(db, user).stores}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Caja de otra tienda")


def _not_future(d: date) -> None:
    if d > date.today():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La fecha de entrega no puede ser futura")


def _open_box(db: Session, store_id: int) -> PettyCash:
    box = get_box(db, store_id, lock=True)
    if box is None or not box.active:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Esta sede no trabaja con caja chica")
    return box


def _pending(db: Session, store_id: int) -> PettyCashMove | None:
    return db.scalar(select(PettyCashMove).where(PettyCashMove.store_id == store_id, PettyCashMove.status == "PENDIENTE")
                     .with_for_update())


def _pending_count(db: Session, store_id: int) -> PettyCashCount | None:
    return db.scalar(select(PettyCashCount).where(PettyCashCount.store_id == store_id, PettyCashCount.status == "PENDIENTE")
                     .with_for_update())


def _add_move(db: Session, store_id: int, type_: str, amount: Decimal, body: HandIn, user: Employee) -> PettyCashMove:
    m = PettyCashMove(store_id=store_id, type=type_, status="HECHO", amount=amount, date=body.date, method=body.method,
                      reference=_clean(body.reference), note=_clean(body.note), add_by=user.fullname, add_by_id=user.id,
                      add_time=datetime.now())
    db.add(m)
    db.flush()
    return m


def _one(db: Session, store_id: int) -> ApiResponse[BoxOut]:
    return ApiResponse(data=_boxes(db, {store_id: _store_name(db, store_id)})[0])


def _tell_store(db: Session, store_id: int, user: Employee, title: str, body: str) -> None:
    """Avisa a quienes ven los gastos de esa sede."""
    ids = set(db.scalars(select(Access.employee_id).where(Access.store_id == store_id, Access.active.is_not(False))))
    to = [i for i in ids if user_perms(db, i).allows((UI["gastos"],), "view")]
    if to:
        realtime.notify(title, body, users=to, exclude=[user.id], link=LINK)


@router.post("/petty-cash/{store_id}/open", response_model=ApiResponse[BoxOut])
def open_box(store_id: int, body: FundIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
             user: Employee = Depends(get_current_user)):
    """La sede pasa a trabajar con caja chica: el gerente le entrega el fondo."""
    _manager_only(db, user)
    _my_store(db, user, store_id, scope)
    _not_future(body.date)
    box = get_box(db, store_id, lock=True)
    if box is not None and box.active:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Esta sede ya trabaja con caja chica")
    if box is None:
        box = PettyCash(store_id=store_id)
        db.add(box)
    box.active, box.fund, box.opened_on, box.upd_by, box.upd_time = True, body.fund, body.date, user.fullname, datetime.now()
    _add_move(db, store_id, "APERTURA", body.fund, body, user)
    db.commit()
    _tell_store(db, store_id, user, "Tu sede ahora usa caja chica",
                f"{user.fullname} abrió la caja de {_store_name(db, store_id)} con S/ {body.fund:,.2f}")
    return _one(db, store_id)


@router.post("/petty-cash/{store_id}/fund", response_model=ApiResponse[BoxOut])
def change_fund(store_id: int, body: FundIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
                user: Employee = Depends(get_current_user)):
    """Sube el fondo (el gerente entrega la diferencia) o lo baja (la sede la devuelve)."""
    _manager_only(db, user)
    _my_store(db, user, store_id, scope)
    _not_future(body.date)
    box = _open_box(db, store_id)
    diff = body.fund - box.fund
    if diff == 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "El fondo ya es de ese monto")
    left = balance(db, store_id, lock=True)
    if -diff > left:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"En la caja quedan S/ {left:,.2f}: no se pueden devolver S/ {-diff:,.2f}. Entrega antes la reposición.")
    box.fund, box.upd_by, box.upd_time = body.fund, user.fullname, datetime.now()
    _add_move(db, store_id, "AUMENTO" if diff > 0 else "REDUCCION", diff, body, user)
    db.commit()
    _tell_store(db, store_id, user, "Cambió el fondo de caja chica",
                f"{user.fullname} fijó el fondo de {_store_name(db, store_id)} en S/ {body.fund:,.2f}")
    return _one(db, store_id)


@router.post("/petty-cash/{store_id}/close", response_model=ApiResponse[BoxOut])
def close_box(store_id: int, body: HandIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
              user: Employee = Depends(get_current_user)):
    """La sede devuelve el saldo y vuelve a trabajar con reembolso; los gastos de la caja quedan cerrados."""
    _manager_only(db, user)
    _my_store(db, user, store_id, scope)
    _not_future(body.date)
    box = _open_box(db, store_id)
    if _pending(db, store_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Hay una reposición por atender: entrégala u obsérvala antes de cerrar la caja")
    if _pending_count(db, store_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Hay un arqueo con diferencia por decidir: resuélvelo antes de cerrar la caja")
    left = balance(db, store_id, lock=True)
    m = _add_move(db, store_id, "CIERRE", -left, body, user)
    _link(db, store_id, m)
    box.active, box.upd_by, box.upd_time = False, user.fullname, datetime.now()
    db.commit()
    _tell_store(db, store_id, user, "Tu sede ahora trabaja con reembolso",
                f"{user.fullname} cerró la caja chica de {_store_name(db, store_id)}. Saldo devuelto: S/ {left:,.2f}")
    return _one(db, store_id)


def _link(db: Session, store_id: int, m: PettyCashMove) -> None:
    """Incluye en el movimiento los gastos de caja que todavía no están en ninguno (quedan bloqueados)."""
    db.execute(update(Expense).where(Expense.store_id == store_id, Expense.mode == CAJA, Expense.voided.is_(False),
                                     Expense.move_id.is_(None)).values(move_id=m.id).execution_options(synchronize_session=False))


@router.post("/petty-cash/{store_id}/request", response_model=ApiResponse[MoveOut], status_code=201)
def request_replenish(store_id: int, body: RequestIn, scope: int | None = Depends(store_scope),
                      db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """La sede pide que le repongan lo gastado desde la última reposición."""
    _my_store(db, user, store_id, scope)
    _open_box(db, store_id)
    if _pending(db, store_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ya hay una reposición esperando al gerente")
    m = PettyCashMove(store_id=store_id, type="REPOSICION", status="PENDIENTE", amount=0, note=_clean(body.note),
                      add_by=user.fullname, add_by_id=user.id, add_time=datetime.now())
    db.add(m)
    db.flush()
    _link(db, store_id, m)
    amount, count = db.execute(select(func.coalesce(func.sum(Expense.amount), 0), func.count())
                               .where(Expense.move_id == m.id)).one()
    if count == 0:
        db.rollback()
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No hay gastos de caja por reponer")
    m.amount = Decimal(str(amount))
    db.commit()
    store = _store_name(db, store_id)
    realtime.notify("Reposición de caja chica por entregar",
                    f"{user.fullname} pide S/ {m.amount:,.2f} para {store} ({count} {'gasto' if count == 1 else 'gastos'})",
                    screens=ADMIN_SCREENS, exclude=[user.id], link=LINK)
    return ApiResponse(data=_move_out(m, store))


def _move(db: Session, user: Employee, move_id: int, scope: int | None) -> PettyCashMove:
    m = db.get(PettyCashMove, move_id)
    if m is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Movimiento de caja no encontrado")
    _my_store(db, user, m.store_id, scope)
    return m


@router.get("/petty-cash-moves/{move_id}", response_model=ApiResponse[MoveDetail])
def move_detail(move_id: int, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
                user: Employee = Depends(get_current_user)):
    """Movimiento con los gastos que incluye (para que el gerente revise la reposición)."""
    m = _move(db, user, move_id, scope)
    store = _store_name(db, m.store_id)
    rows = db.execute(select(Expense, ExpenseCategory.name).join(ExpenseCategory, ExpenseCategory.id == Expense.category_id)
                      .where(Expense.move_id == m.id).order_by(Expense.date, Expense.id)).all()
    return ApiResponse(data=MoveDetail(**_move_out(m, store).model_dump(), expenses=[_out(e, store, c) for e, c in rows]))


def _waiting(db: Session, user: Employee, move_id: int, scope: int | None) -> PettyCashMove:
    _manager_only(db, user)
    m = _move(db, user, move_id, scope)
    get_box(db, m.store_id, lock=True)
    db.refresh(m, with_for_update=True)
    if m.status != "PENDIENTE":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Esta reposición ya se atendió")
    return m


@router.post("/petty-cash-moves/{move_id}/deliver", response_model=ApiResponse[MoveOut])
def deliver(move_id: int, body: HandIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
            user: Employee = Depends(get_current_user)):
    """El gerente entrega el dinero de la reposición: el saldo de la caja vuelve a subir."""
    _not_future(body.date)
    m = _waiting(db, user, move_id, scope)
    m.status, m.date, m.method, m.reference = "HECHO", body.date, body.method, _clean(body.reference)
    m.decided_by, m.decided_time = user.fullname, datetime.now()
    if body.note:
        m.note = (_clean(f"{m.note or ''} Gerente: {body.note}") or "")[:500]
    db.commit()
    store = _store_name(db, m.store_id)
    if m.add_by_id:
        realtime.notify("Reposición de caja entregada", f"{user.fullname} repuso S/ {m.amount:,.2f} en la caja de {store}",
                        users=[m.add_by_id], exclude=[user.id], link=LINK, tone="ok")
    return ApiResponse(data=_move_out(m, store))


@router.post("/petty-cash-moves/{move_id}/observe", response_model=ApiResponse[MoveOut])
def observe(move_id: int, body: ObserveIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
            user: Employee = Depends(get_current_user)):
    """El gerente devuelve la reposición: sus gastos se liberan para corregirlos y volver a pedirla."""
    m = _waiting(db, user, move_id, scope)
    m.status, m.observation = "OBSERVADO", _clean(body.observation)
    m.decided_by, m.decided_time = user.fullname, datetime.now()
    db.execute(update(Expense).where(Expense.move_id == m.id).values(move_id=None).execution_options(synchronize_session=False))
    db.commit()
    store = _store_name(db, m.store_id)
    if m.add_by_id:
        realtime.notify("Reposición observada", f"{user.fullname} observó la reposición de {store}: «{m.observation}»",
                        users=[m.add_by_id], exclude=[user.id], link=LINK, tone="bad")
    return ApiResponse(data=_move_out(m, store))


# ---------- arqueo ----------
@router.get("/petty-cash/{store_id}/counts", response_model=ApiList[CountOut])
def list_counts(store_id: int, take: int = Query(20, ge=1, le=200), scope: int | None = Depends(store_scope),
                db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Arqueos de la caja, los últimos primero."""
    _my_store(db, user, store_id, scope)
    mine = PettyCashCount.store_id == store_id
    rows = db.scalars(select(PettyCashCount).where(mine).order_by(PettyCashCount.id.desc()).limit(take)).all()
    return ApiList(data=[_count_out(c) for c in rows], total=db.scalar(select(func.count(PettyCashCount.id)).where(mine)) or 0)


@router.post("/petty-cash/{store_id}/count", response_model=ApiResponse[CountOut], status_code=201)
def count_box(store_id: int, body: CountIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
              user: Employee = Depends(get_current_user)):
    """Registra el dinero contado. Con diferencia queda pendiente del gerente; el saldo todavía no cambia."""
    if not (user_perms(db, user.id).allows((UI["gastos"],), "add") or _is_manager(db, user)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No tienes permiso para registrar el arqueo")
    _my_store(db, user, store_id, scope)
    _open_box(db, store_id)
    left = balance(db, store_id, lock=True)
    if body.expected != left:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"El saldo cambió mientras contabas: ahora es S/ {left:,.2f}. Revisa el conteo y vuelve a guardar.")
    counted = sum((Decimal(k) * n for k, n in body.detail.items()), body.digital).quantize(Decimal("0.01"))
    diff, note = counted - left, _clean(body.note)
    if diff and len(note or "") < 3:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Explica por qué falta o sobra dinero")
    old = _pending_count(db, store_id)
    if old:
        old.status = "REEMPLAZADO"
    c = PettyCashCount(store_id=store_id, status="PENDIENTE" if diff else "CUADRADO", expected=left, counted=counted,
                       difference=diff, digital=body.digital, detail=json.dumps(body.detail), note=note, add_by=user.fullname,
                       add_by_id=user.id, add_time=datetime.now())
    db.add(c)
    db.commit()
    if diff:
        realtime.notify("Arqueo de caja con diferencia",
                        f"{user.fullname} contó la caja de {_store_name(db, store_id)}: {_diff_text(diff)}. «{note}»",
                        screens=ADMIN_SCREENS, exclude=[user.id], link=LINK, tone="bad")
    return ApiResponse(data=_count_out(c))


def _diff_text(diff: Decimal) -> str:
    return f"{'faltan' if diff < 0 else 'sobran'} S/ {abs(diff):,.2f}"


@router.post("/petty-cash-counts/{count_id}/resolve", response_model=ApiResponse[CountOut])
def resolve_count(count_id: int, body: ResolveIn, scope: int | None = Depends(store_scope), db: Session = Depends(get_db),
                  user: Employee = Depends(get_current_user)):
    """El gerente ajusta la caja a lo contado o la mantiene. Al ajustar cambia también el fondo: si no, la reposición
    nunca volvería a completarlo. Para volver al monto de antes se usa «Cambiar fondo»."""
    _manager_only(db, user)
    c = db.get(PettyCashCount, count_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Arqueo no encontrado")
    _my_store(db, user, c.store_id, scope)
    box = _open_box(db, c.store_id)
    db.refresh(c, with_for_update=True)
    if c.status != "PENDIENTE":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Este arqueo ya se resolvió")
    note, now = _clean(body.note), datetime.now()
    if body.action == "MANTENER":
        if len(note or "") < 3:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Indica a la sede qué debe hacer con la diferencia")
        c.status = "MANTENIDO"
    else:
        left = balance(db, c.store_id, lock=True)
        if left + c.difference < 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"En la caja ya solo quedan S/ {left:,.2f}: pide a la sede que vuelva a contar")
        m = PettyCashMove(store_id=c.store_id, type="AJUSTE", status="HECHO", amount=c.difference, date=now.date(),
                          note=c.note, add_by=user.fullname, add_by_id=user.id, add_time=now)
        db.add(m)
        db.flush()
        c.status, c.move_id = "AJUSTADO", m.id
        box.fund, box.upd_by, box.upd_time = max(box.fund + c.difference, Decimal(0)), user.fullname, now
    c.decision_note, c.decided_by, c.decided_time = note, user.fullname, now
    db.commit()
    if c.add_by_id:
        what = "ajustó el saldo a lo contado" if c.status == "AJUSTADO" else "mantuvo el saldo"
        realtime.notify("Arqueo de caja resuelto",
                        f"{user.fullname} {what} en {_store_name(db, c.store_id)} ({_diff_text(c.difference)})" + (f": «{note}»" if note else ""),
                        users=[c.add_by_id], exclude=[user.id], link=LINK, tone="ok" if c.status == "AJUSTADO" else "bad")
    return ApiResponse(data=_count_out(c))
