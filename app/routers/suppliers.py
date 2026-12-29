from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.listing import Listing, Sort, Table, Text
from app.models import Buy, Supplier, Ubigeo
from app.schemas import ApiList, ApiResponse, SupplierIn, SupplierOut
from app.security import get_current_user

router = APIRouter(prefix="/suppliers", tags=["proveedores"], dependencies=[Depends(get_current_user)])


# La ciudad escrita a mano o, si falta, la del ubigeo: lo mismo que se ve en la tabla
_place = func.coalesce(func.nullif(Supplier.city, ""), select(func.concat(Ubigeo.region, " ", Ubigeo.province, " ", Ubigeo.district))
                       .where(Ubigeo.id == Supplier.ubigeo_id).correlate(Supplier).scalar_subquery())
_phone = func.coalesce(func.nullif(Supplier.phonemobile, ""), Supplier.phone)
TABLE = Table([Supplier.name, Supplier.id], Supplier.id, idn=Text(Supplier.idn), name=Text(Supplier.name), city=Text(_place), phone=Text(_phone),
              email=Text(Supplier.email), address=Text(Supplier.address), state=Sort(Supplier.active))


@router.get("", response_model=ApiList[SupplierOut])
def list_suppliers(
    t: Listing = Depends(TABLE),
    q: str | None = None,
    active: bool | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=500),
    db: Session = Depends(get_db),
):
    stmt = select(Supplier)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Supplier.name.ilike(like), Supplier.idn.ilike(like)))
    if active is not None:
        stmt = stmt.where(Supplier.active == active)
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(Supplier.id).subquery())) or 0
    rows = db.scalars(t.order(stmt).offset((page - 1) * take).limit(take)).all()
    return ApiList(data=[SupplierOut.model_validate(s) for s in rows], total=total)


def _get(db: Session, supplier_id: int) -> Supplier:
    s = db.get(Supplier, supplier_id)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Proveedor no encontrado")
    return s


def _validate(db: Session, body: SupplierIn, supplier_id: int | None = None) -> None:
    if db.get(Ubigeo, body.ubigeo_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El ubigeo no existe")
    dup = select(Supplier.id).where(Supplier.idn == body.idn)
    if supplier_id is not None:
        dup = dup.where(Supplier.id != supplier_id)
    if db.scalar(dup.limit(1)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya existe un proveedor con ese RUC/DNI")


@router.get("/{supplier_id}", response_model=ApiResponse[SupplierOut])
def get_supplier(supplier_id: int, db: Session = Depends(get_db)):
    return ApiResponse(data=SupplierOut.model_validate(_get(db, supplier_id)))


@router.post("", response_model=ApiResponse[SupplierOut], status_code=201)
def create_supplier(body: SupplierIn, db: Session = Depends(get_db)):
    _validate(db, body)
    s = Supplier(**body.model_dump())
    db.add(s)
    db.commit()
    db.refresh(s)
    return ApiResponse(data=SupplierOut.model_validate(s))


@router.put("/{supplier_id}", response_model=ApiResponse[SupplierOut])
def update_supplier(supplier_id: int, body: SupplierIn, db: Session = Depends(get_db)):
    s = _get(db, supplier_id)
    _validate(db, body, supplier_id)
    for k, v in body.model_dump().items():
        setattr(s, k, v)
    db.commit()
    db.refresh(s)
    return ApiResponse(data=SupplierOut.model_validate(s))


@router.delete("/{supplier_id}", response_model=ApiResponse[None])
def delete_supplier(supplier_id: int, db: Session = Depends(get_db)):
    s = _get(db, supplier_id)
    if db.scalar(select(func.count()).select_from(Buy).where(Buy.supplier_id == supplier_id)):
        raise HTTPException(status.HTTP_409_CONFLICT, "El proveedor tiene compras; desactívalo en lugar de eliminarlo")
    db.delete(s)
    db.commit()
    return ApiResponse(data=None)
