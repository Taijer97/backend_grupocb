"""Ficha del socio en la Evaluación crediticia: sus datos, el avance de cada contrato vigente, su historial y préstamos.

Es solo informativa: el cálculo de liquidez no usa nada de aquí.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models import Credit, CreditUnion, Customer, Installment, Payment, PLoan
from app.services.credits import ZERO, discounted_by_installment, paid_by_installment

CENT = Decimal("0.01")


class CreditProgress(BaseModel):
    store: str | None = None
    salesman: str | None = None
    paymentmethod: str | None = None
    financed: Decimal = ZERO  # monto menos la cuota inicial
    installments: int = 0  # cuotas del cronograma, sin las adicionales
    pending: int = 0  # cuotas con saldo, también las adicionales
    carried: int = 0  # cuotas adicionales: se crean al cierre con lo que no se llegó a pagar
    paid_amount: Decimal = ZERO
    overdue_count: int = 0
    overdue_amount: Decimal = ZERO
    overdue_since: date | None = None
    last_installment_date: date | None = None  # vencimiento de la última cuota pendiente
    last_payment_date: date | None = None
    last_payment_amount: Decimal | None = None


class LoanBrief(BaseModel):
    id: int
    code: str | None
    status: str | None
    debt: Decimal
    monthly: Decimal
    overdue: int
    next_due: date | None


class CreditRecord(BaseModel):
    """Todos sus contratos con la cooperativa."""

    total: int = 0
    open: int = 0
    paid: int = 0
    refinanced: int = 0
    since: date | None = None  # fecha del primero
    last_payment_date: date | None = None
    last_payment_amount: Decimal | None = None


def _age(born: date | None, today: date) -> int | None:
    if born is None:
        return None
    years = today.year - born.year - ((today.month, today.day) < (born.month, born.day))
    return years if 0 < years < 120 else None


def person(c: Customer, today: date) -> dict:
    phones = list(dict.fromkeys(p.strip() for p in (c.phonemobile, c.phone) if p and p.strip()))
    return dict(
        id=c.id, name=c.fullname1 or f"{c.lastpatname} {c.lastmatname} {c.firstname}".strip(),
        agreement=c.agreement.shortname if c.agreement else None, workcenter=c.workcenter.name if c.workcenter else None,
        workcenter_place=c.workcenter.ubigeo.label if c.workcenter and c.workcenter.ubigeo else None,
        appointment=c.cw_appointment, condition=c.ca_conditioncode, modular_code=c.ca_modularcode,
        income=c.ca_income, net_income=c.ca_netincome, credit_limit=c.ca_creditlimit,
        phone=phones[0] if phones else None, phones=phones, email=c.email, birthday=c.birthday, age=_age(c.birthday, today),
        address=c.address, place=c.ubigeo.label if c.ubigeo else None)


def _last_payments(db: Session, credit_ids: list[int]) -> dict[int, tuple[date, Decimal]]:
    """Último día en que pagó cada crédito y cuánto pagó ese día."""
    rows = db.execute(select(Payment.credit_id, Payment.date, func.sum(Payment.amount))
                      .where(Payment.credit_id.in_(credit_ids), Payment.deleted.is_not(True), Payment.amount > 0)
                      .group_by(Payment.credit_id, Payment.date).order_by(Payment.date)).all()
    return {cid: (day, Decimal(amount).quantize(CENT)) for cid, day, amount in rows}  # queda el más reciente


def record_and_progress(db: Session, customer_id: int, open_ids: list[int], today: date) -> tuple[CreditRecord, dict[int, CreditProgress]]:
    credits = db.scalars(select(Credit).where(Credit.customer_id == customer_id, Credit.deleted.is_not(True))
                         .options(selectinload(Credit.store), selectinload(Credit.paymentmethod))).all()
    if not credits:
        return CreditRecord(), {}
    ids = [c.id for c in credits]
    refinanced = set(db.scalars(select(CreditUnion.origin_id).where(CreditUnion.origin_id.in_(ids))))
    last = _last_payments(db, ids)
    latest = max((day for day, _ in last.values()), default=None)
    record = CreditRecord(
        total=len(ids), open=len(open_ids), refinanced=len(refinanced), paid=len(set(ids) - refinanced - set(open_ids)),
        since=min(c.date for c in credits), last_payment_date=latest,
        last_payment_amount=sum((a for day, a in last.values() if day == latest), ZERO) if latest else None)
    if not open_ids:
        return record, {}

    out = {c.id: CreditProgress(financed=c.amount - (c.downpayment or ZERO), store=c.store.name if c.store else None, salesman=c.salesman or None,
                                paymentmethod=c.paymentmethod.name if c.paymentmethod else None)
           for c in credits if c.id in set(open_ids)}
    for cid, p in out.items():
        if cid in last:
            p.last_payment_date, p.last_payment_amount = last[cid]
    paid, disc = paid_by_installment(open_ids), discounted_by_installment(open_ids)
    rows = db.execute(
        select(Installment.credit_id, Installment.date, Installment.amount, Installment.closed, Installment.additional,
               func.coalesce(paid.c.paid, 0), func.coalesce(disc.c.disc, 0))
        .outerjoin(paid, paid.c.iid == Installment.id).outerjoin(disc, disc.c.iid == Installment.id)
        .where(Installment.credit_id.in_(open_ids)).order_by(Installment.date, Installment.num)).all()
    for cid, day, amount, closed, additional, got, off in rows:
        p = out[cid]
        got = Decimal(got).quantize(CENT)
        left = ZERO if closed else max(amount - got - Decimal(off).quantize(CENT), ZERO)
        p.paid_amount += got
        if additional:
            p.carried += 1
        else:
            p.installments += 1
        if left > 0:
            p.pending += 1
            p.last_installment_date = day
            if day < today:
                p.overdue_count += 1
                p.overdue_amount += left
                p.overdue_since = p.overdue_since or day
    return record, out


def loans(db: Session, customer_id: int, today: date) -> list[LoanBrief]:
    from app.services.ploan_collect import customer_loans

    rows = customer_loans(db, [customer_id], today).get(customer_id, [])
    if not rows:
        return []
    monthly = dict(db.execute(select(PLoan.id, PLoan.monthly_installment).where(PLoan.id.in_([r["id"] for r in rows]))).all())
    return [LoanBrief(**r, monthly=monthly.get(r["id"]) or ZERO) for r in rows]
