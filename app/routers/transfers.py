import json
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import get_db
from app.models import (
    Employee, InvUnit, InvUnitHistory, InvUnitTransfer, OrgLocation, Product, StockTransference, StockTransferenceDetail,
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


def _labels(db: Session) -> dict[int, str]:
    return dict(db.execute(select(UnitTrackingTemplateLine.id, UnitTrackingTemplateLine.field_label)).all())


def _idents(u: InvUnit, labels: dict[int, str]) -> dict[str, str]:
    return {labels.get(i.template_line_id, str(i.template_line_id)): i.value for i in u.identifiers}


@router.get("/inv/units/available", response_model=ApiList[AvailableUnitOut])
def available_units(
    product_id: int, location_id: int, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)
):
    """Equipos con serie que están físicamente en la ubicación y no se han vendido."""
    if not can_take_from(db, user, db.get(OrgLocation, location_id)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, OTHER_STORE)
    rows = db.scalars(
        select(InvUnit)
        .where(InvUnit.product_id == product_id, InvUnit.location_id == location_id,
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


@router.get("/transfers", response_model=ApiList[TransferSummaryOut])
def list_transfers(
    q: str | None = Query(None, description="Texto de la nota o producto"),
    location_id: int | None = Query(None, description="Origen o destino"),
    from_location_id: int | None = Query(None, description="Solo con este origen"),
    to_location_id: int | None = Query(None, description="Solo con este destino"),
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=200),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    stmt = select(StockTransference).where(StockTransference.deleted.is_(False))
    if q:
        like = f"%{q}%"
        in_lines = (
            select(StockTransferenceDetail.transference_id)
            .join(Product, Product.id == StockTransferenceDetail.product_id)
            .where(or_(Product.name.ilike(like), Product.code.ilike(like)))
        )
        stmt = stmt.where(or_(StockTransference.note.ilike(like), StockTransference.id.in_(in_lines)))
    if location_id:
        stmt = stmt.where(or_(StockTransference.from_location_id == location_id, StockTransference.to_location_id == location_id))
    if from_location_id:
        stmt = stmt.where(StockTransference.from_location_id == from_location_id)
    if to_location_id:
        stmt = stmt.where(StockTransference.to_location_id == to_location_id)
    if date_from:
        stmt = stmt.where(StockTransference.date >= date_from)
    if date_to:
        stmt = stmt.where(StockTransference.date <= date_to)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(
        stmt.options(joinedload(StockTransference.from_location), joinedload(StockTransference.to_location))
        .order_by(StockTransference.id.desc())
        .offset((page - 1) * take)
        .limit(take)
    ).all()
    counts = {tid: (int(n or 0), int(u or 0)) for tid, n, u in db.execute(
        select(StockTransferenceDetail.transference_id, func.count(func.distinct(StockTransferenceDetail.product_id)),
               func.sum(StockTransferenceDetail.quantity))
        .where(StockTransferenceDetail.transference_id.in_([t.id for t in rows]))
        .group_by(StockTransferenceDetail.transference_id)
    )} if rows else {}
    return ApiList(data=[TransferSummaryOut(**_summary(t), items=counts.get(t.id, (0, 0))[0], units=counts.get(t.id, (0, 0))[1])
                         for t in rows], total=total)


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
