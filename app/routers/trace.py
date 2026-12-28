"""Trazabilidad de equipos: buscar una unidad por serie, IMEI u otro identificador y ver su historia
(compra, traslados, venta, anulaciones) y a quién se vendió."""

import json
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import (
    Buy, BuyDetail, Employee, InvUnit, InvUnitHistory, InvUnitIdentifier, InvUnitTransfer, OrgLocation, Product, Sale,
    SaleDetail, StockTransference, StockTransferenceDetail, UnitTrackingTemplateLine,
)
from app.routers.credits import VOUCHER_TYPES, _sale_rows, voucher
from app.security import get_current_user
from app.store_scope import store_scope

router = APIRouter(prefix="/trace", tags=["stock"], dependencies=[Depends(get_current_user)])


class TraceHit(BaseModel):
    unit_id: int
    product_id: int
    product_code: str
    product_name: str
    identifiers: dict[str, str]
    status: str  # IN_STOCK | SOLD | DELETED
    location: str | None
    customer: str | None = None
    sale_date: date | None = None


class TraceEvent(BaseModel):
    kind: str  # PURCHASE | TRANSFER | SALE | SALE_REMOVED | DELETED
    at: date | datetime | None
    title: str
    detail: str | None = None
    by: str | None = None
    location: str | None = None
    amount: Decimal | None = None
    link: str | None = None


class TraceSale(BaseModel):
    sale_id: int
    credit_id: int | None
    date: date
    voucher: str
    customer: str
    customer_idn: str | None
    store: str | None
    price: Decimal | None
    salesman: str | None


class TraceOut(TraceHit):
    purchase: dict | None = None
    sale: TraceSale | None = None
    events: list[TraceEvent]


def _labels(db: Session) -> dict[int, str]:
    return dict(db.execute(select(UnitTrackingTemplateLine.id, UnitTrackingTemplateLine.field_label)).all())


def _status(u: InvUnit) -> str:
    return "DELETED" if u.deleted_at else ("SOLD" if u.sales_order_line_id else "IN_STOCK")


def _sale_of(db: Session, line_id: int | None) -> tuple[Sale, SaleDetail] | None:
    if not line_id:
        return None
    row = db.execute(select(Sale, SaleDetail).join(SaleDetail, SaleDetail.sale_id == Sale.id)
                     .where(SaleDetail.id == line_id).options(selectinload(Sale.store))).first()
    return (row[0], row[1]) if row else None


def _visible(db: Session, u: InvUnit, loc: OrgLocation | None, scope: int | None) -> bool:
    """Con tienda designada: solo unidades que están en su tienda o que se vendieron en ella."""
    if scope is None:
        return True
    if loc is not None and loc.store_id == scope:
        return True
    s = _sale_of(db, u.sales_order_line_id)
    return bool(s and s[0].store_id == scope)


def _hit(db: Session, u: InvUnit, p: Product, loc: OrgLocation | None, labels: dict[int, str]) -> TraceHit:
    s = _sale_of(db, u.sales_order_line_id)
    return TraceHit(
        unit_id=u.id, product_id=p.id, product_code=p.code, product_name=p.name,
        identifiers={labels.get(i.template_line_id, "Serie"): i.value for i in u.identifiers},
        status=_status(u), location=loc.name if loc else None,
        customer=s[0].cus_name if s else None, sale_date=s[0].date if s else None,
    )


@router.get("/units", response_model=list[TraceHit])
def search_units(
    q: str = Query(..., min_length=3, max_length=64, description="Serie, IMEI u otro identificador (o parte)"),
    db: Session = Depends(get_db),
    scope: int | None = Depends(store_scope),
):
    """Unidades cuyo identificador contiene el texto: en stock, vendidas o eliminadas."""
    ids = db.scalars(select(InvUnitIdentifier.unit_id).where(InvUnitIdentifier.value.ilike(f"%{q.strip()}%"))
                     .distinct().limit(200)).all()
    if not ids:
        return []
    labels = _labels(db)
    rows = db.execute(select(InvUnit, Product, OrgLocation).join(Product, Product.id == InvUnit.product_id)
                      .outerjoin(OrgLocation, OrgLocation.id == InvUnit.location_id).where(InvUnit.id.in_(ids))
                      .options(selectinload(InvUnit.identifiers)).order_by(InvUnit.id.desc())).all()
    return [_hit(db, u, p, loc, labels) for u, p, loc in rows if _visible(db, u, loc, scope)][:50]


