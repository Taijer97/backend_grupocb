"""Préstamos personales › Gestionar deuda (aplazar, reprogramar, refinanciar) y Aplazamiento masivo.

Las reglas están en ``services/ploan_restructure``. Aquí solo se listan los préstamos y se toman los bloqueos: los
mismos de Procesar pagos (``ploan-inst:<id>``), para que nadie cobre una cuota mientras otro la mueve."""

import calendar
import json
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import Date, bindparam, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, undefer

from app.database import get_db
from app.listing import Day, Listing, Number, Sort, Table, Text
from app.models import Agreement, Customer, Employee, PaymentMethod, PLoan, PLoanInstallment, PLoanRestructuring
from app.realtime import realtime
from app.routers.ploans import _name
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.services import ploan_restructure as svc
from app.services.ploan_calc import add_months
from app.services.ploan_collect import ACTIVE_LOANS

router = APIRouter(prefix="/ploans/debt", tags=["préstamos personales"], dependencies=[Depends(get_current_user)])
ZERO = Decimal(0)
KINDS = {"reprogram": svc.REPROGRAM, "refinance": svc.REFINANCE}
BUSY = "Otra persona está cobrando o reestructurando estas cuotas ahora. Espera a que termine y vuelve a cargar"


@contextmanager
def _saving(db: Session, installment_ids: Iterable[int], loan_ids: Iterable[int] = ()) -> Iterator[None]:
    keys = [f"ploan-inst:{i}" for i in installment_ids] + [f"ploan:{i}" for i in loan_ids] + ["ploan:restructure"]
    with realtime.lock(keys, BUSY):
        yield
        try:
            db.commit()
        except IntegrityError as e:  # otra operación tomó el mismo número de cuota a la vez
            db.rollback()
            raise svc.conflict(BUSY) from e


def _filters(stmt, q: str | None, agreement_id: int | None, paymentmethod_id: int | None):
    stmt = stmt.where(PLoan.deleted.is_(False), PLoan.record_status.in_(ACTIVE_LOANS))
    if agreement_id:
        stmt = stmt.where(PLoan.agreement_id == agreement_id)
    if paymentmethod_id:
        stmt = stmt.where(PLoan.paymentmethod_id == paymentmethod_id)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(PLoan.doc_number.like(like), PLoan.code.like(like), _name().like(like),
                              Customer.ca_modularcode.like(like)))
    return stmt


def _joined(*cols):
    return (select(*cols).select_from(PLoanInstallment).join(PLoan, PLoan.id == PLoanInstallment.loan_id)
            .outerjoin(Customer, Customer.id == PLoan.customer_id).outerjoin(Agreement, Agreement.id == PLoan.agreement_id)
            .outerjoin(PaymentMethod, PaymentMethod.id == PLoan.paymentmethod_id))


# ------------------------------------------------------------------ consultas

class DebtLoanRow(BaseModel):
    id: int
    code: str | None
    doc_number: str | None
    customer_name: str | None
    agreement: str | None
    record_status: str | None
    balance: Decimal
    open_count: int
    overdue_count: int
    overdue_amount: Decimal
    next_due: date
    deferred_count: int


_I, _TODAY = PLoanInstallment, bindparam("today", callable_=date.today, type_=Date, unique=True)
_late = case((_I.due_date < _TODAY, 1), else_=0)
_late_amount, _balance, _next = func.sum(_late * _I.amount_to_pay), func.sum(_I.amount_to_pay), func.min(_I.due_date)
LOANS = Table([_next, PLoan.id], PLoan.id, customer_name=Text(_name()), doc_number=Text(PLoan.doc_number), agreement=Sort(Agreement.shortname), code=Text(PLoan.code),
              next_due=Day(_next, having=True), overdue_amount=Number(_late_amount, having=True), balance=Number(_balance, having=True), state=Sort(PLoan.record_status))


