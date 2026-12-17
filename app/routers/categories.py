from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Category, Product
from app.schemas import ApiList, ApiResponse, CategoryIn, CategoryNode, CategoryOut
from app.security import get_current_user

router = APIRouter(prefix="/categories", tags=["categorías"], dependencies=[Depends(get_current_user)])


@router.get("", response_model=ApiList[CategoryOut])
def list_categories(active: bool | None = None, db: Session = Depends(get_db)):
    q = select(Category).order_by(Category.position, Category.name)
    if active is not None:
        q = q.where(Category.active == active)
    rows = db.scalars(q).all()
    return ApiList(data=[CategoryOut.model_validate(c) for c in rows], total=len(rows))


@router.get("/tree", response_model=ApiResponse[list[CategoryNode]])
def category_tree(db: Session = Depends(get_db)):
    counts = dict(
        db.execute(
            select(Product.category_id, func.count())
            .where(Product.deleted.is_(False))
            .group_by(Product.category_id)
        ).all()
    )
    nodes = {
        c.id: CategoryNode.model_validate(c).model_copy(update={"product_count": counts.get(c.id, 0), "children": []})
        for c in db.scalars(select(Category).order_by(Category.position, Category.name))
    }
    roots: list[CategoryNode] = []
    for node in nodes.values():
        parent = nodes.get(node.parent_id) if node.parent_id else None
        (parent.children if parent else roots).append(node)
    return ApiResponse(data=roots)


def _get(db: Session, category_id: int) -> Category:
    cat = db.get(Category, category_id)
    if cat is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Categoría no encontrada")
    return cat


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya existe una categoría con ese nombre")


def _check_parent(db: Session, category_id: int | None, parent_id: int | None) -> None:
    seen = set()
    while parent_id:
        if parent_id == category_id or parent_id in seen:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Una categoría no puede ser su propia subcategoría")
        seen.add(parent_id)
        parent_id = _get(db, parent_id).parent_id


@router.post("", response_model=ApiResponse[CategoryOut], status_code=201)
def create_category(body: CategoryIn, db: Session = Depends(get_db)):
    _check_parent(db, None, body.parent_id)
    cat = Category(**{**body.model_dump(), "parent_id": body.parent_id or 0})
    db.add(cat)
    _commit(db)
    return ApiResponse(data=CategoryOut.model_validate(cat))


@router.put("/{category_id}", response_model=ApiResponse[CategoryOut])
def update_category(category_id: int, body: CategoryIn, db: Session = Depends(get_db)):
    cat = _get(db, category_id)
    _check_parent(db, category_id, body.parent_id)
    for k, v in body.model_dump().items():
        setattr(cat, k, v)
    cat.parent_id = body.parent_id or 0
    _commit(db)
    return ApiResponse(data=CategoryOut.model_validate(cat))


@router.delete("/{category_id}", response_model=ApiResponse[None])
def delete_category(category_id: int, db: Session = Depends(get_db)):
    cat = _get(db, category_id)
    if db.scalar(select(func.count()).select_from(Category).where(Category.parent_id == category_id)):
        raise HTTPException(status.HTTP_409_CONFLICT, "La categoría tiene subcategorías")
    if db.scalar(select(func.count()).select_from(Product).where(Product.category_id == category_id)):  # incluye papelera
        raise HTTPException(status.HTTP_409_CONFLICT, "La categoría tiene productos asignados")
    db.delete(cat)
    db.commit()
    return ApiResponse(data=None)
