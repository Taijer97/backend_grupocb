"""Stock › Monitoreo: «vista de águila» del inventario y recorrido de un producto.

Reglas tomadas de la pantalla del sistema anterior (``Gnsis.view.stock.monitoring.EagleView`` y ``FlowDiagram``,
endpoints ``/stock/eagleviewdata`` y ``/stock/productflowpath/{id}``):

- Una columna por ubicación: almacenes (``W`` + id) y tiendas (``S`` + id), con la cantidad de la tabla ``stock``.
- **Compras** = unidades que entraron por compras (``stockmvt`` con ``id_buydetail``); **Ventas** = unidades que
  salieron por ventas (``stockmvt`` con ``id_saledetail``, en positivo); **Inventario** = suma de las ubicaciones.
- La fila está **descuadrada** cuando inventario ≠ compras − ventas (los traslados suman 0).
- Se listan los productos con alguna ubicación distinta de 0 o descuadrados, ordenados por nombre.
- El recorrido lista los movimientos del producto en orden de registro: compra (proveedor), traslado (nota del
  traslado; sale de una ubicación y entra en otra) y venta (cliente; si fue a crédito, su crédito).
"""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db, parallel
from app.models import (
    Buy, BuyDetail, InvUnit, OrgLocation, Product, Sale, SaleDetail, Stock, StockMvt, StockTransference,
    StockTransferenceDetail, Store, Supplier, UnitTrackingTemplateLine, Warehouse,
)
from app.security import get_current_user
from app.store_scope import store_scope

router = APIRouter(prefix="/stock-monitor", tags=["stock"], dependencies=[Depends(get_current_user)])


class LocationCol(BaseModel):
    key: str  # W1, S4…
    type: str  # W almacén / S tienda
    id: int
    name: str


class EagleRow(BaseModel):
    product_id: int
    name: str
    code: str
    tracking_type: str
    input: int
    output: int
    stock: int
    ok: bool
    quantities: dict[str, int]  # solo ubicaciones distintas de 0


class EagleOut(BaseModel):
    locations: list[LocationCol]
    rows: list[EagleRow]


class FlowRow(BaseModel):
    id: int
    date: date | None
    kind: str  # BUY | TRANSFER | SALE | OTHER
    quantity: int
    location: str
    reference: str | None
    parent_id: int | None  # compra, traslado o venta
    credit_id: int | None


class FlowOut(BaseModel):
    product_id: int
    name: str
    tracking_type: str
    locations: list[LocationCol]
    rows: list[FlowRow]
    totals: dict[str, int]
    stock: dict[str, int]  # cantidades actuales de la tabla stock, para comparar con los totales


class UnitOut(BaseModel):
    id: int
    location: str
    identifiers: dict[str, str]


def _key(type_: str, warehouse_id: int | None, store_id: int | None) -> str:
    return f"{type_}{warehouse_id if type_ == 'W' else store_id}"


def _locations(db: Session, used: set[str]) -> list[LocationCol]:
    """Almacenes y tiendas activos, más los inactivos que aparezcan en los datos."""
    cols = [LocationCol(key=f"W{w.id}", type="W", id=w.id, name=w.name) for w in db.scalars(select(Warehouse).order_by(Warehouse.id))
            if w.active or f"W{w.id}" in used]
    cols += [LocationCol(key=f"S{s.id}", type="S", id=s.id, name=s.name) for s in db.scalars(select(Store).order_by(Store.id))
             if s.active or f"S{s.id}" in used]
    return cols


