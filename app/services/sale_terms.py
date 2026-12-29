"""Facturas al crédito: las cuotas por cobrar de una venta y la forma de pago que cada factura informó a SUNAT.

- ``SaleInstallment``: lo que el cliente debe de la venta. Al cobrar una cuota se registra el pago y queda enlazado.
- ``EDocInstallment``: las cuotas tal como salieron en la factura; no cambian al cobrar.
- Lo que el cliente paga al comprar (la inicial) es un pago normal: total − suma de las cuotas.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from app.database import engine
from app.models import EDocInstallment, Payment, PaymentMethod, SaleInstallment
from app.schemas import InstallmentIn

SQL = "2026-12-29_facturas_al_credito.sql"
MAX = 60
_ready = False


def ready() -> bool:
    global _ready
    if not _ready:
        _ready = inspect(engine).has_table("edoc_installment")
    return _ready


class TermOut(BaseModel):
    num: int
    date: date
    amount: Decimal


class TermsError(Exception):
    """Mensaje para el usuario."""


def check(rows: list[InstallmentIn], total: Decimal, day: date) -> None:
    """Lo que pide SUNAT: cuotas con vencimiento posterior a la emisión y que no superen el total."""
    if not rows:
        return
    if not ready():
        raise TermsError(f"Falta ejecutar sql/{SQL} en la base de datos.")
    if len(rows) > MAX:
        raise TermsError(f"Una factura al crédito admite hasta {MAX} cuotas")
    if rows[0].date <= day:
        raise TermsError("La primera cuota debe vencer después de la fecha de la factura")
    if any(b.date <= a.date for a, b in zip(rows, rows[1:])):
        raise TermsError("Las fechas de las cuotas deben ir en orden y no repetirse")
    if (s := sum(r.amount for r in rows)) > total:
        raise TermsError(f"Las cuotas suman S/ {s:.2f} y la factura es de S/ {total:.2f}")


def of_doc(db: Session, doc_id: int) -> list[EDocInstallment]:
    if not ready():
        return []
    return list(db.scalars(select(EDocInstallment).where(EDocInstallment.edoc_id == doc_id).order_by(EDocInstallment.num)))


def unpaid(db: Session, sale_id: int, lock: bool = False) -> list[SaleInstallment]:
    if not ready():
        return []
    stmt = select(SaleInstallment).where(SaleInstallment.sale_id == sale_id, SaleInstallment.payment_id.is_(None)).order_by(SaleInstallment.num)
    return list(db.scalars(stmt.with_for_update() if lock else stmt))


def save(db: Session, sale_id: int, rows: list[InstallmentIn]) -> None:
    """Las cuotas por cobrar de la venta pasan a ser estas; las ya cobradas quedan como están."""
    for old in unpaid(db, sale_id, lock=True):
        db.delete(old)
    db.flush()
    last = db.scalar(select(func.max(SaleInstallment.num)).where(SaleInstallment.sale_id == sale_id)) or 0
    db.add_all(SaleInstallment(sale_id=sale_id, num=last + n, date=r.date, amount=r.amount) for n, r in enumerate(rows, 1))


def due(db: Session, sale_ids: list[int]) -> dict[int, tuple[Decimal, date]]:
    """De cada venta con cuotas por cobrar: cuánto falta y cuándo vence la más antigua."""
    if not sale_ids or not ready():
        return {}
    S = SaleInstallment
    return {i: (Decimal(a), d) for i, a, d in db.execute(
        select(S.sale_id, func.sum(S.amount), func.min(S.date)).where(S.sale_id.in_(sale_ids), S.payment_id.is_(None)).group_by(S.sale_id))}


def detail(db: Session, sale_id: int) -> list[dict]:
    if not ready():
        return []
    S = SaleInstallment
    return [{"id": s.id, "num": s.num, "date": s.date, "amount": s.amount, "paid_date": p.date if p else None, "paid_by": p.add_by if p else None, "paid_method": m}
            for s, p, m in db.execute(select(S, Payment, PaymentMethod.name).outerjoin(Payment, Payment.id == S.payment_id)
                                      .outerjoin(PaymentMethod, PaymentMethod.id == Payment.paymentmethod_id).where(S.sale_id == sale_id).order_by(S.num))]
