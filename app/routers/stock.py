from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from decimal import Decimal
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.listing import Listing, Number, Table, Text
from app.models import Employee, InvUnit, InvUnitIdentifier, OrgLocation, Product, Stock
from app.schemas import ApiList
from app.security import get_current_user
from app.store_scope import can_take_from, store_scope

router = APIRouter(prefix="/stock", tags=["stock"], dependencies=[Depends(get_current_user)])


class StockRow(BaseModel):
    id: int
    location_id: int
    location_name: str
    product_id: int
    product_code: str
    product_name: str
    tracking_type: str
    quantity: int
    cost: Decimal
    price: Decimal
    serials: list[str] = []  # series/IMEI que coinciden con la búsqueda «serial»


TABLE = Table([OrgLocation.name, Product.name, Stock.id], Stock.id, location=Text(OrgLocation.name), code=Text(Product.code), product=Text(Product.name),
              quantity=Number(Stock.quantity), cost=Number(Stock.cost), price=Number(Stock.price))


@router.get("", response_model=ApiList[StockRow])
def list_stock(
    t: Listing = Depends(TABLE),
    q: str | None = None,
    serial: str | None = Query(None, min_length=3, max_length=64, description="Serie o IMEI (en existencia, sin vender)"),
    location_id: int | None = None,
    product_id: int | None = None,
    only_available: bool = True,
    page: int = Query(1, ge=1),
    take: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    scope: int | None = Depends(store_scope),
    user: Employee = Depends(get_current_user),
):
    stmt = (
        select(Stock, Product, OrgLocation)
        .join(Product, Product.id == Stock.product_id)
        .join(OrgLocation, OrgLocation.id == Stock.location_id)
        .where(Product.deleted.is_(False))
    )
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Product.name.ilike(like), Product.code.ilike(like), Product.model.ilike(like)))
    found: dict[tuple[int, int], list[str]] = {}
    if serial:  # unidades en existencia (sin vender) cuya serie/IMEI contiene lo buscado
        for pid, lid, val in db.execute(
            select(InvUnit.product_id, InvUnit.location_id, InvUnitIdentifier.value)
            .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnit.id)
            .where(InvUnitIdentifier.value.ilike(f"%{serial.strip()}%"), InvUnit.deleted_at.is_(None),
                   InvUnit.sales_order_line_id.is_(None))
            .order_by(InvUnitIdentifier.value).limit(500)
        ):
            vals = found.setdefault((pid, lid), [])
            if val not in vals:
                vals.append(val)
        if not found:
            return ApiList(data=[], total=0)
        stmt = stmt.where(or_(*[(Stock.product_id == pid) & (Stock.location_id == lid) for pid, lid in found]))
    # Al armar un traslado se consulta un producto en el origen, que puede ser un almacén u otra de sus tiendas
    origin = bool(location_id and product_id) and can_take_from(db, user, db.get(OrgLocation, location_id))
    if scope is not None and not origin:  # tienda designada: solo sus artículos
        stmt = stmt.where(OrgLocation.store_id == scope)
    if location_id:
        stmt = stmt.where(Stock.location_id == location_id)
    if product_id:
        stmt = stmt.where(Stock.product_id == product_id)
    if only_available:
        stmt = stmt.where(Stock.quantity > 0)
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(Stock.id).subquery())) or 0
    rows = db.execute(t.order(stmt).offset((page - 1) * take).limit(take)).all()
    data = [
        StockRow(
            id=s.id, location_id=l.id, location_name=l.name, product_id=p.id, product_code=p.code, product_name=p.name,
            tracking_type=p.tracking_type, quantity=s.quantity, cost=s.cost, price=s.price,
            serials=found.get((p.id, l.id), []),
        )
        for s, p, l in rows
    ]
    return ApiList(data=data, total=total)