@router.get("/units/{unit_id}", response_model=TraceOut)
def unit_trace(unit_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    row = db.execute(select(InvUnit, Product, OrgLocation).join(Product, Product.id == InvUnit.product_id)
                     .outerjoin(OrgLocation, OrgLocation.id == InvUnit.location_id).where(InvUnit.id == unit_id)
                     .options(selectinload(InvUnit.identifiers))).first()
    if row is None or not _visible(db, row[0], row[2], scope):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unidad no encontrada")
    u, p, loc = row
    hit = _hit(db, u, p, loc, _labels(db))
    loc_names = dict(db.execute(select(OrgLocation.id, OrgLocation.name)).all())
    people = {e.id: e.fullname for e in db.scalars(select(Employee))}
    events: list[TraceEvent] = []

    purchase = None
    if u.purchase_order_line_id:
        b = db.execute(select(Buy, BuyDetail).join(BuyDetail, BuyDetail.buy_id == Buy.id)
                       .where(BuyDetail.id == u.purchase_order_line_id).options(selectinload(Buy.supplier))).first()
        if b:
            buy, det = b
            doc = f"{'Factura' if buy.voucher_type == 'I' else 'Boleta'} {voucher(buy.voucher_series, buy.voucher_num)}"
            purchase = {"buy_id": buy.id, "date": buy.date, "supplier": buy.supplier.name if buy.supplier else None,
                        "voucher": doc, "cost": det.buyprice, "location": loc_names.get(buy.location_id)}
            events.append(TraceEvent(kind="PURCHASE", at=buy.date, title=f"Compra a {purchase['supplier'] or 'proveedor'}",
                                     detail=doc, by=buy.add_by, location=loc_names.get(buy.location_id),
                                     amount=det.buyprice, link=f"/compras?ver={buy.id}"))

    if purchase is None:  # equipos migrados del sistema anterior sin línea de compra
        events.append(TraceEvent(kind="PURCHASE", at=u.created_at, title="Registrado en el sistema (sin compra asociada)",
                                 by=people.get(u.created_by)))

    for t, det in db.execute(
        select(StockTransference, StockTransferenceDetail)
        .join(StockTransferenceDetail, StockTransferenceDetail.transference_id == StockTransference.id)
        .join(InvUnitTransfer, InvUnitTransfer.inventory_transfer_line_id == StockTransferenceDetail.id)
        .where(InvUnitTransfer.unit_id == u.id, StockTransference.deleted.is_(False))
    ):
        events.append(TraceEvent(
            kind="TRANSFER", at=t.date or t.add_time, title=f"Traslado #{t.id}",
            detail=f"{loc_names.get(t.from_location_id, '?')} → {loc_names.get(t.to_location_id, '?')}" + (f" · {t.note}" if t.note else ""),
            by=t.add_by, location=loc_names.get(t.to_location_id), link="/compras/movimientos"))

    # Ventas: la actual y las anteriores (si una venta se anuló, el equipo volvió a stock)
    sale_lines: list[int] = []
    for h in db.scalars(select(InvUnitHistory).where(InvUnitHistory.unit_id == u.id).order_by(InvUnitHistory.id)):
        ch = {}
        try:
            ch = json.loads(h.changes or "{}") or {}
        except ValueError:
            pass
        if h.action_type == "UNIT_SOLD" and ch.get("salesOrderLineId"):
            sale_lines.append(int(ch["salesOrderLineId"]))
        elif h.action_type == "UNIT_REMOVED_FROM_SALES_ORDER_LINE":
            events.append(TraceEvent(kind="SALE_REMOVED", at=h.changed_at, title="Venta anulada: el equipo volvió a stock",
                                     by=people.get(h.changed_by)))
        elif h.action_type == "UNIT_SOFT_DELETED":
            events.append(TraceEvent(kind="DELETED", at=h.changed_at, title="Unidad eliminada", by=people.get(h.changed_by)))
    if u.sales_order_line_id and u.sales_order_line_id not in sale_lines:
        sale_lines.append(u.sales_order_line_id)

    current_sale = None
    for line_id in sale_lines:
        s = _sale_of(db, line_id)
        if not s:
            continue
        sale, det = s
        doc = f"{VOUCHER_TYPES.get(sale.voucher_type, sale.voucher_type)} {voucher(sale.voucher_series, sale.voucher_num)}"
        if sale.voucher_num is None and sale.voucher_type != "C":  # venta con comprobante electrónico
            doc = _sale_rows(db, select(Sale).where(Sale.id == sale.id))[sale.id]["voucher"]
        link = f"/creditos?ver={sale.credit_id}" if sale.credit_id else f"/creditos/ventas?ver={sale.id}"
        events.append(TraceEvent(kind="SALE", at=sale.date, title=f"Vendido a {sale.cus_name}",
                                 detail=f"{doc}" + (f" · DNI/RUC {sale.cus_idn}" if sale.cus_idn else "") + (" · anulada" if sale.deleted else ""),
                                 by=people.get(sale.salesman_id) or sale.add_by, location=sale.store.name if sale.store else None,
                                 amount=det.price, link=None if sale.deleted else link))
        if line_id == u.sales_order_line_id:
            current_sale = TraceSale(sale_id=sale.id, credit_id=sale.credit_id, date=sale.date, voucher=doc,
                                     customer=sale.cus_name, customer_idn=sale.cus_idn,
                                     store=sale.store.name if sale.store else None, price=det.price,
                                     salesman=people.get(sale.salesman_id))
    if u.deleted_at and not any(e.kind == "DELETED" for e in events):
        events.append(TraceEvent(kind="DELETED", at=u.deleted_at, title="Unidad eliminada", by=people.get(u.deleted_by)))

    def key(e: TraceEvent):
        a = e.at
        return (a if isinstance(a, datetime) else datetime.combine(a, datetime.min.time())) if a else datetime.min
    events.sort(key=key)
    return TraceOut(**hit.model_dump(), purchase=purchase, sale=current_sale, events=events)
