"""Reglas de caja chica que comparten los gastos y la pantalla de caja (sql/2026-12-22_caja_chica.sql).

- Cada sede trabaja de una de dos formas, que elige el gerente: REEMBOLSO (rendición mensual) o CAJA (fondo fijo).
- Saldo de la caja = movimientos hechos (entregas, reposiciones, devoluciones) − gastos de caja no anulados.
- Los gastos con fecha anterior a la apertura de la caja se pagaron sin ella: van por reembolso.
"""

from datetime import date
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Expense, PettyCash, PettyCashMove

REEMBOLSO, CAJA = "REEMBOLSO", "CAJA"


def get_box(db: Session, store_id: int, lock: bool = False) -> PettyCash | None:
    """Caja de la sede. ``lock``: la bloquea hasta guardar, para que dos gastos a la vez no pasen del saldo."""
    stmt = select(PettyCash).where(PettyCash.store_id == store_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return db.scalar(stmt)


def balance(db: Session, store_id: int, lock: bool = False, without: int | None = None) -> Decimal:
    """Dinero que debe haber en la caja. ``lock``: lee lo último confirmado (no la foto del inicio de la
    transacción); ``without``: sin contar ese gasto (al editarlo)."""
    moves = select(func.coalesce(func.sum(PettyCashMove.amount), 0)).where(
        PettyCashMove.store_id == store_id, PettyCashMove.status == "HECHO")
    spent = select(func.coalesce(func.sum(Expense.amount), 0)).where(
        Expense.store_id == store_id, Expense.mode == CAJA, Expense.voided.is_(False))
    if without is not None:
        spent = spent.where(Expense.id != without)
    if lock:
        moves, spent = moves.with_for_update(read=True), spent.with_for_update(read=True)
    return (Decimal(str(db.scalar(moves))) - Decimal(str(db.scalar(spent)))).quantize(Decimal("0.01"))


def mode_for(box: PettyCash | None, d: date) -> str:
    return CAJA if box is not None and box.active and d >= box.opened_on else REEMBOLSO


def check_balance(db: Session, store_id: int, amount: Decimal, without: int | None = None) -> None:
    left = balance(db, store_id, lock=True, without=without)
    if amount > left:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"En la caja chica quedan S/ {left:,.2f}: no alcanza para este gasto. Pide una reposición.")