@router.get("/loans", response_model=ApiList[DebtLoanRow])
def debt_loans(t: Listing = Depends(LOANS), record_status: str | None = Query(None, max_length=30), q: str | None = None, agreement_id: int | None = None, overdue: bool = False,
               page: int = Query(1, ge=1), take: int = Query(25, ge=1, le=250), db: Session = Depends(get_db)):
    """Préstamos vigentes con saldo, primero los más atrasados."""
    I = PLoanInstallment
    stmt = _filters(_joined(PLoan.id, PLoan.code, PLoan.doc_number, _name(), Agreement.shortname, PLoan.record_status,
                            _balance, func.count(I.id), func.sum(_late), _late_amount, _next), q, agreement_id, None)
    if record_status:
        stmt = stmt.where(PLoan.record_status == record_status)
    stmt = t.having(t.where(stmt))
    stmt = stmt.where(*svc.open_filter()).group_by(PLoan.id, PLoan.code, PLoan.doc_number, _name(), Agreement.shortname,
                                                   PLoan.record_status)
    if overdue:
        stmt = stmt.having(_next < _TODAY)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(t.order(stmt).offset((page - 1) * take).limit(take)).all()
    moved = dict(db.execute(select(I.loan_id, func.count()).where(I.loan_id.in_([r[0] for r in rows]), I.active.is_(True),
                                                                  I.status == "Aplazada").group_by(I.loan_id)).all())
    return ApiList(total=total, data=[
        DebtLoanRow(id=r[0], code=r[1], doc_number=r[2], customer_name=r[3], agreement=r[4], record_status=r[5], balance=r[6],
                    open_count=r[7], overdue_count=r[8], overdue_amount=r[9], next_due=r[10], deferred_count=moved.get(r[0], 0))
        for r in rows])


class DueRow(BaseModel):
    id: int
    loan_id: int
    loan_code: str | None
    num: int
    due_date: date
    payment_day: int
    amount: Decimal
    paid_amount: Decimal
    doc_number: str | None
    customer_name: str | None
    agreement: str | None
    paymentmethod: str | None


@router.get("/due", response_model=ApiList[DueRow])
def due_installments(year: int = Query(ge=2000, le=2100), month: int = Query(ge=1, le=12), q: str | None = None,
                     agreement_id: int | None = None, paymentmethod_id: int | None = None, db: Session = Depends(get_db)):
    """Cuotas sin cobrar que vencen hasta el fin de ese mes (incluye las atrasadas)."""
    I = PLoanInstallment
    end = date(year, month, calendar.monthrange(year, month)[1])
    stmt = _filters(_joined(I, PLoan, _name(), Agreement.shortname, PaymentMethod.name), q, agreement_id, paymentmethod_id)
    rows = db.execute(stmt.where(*svc.open_filter(), I.due_date <= end).order_by(Agreement.shortname, _name(), I.due_date, I.num)).all()
    return ApiList(total=len(rows), data=[
        DueRow(id=i.id, loan_id=loan.id, loan_code=loan.code, num=i.num, due_date=i.due_date,
               payment_day=loan.payment_day or i.due_date.day, amount=i.amount_to_pay, paid_amount=i.paid_amount,
               doc_number=loan.doc_number, customer_name=name, agreement=agr, paymentmethod=pm) for i, loan, name, agr, pm in rows])


class HistoryRow(BaseModel):
    id: int
    loan_id: int | None
    loan_code: str | None
    customer_name: str | None
    doc_number: str | None
    type: str | None
    correlative: str | None
    batch: bool
    installments: str | None
    restructured_amount: Decimal
    new_amount: Decimal
    record_date: datetime | None
    responsible_name: str | None
    note: str | None
    active: bool
    undone_by: str | None
    undone_at: datetime | None
    undone_reason: str | None


class BatchRow(BaseModel):
    batch: str
    record_date: datetime | None
    responsible_name: str | None
    loans: int
    active_loans: int
    amount: Decimal


class HistoryOut(ApiList[HistoryRow]):
    batches: list[BatchRow]


_R = PLoanRestructuring
HISTORY = Table([_R.id.desc()], _R.id, date=Day(_R.record_date), type=Sort(_R.type), customer_name=Text(_name()), loan_code=Text(_R.loan_code),
                moved=Number(_R.restructured_amount), new_amount=Number(_R.new_amount), responsible=Text(_R.responsible_name))


