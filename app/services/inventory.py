"""Reglas de inventario del sistema anterior (deducidas de los datos de la BD):

- Cada producto tiene UNA fila de stock por ubicación (stock.type W = almacén, S = tienda).
- Una compra suma cantidad y REEMPLAZA el costo por el último costo de compra:
      costo = total de la línea (con IGV) / cantidad * tipo de cambio
- Cada cambio de stock deja una fila en stock_audit (foto de cantidad/costo/precio);
  al crear la fila de stock se registra primero la foto con cantidad 0.
- Cada línea genera un stockmvt (I = ingreso, O = salida) ligado a la línea de compra.
"""

from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import OrgLocation, Stock, StockAudit, StockMvt

CENT = Decimal("0.01")


def money(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def line_amounts(price: Decimal, quantity: int, taxed: bool, tax_free: bool, igv: Decimal) -> dict[str, Decimal]:
    """Importe, subtotal, IGV y total de una línea, como los calcula Gnsis."""
    amount = money(price * quantity)
    if tax_free:
        subtotal, tax, total = amount, Decimal("0.00"), amount
    elif taxed:  # el precio ya incluye IGV
        total = amount
        subtotal = money(total / (1 + igv))
        tax = total - subtotal
    else:
        subtotal = amount
        tax = money(subtotal * igv)
        total = subtotal + tax
    return {"amount": amount, "subtotal": subtotal, "tax": tax, "total": total}


def _audit(db: Session, stock: Stock) -> None:
    db.add(StockAudit(stock_id=stock.id, quantity=stock.quantity, cost=stock.cost, price=stock.price))


def get_stock_for_update(db: Session, location: OrgLocation, product_id: int, create: bool, cost: Decimal) -> Stock | None:
    stock = db.scalar(
        select(Stock).where(Stock.location_id == location.id, Stock.product_id == product_id).with_for_update()
    )
    if stock is None and create:
        is_wh = location.type_code == "WAREHOUSE"
        stock = Stock(
            location_id=location.id,
            type="W" if is_wh else "S",
            warehouse_id=location.warehouse_id if is_wh else None,
            store_id=None if is_wh else location.store_id,
            product_id=product_id,
            quantity=0,
            cost=cost,
            price=Decimal("0.00"),
        )
        db.add(stock)
        db.flush()
        _audit(db, stock)
    return stock


def stock_in(db: Session, location: OrgLocation, product_id: int, quantity: int, unit_cost: Decimal, buydetail_id: int) -> None:
    stock = get_stock_for_update(db, location, product_id, create=True, cost=unit_cost)
    assert stock is not None
    stock.quantity += quantity
    stock.cost = unit_cost
    db.add(StockMvt(stock_id=stock.id, type="I", buydetail_id=buydetail_id, quantity=quantity))
    db.flush()
    _audit(db, stock)


def stock_out_for_reversal(db: Session, location: OrgLocation, product_id: int, quantity: int, buydetail_id: int, label: str) -> None:
    """Salida por anulación de compra. Igual que el sistema anterior: stockmvt tipo O con cantidad negativa."""
    stock = get_stock_for_update(db, location, product_id, create=False, cost=Decimal(0))
    if stock is None or stock.quantity < quantity:
        disponible = stock.quantity if stock else 0
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"No hay stock suficiente para anular «{label}»: disponible {disponible}, se necesitan {quantity}",
        )
    stock.quantity -= quantity
    db.add(StockMvt(stock_id=stock.id, type="O", buydetail_id=buydetail_id, quantity=-quantity))
    db.flush()
    _audit(db, stock)


def transfer_line(db: Session, origin: OrgLocation, dest: OrgLocation, product_id: int, quantity: int, line_id: int, label: str) -> None:
    """Mueve stock entre ubicaciones, como el sistema anterior:
    salida O (cantidad negativa) en el origen, ingreso I en el destino y el destino
    toma el costo del origen."""
    src = get_stock_for_update(db, origin, product_id, create=False, cost=Decimal(0))
    if src is None or src.quantity < quantity:
        disponible = src.quantity if src else 0
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"No hay stock suficiente de «{label}» en {origin.name}: disponible {disponible}, se piden {quantity}",
        )
    src.quantity -= quantity
    db.add(StockMvt(stock_id=src.id, type="O", transferencedetail_id=line_id, quantity=-quantity))
    db.flush()
    _audit(db, src)

    dst = get_stock_for_update(db, dest, product_id, create=True, cost=src.cost)
    assert dst is not None
    dst.quantity += quantity
    dst.cost = src.cost
    db.add(StockMvt(stock_id=dst.id, type="I", transferencedetail_id=line_id, quantity=quantity))
    db.flush()
    _audit(db, dst)


def stock_out_sale(db: Session, location: OrgLocation, product_id: int, quantity: int, saledetail_id: int,
                   label: str, allow_negative: bool) -> None:
    """Salida por venta (contrato, boleta o factura): stockmvt O con cantidad negativa ligado a la
    línea de venta. Los conceptos sin existencias físicas (categoría «OTROS CONCEPTOS», p. ej. la
    línea DEUDA de una refinanciación) también generan la salida y su stock queda en negativo,
    igual que en el sistema anterior."""
    stock = get_stock_for_update(db, location, product_id, create=allow_negative, cost=Decimal(0))
    if not allow_negative and (stock is None or stock.quantity < quantity):
        disponible = stock.quantity if stock else 0
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"No hay stock suficiente de «{label}» en {location.name}: disponible {disponible}, se piden {quantity}",
        )
    assert stock is not None
    stock.quantity -= quantity
    db.add(StockMvt(stock_id=stock.id, type="O", saledetail_id=saledetail_id, quantity=-quantity))
    db.flush()
    _audit(db, stock)
