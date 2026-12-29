"""Préstamos personales (antes en GNSIS NEXT): bandeja, detalle, pagos, registro y aprobación.

Los préstamos del sistema anterior se copian con ``app.tools.sync_ploans`` (con sus mismos id). Los registrados aquí
usan id desde LOCAL_ID para no chocar con una nueva copia. Flujo: se registra «Pendiente» → un usuario con permiso
de editar en Gestión de préstamos lo aprueba (asigna código, fecha y cronograma: «En curso») o lo rechaza."""

from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import Select, case, func, or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.listing import Day, Listing, Number, Sort, Table, Text
from app.models import (Agreement, Customer, Employee, PaymentMethod, PLoan, PLoanCustomerInfo, PLoanInstallment,
                        PLoanPayment, PLoanRestructuring)
from app.permissions import UI
from app.realtime import realtime
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.services.deletions import DeletionPendingOut, DeletionRequestOut, ReasonIn, create_request, pending_for, pending_out
from app.services.deletions import to_out as deletion_out
from app.services.ploan_calc import schedule

router = APIRouter(prefix="/ploans", tags=["préstamos personales"], dependencies=[Depends(get_current_user)])
ZERO = Decimal(0)
ACTIVE = ("En curso", "Aplazado")
LOCAL_ID, LOCAL_INSTALLMENT_ID = 1_000_000, 100_000_000
PENDING, APPROVED, REJECTED = "Pendiente", "En curso", "Rechazado"  # préstamos vigentes (aplazado = con cuotas pasadas al mes siguiente)


class PLoanRow(BaseModel):
    id: int
    code: str | None
    doc_number: str | None
    customer_id: int | None
    customer_name: str | None
    codmod: str | None
    agreement: str | None
    paymentmethod: str | None
    granted_amount: Decimal
    monthly_installment: Decimal
    installment_count: int
    total_amount: Decimal
    paid_amount: Decimal
    pending_amount: Decimal
    record_status: str | None
    loan_status: str | None
    approval_date: datetime | None
    record_date: datetime | None
    responsible_name: str | None


class PLoanInstallmentOut(BaseModel):
    id: int
    num: int
    due_date: date
    capital_amount: Decimal
    interest_amount: Decimal
    additional_amount: Decimal
    total_amount: Decimal
    amount_to_pay: Decimal
    paid_amount: Decimal
    paid_date: date | None
    status: str | None
    restructured: bool
    active: bool


class PLoanPaymentOut(BaseModel):
    id: int
    loan_id: int | None
    loan_code: str | None
    doc_number: str | None = None
    customer_name: str | None = None
    agreement: str | None = None
    receipt_number: str | None
    amount: Decimal
    paymentmethod: str | None = None
    installments: str | None
    status: str | None
    note: str | None
    record_date: datetime | None
    responsible_name: str | None


class PLoanRestructuringOut(BaseModel):
    id: int
    loan_id: int | None
    loan_code: str | None
    type: str | None
    correlative: str | None
    restructured_amount: Decimal
    new_amount: Decimal
    installments: str | None
    active: bool
    record_date: datetime | None
    responsible_name: str | None


class PLoanDetail(PLoanRow):
    requested_amount: Decimal
    interest_rate: Decimal
    interest_type: str | None
    interest_total: Decimal
    tcea: Decimal | None
    grace_period: int
    payment_day: int | None
    currency: str
    deposit_bank: str | None
    deposit_account: str | None
    observation: str | None
    is_refinanced: bool
    approver_name: str | None
    customer_info: dict | None
    installments: list[PLoanInstallmentOut]
    payments: list[PLoanPaymentOut]
    restructurings: list[PLoanRestructuringOut]
    deletion_pending: DeletionPendingOut | None = None


def _name():
    return func.coalesce(Customer.fullname1, func.concat(Customer.lastpatname, " ", Customer.lastmatname, " ", Customer.firstname))


# Cuotas cuyo saldo pasó a otra cuota (aplazar crea una cuota nueva con el monto y deja ésta «Aplazada»)
MOVED = ("Aplazada", "Reprogramada", "Refinanciada")