@router.get("/history", response_model=HistoryOut)
def history(t: Listing = Depends(HISTORY), kind: str | None = Query(None, max_length=40), active: bool | None = None, q: str | None = None, mass: bool = False, page: int = Query(1, ge=1), take: int = Query(25, ge=1, le=250),
            db: Session = Depends(get_db)):
    """Operaciones hechas; con ``mass``, agrupadas por aplazamiento masivo (en ``batches``)."""
    R = PLoanRestructuring
    if mass:
        g = (select(R.correlative, func.min(R.record_date), func.min(R.responsible_name), func.count(),
                    func.sum(case((R.active.is_(True), 1), else_=0)), func.sum(R.restructured_amount))
             .where(R.correlative.like("AM-%")).group_by(R.correlative))
        total = db.scalar(select(func.count()).select_from(g.subquery())) or 0
        rows = db.execute(g.order_by(R.correlative.desc()).offset((page - 1) * take).limit(take)).all()
        return HistoryOut(data=[], total=total, batches=[
            BatchRow(batch=b, record_date=at, responsible_name=by, loans=n, active_loans=a, amount=amt) for b, at, by, n, a, amt in rows])
    stmt = (select(R, _name(), PLoan.doc_number).options(undefer(R.detail)).outerjoin(PLoan, PLoan.id == R.loan_id)
            .outerjoin(Customer, Customer.id == PLoan.customer_id))
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(R.loan_code.like(like), PLoan.doc_number.like(like), _name().like(like), R.correlative.like(like)))
    if kind:
        stmt = stmt.where(R.type == kind)
    if active is not None:
        stmt = stmt.where(R.active.is_(active))
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(R.id).subquery())) or 0
    out = []
    for r, name, dni in db.execute(t.order(stmt).offset((page - 1) * take).limit(take)).all():
        d = json.loads(r.detail) if r.detail else {}
        u = d.get("undone") or {}
        out.append(HistoryRow(
            id=r.id, loan_id=r.loan_id, loan_code=r.loan_code, customer_name=name, doc_number=dni, type=r.type,
            correlative=r.correlative, batch=(r.correlative or "").startswith("AM-"), installments=r.installments,
            restructured_amount=r.restructured_amount, new_amount=r.new_amount, record_date=r.record_date,
            responsible_name=r.responsible_name, note=d.get("note"), active=r.active, undone_by=u.get("by"),
            undone_at=u.get("at"), undone_reason=u.get("reason")))
    return HistoryOut(data=out, total=total, batches=[])


# ------------------------------------------------------------------ un préstamo

class DoneOut(BaseModel):
    id: int
    correlative: str | None
    installments: str | None
    new_amount: Decimal


def _done(r: PLoanRestructuring) -> ApiResponse[DoneOut]:
    return ApiResponse(data=DoneOut(id=r.id, correlative=r.correlative, installments=r.installments, new_amount=r.new_amount))


class DeferIn(BaseModel):
    loan_id: int
    installment_ids: list[int] = Field(min_length=1, max_length=120)
    months: int = Field(1, ge=1, le=12, description="Meses que se corre cada cuota")
    note: str | None = Field(None, max_length=500)


