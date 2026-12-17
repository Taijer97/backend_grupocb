from fastapi import APIRouter, Depends, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import Currency, OrgLocation, Ubigeo, UnitTrackingTemplate
from app.schemas import ApiList, CurrencyOut, LocationOut, TemplateLineOut, TemplateOut, UbigeoOut
from app.security import get_current_user

router = APIRouter(tags=["consultas"], dependencies=[Depends(get_current_user)])


@router.get("/locations", response_model=ApiList[LocationOut])
def list_locations(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(OrgLocation).where(OrgLocation.is_active.is_(True), OrgLocation.deleted_at.is_(None)).order_by(OrgLocation.name)
    ).all()
    return ApiList(data=[LocationOut.model_validate(r) for r in rows], total=len(rows))


@router.get("/currencies", response_model=ApiList[CurrencyOut])
def list_currencies(db: Session = Depends(get_db)):
    rows = db.scalars(select(Currency).where(Currency.active.is_(True)).order_by(Currency.id)).all()
    return ApiList(data=[CurrencyOut.model_validate(r) for r in rows], total=len(rows))


@router.get("/ubigeo", response_model=ApiList[UbigeoOut])
def search_ubigeo(q: str = Query(min_length=2), db: Session = Depends(get_db)):
    like = f"%{q}%"
    rows = db.scalars(
        select(Ubigeo)
        .where(or_(Ubigeo.district.ilike(like), Ubigeo.province.ilike(like), Ubigeo.region.ilike(like)))
        .order_by(Ubigeo.region, Ubigeo.province, Ubigeo.district)
        .limit(30)
    ).all()
    return ApiList(data=[UbigeoOut.model_validate(r) for r in rows], total=len(rows))


@router.get("/unit-tracking-templates", response_model=ApiList[TemplateOut])
def list_templates(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(UnitTrackingTemplate)
        .where(UnitTrackingTemplate.deleted_at.is_(None))
        .options(selectinload(UnitTrackingTemplate.lines))
        .order_by(UnitTrackingTemplate.id)
    ).all()
    data = [
        TemplateOut(
            id=t.id,
            code=t.code,
            name=t.name,
            lines=[TemplateLineOut.model_validate(l) for l in t.lines if l.is_active and l.deleted_at is None],
        )
        for t in rows
    ]
    return ApiList(data=data, total=len(data))
