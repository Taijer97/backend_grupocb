"""Cálculos de saldo de créditos, como en el sistema anterior.

- Pagado de una cuota = suma de pagos (no borrados) asociados a la cuota.
- Descontado = suma de descuentos (condonaciones, tabla discount) de la cuota.
- Cuota cerrada → saldo 0 (lo no pagado se arrastró a una cuota adicional).
- Cuota abierta → saldo = monto − pagado − descontado.
- Saldo del crédito = suma de saldos de sus cuotas; pagado = suma de pagos del crédito.
"""

from datetime import date
from decimal import Decimal

from sqlalchemy import Select, and_, case, func, literal, select
from sqlalchemy.orm import Session

from app.models import Credit, CreditUnion, Discount, Installment, Payment

ZERO = Decimal("0.00")


def paid_by_installment(credit_ids=None):
    stmt = select(Payment.installment_id.label("iid"), func.sum(Payment.amount).label("paid")).where(
        Payment.deleted.is_not(True), Payment.installment_id.is_not(None)
    )
    if credit_ids is not None:
        stmt = stmt.where(Payment.credit_id.in_(credit_ids))
    return stmt.group_by(Payment.installment_id).subquery()


def discounted_by_installment(credit_ids=None):
    stmt = select(Discount.installment_id.label("iid"), func.sum(Discount.amount).label("disc")).where(
        Discount.deleted.is_not(True), Discount.installment_id.is_not(None)
    )
    if credit_ids is not None:
        stmt = stmt.where(Discount.credit_id.in_(credit_ids))
    return stmt.group_by(Discount.installment_id).subquery()


def credit_aggregates(today: date, credit_ids=None):
    """Subconsultas por crédito: pagado, saldo y cuotas vencidas.
    Con ``credit_ids`` se limitan a esos créditos (mucho más rápido en listados)."""
    pbi = paid_by_installment(credit_ids)
    dbi = discounted_by_installment(credit_ids)
    remaining = Installment.amount - func.coalesce(pbi.c.paid, 0) - func.coalesce(dbi.c.disc, 0)
    open_rem = case((Installment.closed.is_(False), remaining), else_=literal(0))
    inst = (
        select(
            Installment.credit_id.label("cid"),
            func.sum(open_rem).label("open_debt"),  # saldo de cuotas abiertas
            func.sum(func.coalesce(dbi.c.disc, 0)).label("disc"),
            func.sum(case((and_(Installment.closed.is_(False), Installment.date < today, remaining > 0), 1), else_=0)).label("overdue"),
        )
        .outerjoin(pbi, pbi.c.iid == Installment.id)
        .outerjoin(dbi, dbi.c.iid == Installment.id)
        .where(*([Installment.credit_id.in_(credit_ids)] if credit_ids is not None else []))
        .group_by(Installment.credit_id)
        .subquery()
    )
    paid = (
        # Como el sistema anterior: «pagado» son los pagos de cuotas; la cuota inicial (pago sin cuota) no cuenta.
        select(Payment.credit_id.label("cid"), func.sum(Payment.amount).label("paid"))
        .where(Payment.deleted.is_not(True), Payment.credit_id.is_not(None), Payment.installment_id.is_not(None),
               Payment.installment_id != 0,
               *([Payment.credit_id.in_(credit_ids)] if credit_ids is not None else []))
        .group_by(Payment.credit_id)
        .subquery()
    )
    refin = (
        select(CreditUnion.origin_id.label("cid"), func.max(CreditUnion.target_id).label("target"))
        .where(*([CreditUnion.origin_id.in_(credit_ids)] if credit_ids is not None else []))
        .group_by(CreditUnion.origin_id)
        .subquery()
    )
    return inst, paid, refin