def _paid_subq():
    # amount_to_pay es el saldo que falta (total = saldo + pagado); el de las cuotas aplazadas ya no se debe aquí
    due = PLoanInstallment.paid_amount + case((PLoanInstallment.status.in_(MOVED), 0), else_=PLoanInstallment.amount_to_pay)
    return (select(PLoanInstallment.loan_id, func.sum(PLoanInstallment.paid_amount).label("paid"),
                   func.sum(due).label("due"))
            .where(PLoanInstallment.active.is_(True)).group_by(PLoanInstallment.loan_id).subquery())


PAID = _paid_subq()


def _base(q, agreement_id, record_status, loan_status, date_from, date_to) -> Select:
    paid = PAID
    stmt = (select(PLoan, _name().label("customer_name"), Customer.ca_modularcode, Agreement.shortname,
                   PaymentMethod.name, func.coalesce(paid.c.paid, 0), func.coalesce(paid.c.due, 0))
            .outerjoin(Customer, Customer.id == PLoan.customer_id)
            .outerjoin(Agreement, Agreement.id == PLoan.agreement_id)
            .outerjoin(PaymentMethod, PaymentMethod.id == PLoan.paymentmethod_id)
            .outerjoin(paid, paid.c.loan_id == PLoan.id)
            .where(PLoan.deleted.is_(False)))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(PLoan.doc_number.like(like), PLoan.code.like(like), _name().like(like),
                              Customer.ca_modularcode.like(like)))
    if agreement_id:
        stmt = stmt.where(PLoan.agreement_id == agreement_id)
    if record_status:
        stmt = stmt.where(PLoan.record_status == record_status)
    if loan_status:
        stmt = stmt.where(PLoan.loan_status == loan_status)
    if date_from:
        stmt = stmt.where(func.coalesce(PLoan.approval_date, PLoan.record_date) >= date_from)
    if date_to:
        stmt = stmt.where(func.date(func.coalesce(PLoan.approval_date, PLoan.record_date)) <= date_to)
    return stmt


def _row(r) -> PLoanRow:
    loan, name, codmod, agr, pm, paid, due = r
    paid, due = Decimal(paid or 0), Decimal(due or 0)
    return PLoanRow(id=loan.id, code=loan.code, doc_number=loan.doc_number, customer_id=loan.customer_id,
                    customer_name=name, codmod=codmod, agreement=agr, paymentmethod=pm,
                    granted_amount=loan.granted_amount, monthly_installment=loan.monthly_installment,
                    installment_count=loan.installment_count, total_amount=loan.total_amount, paid_amount=paid,
                    pending_amount=max(due - paid, ZERO), record_status=loan.record_status, loan_status=loan.loan_status,
                    approval_date=loan.approval_date, record_date=loan.record_date, responsible_name=loan.responsible_name)


_day = func.coalesce(PLoan.approval_date, PLoan.record_date)
_paid = func.coalesce(PAID.c.paid, 0)
LOANS = Table([_day.desc(), PLoan.id.desc()], PLoan.id, approval_date=Sort(_day), doc_number=Text(PLoan.doc_number), customer_name=Text(_name()),
              agreement=Sort(Agreement.shortname), paymentmethod=Sort(PaymentMethod.name), code=Text(PLoan.code), granted=Number(PLoan.granted_amount),
              monthly=Number(PLoan.monthly_installment), paid=Number(_paid), pending=Number(func.coalesce(PAID.c.due, 0) - _paid),
              record_state=Sort(PLoan.record_status), loan_state=Sort(PLoan.loan_status), responsible=Text(PLoan.responsible_name))


@router.get("", response_model=ApiList[PLoanRow])
def list_loans(
    t: Listing = Depends(LOANS),
    q: str | None = Query(None, description="DNI, código modular, nombre o código de préstamo"),
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    record_status: str | None = None,
    loan_status: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=250),
    db: Session = Depends(get_db),
):
    base = t.where(_base(q, agreement_id, record_status, loan_status, date_from, date_to))
    if paymentmethod_id:
        base = base.where(PLoan.paymentmethod_id == paymentmethod_id)
    total = db.scalar(select(func.count()).select_from(base.with_only_columns(PLoan.id).subquery())) or 0
    rows = db.execute(t.order(base).offset((page - 1) * take).limit(take)).all()
    return ApiList(data=[_row(r) for r in rows], total=total)


