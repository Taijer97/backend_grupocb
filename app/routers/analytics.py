"""Análisis de ventas: totales por sede (tienda), por vendedor y por mes, con el periodo anterior para comparar."""
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.store_scope import allowed_stores
from app.database import get_db
from app.models import Employee, Sale, Store
from app.realtime import realtime
from app.security import get_current_user

router = APIRouter(prefix="/analytics", tags=["análisis"])


def _base(date_from: date, date_to: date, voucher_type: str | None, store_id: int | None, salesman_id: int | None,
          stores: tuple[int, ...] | None):
    conds = [Sale.deleted.is_(False), Sale.date >= date_from, Sale.date <= date_to]
    if stores is not None:
        conds.append(Sale.store_id.in_(stores))
    if voucher_type:
        conds.append(Sale.voucher_type.in_(list(voucher_type)))
    if store_id:
        conds.append(Sale.store_id == store_id)
    if salesman_id:
        conds.append(Sale.salesman_id == salesman_id)
    return conds


def _money(v) -> Decimal:
    return Decimal(v or 0).quantize(Decimal("0.01"))


@router.get("/sales")
def sales_analysis(
    date_from: date = Query(..., description="Desde (fecha de la venta)"),
    date_to: date = Query(..., description="Hasta (fecha de la venta)"),
    voucher_type: str | None = Query(None, pattern="^(C|T|I|TI)$",
                                     description="C contratos, T boletas, I facturas, TI boletas y facturas; vacío: todas"),
    store_id: int | None = Query(None, description="Solo esta sede"),
    salesman_id: int | None = Query(None, description="Solo este vendedor"),
    db: Session = Depends(get_db),
    user: Employee = Depends(get_current_user),
):
    """La tienda elegida arriba no influye: manda el filtro de sedes, entre las que el usuario tiene asignadas.

    Guardado en caché 5 minutos; se renueva solo cuando se registra o elimina una venta o contrato."""
    stores = allowed_stores(db, user)
    params = {"from": date_from, "to": date_to, "type": voucher_type, "store": store_id, "salesman": salesman_id, "stores": stores}
    return realtime.cached("analytics", params, 300,
                           lambda: _sales_analysis(date_from, date_to, voucher_type, store_id, salesman_id, stores, db))


def _sales_analysis(date_from: date, date_to: date, voucher_type: str | None, store_id: int | None,
                    salesman_id: int | None, stores: tuple[int, ...] | None, db: Session):
    if date_to < date_from:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "La fecha «hasta» es anterior a «desde»")
    conds = _base(date_from, date_to, voucher_type, store_id, salesman_id, stores)
    total_expr, count_expr = func.coalesce(func.sum(Sale.total), 0), func.count(Sale.id)

    # Periodo anterior de la misma duración, para comparar
    days = (date_to - date_from).days + 1
    prev_to = date_from - timedelta(days=1)
    prev_from = prev_to - timedelta(days=days - 1)
    cur = db.execute(select(total_expr, count_expr).where(*conds)).one()
    prev = db.execute(select(total_expr, count_expr).where(*_base(prev_from, prev_to, voucher_type, store_id, salesman_id, stores))).one()

    # Cada ranking ignora su propio filtro (muestra todas las sedes, resaltando la elegida en la página),
    # pero sí aplica los demás: elegir un vendedor muestra en qué sedes vendió, y al revés.
    by_store = db.execute(
        select(Store.id, Store.name, total_expr, count_expr).join(Store, Store.id == Sale.store_id)
        .where(*_base(date_from, date_to, voucher_type, None, salesman_id, stores)).group_by(Store.id, Store.name).order_by(total_expr.desc())
    ).all()
    by_salesman_rows = db.execute(
        select(Sale.salesman_id, total_expr, count_expr).where(*_base(date_from, date_to, voucher_type, store_id, None, stores)).group_by(Sale.salesman_id).order_by(total_expr.desc())
    ).all()
    names = {e.id: e.fullname for e in db.scalars(select(Employee).where(
        Employee.id.in_([r[0] for r in by_salesman_rows if r[0] is not None])))}

    # Por mes (o por día si el periodo es corto). Se agrupa por fecha en la base y se junta aquí:
    # así funciona igual en MySQL y en SQLite.
    daily = days <= 62
    buckets: dict[str, list] = {}
    d = date_from if daily else date_from.replace(day=1)
    while d <= date_to:  # todos los meses/días del periodo, aunque no tengan ventas
        buckets[d.isoformat() if daily else d.strftime("%Y-%m")] = [Decimal(0), 0]
        d = d + timedelta(days=1) if daily else (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    for day, tot, cnt in db.execute(select(Sale.date, total_expr, count_expr).where(*conds).group_by(Sale.date)).all():
        key = day.isoformat() if daily else day.strftime("%Y-%m")
        buckets[key][0] += Decimal(tot or 0)
        buckets[key][1] += cnt

    last_date = db.scalar(select(func.max(Sale.date)).where(Sale.deleted.is_(False), *([] if stores is None else [Sale.store_id.in_(stores)])))
    return {"success": True, "data": {
        "date_from": date_from, "date_to": date_to, "prev_from": prev_from, "prev_to": prev_to,
        "granularity": "day" if daily else "month", "last_sale_date": last_date,
        "kpis": {"total": _money(cur[0]), "count": cur[1], "prev_total": _money(prev[0]), "prev_count": prev[1]},
        "by_store": [{"id": i, "name": n, "total": _money(t), "count": c} for i, n, t, c in by_store],
        "by_salesman": [{"id": i, "name": names.get(i, "Sin vendedor") if i else "Sin vendedor", "total": _money(t), "count": c}
                        for i, t, c in by_salesman_rows],
        "by_period": [{"period": k, "total": _money(v[0]), "count": v[1]} for k, v in buckets.items()],
    }}
