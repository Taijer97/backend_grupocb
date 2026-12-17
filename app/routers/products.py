from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import Category, CombinationGroup, Manufacturer, Product, Stock
from app.schemas import ApiList, ApiResponse, ProductIn, ProductOut
from app.security import get_current_user

router = APIRouter(prefix="/products", tags=["productos"], dependencies=[Depends(get_current_user)])

SORTABLE = {"name": Product.name, "code": Product.code, "upd_time": Product.upd_time}


def _out(p: Product) -> ProductOut:
    return ProductOut.model_validate(p).model_copy(
        update={
            "category_name": p.category.name if p.category else None,
            "manufacturer_name": p.manufacturer.name if p.manufacturer else None,
        }
    )


@router.get("", response_model=ApiList[ProductOut])
def list_products(
    q: str | None = None,
    category_id: int | None = None,
    manufacturer_id: int | None = None,
    active: bool | None = None,
    in_stock_at: int | None = Query(None, description="Solo productos con stock > 0 en esta ubicación; sin los conceptos "
                                                         "de «OTROS CONCEPTOS» (DEUDA, OTROS)"),
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=200),
    sort: str = "name",
    dir: str = Query("asc", pattern="^(asc|desc)$"),
    db: Session = Depends(get_db),
):
    stmt = select(Product).where(Product.deleted.is_(False))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Product.name.ilike(like), Product.name2.ilike(like), Product.code.ilike(like), Product.model.ilike(like)))
    if category_id is not None:
        stmt = stmt.where(Product.category_id == category_id)
    if manufacturer_id is not None:
        stmt = stmt.where(Product.manufacturer_id == manufacturer_id)
    if active is not None:
        stmt = stmt.where(Product.active == active)
    qty = None
    if in_stock_at is not None:
        from app.routers.contracts import CONCEPTS_CATEGORY
        qty = (select(Stock.quantity).where(Stock.location_id == in_stock_at, Stock.product_id == Product.id)
               .limit(1).scalar_subquery())
        concepts = select(Category.id).where(Category.name == CONCEPTS_CATEGORY).scalar_subquery()
        stmt = stmt.where(qty > 0, or_(Product.category_id.is_(None), Product.category_id != concepts))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    col = SORTABLE.get(sort, Product.name)
    stmt = stmt.options(joinedload(Product.category), joinedload(Product.manufacturer)) \
        .order_by(col.desc() if dir == "desc" else col.asc(), Product.id).offset((page - 1) * take).limit(take)
    if qty is None:
        return ApiList(data=[_out(p) for p in db.scalars(stmt).unique()], total=total)
    rows = db.execute(stmt.add_columns(qty)).unique().all()
    return ApiList(data=[_out(p).model_copy(update={"stock": q}) for p, q in rows], total=total)


def _get(db: Session, product_id: int) -> Product:
    p = db.get(Product, product_id)
    if p is None or p.deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Producto no encontrado")
    return p


def _validate(db: Session, body: ProductIn, product_id: int | None = None) -> None:
    if db.get(Category, body.category_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "La categoría no existe")
    if db.get(Manufacturer, body.manufacturer_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El fabricante no existe")
    # La BD no tiene índice único en code; se valida aquí entre productos no eliminados.
    dup = select(Product.id).where(Product.code == body.code, Product.deleted.is_(False))
    if product_id is not None:
        dup = dup.where(Product.id != product_id)
    if db.scalar(dup.limit(1)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya existe un producto con ese código")


@router.get("/{product_id}", response_model=ApiResponse[ProductOut])
def get_product(product_id: int, db: Session = Depends(get_db)):
    return ApiResponse(data=_out(_get(db, product_id)))


@router.post("", response_model=ApiResponse[ProductOut], status_code=201)
def create_product(body: ProductIn, db: Session = Depends(get_db)):
    _validate(db, body)
    group = CombinationGroup()
    db.add(group)
    db.flush()
    p = Product(**body.model_dump(), combinationgroup_id=group.id)
    db.add(p)
    db.commit()
    db.refresh(p)
    return ApiResponse(data=_out(p))


@router.put("/{product_id}", response_model=ApiResponse[ProductOut])
def update_product(product_id: int, body: ProductIn, db: Session = Depends(get_db)):
    p = _get(db, product_id)
    _validate(db, body, product_id)
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    db.commit()
    db.refresh(p)
    return ApiResponse(data=_out(p))


@router.delete("/{product_id}", response_model=ApiResponse[None])
def delete_product(product_id: int, db: Session = Depends(get_db)):
    """Envía el producto a la papelera (deleted = 1), igual que el sistema anterior."""
    p = _get(db, product_id)
    p.deleted = True
    db.commit()
    return ApiResponse(data=None)