@router.get("/summary")
def summary(db: Session = Depends(get_db)):
    """Totales para la cabecera de la bandeja y los filtros de estado."""
    paid = _paid_subq()
    by = lambda col: [{"value": v, "count": n} for v, n in db.execute(  # noqa: E731
        select(col, func.count()).where(PLoan.deleted.is_(False)).group_by(col).order_by(func.count().desc())).all() if v]
    active = (select(func.count(PLoan.id), func.coalesce(func.sum(PLoan.granted_amount), 0),
                     func.coalesce(func.sum(paid.c.due - paid.c.paid), 0))
              .outerjoin(paid, paid.c.loan_id == PLoan.id)
              .where(PLoan.deleted.is_(False), PLoan.record_status.in_(ACTIVE)))
    n, granted, pending = db.execute(active).one()
    last = db.scalar(select(func.max(PLoan.synced_at)))
    return {"success": True, "data": {"record_statuses": by(PLoan.record_status), "loan_statuses": by(PLoan.loan_status),
                                      "active_count": n, "active_granted": granted, "active_pending": pending,
                                      "synced_at": last}}


PAYMENTS = Table([PLoanPayment.record_date.desc(), PLoanPayment.id.desc()], PLoanPayment.id, date=Day(PLoanPayment.record_date), doc_number=Text(PLoan.doc_number),
                 customer_name=Text(_name()), agreement=Sort(Agreement.shortname), loan_code=Text(PLoanPayment.loan_code), receipt=Text(PLoanPayment.receipt_number),
                 paymentmethod=Sort(PaymentMethod.name), amount=Number(PLoanPayment.amount), state=Sort(PLoanPayment.status), responsible=Text(PLoanPayment.responsible_name))


@router.get("/payments", response_model=ApiList[PLoanPaymentOut])
def list_payments(t: Listing = Depends(PAYMENTS), q: str | None = None, agreement_id: int | None = None, paymentmethod_id: int | None = None,
                  payment_status: str | None = Query(None, max_length=30), page: int = Query(1, ge=1), take: int = Query(25, ge=1, le=250), db: Session = Depends(get_db)):
    stmt = (select(PLoanPayment, PLoan.doc_number, _name(), Agreement.shortname, PaymentMethod.name)
            .outerjoin(PLoan, PLoan.id == PLoanPayment.loan_id)
            .outerjoin(Customer, Customer.id == PLoan.customer_id)
            .outerjoin(Agreement, Agreement.id == PLoan.agreement_id)
            .outerjoin(PaymentMethod, PaymentMethod.id == PLoanPayment.paymentmethod_id)
            .where(PLoanPayment.deleted.is_(False)))
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(PLoan.doc_number.like(like), PLoanPayment.loan_code.like(like), _name().like(like),
                              PLoanPayment.receipt_number.like(like)))
    for col, value in ((PLoan.agreement_id, agreement_id), (PLoanPayment.paymentmethod_id, paymentmethod_id), (PLoanPayment.status, payment_status)):
        if value:
            stmt = stmt.where(col == value)
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(PLoanPayment.id).subquery())) or 0
    rows = db.execute(t.order(stmt).offset((page - 1) * take).limit(take)).all()
    return ApiList(total=total, data=[_payment(p, dni, name, agr, pm) for p, dni, name, agr, pm in rows])


def _payment(p: PLoanPayment, dni=None, name=None, agr=None, pm=None) -> PLoanPaymentOut:
    return PLoanPaymentOut(id=p.id, loan_id=p.loan_id, loan_code=p.loan_code, doc_number=dni, customer_name=name,
                           agreement=agr, receipt_number=p.receipt_number, amount=p.amount, paymentmethod=pm,
                           installments=p.installments, status=p.status, note=p.note, record_date=p.record_date,
                           responsible_name=p.responsible_name)