@router.post("/defer", response_model=ApiResponse[DoneOut])
def defer_one(body: DeferIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    with _saving(db, body.installment_ids, [body.loan_id]):
        recs = svc.defer(db, body.installment_ids, lambda i, loan: add_months(i.due_date, body.months, loan.payment_day or i.due_date.day),
                         user, body.note, loan_id=body.loan_id)
    return _done(recs[0])


class PlanIn(BaseModel):
    loan_id: int
    kind: Literal["reprogram", "refinance"]
    installment_count: int = Field(ge=1, le=60)
    payment_day: int = Field(ge=1, le=31)
    first_month: date  # cualquier día del mes de la primera cuota
    interest_rate: Decimal | None = Field(None, ge=0, le=100)  # solo al refinanciar


class PlanRow(BaseModel):
    num: int
    due_date: date
    capital: Decimal
    interest: Decimal
    total: Decimal


class PlanOut(BaseModel):
    balance: Decimal
    capital: Decimal
    interest: Decimal
    new_total: Decimal
    replaced: list[int]
    rows: list[PlanRow]


def _loan(db: Session, loan_id: int) -> PLoan:
    loan = db.get(PLoan, loan_id)
    if loan is None or loan.deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Préstamo no encontrado")
    return loan


def _first(body: PlanIn) -> date:
    if body.first_month.replace(day=1) < date.today().replace(day=1):
        raise svc.bad("La primera cuota no puede ser de un mes pasado")
    return body.first_month


@router.post("/quote", response_model=ApiResponse[PlanOut])
def quote_plan(body: PlanIn, db: Session = Depends(get_db)):
    """Cronograma de prueba (no guarda nada)."""
    old, capital, rows = svc.plan(db, _loan(db, body.loan_id), KINDS[body.kind], body.installment_count, body.payment_day,
                                  _first(body), body.interest_rate)
    interest = sum((r.interest for r in rows), ZERO)
    return ApiResponse(data=PlanOut(balance=sum((i.amount_to_pay for i in old), ZERO), capital=capital, interest=interest,
                                    new_total=capital + interest, replaced=[i.num for i in old],
                                    rows=[PlanRow(num=r.num, due_date=r.due_date, capital=r.capital, interest=r.interest, total=r.total)
                                          for r in rows]))


class RestructureIn(PlanIn):
    expected_balance: Decimal  # el saldo que se vio al calcular
    note: str | None = Field(None, max_length=500)


@router.post("/restructure", response_model=ApiResponse[DoneOut])
def restructure_one(body: RestructureIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    ids = db.scalars(select(PLoanInstallment.id).where(PLoanInstallment.loan_id == body.loan_id, *svc.open_filter())).all()
    with _saving(db, ids, [body.loan_id]):
        rec = svc.restructure(db, _loan(db, body.loan_id), KINDS[body.kind], body.installment_count, body.payment_day,
                              _first(body), body.interest_rate, body.expected_balance, user, body.note)
    return _done(rec)


class UndoIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


def _new_ids(recs: list[PLoanRestructuring]) -> list[int]:
    return [i for r in recs if r.detail for i in json.loads(r.detail)["new"]]


@router.post("/{restructuring_id}/undo", response_model=ApiResponse[None])
def undo_one(restructuring_id: int, body: UndoIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    recs = svc.load(db, PLoanRestructuring.id == restructuring_id)
    if not recs:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No se encontró la reestructuración")
    with _saving(db, _new_ids(recs), [recs[0].loan_id] if recs[0].loan_id else []):
        if failed := svc.undo(db, recs, user, body.reason.strip()):
            raise svc.conflict(f"No se puede deshacer: {failed[0][1]}")
    return ApiResponse(data=None)


# ------------------------------------------------------------------ aplazamiento masivo

class MassDeferIn(BaseModel):
    installment_ids: list[int] = Field(min_length=1, max_length=3000)
    target: date  # cualquier día del mes al que pasan
    note: str | None = Field(None, max_length=500)


class MassDeferOut(BaseModel):
    batch: str
    loans: int
    installments: int
    amount: Decimal


@router.post("/mass-defer", response_model=ApiResponse[MassDeferOut])
def mass_defer(body: MassDeferIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Pasa las cuotas elegidas al mes indicado, cada una al día de pago de su préstamo. Todo o nada."""
    if body.target.replace(day=1) < date.today().replace(day=1):
        raise svc.bad("No se puede aplazar a un mes pasado")
    batch = f"AM-{datetime.now():%y%m%d-%H%M%S}"
    first = body.target.replace(day=1)
    with _saving(db, set(body.installment_ids)):
        recs = svc.defer(db, body.installment_ids, lambda i, loan: add_months(first, 0, loan.payment_day or i.due_date.day),
                         user, body.note, batch)
    return ApiResponse(data=MassDeferOut(batch=batch, loans=len(recs), installments=len(set(body.installment_ids)),
                                         amount=sum((r.restructured_amount for r in recs), ZERO)))


class MassUndoIn(UndoIn):
    batch: str = Field(pattern=r"^AM-\d{6}-\d{6}$")


class MassUndoOut(BaseModel):
    undone: int
    failed: list[str]


@router.post("/mass-undo", response_model=ApiResponse[MassUndoOut])
def mass_undo(body: MassUndoIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Deshace un aplazamiento masivo. Los préstamos que ya tuvieron cobros o cambios se quedan como están y se informan."""
    recs = svc.load(db, PLoanRestructuring.correlative == body.batch, PLoanRestructuring.active.is_(True))
    if not recs:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ese aplazamiento no existe o ya se deshizo")
    with _saving(db, _new_ids(recs)):
        failed = svc.undo(db, recs, user, body.reason.strip())
    return ApiResponse(data=MassUndoOut(undone=len(recs) - len(failed),
                                        failed=[f"Préstamo {r.loan_code or r.loan_id}: {why}" for r, why in failed]))
