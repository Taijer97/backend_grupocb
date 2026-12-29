import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased, defer, joinedload, selectinload

from app.database import get_db
from app.excel import plain
from app.models import (
    Employee, InvUnit, InvUnitHistory, InvUnitIdentifier, InvUnitTransfer, OrgLocation, Product, StockTransference, StockTransferenceDetail,
    UnitTrackingTemplateLine,
)
from app.schemas import (
    ApiList, ApiResponse, AvailableUnitOut, TransferIn, TransferLineOut, TransferOut, TransferSummaryOut,
)
from app.security import get_current_user
from app.services.inventory import transfer_line
from app.store_scope import can_take_from

router = APIRouter(tags=["movimientos de stock"])
OTHER_STORE = "Esa tienda no es tuya: pide el traslado a su encargado o a un administrador."
MAX_LISTED = 20  # productos que se nombran por movimiento en la tabla; en su ficha y en el Excel van todos


def _labels(db: Session) -> dict[int, str]:
    return dict(db.execute(select(UnitTrackingTemplateLine.id, UnitTrackingTemplateLine.field_label)).all())


def _idents(u: InvUnit, labels: dict[int, str]) -> dict[str, str]:
    return {labels.get(i.template_line_id, str(i.template_line_id)): i.value for i in u.identifiers}


@router.get("/inv/units/available", response_model=ApiList[AvailableUnitOut])
def available_units(
    location_id: int, product_id: int | None = None, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)
):
    """Equipos con serie que están físicamente en la ubicación y no se han vendido: de un producto o de todos."""
    if not can_take_from(db, user, db.get(OrgLocation, location_id)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, OTHER_STORE)
    rows = db.scalars(
        select(InvUnit)
        .where(*([InvUnit.product_id == product_id] if product_id is not None else []), InvUnit.location_id == location_id,
               InvUnit.deleted_at.is_(None), InvUnit.sales_order_line_id.is_(None))
        .options(selectinload(InvUnit.identifiers))
        .order_by(InvUnit.id)
    ).all()
    labels = _labels(db)
    data = [AvailableUnitOut(id=u.id, product_id=u.product_id, identifiers=_idents(u, labels)) for u in rows]
    return ApiList(data=data, total=len(data))


def _summary(t: StockTransference) -> dict:
    return {
        "id": t.id, "date": t.date, "from_location_id": t.from_location_id, "from_location_name": t.from_location.name,
        "to_location_id": t.to_location_id, "to_location_name": t.to_location.name, "note": t.note,
        "add_time": t.add_time, "add_by": t.add_by,
    }


T, D = StockTransference, StockTransferenceDetail
_origin, _dest = aliased(OrgLocation), aliased(OrgLocation)
_items = select(func.count(func.distinct(D.product_id))).where(D.transference_id == T.id).correlate(T).scalar_subquery()
_units = select(func.coalesce(func.sum(D.quantity), 0)).where(D.transference_id == T.id).correlate(T).scalar_subquery()
_SORT_COLS = {
    "id": T.id, "date": T.date, "from_location_name": _origin.name, "to_location_name": _dest.name, "items": _items, "units": _units,
    "note": T.note, "add_time": T.add_time, "add_by": T.add_by,
}
SORT_PATTERN = "^-?(" + "|".join(_SORT_COLS) + ")$"


@dataclass
class TransferFilters:
    """Buscador y filtros de cada columna de la tabla de movimientos (texto: «contiene»; números y fechas: rango)."""
    q: str | None = Query(None, description="Producto, código, serie, nota o ID")
    id: int | None = Query(None, description="ID exacto")
    location_id: int | None = Query(None, description="Origen o destino")
    from_location_id: int | None = Query(None, description="Solo con este origen")
    to_location_id: int | None = Query(None, description="Solo con este destino")
    date_from: date | None = None
    date_to: date | None = None
    product: str | None = Query(None, description="Producto o código (contiene)")
    items_min: int | None = None
    items_max: int | None = None
    units_min: int | None = None
    units_max: int | None = None
    note: str | None = Query(None, description="Nota (contiene)")
    add_by: str | None = Query(None, description="Registrado por (contiene)")
    add_from: date | None = Query(None, description="Registrado desde")
    add_to: date | None = Query(None, description="Registrado hasta")


def _with_product(text: str):
    """Movimientos que llevan un producto: cada palabra en su nombre o su código, en cualquier orden."""
    return T.id.in_(select(D.transference_id).join(Product, Product.id == D.product_id)
                    .where(*[or_(Product.name.ilike(f"%{w}%"), Product.code.ilike(f"%{w}%")) for w in text.split()]))