def _restr(r: PLoanRestructuring) -> PLoanRestructuringOut:
    return PLoanRestructuringOut(id=r.id, loan_id=r.loan_id, loan_code=r.loan_code, type=r.type, correlative=r.correlative,
                                 restructured_amount=r.restructured_amount, new_amount=r.new_amount,
                                 installments=r.installments, active=r.active, record_date=r.record_date,
                                 responsible_name=r.responsible_name)


@router.get("/{loan_id}", response_model=ApiResponse[PLoanDetail])
def get_loan(loan_id: int, db: Session = Depends(get_db)):
    r = db.execute(_base(None, None, None, None, None, None).where(PLoan.id == loan_id)).first()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Préstamo no encontrado")
    loan = r[0]
    insts = db.scalars(select(PLoanInstallment).where(PLoanInstallment.loan_id == loan_id)
                       .order_by(PLoanInstallment.num, PLoanInstallment.id)).all()
    pays = db.scalars(select(PLoanPayment).where(PLoanPayment.loan_id == loan_id, PLoanPayment.deleted.is_(False))
                      .order_by(PLoanPayment.record_date)).all()
    restr = db.scalars(select(PLoanRestructuring).where(PLoanRestructuring.loan_id == loan_id)
                       .order_by(PLoanRestructuring.record_date)).all()
    info = db.get(PLoanCustomerInfo, loan.customer_id) if loan.customer_id else None
    pm_names = dict(db.execute(select(PaymentMethod.id, PaymentMethod.name)).all())
    return ApiResponse(data=PLoanDetail(
        **_row(r).model_dump(), requested_amount=loan.requested_amount, interest_rate=loan.interest_rate,
        interest_type=loan.interest_type,
        # con cuotas aplazadas la suma repetiría el interés: la cuota nueva lo lleva otra vez
        interest_total=sum((i.interest_amount for i in insts if i.active), ZERO)
        if insts and not any(i.status in MOVED for i in insts) else max(loan.total_amount - loan.granted_amount, ZERO),
        tcea=loan.tcea, grace_period=loan.grace_period, payment_day=loan.payment_day, currency=loan.currency,
        deposit_bank=loan.deposit_bank, deposit_account=loan.deposit_account, observation=loan.observation,
        is_refinanced=loan.is_refinanced, approver_name=loan.approver_name,
        customer_info=None if info is None else {"income": info.income, "net_income": info.net_income,
                                                 "credit_limit": info.credit_limit, "condition_code": info.condition_code,
                                                 "is_client": info.is_client},
        installments=[PLoanInstallmentOut.model_validate(i, from_attributes=True) for i in insts],
        payments=[_payment(p, pm=pm_names.get(p.paymentmethod_id)) for p in pays],
        restructurings=[_restr(x) for x in restr], deletion_pending=pending_out(db, "ploan", loan.id)))


# ------------------------------------------------------------------ registro y aprobación

class QuoteIn(BaseModel):
    amount: Decimal = Field(gt=0, le=100000)
    interest_rate: Decimal = Field(ge=0, le=100)
    installment_count: int = Field(ge=1, le=60)
    payment_day: int = Field(ge=1, le=31)
    grace_period: int = Field(0, ge=0, le=12)
    start: date | None = None  # fecha de aprobación supuesta (hoy)


class QuoteRow(BaseModel):
    num: int
    due_date: date
    capital: Decimal
    interest: Decimal
    total: Decimal


class QuoteOut(BaseModel):
    interest_total: Decimal
    total_amount: Decimal
    monthly_installment: Decimal
    rows: list[QuoteRow]


def _quote(body: QuoteIn) -> QuoteOut:
    rows = schedule(body.amount, body.interest_rate, body.installment_count, body.payment_day,
                    body.start or date.today(), body.grace_period)
    interest = sum((r.interest for r in rows), ZERO)
    return QuoteOut(interest_total=interest, total_amount=body.amount + interest, monthly_installment=rows[0].total,
                    rows=[QuoteRow(num=r.num, due_date=r.due_date, capital=r.capital, interest=r.interest, total=r.total)
                          for r in rows])


