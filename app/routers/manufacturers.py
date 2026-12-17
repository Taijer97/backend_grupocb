from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Manufacturer, Product
from app.schemas import ApiList, ApiResponse, ManufacturerIn, ManufacturerOut
from app.security import get_current_user

router = APIRouter(prefix="/manufacturers", tags=["fabricantes"], dependencies=[Depends(get_current_user)])


@router.get("", response_model=ApiList[ManufacturerOut])
def list_manufacturers(q: str | None = None, active: bool | None = None, db: Session = Depends(get_db)):
    stmt = select(Manufacturer).order_by(Manufacturer.name)
    if q:
        stmt = stmt.where(Manufacturer.name.ilike(f"%{q}%"))
    if active is not None:
        stmt = stmt.where(Manufacturer.active == active)
    rows = db.scalars(stmt).all()
    return ApiList(data=[ManufacturerOut.model_validate(m) for m in rows], total=len(rows))


def _get(db: Session, manufacturer_id: int) -> Manufacturer:
    m = db.get(Manufacturer, manufacturer_id)
    if m is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Fabricante no encontrado")
    return m


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya existe un fabricante con ese nombre")


@router.post("", response_model=ApiResponse[ManufacturerOut], status_code=201)
def create_manufacturer(body: ManufacturerIn, db: Session = Depends(get_db)):
    m = Manufacturer(**body.model_dump())
    db.add(m)
    _commit(db)
    return ApiResponse(data=ManufacturerOut.model_validate(m))


@router.put("/{manufacturer_id}", response_model=ApiResponse[ManufacturerOut])
def update_manufacturer(manufacturer_id: int, body: ManufacturerIn, db: Session = Depends(get_db)):
    m = _get(db, manufacturer_id)
    for k, v in body.model_dump().items():
        setattr(m, k, v)
    _commit(db)
    return ApiResponse(data=ManufacturerOut.model_validate(m))


@router.delete("/{manufacturer_id}", response_model=ApiResponse[None])
def delete_manufacturer(manufacturer_id: int, db: Session = Depends(get_db)):
    m = _get(db, manufacturer_id)
    if db.scalar(select(func.count()).select_from(Product).where(Product.manufacturer_id == manufacturer_id)):
        raise HTTPException(status.HTTP_409_CONFLICT, "El fabricante tiene productos asignados")
    db.delete(m)
    db.commit()
    return ApiResponse(data=None)