def _filtered(f: TransferFilters):
    stmt = select(T).where(T.deleted.is_(False))
    if q := (f.q or "").strip():
        by_serial = (select(D.transference_id).join(InvUnitTransfer, InvUnitTransfer.inventory_transfer_line_id == D.id)
                     .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnitTransfer.unit_id).where(InvUnitIdentifier.value.ilike(f"%{q}%")))
        conds = [T.note.ilike(f"%{q}%"), _with_product(q), T.id.in_(by_serial)]
        if (n := q.lstrip("#")).isdecimal() and len(n) < 10:
            conds.append(T.id == int(n))
        stmt = stmt.where(or_(*conds))
    if f.location_id:
        stmt = stmt.where(or_(T.from_location_id == f.location_id, T.to_location_id == f.location_id))
    for col, val in ((T.id, f.id), (T.from_location_id, f.from_location_id), (T.to_location_id, f.to_location_id)):
        if val:
            stmt = stmt.where(col == val)
    if product := (f.product or "").strip():
        stmt = stmt.where(_with_product(product))
    for col, text in ((T.note, f.note), (T.add_by, f.add_by)):
        if text and text.strip():
            stmt = stmt.where(col.ilike(f"%{text.strip()}%"))
    for col, lo, hi in ((T.date, f.date_from, f.date_to), (_items, f.items_min, f.items_max), (_units, f.units_min, f.units_max)):
        if lo is not None:
            stmt = stmt.where(col >= lo)
        if hi is not None:
            stmt = stmt.where(col <= hi)
    if f.add_from:
        stmt = stmt.where(T.add_time >= datetime.combine(f.add_from, time.min))
    if f.add_to:
        stmt = stmt.where(T.add_time < datetime.combine(f.add_to + timedelta(days=1), time.min))
    return stmt


def _ordered(stmt, sort: str | None):
    """Orden de la tabla. Sin ``sort``: los más recientes primero."""
    stmt = stmt.options(joinedload(T.from_location), joinedload(T.to_location), defer(T.detail_json))
    key = (sort or "-id").lstrip("-")
    desc = (sort or "-id").startswith("-")
    if key == "from_location_name":
        stmt = stmt.join(_origin, _origin.id == T.from_location_id)
    elif key == "to_location_name":
        stmt = stmt.join(_dest, _dest.id == T.to_location_id)
    col = _SORT_COLS[key]
    return stmt.order_by(col.desc() if desc else col.asc(), T.id.desc() if desc else T.id.asc())


def _products(db: Session, ids: list[int]) -> dict[int, list]:
    """Por movimiento: sus productos, en el orden en que se registraron, y cuántas unidades de cada uno."""
    out: dict[int, dict[int, list]] = {}
    for k in range(0, len(ids), 5000):
        for tid, pid, name, n in db.execute(select(D.transference_id, D.product_id, Product.name, D.quantity).join(Product, Product.id == D.product_id)
                                            .where(D.transference_id.in_(ids[k:k + 5000])).order_by(D.id)):
            out.setdefault(tid, {}).setdefault(pid, [name, 0])[1] += n or 0
    return {tid: list(p.values()) for tid, p in out.items()}


def _rows(db: Session, transfers) -> list[TransferSummaryOut]:
    products = _products(db, [t.id for t in transfers])
    return [TransferSummaryOut(**_summary(t), items=len(p := products.get(t.id, [])), units=sum(n for _, n in p),
                               products=[f"{n} × {name}" for name, n in p]) for t in transfers]


@router.get("/transfers", response_model=ApiList[TransferSummaryOut])
def list_transfers(
    f: TransferFilters = Depends(),
    sort: str | None = Query(None, pattern=SORT_PATTERN, description="Columna; con «-» delante, descendente"),
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=250),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    stmt = _filtered(f)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(T.id).subquery())) or 0
    rows = _rows(db, db.scalars(_ordered(stmt, sort).offset((page - 1) * take).limit(take)).all())
    for r in rows:
        r.products = r.products[:MAX_LISTED]
    return ApiList(data=rows, total=total)


_EXPORT_COLS = [
    ("ID", "id", 8), ("Fecha", "date", 11), ("Origen", "from_location_name", 28), ("Destino", "to_location_name", 28), ("Productos", "products", 60),
    ("Productos distintos", "items", 12), ("Unidades", "units", 10), ("Nota", "note", 40), ("Registro", "add_time", 17), ("Registrado por", "add_by", 28),
]