@router.get("/overview", response_model=EagleOut)
def overview(db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    q_stmt = (select(Stock.product_id, Stock.type, Stock.warehouse_id, Stock.store_id, func.sum(Stock.quantity))
              .group_by(Stock.product_id, Stock.type, Stock.warehouse_id, Stock.store_id))
    if scope is not None:  # tienda designada: solo su columna
        q_stmt = q_stmt.where(Stock.store_id == scope)
    moves_stmt = (select(Stock.product_id,
                         func.sum(case((func.coalesce(StockMvt.buydetail_id, 0) != 0, StockMvt.quantity), else_=0)),
                         func.sum(case((func.coalesce(StockMvt.saledetail_id, 0) != 0, StockMvt.quantity), else_=0)))
                  .join(Stock, Stock.id == StockMvt.stock_id).group_by(Stock.product_id))
    # Las 5 consultas son independientes: van a la vez (ver database.parallel)
    stock_rows, move_rows, products, warehouses, stores = parallel(
        db,
        lambda s: s.execute(q_stmt).all(),
        lambda s: s.execute(moves_stmt).all(),
        lambda s: s.execute(select(Product.id, Product.name, Product.code, Product.tracking_type)
                            .where(Product.deleted.is_(False)).order_by(Product.name, Product.id)).all(),
        lambda s: s.execute(select(Warehouse.id, Warehouse.name, Warehouse.active).order_by(Warehouse.id)).all(),
        lambda s: s.execute(select(Store.id, Store.name, Store.active).order_by(Store.id)).all(),
    )
    quantities: dict[int, dict[str, int]] = {}
    for pid, type_, wid, sid, qty in stock_rows:
        if qty:
            quantities.setdefault(pid, {})[_key(type_, wid, sid)] = int(qty)
    moves = {pid: (int(b or 0), -int(s or 0)) for pid, b, s in move_rows}
    rows = []
    for pid, name, code, tracking in products:
        q = quantities.get(pid, {})
        inp, out = moves.get(pid, (0, 0))
        stock = sum(q.values())
        ok = stock == inp - out
        if scope is not None:  # el cuadre total (compras − ventas) es de todas las ubicaciones
            if q:
                rows.append(EagleRow(product_id=pid, name=name, code=code, tracking_type=tracking or "NONE",
                                     input=inp, output=out, stock=stock, ok=True, quantities=q))
            continue
        if q or not ok:
            rows.append(EagleRow(product_id=pid, name=name, code=code, tracking_type=tracking or "NONE",
                                 input=inp, output=out, stock=stock, ok=ok, quantities=q))
    used = {k for r in rows for k in r.quantities}
    cols = [LocationCol(key=f"W{i}", type="W", id=i, name=n) for i, n, a in warehouses if a or f"W{i}" in used]
    cols += [LocationCol(key=f"S{i}", type="S", id=i, name=n) for i, n, a in stores if a or f"S{i}" in used]
    return EagleOut(locations=cols, rows=rows)


def _product(db: Session, product_id: int) -> Product:
    p = db.get(Product, product_id)
    if p is None or p.deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Producto no encontrado")
    return p


@router.get("/products/{product_id}/flow", response_model=FlowOut)
def flow(product_id: int, db: Session = Depends(get_db)):
    p = _product(db, product_id)
    rows = db.execute(
        select(StockMvt, Stock.type, Stock.warehouse_id, Stock.store_id,
               Buy.id, Buy.date, Supplier.name,
               StockTransference.id, StockTransference.date, StockTransference.note,
               Sale.id, Sale.date, Sale.cus_name, Sale.credit_id)
        .join(Stock, Stock.id == StockMvt.stock_id)
        .outerjoin(BuyDetail, BuyDetail.id == StockMvt.buydetail_id)
        .outerjoin(Buy, Buy.id == BuyDetail.buy_id)
        .outerjoin(Supplier, Supplier.id == Buy.supplier_id)
        .outerjoin(StockTransferenceDetail, StockTransferenceDetail.id == StockMvt.transferencedetail_id)
        .outerjoin(StockTransference, StockTransference.id == StockTransferenceDetail.transference_id)
        .outerjoin(SaleDetail, SaleDetail.id == StockMvt.saledetail_id)
        .outerjoin(Sale, Sale.id == SaleDetail.sale_id)
        .where(Stock.product_id == product_id)
        .order_by(StockMvt.id)
    ).all()
    out: list[FlowRow] = []
    totals: dict[str, int] = {}
    for m, type_, wid, sid, buy_id, buy_date, supplier, tr_id, tr_date, tr_note, sale_id, sale_date, customer, credit_id in rows:
        key = _key(type_, wid, sid)
        if buy_id:
            kind, d, ref, parent = "BUY", buy_date, supplier, buy_id
        elif tr_id:
            kind, d, ref, parent = "TRANSFER", tr_date, tr_note, tr_id
        elif sale_id:
            kind, d, ref, parent = "SALE", sale_date, customer, sale_id
        else:
            kind, d, ref, parent = "OTHER", None, None, None
        if d is None and m.add_time:
            d = m.add_time.date()
        out.append(FlowRow(id=m.id, date=d, kind=kind, quantity=m.quantity, location=key, reference=ref,
                           parent_id=parent, credit_id=credit_id or None))
        totals[key] = totals.get(key, 0) + m.quantity
    stock: dict[str, int] = {}
    for type_, wid, sid, qty in db.execute(select(Stock.type, Stock.warehouse_id, Stock.store_id, Stock.quantity)
                                           .where(Stock.product_id == product_id)):
        if qty:
            k = _key(type_, wid, sid)
            stock[k] = stock.get(k, 0) + int(qty)
    used = set(totals) | set(stock)
    return FlowOut(product_id=p.id, name=p.name, tracking_type=p.tracking_type or "NONE",
                   locations=[c for c in _locations(db, used) if c.key in used], rows=out,
                   totals={k: v for k, v in totals.items() if v}, stock=stock)


@router.get("/products/{product_id}/units", response_model=list[UnitOut])
def units(product_id: int, location_id: int | None = None, db: Session = Depends(get_db),
          scope: int | None = Depends(store_scope)):
    """Unidades (series/IMEI) en existencia de un producto con control por unidad; opcional: solo de una ubicación.
    Con tienda designada, solo las de esa tienda."""
    _product(db, product_id)
    labels = dict(db.execute(select(UnitTrackingTemplateLine.id, UnitTrackingTemplateLine.field_label)).all())
    stmt = (select(InvUnit, OrgLocation.name).join(OrgLocation, OrgLocation.id == InvUnit.location_id)
            .where(InvUnit.product_id == product_id, InvUnit.deleted_at.is_(None), InvUnit.sales_order_line_id.is_(None)))
    if location_id:
        stmt = stmt.where(InvUnit.location_id == location_id)
    if scope is not None:
        stmt = stmt.where(OrgLocation.store_id == scope)
    rows = db.execute(stmt.order_by(OrgLocation.name, InvUnit.id)).all()
    ids = [u.id for u, _ in rows]
    loaded = {u.id: u for u in db.scalars(select(InvUnit).where(InvUnit.id.in_(ids)).options(selectinload(InvUnit.identifiers)))} if ids else {}
    return [UnitOut(id=u.id, location=loc, identifiers={labels.get(i.template_line_id, str(i.template_line_id)): i.value
                                                        for i in loaded[u.id].identifiers})
            for u, loc in rows]