@router.post("/quote", response_model=ApiResponse[QuoteOut])
def quote(body: QuoteIn):
    """Cronograma de prueba (no guarda nada)."""
    return ApiResponse(data=_quote(body))


class CustomerLoanInfo(BaseModel):
    customer_id: int
    name: str | None
    dni: str | None
    codmod: str | None
    agreement_id: int | None
    agreement: str | None
    income: Decimal | None
    net_income: Decimal | None
    credit_limit: Decimal | None
    condition_code: str | None
    active_loans: int
    active_debt: Decimal
    pending_requests: int
    suggested_payment_day: int
    suggested_rate: Decimal


@router.get("/customer/{customer_id}", response_model=ApiResponse[CustomerLoanInfo])
def customer_info(customer_id: int, db: Session = Depends(get_db)):
    """Datos para evaluar a un socio antes de registrarle un préstamo."""
    c = db.get(Customer, customer_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Socio no encontrado")
    info = db.get(PLoanCustomerInfo, customer_id)
    paid = _paid_subq()
    n, debt = db.execute(select(func.count(PLoan.id), func.coalesce(func.sum(paid.c.due - paid.c.paid), 0))
                         .outerjoin(paid, paid.c.loan_id == PLoan.id)
                         .where(PLoan.customer_id == customer_id, PLoan.deleted.is_(False),
                                PLoan.record_status.in_(ACTIVE))).one()
    pending = db.scalar(select(func.count(PLoan.id)).where(PLoan.customer_id == customer_id,
                                                           PLoan.deleted.is_(False), PLoan.record_status == PENDING)) or 0
    # día de pago y tasa más usados en su convenio (como lo hacía el sistema anterior), si no 30 y 17 %
    common = lambda col: db.scalar(select(col).where(PLoan.agreement_id == c.agreement_id, col.is_not(None),  # noqa: E731
                                                     PLoan.interest_rate > 0)
                                   .group_by(col).order_by(func.count().desc()).limit(1))
    agr = db.get(Agreement, c.agreement_id) if c.agreement_id else None
    return ApiResponse(data=CustomerLoanInfo(
        customer_id=c.id, name=c.fullname1 or f"{c.lastpatname} {c.lastmatname} {c.firstname}", dni=c.dni,
        codmod=c.ca_modularcode, agreement_id=c.agreement_id, agreement=agr.shortname if agr else None,
        income=info.income if info else None, net_income=info.net_income if info else None,
        credit_limit=info.credit_limit if info else None, condition_code=info.condition_code if info else None,
        active_loans=n, active_debt=Decimal(debt or 0), pending_requests=pending,
        suggested_payment_day=(common(PLoan.payment_day) or 30) if c.agreement_id else 30,
        suggested_rate=(common(PLoan.interest_rate) or Decimal(17)) if c.agreement_id else Decimal(17)))


class PLoanIn(QuoteIn):
    customer_id: int
    agreement_id: int | None = None
    paymentmethod_id: int
    deposit_bank: str | None = Field(None, max_length=80)
    deposit_account: str | None = Field(None, max_length=40)
    observation: str | None = Field(None, max_length=1000)


def _next_id(db: Session, col, floor: int) -> int:
    return max(db.scalar(select(func.max(col))) or 0, floor) + 1


@router.post("", response_model=ApiResponse[PLoanDetail], status_code=status.HTTP_201_CREATED)
def create_loan(body: PLoanIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    c = db.get(Customer, body.customer_id)
    if c is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Socio no encontrado")
    if db.get(PaymentMethod, body.paymentmethod_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Modo de pago no válido")
    agreement_id = body.agreement_id or c.agreement_id
    q = _quote(body)
    with realtime.lock(["ploan:new"], "Otra persona está registrando un préstamo; intenta de nuevo"):
        loan = PLoan(id=_next_id(db, PLoan.id, LOCAL_ID), code=None, customer_id=c.id, doc_number=c.dni,
                     agreement_id=agreement_id, paymentmethod_id=body.paymentmethod_id, currency="PEN",
                     requested_amount=body.amount, granted_amount=body.amount, interest_rate=body.interest_rate,
                     interest_type="Simple", installment_count=body.installment_count,
                     monthly_installment=q.monthly_installment, total_amount=q.total_amount, grace_period=body.grace_period,
                     payment_day=body.payment_day, deposit_bank=(body.deposit_bank or "").strip() or None,
                     deposit_account=(body.deposit_account or "").strip() or None,
                     observation=(body.observation or "").strip() or None, record_status=PENDING, loan_status="Al día",
                     record_date=datetime.now(), recorder_id=user.id, responsible_name=user.fullname)
        db.add(loan)
        db.commit()
    realtime.notify("Préstamo por aprobar", f"{user.fullname} registró un préstamo de S/ {body.amount:,.2f} para "
                    f"{loan.doc_number or ''} en {body.installment_count} cuota{'' if body.installment_count == 1 else 's'}",
                    screens=[UI["prestamos"]], action="edit", exclude=[user.id], link=f"/prestamos?ver={loan.id}", tone="warn")
    return get_loan(loan.id, db)


class DecisionIn(BaseModel):
    note: str | None = Field(None, max_length=500)


def _pending_loan(db: Session, loan_id: int) -> PLoan:
    loan = db.get(PLoan, loan_id)
    if loan is None or loan.deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Préstamo no encontrado")
    if pending_for(db, "ploan", loan_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Hay una solicitud para eliminar este préstamo: espera la decisión del administrador")
    if loan.record_status != PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, f"El préstamo ya no está pendiente (está «{loan.record_status}»)")
    return loan


def _next_code(db: Session) -> str:
    """Continúa la numeración actual (la de los últimos préstamos aprobados; hay códigos antiguos más altos)."""
    recent = db.scalars(select(PLoan.code).where(PLoan.code.is_not(None), PLoan.approval_date.is_not(None))
                        .order_by(PLoan.approval_date.desc()).limit(50)).all()
    nums = [int(x) for x in recent if x and x.isdigit()]
    n = (max(nums) if nums else 0) + 1
    while db.scalar(select(PLoan.id).where(PLoan.code == f"{n:06d}")):
        n += 1
    return f"{n:06d}"


@router.post("/{loan_id}/approve", response_model=ApiResponse[PLoanDetail])
def approve(loan_id: int, body: DecisionIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    with realtime.lock([f"ploan:{loan_id}", "ploan:code"], "Otra persona está aprobando un préstamo ahora; intenta de nuevo"):
        loan = _pending_loan(db, loan_id)
        now = datetime.now()
        rows = schedule(loan.granted_amount, loan.interest_rate, loan.installment_count, loan.payment_day or 30,
                        now.date(), loan.grace_period)
        next_id = _next_id(db, PLoanInstallment.id, LOCAL_INSTALLMENT_ID)
        for k, r in enumerate(rows):
            db.add(PLoanInstallment(id=next_id + k, loan_id=loan.id, num=r.num, due_date=r.due_date, capital_amount=r.capital,
                                    interest_amount=r.interest, additional_amount=ZERO, total_amount=r.total,
                                    amount_to_pay=r.total, paid_amount=ZERO, status="Pendiente"))
        loan.code, loan.approval_date, loan.record_status = _next_code(db), now, APPROVED
        loan.approver_id, loan.approver_name = user.id, user.fullname
        loan.monthly_installment = rows[0].total
        if body.note and body.note.strip():
            loan.observation = ((loan.observation or "") + f"\nAprobación: {body.note.strip()}").strip()[:1000]
        db.commit()
    _notify_decision(loan, user, True, body.note)
    return get_loan(loan.id, db)


@router.post("/{loan_id}/reject", response_model=ApiResponse[PLoanDetail])
def reject(loan_id: int, body: DecisionIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    note = (body.note or "").strip()
    if len(note) < 3:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Escribe el motivo del rechazo")
    with realtime.lock([f"ploan:{loan_id}"], "Otra persona está decidiendo este préstamo ahora"):
        loan = _pending_loan(db, loan_id)
        loan.record_status, loan.approver_id, loan.approver_name = REJECTED, user.id, user.fullname
        loan.observation = ((loan.observation or "") + f"\nRechazo ({datetime.now():%d/%m/%Y}): {note}").strip()[:1000]
        db.commit()
    _notify_decision(loan, user, False, note)
    return get_loan(loan.id, db)


def _notify_decision(loan: PLoan, user: Employee, ok: bool, note: str | None) -> None:
    if not loan.recorder_id:
        return
    realtime.notify(f"Préstamo {'aprobado' if ok else 'rechazado'}",
                    f"{user.fullname} {'aprobó' if ok else 'rechazó'} el préstamo de S/ {loan.granted_amount:,.2f} "
                    f"({loan.doc_number or ''})" + (f" · código {loan.code}" if ok else "")
                    + (f": «{note.strip()}»" if note and note.strip() else ""),
                    users=[loan.recorder_id], exclude=[user.id], link=f"/prestamos?ver={loan.id}",
                    tone="ok" if ok else "bad")


# ------------------------------------------------------------------ eliminación (con aprobación)

def _loan_for_deletion(db: Session, loan_id: int) -> PLoan:
    stmt = select(PLoan).where(PLoan.id == loan_id)
    loan = db.scalar(stmt.with_for_update() if db.get_bind().dialect.name != "sqlite" else stmt)
    if loan is None or loan.deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Préstamo no encontrado")
    paid = db.scalar(select(func.count(PLoanPayment.id)).where(PLoanPayment.loan_id == loan.id, PLoanPayment.deleted.is_(False)))
    if paid:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"El préstamo tiene {paid} pago{'' if paid == 1 else 's'} registrado{'' if paid == 1 else 's'}: "
                            "no se puede eliminar un préstamo con cobros")
    return loan


def _label(loan: PLoan) -> str:
    return f"Préstamo {loan.code}" if loan.code else f"Préstamo #{loan.id} (sin aprobar)"


@router.post("/{loan_id}/delete", response_model=ApiResponse[DeletionRequestOut], status_code=status.HTTP_201_CREATED)
def request_loan_deletion(loan_id: int, body: ReasonIn, db: Session = Depends(get_db),
                          user: Employee = Depends(get_current_user)):
    """Pide eliminar el préstamo (mal ingresado, duplicado, desistió el socio…). Queda pendiente hasta que un
    administrador lo apruebe en Registros eliminados. Solo préstamos sin pagos."""
    loan = _loan_for_deletion(db, loan_id)
    c = db.get(Customer, loan.customer_id) if loan.customer_id else None
    when = loan.approval_date or loan.record_date
    req = create_request(db, entity_type="ploan", entity_id=loan.id, document=_label(loan),
                         party=(c.fullname1 if c else None) or loan.doc_number, amount=loan.granted_amount,
                         entity_date=when.date() if when else None, reason=body.reason, user=user)
    db.commit()
    realtime.notify("Solicitud de eliminación por aprobar", f"{user.fullname} pide eliminar el {req.document.lower()} "
                    f"({req.party or '—'}): «{req.reason}»", screens=[UI["registros_eliminados"]], action="delete",
                    exclude=[user.id], link="/admin/eliminados", tone="warn")
    return ApiResponse(data=deletion_out(req))


def execute_loan_deletion(db: Session, loan_id: int, reason: str, requested_by: str, user: Employee) -> None:
    """Elimina el préstamo (lo llama la aprobación; no hace commit). No borra filas: lo marca eliminado y desactiva
    su cronograma, así deja de contar en la bandeja, en la deuda del socio y en Procesar pagos."""
    loan = _loan_for_deletion(db, loan_id)
    stamp = (f"ELIMINADO {date.today():%d/%m/%Y}; solicitado por {requested_by}, aprobado por {user.fullname}: {reason}")
    loan.deleted = True
    loan.observation = ((loan.observation or "") + "\n" + stamp).strip()[:1000]
    for i in db.scalars(select(PLoanInstallment).where(PLoanInstallment.loan_id == loan.id)):
        i.active = False