@router.get("/transfers/export.xlsx")
def export_transfers(f: TransferFilters = Depends(), sort: str | None = Query(None, pattern=SORT_PATTERN), db: Session = Depends(get_db),
                     _: Employee = Depends(get_current_user)):
    """Exportar a Excel: todos los movimientos que cumplen los filtros, en el orden de la tabla."""
    from io import BytesIO

    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    rows = _rows(db, db.scalars(_ordered(_filtered(f), sort)).all())
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Movimientos")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_EXPORT_COLS))}{len(rows) + 1}"
    head = []
    for i, (title, _key, width) in enumerate(_EXPORT_COLS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
        cell = WriteOnlyCell(ws, value=title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="08703D")
        head.append(cell)
    ws.append(head)
    formats = {"date": "dd/mm/yyyy", "add_time": "dd/mm/yyyy hh:mm"}
    for r in rows:
        out = []
        for _title, key, _width in _EXPORT_COLS:
            v = getattr(r, key)
            if key == "products":
                v = "; ".join(v)[:32000]  # una celda de Excel no admite más de 32 767 letras
            elif key in formats and v is not None:
                v = WriteOnlyCell(ws, value=v.replace(tzinfo=None) if key == "add_time" else v)
                v.number_format = formats[key]
            out.append(v)
        ws.append(plain(ws, out))
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="movimientos-stock-{date.today():%Y-%m-%d}.xlsx"'})


def _out(db: Session, transfer_id: int) -> TransferOut:
    t = db.scalar(
        select(StockTransference)
        .where(StockTransference.id == transfer_id, StockTransference.deleted.is_(False))
        .options(joinedload(StockTransference.from_location), joinedload(StockTransference.to_location),
                 selectinload(StockTransference.lines).joinedload(StockTransferenceDetail.product))
    )
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Movimiento no encontrado")
    line_ids = [l.id for l in t.lines]
    moved = db.execute(
        select(InvUnitTransfer.inventory_transfer_line_id, InvUnit)
        .join(InvUnit, InvUnit.id == InvUnitTransfer.unit_id)
        .where(InvUnitTransfer.inventory_transfer_line_id.in_(line_ids))
        .options(selectinload(InvUnit.identifiers))
    ).all() if line_ids else []
    labels = _labels(db)
    by_line: dict[int, list[dict[str, str]]] = {}
    for line_id, u in moved:
        by_line.setdefault(line_id, []).append(_idents(u, labels))
    lines = [
        TransferLineOut(id=l.id, product_id=l.product_id, product_code=l.product.code, product_name=l.product.name,
                        quantity=l.quantity or 0, units=by_line.get(l.id, []))
        for l in t.lines
    ]
    return TransferOut(**_summary(t), lines=lines)


@router.get("/transfers/{transfer_id}", response_model=ApiResponse[TransferOut])
def get_transfer(transfer_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return ApiResponse(data=_out(db, transfer_id))


@router.post("/transfers", response_model=ApiResponse[TransferOut], status_code=201)
def create_transfer(body: TransferIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    if body.from_location_id == body.to_location_id:
        raise bad("El origen y el destino deben ser distintos")
    origin = db.get(OrgLocation, body.from_location_id)
    dest = db.get(OrgLocation, body.to_location_id)
    if origin is None or not origin.is_active or dest is None or not dest.is_active:
        raise bad("Ubicación de origen o destino no válida")
    if not can_take_from(db, user, origin):
        raise HTTPException(status.HTTP_403_FORBIDDEN, OTHER_STORE)

    products: dict[int, Product] = {}
    units_by_line: list[list[InvUnit]] = []
    used_units: set[int] = set()
    for line in body.lines:
        p = db.get(Product, line.product_id)
        if p is None or p.deleted:
            raise bad(f"El producto {line.product_id} no existe")
        products[p.id] = p
        if p.tracking_type == "UNIT":
            if len(line.unit_ids) != line.quantity or len(set(line.unit_ids)) != len(line.unit_ids):
                raise bad(f"«{p.name}»: elige exactamente {line.quantity} equipo(s) distintos")
            if used_units & set(line.unit_ids):
                raise bad(f"«{p.name}»: un equipo está repetido en el movimiento")
            used_units |= set(line.unit_ids)
            units = db.scalars(select(InvUnit).where(InvUnit.id.in_(line.unit_ids)).with_for_update()).all()
            ok = [u for u in units if u.product_id == p.id and u.location_id == origin.id
                  and u.deleted_at is None and u.sales_order_line_id is None]
            if len(ok) != line.quantity:
                raise HTTPException(status.HTTP_409_CONFLICT, f"«{p.name}»: algún equipo elegido ya no está disponible en {origin.name}")
            units_by_line.append(ok)
        else:
            if line.unit_ids:
                raise bad(f"«{p.name}» no lleva control por unidad")
            units_by_line.append([])

    t = StockTransference(from_location_id=origin.id, to_location_id=dest.id, date=body.date, note=body.note,
                          detail_json="[]", add_by=user.fullname, upd_by=user.fullname, deleted=False)
    db.add(t)
    db.flush()

    snapshot = []
    for line, units in zip(body.lines, units_by_line):
        p = products[line.product_id]
        det = StockTransferenceDetail(transference_id=t.id, product_id=p.id, quantity=line.quantity)
        db.add(det)
        db.flush()
        transfer_line(db, origin, dest, p.id, line.quantity, det.id, p.name)
        for u in units:
            u.location_id = dest.id
            u.updated_by = user.id
            u.version += 1
            db.add(InvUnitTransfer(unit_id=u.id, inventory_transfer_line_id=det.id))
            db.add(InvUnitHistory(unit_id=u.id, action_type="UNIT_MOVED", changed_by=user.id,
                                  changes=json.dumps({"locationId": dest.id, "version": u.version})))
        snapshot.append({"id_stocktransferencedetail": det.id, "id_stocktransference": t.id, "id_product": p.id,
                         "description": p.name2 or p.name, "quantity": line.quantity,
                         "units": [{"id": u.id, "version": u.version} for u in units]})
    t.detail_json = json.dumps(snapshot, ensure_ascii=False)
    db.commit()
    return ApiResponse(data=_out(db, t.id))
