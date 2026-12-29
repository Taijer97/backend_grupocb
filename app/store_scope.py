"""Tienda designada de cada usuario: solo ve artículos (stock), ventas y créditos de esa tienda.

- Puede cambiar entre las tiendas que tiene asignadas en «access»; arranca en la principal (is_default).
- Los roles Desarrollador, Administrador y Adm. General ven todas las tiendas (o eligen una para trabajar).
- La elección se guarda en el servidor (user_preference «store»), así vale en todas sus pestañas y equipos.
"""

import time
from threading import Lock

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.models import Access, Employee, OrgLocation, Store, UserPreference
from app.permissions import user_perms
from app.security import get_current_user

FULL_ACCESS_ROLES = {"Administrador", "Adm. General"}
PREF = "store"


class StoreOption(BaseModel):
    id: int
    name: str
    is_default: bool = False


class StoreScopeOut(BaseModel):
    stores: list[StoreOption]
    active: int | None  # None: todas las tiendas (solo quien puede ver todas)
    can_all: bool


def can_see_all(db: Session, user: Employee) -> bool:
    p = user_perms(db, user.id)
    return p.is_admin or bool(FULL_ACCESS_ROLES & set(p.roles))


def assigned_stores(db: Session, user: Employee) -> list[StoreOption]:
    rows = db.execute(
        select(Store.id, Store.name, Access.is_default).join(Store, Store.id == Access.store_id)
        .where(Access.employee_id == user.id, Access.active.is_not(False), Store.active.is_(True))
        .order_by(Access.is_default.desc(), Store.name)
    ).all()
    seen: dict[int, StoreOption] = {}
    for sid, name, d in rows:
        if sid not in seen:
            seen[sid] = StoreOption(id=sid, name=name, is_default=bool(d))
        elif d:
            seen[sid].is_default = True
    return sorted(seen.values(), key=lambda s: (not s.is_default, s.name))


def _saved(db: Session, user: Employee) -> str | None:
    pref = db.get(UserPreference, (user.id, PREF))
    return pref.value_json if pref else None


def scope_info(db: Session, user: Employee) -> StoreScopeOut:
    full = can_see_all(db, user)
    stores = (
        [StoreOption(id=s.id, name=s.name, is_default=False) for s in
         db.scalars(select(Store).where(Store.active.is_(True)).order_by(Store.name))]
        if full else assigned_stores(db, user)
    )
    if full:
        for s in assigned_stores(db, user):
            for o in stores:
                if o.id == s.id:
                    o.is_default = s.is_default
    saved = _saved(db, user)
    ids = {s.id for s in stores}
    if saved is not None and saved.isdigit() and int(saved) in ids:
        active: int | None = int(saved)
    elif full:
        active = None  # por defecto ve todas
    else:
        active = stores[0].id if stores else -1  # sin tiendas asignadas: no ve nada
    return StoreScopeOut(stores=stores, active=active, can_all=full)


# Casi todas las pantallas consultan la tienda del usuario; calcularla son 4 consultas a la base.
# Se recuerda unos segundos por usuario; cualquier cambio hecho por la API (elegir tienda, editar usuarios,
# roles o tiendas) la olvida al instante (ver forget_scopes en main.py).
_url = get_settings().database_url
SCOPE_TTL = 0.0 if ("memory" in _url) else 30.0  # pruebas: sin memoria, cada prueba cambia datos por su cuenta
_scopes: dict[int, tuple[float, int | None]] = {}
_lock = Lock()


def forget_scopes() -> None:
    with _lock:
        _scopes.clear()


def store_scope(db: Session = Depends(get_db), user: Employee = Depends(get_current_user)) -> int | None:
    """Tienda a la que se limita lo que ve el usuario; None = todas."""
    now = time.monotonic()
    hit = _scopes.get(user.id)
    if hit and now - hit[0] < SCOPE_TTL:
        return hit[1]
    active = scope_info(db, user).active
    if SCOPE_TTL:
        with _lock:
            _scopes[user.id] = (now, active)
    return active


def set_active_store(db: Session, user: Employee, store_id: int | None) -> StoreScopeOut:
    info = scope_info(db, user)
    if store_id is None and not info.can_all:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo un administrador puede ver todas las tiendas.")
    if store_id is not None and store_id not in {s.id for s in info.stores}:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No tienes acceso a esa tienda.")
    from datetime import datetime
    pref = db.get(UserPreference, (user.id, PREF))
    if pref is None:
        pref = UserPreference(employee_id=user.id, key=PREF)
        db.add(pref)
    pref.value_json = "" if store_id is None else str(store_id)
    pref.upd_time = datetime.now()
    db.commit()
    forget_scopes()
    return scope_info(db, user)


def allowed_stores(db: Session, user: Employee) -> tuple[int, ...] | None:
    """Todas las tiendas que el usuario puede ver, sin importar en cuál trabaja ahora; None = todas."""
    return None if can_see_all(db, user) else tuple(sorted(s.id for s in assigned_stores(db, user)))


def scoped(requested: int | None, scope: int | None) -> int | None:
    """Filtro de tienda que se aplica: el pedido si ve todas, si no, siempre su tienda."""
    return requested if scope is None else scope


def can_take_from(db: Session, user: Employee, location: OrgLocation | None) -> bool:
    """Si el usuario puede sacar stock de esa ubicación: los almacenes y sus tiendas asignadas, no las de otros."""
    if location is None:
        return False
    return location.store_id is None or can_see_all(db, user) or location.store_id in {s.id for s in assigned_stores(db, user)}


def check_store(store_id: int | None, scope: int | None, what: str = "registro") -> None:
    """404 si el registro es de otra tienda (como si no existiera para este usuario)."""
    if scope is not None and store_id != scope:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what[:1].upper()}{what[1:]} de otra tienda")