def overdue_exists(credit_id_col, today: date):
    """EXISTS: el crédito tiene alguna cuota abierta, vencida y con saldo."""
    paid = (
        select(func.coalesce(func.sum(Payment.amount), 0))
        .where(Payment.installment_id == Installment.id, Payment.deleted.is_not(True))
        .scalar_subquery()
    ) + (
        select(func.coalesce(func.sum(Discount.amount), 0))
        .where(Discount.installment_id == Installment.id, Discount.deleted.is_not(True))
        .scalar_subquery()
    )
    return (
        select(Installment.id)
        .where(Installment.credit_id == credit_id_col, Installment.closed.is_(False), Installment.date < today,
               Installment.amount > paid)
        .exists()
    )


def sort_aggregates():
    """Solo para ORDENAR todo el listado por pagado / descontado / saldo: sumas directas por crédito, sin pasar por
    las cuotas (credit_aggregates arma subconsultas anidadas sobre todas las cuotas y tarda ~10 s con la BD completa).
    Dan los mismos montos: «pagado» = pagos de cuotas; «descontado» = descuentos de las cuotas del crédito."""
    paid = (
        select(Payment.credit_id.label("cid"), func.sum(Payment.amount).label("paid"))
        .where(Payment.deleted.is_not(True), Payment.credit_id.is_not(None), Payment.installment_id.is_not(None),
               Payment.installment_id != 0)
        .group_by(Payment.credit_id)
        .subquery()
    )
    disc = (
        select(Installment.credit_id.label("cid"), func.sum(Discount.amount).label("disc"))
        .join(Installment, Installment.id == Discount.installment_id)
        .where(Discount.deleted.is_not(True))
        .group_by(Installment.credit_id)
        .subquery()
    )
    return paid, disc


def debt_expr(inst, paid):
    """Saldo como en el sistema anterior: monto − cuota inicial − pagado − descontado (no la suma de las cuotas
    abiertas, que puede diferir unos céntimos por redondeo del cronograma)."""
    return (Credit.amount - func.coalesce(Credit.downpayment, 0) - func.coalesce(paid.c.paid, 0)
            - func.coalesce(inst.c.disc, 0))


def with_aggregates(stmt: Select, credit_id_col, today: date, credit_ids=None) -> tuple[Select, tuple]:
    inst, paid, refin = credit_aggregates(today, credit_ids)
    stmt = (
        stmt.outerjoin(inst, inst.c.cid == credit_id_col)
        .outerjoin(paid, paid.c.cid == credit_id_col)
        .outerjoin(refin, refin.c.cid == credit_id_col)
        .add_columns(
            func.coalesce(paid.c.paid, 0).label("paid_amount"),
            debt_expr(inst, paid).label("debt"),
            func.coalesce(inst.c.overdue, 0).label("overdue"),
            refin.c.target.label("refinanced_into"),
        )
    )
    return stmt, (inst, paid, refin)


def status_of(paid_flag: bool | None, debt: Decimal, refinanced_into: int | None) -> str:
    if refinanced_into:
        return "REFINANCED"
    if paid_flag or debt <= 0:
        return "PAID"
    return "PENDING"


def installment_rows(db: Session, credit_id: int, today: date) -> list[dict]:
    pbi = paid_by_installment([credit_id])
    dbi = discounted_by_installment([credit_id])
    rows = db.execute(
        select(Installment, func.coalesce(pbi.c.paid, 0), func.coalesce(dbi.c.disc, 0))
        .outerjoin(pbi, pbi.c.iid == Installment.id)
        .outerjoin(dbi, dbi.c.iid == Installment.id)
        .where(Installment.credit_id == credit_id)
        .order_by(Installment.num)
    ).all()
    out = []
    for i, paid, disc in rows:
        paid = Decimal(paid).quantize(Decimal("0.01"))
        disc = Decimal(disc).quantize(Decimal("0.01"))
        debt = ZERO if i.closed else max(i.amount - paid - disc, ZERO)
        out.append({"id": i.id, "num": i.num, "date": i.date, "amount": i.amount, "additional": bool(i.additional),
                    "closed": bool(i.closed), "paid_amount": paid, "discounted_amount": disc, "debt": debt,
                    "overdue": debt > 0 and i.date < today})
    return out
