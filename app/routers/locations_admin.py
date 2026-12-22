"""Stock › Almacenes y Tiendas.

Cada almacén (``warehouse``) y cada tienda (``store``) tiene su ubicación de inventario en ``org_location``
(tipo WAREHOUSE / STORE); el stock y los traslados usan esa ubicación. Al crear o renombrar uno se crea o
actualiza su ``org_location`` con el mismo nombre, y el estado activo se copia. Reglas del clon:

- Nombres únicos por tipo (la base ya lo exige en ``warehouse.name`` y en ``org_location``).
- No se borra: se desactiva. No se puede desactivar una ubicación que todavía tiene existencias.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db, parallel
from app.models import OrgLocation, Stock, Store, StoreEstablishmentLink, Ubigeo, Warehouse
from app.schemas import ApiList, UbigeoOut
from app.security import get_current_user

router = APIRouter(prefix="/locations", tags=["stock"], dependencies=[Depends(get_current_user)])

WAREHOUSE_TYPE, STORE_TYPE = 1, 2


def _clean(v: str) -> str:
    return " ".join(v.split())


class WarehouseIn(BaseModel):
    name: str = Field(min_length=2, max_length=64)
    active: bool = True

    _n = field_validator("name")(lambda cls, v: _clean(v))


class StoreIn(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    ubigeo_id: int
    city: str = Field("", max_length=64)
    address: str = Field("", max_length=128)
    phone: str | None = Field(None, max_length=16)
    active: bool = True

    _n = field_validator("name", "city", "address")(lambda cls, v: _clean(v))


class LocationStats(BaseModel):
    location_id: int | None
    products: int  # productos con existencias
    units: int  # unidades en existencia


class WarehouseOut(LocationStats):
    id: int
    name: str
    active: bool


class EstablishmentOut(BaseModel):
    id: int
    legal_entity_name: str | None
    registration_number: str | None
    establishment_number: str | None
    establishment_name: str | None
    establishment_city: str | None


class StoreOut(LocationStats):
    id: int
    name: str
    city: str
    address: str
    phone: str | None
    active: bool
    ubigeo: UbigeoOut | None
    establishments: list[EstablishmentOut]


def _stats(db: Session) -> dict[int, tuple[int, int]]:
    return {loc: (int(p), int(u or 0)) for loc, p, u in db.execute(
        select(Stock.location_id, func.count(func.distinct(Stock.product_id)), func.sum(Stock.quantity))
        .where(Stock.quantity > 0).group_by(Stock.location_id)
    )}


def _location(db: Session, *, warehouse_id: int | None = None, store_id: int | None = None) -> OrgLocation | None:
    stmt = select(OrgLocation).where(OrgLocation.deleted_at.is_(None))
    stmt = stmt.where(OrgLocation.warehouse_id == warehouse_id) if warehouse_id else stmt.where(OrgLocation.store_id == store_id)
    return db.scalars(stmt.order_by(OrgLocation.id)).first()


def _locations_of(db: Session, field) -> dict[int, OrgLocation]:
    """Ubicación (la primera vigente) de cada almacén o tienda, en UNA consulta (antes era una por cada uno)."""
    out: dict[int, OrgLocation] = {}
    for loc in db.scalars(select(OrgLocation).where(OrgLocation.deleted_at.is_(None), field.is_not(None)).order_by(OrgLocation.id)):
        out.setdefault(getattr(loc, field.key), loc)
    return out


def _sync_location(db: Session, user_id: int, type_id: int, name: str, active: bool, *, warehouse_id=None, store_id=None) -> None:
    loc = _location(db, warehouse_id=warehouse_id, store_id=store_id)
    clash = db.scalar(select(OrgLocation.id).where(
        OrgLocation.location_type_id == type_id, OrgLocation.deleted_at.is_(None),
        (OrgLocation.name == name) | (OrgLocation.code == name[:64]) | (OrgLocation.short_name == name[:128]),
        OrgLocation.id != (loc.id if loc else 0)))
    if clash:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Ya existe una ubicación llamada «{name}»")
    if loc is None:
        loc = OrgLocation(location_type_id=type_id, warehouse_id=warehouse_id, store_id=store_id, created_by=user_id)
        db.add(loc)
    loc.code, loc.short_name, loc.name = name[:64], name[:128], name
    loc.is_active, loc.updated_by = active, user_id


def _check_can_deactivate(db: Session, active: bool, was_active: bool, loc: OrgLocation | None) -> None:
    if was_active and not active and loc is not None:
        units = db.scalar(select(func.coalesce(func.sum(Stock.quantity), 0)).where(Stock.location_id == loc.id, Stock.quantity > 0))
        if units:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"No se puede desactivar: todavía tiene {units} unidades en existencia. Trasládalas antes.")


# ---------------- Almacenes ----------------
def _warehouse_out(db: Session, w: Warehouse, stats: dict, locs: dict[int, OrgLocation] | None = None) -> WarehouseOut:
    loc = locs.get(w.id) if locs is not None else _location(db, warehouse_id=w.id)
    p, u = stats.get(loc.id, (0, 0)) if loc else (0, 0)
    return WarehouseOut(id=w.id, name=w.name, active=bool(w.active), location_id=loc.id if loc else None, products=p, units=u)


@router.get("/warehouses", response_model=ApiList[WarehouseOut])
def list_warehouses(q: str | None = None, db: Session = Depends(get_db)):
    stmt = select(Warehouse).order_by(Warehouse.id)
    if q:
        stmt = stmt.where(Warehouse.name.ilike(f"%{q}%"))
    stats = _stats(db)
    locs = _locations_of(db, OrgLocation.warehouse_id)
    data = [_warehouse_out(db, w, stats, locs) for w in db.scalars(stmt)]
    return ApiList(data=data, total=len(data))


def _save_warehouse(db: Session, user, w: Warehouse, body: WarehouseIn) -> WarehouseOut:
    dup = db.scalar(select(Warehouse.id).where(Warehouse.name == body.name, Warehouse.id != (w.id or 0)))
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Ya existe un almacén llamado «{body.name}»")
    _check_can_deactivate(db, body.active, bool(w.active) if w.id else False, _location(db, warehouse_id=w.id) if w.id else None)
    w.name, w.active = body.name, body.active
    db.add(w)
    db.flush()
    _sync_location(db, user.id, WAREHOUSE_TYPE, body.name, body.active, warehouse_id=w.id)
    db.commit()
    return _warehouse_out(db, w, _stats(db))


@router.post("/warehouses", response_model=WarehouseOut, status_code=status.HTTP_201_CREATED)
def create_warehouse(body: WarehouseIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _save_warehouse(db, user, Warehouse(), body)


@router.put("/warehouses/{warehouse_id}", response_model=WarehouseOut)
def update_warehouse(warehouse_id: int, body: WarehouseIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    w = db.get(Warehouse, warehouse_id)
    if w is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Almacén no encontrado")
    return _save_warehouse(db, user, w, body)


# ---------------- Tiendas ----------------
def _store_out(s: Store, stats: dict, ubigeos: dict[int, UbigeoOut], links: dict[int, list],
               locs: dict[int, tuple[int]]) -> StoreOut:
    loc_id = locs[s.id][0] if s.id in locs else None
    p, u = stats.get(loc_id, (0, 0)) if loc_id else (0, 0)
    return StoreOut(id=s.id, name=s.name, city=s.city or "", address=s.address or "", phone=s.phone, active=bool(s.active),
                    ubigeo=ubigeos.get(s.id_ubigeo), establishments=links.get(s.id, []),
                    location_id=loc_id, products=p, units=u)


def _stores_out(db: Session, stores: list[Store]) -> list[StoreOut]:
    ids = {s.id_ubigeo for s in stores}

    def links_of(s: Session) -> dict[int, list]:
        out: dict[int, list] = {}
        for link in s.scalars(select(StoreEstablishmentLink).where(StoreEstablishmentLink.terminated_at.is_(None))
                              .order_by(StoreEstablishmentLink.establishment_number)):
            out.setdefault(link.store_id, []).append(EstablishmentOut.model_validate(link, from_attributes=True))
        return out

    # Ubigeos, establecimientos, existencias y ubicaciones: independientes, van a la vez (ver database.parallel)
    ubigeos, links, stats, locs = parallel(
        db,
        lambda s: {u.id: UbigeoOut.model_validate(u) for u in s.scalars(select(Ubigeo).where(Ubigeo.id.in_(ids)))} if ids else {},
        links_of,
        _stats,
        lambda s: {k: (loc.id,) for k, loc in _locations_of(s, OrgLocation.store_id).items()},
    )
    return [_store_out(s, stats, ubigeos, links, locs) for s in stores]


@router.get("/stores", response_model=ApiList[StoreOut])
def list_stores(q: str | None = None, active: bool | None = Query(None), db: Session = Depends(get_db)):
    stmt = select(Store).order_by(Store.id)
    if q:
        stmt = stmt.where(Store.name.ilike(f"%{q}%") | Store.city.ilike(f"%{q}%"))
    if active is not None:
        stmt = stmt.where(Store.active.is_(active))
    data = _stores_out(db, list(db.scalars(stmt)))
    return ApiList(data=data, total=len(data))


def _save_store(db: Session, user, s: Store, body: StoreIn) -> StoreOut:
    ub = db.get(Ubigeo, body.ubigeo_id)
    if ub is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El ubigeo no existe")
    dup = db.scalar(select(Store.id).where(Store.name == body.name, Store.id != (s.id or 0)))
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Ya existe una tienda llamada «{body.name}»")
    _check_can_deactivate(db, body.active, bool(s.active) if s.id else False, _location(db, store_id=s.id) if s.id else None)
    s.name, s.id_ubigeo, s.city, s.address, s.phone, s.active = (
        body.name, ub.id, body.city or ub.district, body.address, body.phone or None, body.active)
    db.add(s)
    db.flush()
    _sync_location(db, user.id, STORE_TYPE, body.name, body.active, store_id=s.id)
    db.commit()
    return _stores_out(db, [s])[0]


@router.post("/stores", response_model=StoreOut, status_code=status.HTTP_201_CREATED)
def create_store(body: StoreIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    return _save_store(db, user, Store(), body)


@router.put("/stores/{store_id}", response_model=StoreOut)
def update_store(store_id: int, body: StoreIn, db: Session = Depends(get_db), user=Depends(get_current_user)):
    s = db.get(Store, store_id)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tienda no encontrada")
    return _save_store(db, user, s, body)
