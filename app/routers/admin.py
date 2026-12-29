"""Administración: usuarios, accesos por tienda, roles, permisos, convenios y registros eliminados.

Los permisos de cada ruta están en app/permissions.py (RULES).
"""

from datetime import date as date_, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.database import get_db, parallel
from app.listing import Day, Listing, Number, Sort, Table, Text
from app.models import (
    Access, Agreement, Buy, Credit, CreditAudit, DeletionRequest, Employee, Permission, Profile, Sale, Store, Supplier, UserInterface,
)
from app.permissions import ACTIONS, ADMIN_ROLE, DEV_ROLE, DEV_SCREENS, FULL_ROLES, HIDDEN_SCREENS, MODULE_ROWS, SCREEN_NAMES, SCREEN_PARENTS, UserPerms, user_perms
from app.schemas import ApiList, ApiResponse
from app.security import MIN_PASSWORD, easy_password, get_current_user, hash_password
from app.realtime import realtime
from app.services.deletions import DeletionRequestOut, to_out as deletion_out

router = APIRouter(prefix="/admin", tags=["administración"], dependencies=[Depends(get_current_user)])

EASY = "Esa contraseña es muy fácil de adivinar: usa otra que no sea común ni el usuario, DNI o celular."
bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
conflict = lambda m: HTTPException(status.HTTP_409_CONFLICT, m)  # noqa: E731
not_found = lambda m: HTTPException(status.HTTP_404_NOT_FOUND, m)  # noqa: E731


def _full_role_ids(db: Session) -> dict[int, str]:
    return {i: n for i, n in db.execute(select(Profile.id, Profile.name).where(Profile.name.in_(FULL_ROLES)))}


def _can_manage_devs(db: Session, p: UserPerms) -> bool:
    """El rol Desarrollador lo maneja otro Desarrollador; mientras no haya ninguno activo, un Administrador nombra al primero."""
    return p.is_dev or (p.is_admin and not _active_with(db, (DEV_ROLE,)))


def _guard_admin(db: Session, actor: Employee, target_id: int | None = None, granting: str | None = None) -> None:
    """Solo un Administrador puede tocar la cuenta de otro Administrador o dar ese rol, y solo un Desarrollador la de
    otro Desarrollador. Sin esto, cualquiera con permiso para editar usuarios podría tomar esos roles."""
    p = user_perms(db, actor.id)
    if p.is_dev:
        return
    if (granting == DEV_ROLE or (target_id is not None and _has_role(db, target_id, DEV_ROLE))) and not _can_manage_devs(db, p):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo un Desarrollador puede dar el rol Desarrollador." if granting else
                            "Solo un Desarrollador puede cambiar la cuenta de otro Desarrollador.")
    if p.is_admin:
        return
    if granting:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo un Administrador puede dar el rol Administrador.")
    if target_id is not None and _has_role(db, target_id, ADMIN_ROLE):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo un Administrador puede cambiar la cuenta de otro Administrador.")


def _has_role(db: Session, employee_id: int, role: str) -> bool:
    return db.scalar(select(Access.id).join(Profile, Profile.id == Access.profile_id).where(
        Access.employee_id == employee_id, Profile.name == role).limit(1)) is not None


def _active_admins(db: Session, exclude_employee: int | None = None) -> int:
    """Usuarios activos que administran el sistema (para no dejarlo sin ninguno)."""
    return _active_with(db, FULL_ROLES, exclude_employee)


def _active_with(db: Session, roles: tuple[str, ...], exclude_employee: int | None = None) -> int:
    stmt = (select(func.count(func.distinct(Access.employee_id))).join(Employee, Employee.id == Access.employee_id)
            .join(Profile, Profile.id == Access.profile_id)
            .where(Profile.name.in_(roles), Access.active.is_(True), Employee.active.is_(True)))
    if exclude_employee is not None:
        stmt = stmt.where(Access.employee_id != exclude_employee)
    return db.scalar(stmt) or 0


# ---------- resumen ----------
class CountRow(BaseModel):
    id: int | None
    name: str
    count: int


class SummaryOut(BaseModel):
    users_total: int
    users_active: int
    users_without_role: int
    roles: list[CountRow]
    agreements_active: int
    agreements_incomplete: int
    deleted_credits: int
    deleted_sales: int
    reversed_buys: int
    pending_deletions: int = 0


@router.get("/summary", response_model=ApiResponse[SummaryOut])
def summary(db: Session = Depends(get_db)):
    has_access = select(Access.id).where(Access.employee_id == Employee.id, Access.active.is_(True)).exists()
    roles = db.execute(
        select(Profile.id, Profile.name, func.count(func.distinct(Employee.id)))
        .outerjoin(Access, (Access.profile_id == Profile.id) & Access.active.is_(True))
        .outerjoin(Employee, (Employee.id == Access.employee_id) & Employee.active.is_(True))
        .group_by(Profile.id, Profile.name).order_by(Profile.name)
    ).all()
    incomplete = or_(Agreement.companycode == "", Agreement.discountcode == "", Agreement.companycode.is_(None))
    count = lambda col, *where: select(func.count(col)).where(*where).scalar_subquery()  # noqa: E731
    # Todos los conteos en UNA consulta (eran 9 consultas, ~200 ms cada una con la BD remota)
    c = db.execute(select(
        count(Employee.id).label("users_total"),
        count(Employee.id, Employee.active.is_(True)).label("users_active"),
        count(Employee.id, Employee.active.is_(True), ~has_access).label("users_without_role"),
        count(Agreement.id, Agreement.active.is_(True)).label("agreements_active"),
        count(Agreement.id, Agreement.active.is_(True), incomplete).label("agreements_incomplete"),
        count(DeletionRequest.id, DeletionRequest.status == "PENDING").label("pending_deletions"),
        count(Credit.id, Credit.deleted.is_(True)).label("deleted_credits"),
        count(Sale.id, Sale.deleted.is_(True)).label("deleted_sales"),
        count(Buy.id, Buy.status == "REVERSED").label("reversed_buys"),
    )).one()._mapping
    return ApiResponse(data=SummaryOut(roles=[CountRow(id=i, name=n, count=cnt) for i, n, cnt in roles],
                                       **{k: v or 0 for k, v in c.items()}))


# ---------- usuarios ----------
class AccessRow(BaseModel):
    id: int | None = None
    store_id: int
    store: str | None = None
    profile_id: int
    profile: str | None = None
    is_default: bool = False
    active: bool = True


class UserRow(BaseModel):
    id: int
    fullname: str
    nickname: str | None
    email: str
    idn: str | None
    phone_mobile: str | None
    active: bool
    roles: list[str]
    stores: list[str]
    add_time: datetime | None


class UserDetail(UserRow):
    firstname: str
    lastpatname: str
    lastmatname: str
    city: str
    address: str
    ubigeo_id: int
    access: list[AccessRow]
    temp_password: dict | None = None  # {by, at, expires} si tiene una contraseña provisional sin cambiar


class UserIn(BaseModel):
    firstname: str = Field(min_length=1, max_length=32)
    lastpatname: str = Field("", max_length=32)
    lastmatname: str = Field("", max_length=32)
    nickname: str | None = Field(None, max_length=64)
    email: str = Field(max_length=128, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    idn: str | None = Field(None, pattern=r"^\d{8}$")
    phone_mobile: str | None = Field(None, max_length=16)
    city: str = Field("", max_length=32)
    address: str = Field("", max_length=256)
    ubigeo_id: int | None = None
    active: bool = True

    @field_validator("firstname", "lastpatname", "lastmatname", "city", "address")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()

    @field_validator("nickname", "idn", "phone_mobile")
    @classmethod
    def _blank(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


class UserCreate(UserIn):
    password: str = Field(min_length=MIN_PASSWORD, max_length=64)


class PasswordIn(BaseModel):
    password: str = Field(min_length=MIN_PASSWORD, max_length=64)
    temporary: bool = False  # provisional: al entrar con ella, el usuario debe cambiarla


class PasswordSet(BaseModel):
    temporary: bool
    expires: datetime | None = None


def _access_rows(db: Session, employee_ids: list[int]) -> dict[int, list[AccessRow]]:
    out: dict[int, list[AccessRow]] = {}
    if not employee_ids:
        return out
    rows = db.execute(
        select(Access, Store.name, Profile.name).join(Store, Store.id == Access.store_id)
        .join(Profile, Profile.id == Access.profile_id).where(Access.employee_id.in_(employee_ids))
        .order_by(Store.name)
    ).all()
    for a, store, profile in rows:
        out.setdefault(a.employee_id, []).append(AccessRow(
            id=a.id, store_id=a.store_id, store=store, profile_id=a.profile_id, profile=profile,
            is_default=bool(a.is_default), active=bool(a.active)))
    return out


def _row(e: Employee, acc: list[AccessRow]) -> dict:
    on = [a for a in acc if a.active]
    return dict(id=e.id, fullname=e.fullname, nickname=e.nickname, email=e.email, idn=e.idn, phone_mobile=e.phone_mobile,
                active=bool(e.active), roles=sorted({a.profile for a in on if a.profile}),
                stores=sorted({a.store for a in on if a.store}), add_time=e.add_time)


@router.get("/users", response_model=ApiList[UserRow])
def list_users(
    q: str | None = None,
    active: bool | None = None,
    role_id: int | None = None,
    without_role: bool = False,
    db: Session = Depends(get_db),
):
    stmt = select(Employee)
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Employee.fullname_db.ilike(like), Employee.firstname.ilike(like), Employee.lastpatname.ilike(like),
                              Employee.nickname.ilike(like), Employee.email.ilike(like), Employee.idn.ilike(like)))
    if active is not None:
        stmt = stmt.where(Employee.active.is_(active))
    if role_id:
        stmt = stmt.where(select(Access.id).where(Access.employee_id == Employee.id, Access.profile_id == role_id,
                                                  Access.active.is_(True)).exists())
    if without_role:
        stmt = stmt.where(~select(Access.id).where(Access.employee_id == Employee.id, Access.active.is_(True)).exists())
    users = db.scalars(stmt.order_by(Employee.active.desc(), Employee.lastpatname, Employee.firstname)).all()
    acc = _access_rows(db, [u.id for u in users])
    data = [UserRow(**_row(u, acc.get(u.id, []))) for u in users]
    return ApiList(data=data, total=len(data))


def _detail(db: Session, e: Employee) -> UserDetail:
    from app.routers.auth import temp_password

    acc = _access_rows(db, [e.id]).get(e.id, [])
    return UserDetail(**_row(e, acc), firstname=e.firstname, lastpatname=e.lastpatname, lastmatname=e.lastmatname,
                      city=e.city, address=e.address, ubigeo_id=e.id_ubigeo, access=acc, temp_password=temp_password(db, e.id))


@router.get("/users/{user_id}", response_model=ApiResponse[UserDetail])
def get_user(user_id: int, db: Session = Depends(get_db)):
    e = db.get(Employee, user_id)
    if e is None:
        raise not_found("Usuario no encontrado")
    return ApiResponse(data=_detail(db, e))


def _check_unique(db: Session, body: UserIn, user_id: int | None) -> None:
    others = select(Employee.id).where(Employee.id != (user_id or 0))
    if db.scalar(others.where(func.lower(Employee.email) == body.email.lower())):
        raise conflict(f"Ya hay un usuario con el email {body.email}")
    if body.nickname and db.scalar(others.where(func.lower(Employee.nickname) == body.nickname.lower())):
        raise conflict(f"Ya hay un usuario con el nombre de usuario {body.nickname}")
    if body.idn and db.scalar(others.where(Employee.idn == body.idn)):
        raise conflict(f"Ya hay un usuario con el DNI {body.idn}")


def _apply(e: Employee, body: UserIn) -> None:
    for f in ("firstname", "lastpatname", "lastmatname", "nickname", "idn", "phone_mobile", "city", "address", "active"):
        setattr(e, f, getattr(body, f))
    e.email = body.email.lower()
    e.fullname_db = f"{body.firstname} {body.lastpatname} {body.lastmatname}".strip()
    if body.ubigeo_id:
        e.id_ubigeo = body.ubigeo_id


@router.post("/users", response_model=ApiResponse[UserDetail], status_code=201)
def create_user(body: UserCreate, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    _check_unique(db, body, None)
    if easy_password(body.password, Employee(nickname=body.nickname, idn=body.idn, phone_mobile=body.phone_mobile, email=body.email)):
        raise bad(EASY)
    e = Employee(passwd=hash_password(body.password), id_lang=1, id_ubigeo=body.ubigeo_id or user.id_ubigeo,
                 add_by=user.fullname[:45], upd_by=user.fullname[:45])
    _apply(e, body)
    db.add(e)
    db.commit()
    db.refresh(e)
    return ApiResponse(data=_detail(db, e))


@router.put("/users/{user_id}", response_model=ApiResponse[UserDetail])
def update_user(user_id: int, body: UserIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    e = db.get(Employee, user_id)
    if e is None:
        raise not_found("Usuario no encontrado")
    _guard_admin(db, user, user_id)
    if not body.active and e.active:
        if e.id == user.id:
            raise bad("No puedes desactivar tu propio usuario")
        if _active_admins(db) and not _active_admins(db, exclude_employee=e.id):
            raise bad("Es el último administrador activo: no se puede desactivar")
    _check_unique(db, body, user_id)
    _apply(e, body)
    e.upd_by = user.fullname[:45]
    db.commit()
    db.refresh(e)
    return ApiResponse(data=_detail(db, e))


@router.put("/users/{user_id}/password", response_model=ApiResponse[PasswordSet])
def set_password(user_id: int, body: PasswordIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    from app.routers.auth import set_temp_password

    e = db.get(Employee, user_id)
    if e is None:
        raise not_found("Usuario no encontrado")
    if e.id == user.id:  # allí se pide la actual
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Tu propia contraseña cámbiala en Mi perfil.")
    _guard_admin(db, user, user_id)
    if easy_password(body.password, e):
        raise bad(EASY)
    e.passwd = hash_password(body.password)
    e.upd_by = user.fullname[:45]
    expires = set_temp_password(db, e.id, user.fullname[:45] if body.temporary else None)
    db.commit()
    return ApiResponse(data=PasswordSet(temporary=body.temporary, expires=expires))


@router.put("/users/{user_id}/access", response_model=ApiResponse[UserDetail])
def set_access(user_id: int, body: list[AccessRow], db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Reemplaza los accesos del usuario (tienda + rol). Uno puede marcarse como predeterminado."""
    e = db.get(Employee, user_id)
    if e is None:
        raise not_found("Usuario no encontrado")
    _guard_admin(db, user, user_id)
    seen: set[tuple[int, int]] = set()
    for a in body:
        if (a.store_id, a.profile_id) in seen:
            raise bad("Hay un acceso repetido (misma tienda y rol)")
        seen.add((a.store_id, a.profile_id))
        if db.get(Store, a.store_id) is None:
            raise bad(f"Tienda #{a.store_id} no existe")
        if db.get(Profile, a.profile_id) is None:
            raise bad(f"Rol #{a.profile_id} no existe")
    if sum(1 for a in body if a.is_default and a.active) > 1:
        raise bad("Solo un acceso puede ser el predeterminado")

    full = _full_role_ids(db)
    for role in {full[a.profile_id] for a in body if a.profile_id in full}:
        _guard_admin(db, user, granting=role)
    keeps_admin = any(a.profile_id in full and a.active for a in body)
    if not keeps_admin and e.active and _active_admins(db) and not _active_admins(db, exclude_employee=e.id):
        raise bad("Es el último administrador activo: debe conservar el rol Administrador o Desarrollador")
    if e.id == user.id and not keeps_admin and any(
            a.profile_id in full and a.active for a in _access_rows(db, [e.id]).get(e.id, [])):
        raise bad("No puedes quitarte a ti mismo el rol con el que administras el sistema")

    current = {(a.store_id, a.profile_id): a for a in db.scalars(select(Access).where(Access.employee_id == e.id))}
    for key, a in current.items():
        if key not in seen:
            db.delete(a)
    for row in body:
        a = current.get((row.store_id, row.profile_id))
        if a is None:
            a = Access(employee_id=e.id, store_id=row.store_id, profile_id=row.profile_id)
            db.add(a)
        a.is_default = row.is_default
        a.active = row.active
    e.upd_by = user.fullname[:45]
    db.commit()
    return ApiResponse(data=_detail(db, e))


# ---------- roles y permisos ----------
class RoleOut(BaseModel):
    id: int
    name: str
    users: int
    is_admin: bool  # rol fijo: Administrador o Desarrollador
    assignable: bool = True  # quien consulta puede dar este rol y cambiar las cuentas que lo tienen


class RoleIn(BaseModel):
    name: str = Field(min_length=2, max_length=64)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        return " ".join(v.split())


class ScreenOut(BaseModel):
    id: int
    parent_id: int | None
    name: str
    position: int
    own_row: str | None = None  # solo en los módulos que se controlan enteros: qué abarca


class PermRow(BaseModel):
    ui_id: int
    view: bool = False
    add: bool = False
    edit: bool = False
    delete: bool = False


def _roles(db: Session) -> list[RoleOut]:
    rows = db.execute(
        select(Profile.id, Profile.name, func.count(func.distinct(Access.employee_id)))
        .outerjoin(Access, (Access.profile_id == Profile.id) & Access.active.is_(True))
        .group_by(Profile.id, Profile.name).order_by(Profile.name)
    ).all()
    return [RoleOut(id=i, name=n, users=c, is_admin=n in FULL_ROLES) for i, n, c in rows]


@router.get("/roles", response_model=ApiList[RoleOut])
def list_roles(db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    data = _roles(db)
    p = user_perms(db, user.id)
    for r in data:
        if r.is_admin:
            r.assignable = _can_manage_devs(db, p) if r.name == DEV_ROLE else p.is_admin
    return ApiList(data=data, total=len(data))


def _role(db: Session, role_id: int) -> Profile:
    p = db.get(Profile, role_id)
    if p is None:
        raise not_found("Rol no encontrado")
    return p


def _name_free(db: Session, name: str, role_id: int | None) -> None:
    if db.scalar(select(Profile.id).where(func.lower(Profile.name) == name.lower(), Profile.id != (role_id or 0))):
        raise conflict(f"Ya existe el rol «{name}»")


@router.post("/roles", response_model=ApiResponse[RoleOut], status_code=201)
def create_role(body: RoleIn, copy_from: int | None = None, db: Session = Depends(get_db)):
    """Crea un rol; con copy_from copia los permisos de otro rol."""
    _name_free(db, body.name, None)
    p = Profile(name=body.name)
    db.add(p)
    db.flush()
    if copy_from:
        for src in db.scalars(select(Permission).where(Permission.profile_id == _role(db, copy_from).id)):
            db.add(Permission(profile_id=p.id, ui_id=src.ui_id, view=src.view, add=src.add, edit=src.edit, delete=src.delete))
    db.commit()
    return ApiResponse(data=next(r for r in _roles(db) if r.id == p.id))


@router.put("/roles/{role_id}", response_model=ApiResponse[RoleOut])
def rename_role(role_id: int, body: RoleIn, db: Session = Depends(get_db)):
    p = _role(db, role_id)
    if p.name in FULL_ROLES:
        raise bad(f"El rol {p.name} no se puede renombrar")
    if body.name.lower() in {r.lower() for r in FULL_ROLES}:
        raise bad("Ese nombre está reservado")
    _name_free(db, body.name, role_id)
    p.name = body.name
    db.commit()
    return ApiResponse(data=next(r for r in _roles(db) if r.id == p.id))


@router.delete("/roles/{role_id}", response_model=ApiResponse[None])
def delete_role(role_id: int, db: Session = Depends(get_db)):
    p = _role(db, role_id)
    if p.name in FULL_ROLES:
        raise bad(f"El rol {p.name} no se puede eliminar")
    used = db.scalar(select(func.count(Access.id)).where(Access.profile_id == p.id)) or 0
    if used:
        raise conflict(f"El rol «{p.name}» está asignado en {used} acceso(s); quítalo de los usuarios antes de eliminarlo")
    for perm in db.scalars(select(Permission).where(Permission.profile_id == p.id)):
        db.delete(perm)
    db.delete(p)
    db.commit()
    return ApiResponse(data=None)


@router.get("/screens", response_model=ApiList[ScreenOut])
def list_screens(db: Session = Depends(get_db)):
    rows = db.scalars(select(UserInterface).where(UserInterface.active.is_not(False), UserInterface.parent_id.is_not(None),
                                                   UserInterface.id.not_in((*DEV_SCREENS, *HIDDEN_SCREENS)))  # las primeras, solo del rol Desarrollador
                      .order_by(UserInterface.position, UserInterface.id)).all()
    data = [ScreenOut(id=u.id, parent_id=SCREEN_PARENTS.get(u.id, u.parent_id), name=SCREEN_NAMES.get(u.id, u.name), position=u.position, own_row=MODULE_ROWS.get(u.id)) for u in rows]
    return ApiList(data=data, total=len(data))


@router.get("/roles/{role_id}/permissions", response_model=ApiList[PermRow])
def role_permissions(role_id: int, db: Session = Depends(get_db)):
    p = _role(db, role_id)
    if p.name in FULL_ROLES:  # fijos
        ids = db.scalars(select(UserInterface.id).where(UserInterface.parent_id.is_not(None))).all()
        data = [PermRow(ui_id=i, view=True, add=True, edit=True, delete=True) for i in ids
                if p.name == DEV_ROLE or i not in DEV_SCREENS]
    else:
        merged: dict[int, PermRow] = {}
        for x in db.scalars(select(Permission).where(Permission.profile_id == p.id)):
            r = merged.setdefault(x.ui_id, PermRow(ui_id=x.ui_id))
            for a in ACTIONS:
                setattr(r, a, getattr(r, a) or bool(getattr(x, a)))
        data = list(merged.values())
    return ApiList(data=data, total=len(data))


@router.put("/roles/{role_id}/permissions", response_model=ApiList[PermRow])
def set_role_permissions(role_id: int, body: list[PermRow], db: Session = Depends(get_db)):
    p = _role(db, role_id)
    if p.name in FULL_ROLES:
        raise bad(f"Los permisos del rol {p.name} son fijos")
    valid = set(db.scalars(select(UserInterface.id)).all())
    wanted = {r.ui_id: r for r in body}
    if missing := set(wanted) - valid:
        raise bad(f"Pantallas desconocidas: {sorted(missing)}")
    existing: dict[int, Permission] = {}
    for x in db.scalars(select(Permission).where(Permission.profile_id == p.id).order_by(Permission.id)):
        if x.ui_id in existing:  # duplicado heredado: se deja uno
            db.delete(x)
        else:
            existing[x.ui_id] = x
    for ui_id, r in wanted.items():
        x = existing.get(ui_id) or Permission(profile_id=p.id, ui_id=ui_id)
        if x.id is None:
            db.add(x)
        for a in ACTIONS:
            setattr(x, a, getattr(r, a))
    for ui_id, x in existing.items():
        if ui_id not in wanted:
            for a in ACTIONS:
                setattr(x, a, False)
    db.commit()
    return role_permissions(role_id, db)


# ---------- convenios ----------
class AgreementOut(BaseModel):
    id: int
    type: str
    name: str
    shortname: str
    companycode: str
    discountcode: str
    discountday: int
    collection_format: str
    start_date: date_ | None
    end_date: date_ | None
    active: bool
    incomplete: bool


class AgreementIn(BaseModel):
    type: str = Field("E", pattern="^[A-Z]$")
    name: str = Field(min_length=2, max_length=64)
    shortname: str = Field(min_length=1, max_length=24)
    companycode: str = Field("", max_length=3)
    discountcode: str = Field("", max_length=4)
    discountday: int = Field(1, ge=1, le=31)
    collection_format: str = Field("ME", max_length=3)
    start_date: date_ | None = None
    end_date: date_ | None = None
    active: bool = True

    @field_validator("name", "shortname", "companycode", "discountcode", "collection_format")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.strip().upper()


def _agreement_out(a: Agreement) -> AgreementOut:
    return AgreementOut(id=a.id, type=a.type or "E", name=a.name, shortname=a.shortname, companycode=a.companycode or "",
                        discountcode=a.discountcode or "", discountday=a.discountday or 1,
                        collection_format=a.collection_format or "ME", start_date=a.start_date, end_date=a.end_date,
                        active=bool(a.active), incomplete=not (a.companycode and a.discountcode))


@router.get("/agreements", response_model=ApiList[AgreementOut])
def list_agreements(db: Session = Depends(get_db)):
    data = [_agreement_out(a) for a in db.scalars(select(Agreement).order_by(Agreement.active.desc(), Agreement.shortname))]
    return ApiList(data=data, total=len(data))


def _save_agreement(db: Session, a: Agreement, body: AgreementIn) -> AgreementOut:
    if body.end_date and body.start_date and body.end_date < body.start_date:
        raise bad("La fecha de fin no puede ser anterior a la de inicio")
    if db.scalar(select(Agreement.id).where(func.upper(Agreement.shortname) == body.shortname, Agreement.id != (a.id or 0))):
        raise conflict(f"Ya hay un convenio con la abreviatura {body.shortname}")
    for f, v in body.model_dump().items():
        setattr(a, f, v)
    db.add(a)
    db.commit()
    db.refresh(a)
    return _agreement_out(a)


@router.post("/agreements", response_model=ApiResponse[AgreementOut], status_code=201)
def create_agreement(body: AgreementIn, db: Session = Depends(get_db)):
    return ApiResponse(data=_save_agreement(db, Agreement(), body))


@router.put("/agreements/{agreement_id}", response_model=ApiResponse[AgreementOut])
def update_agreement(agreement_id: int, body: AgreementIn, db: Session = Depends(get_db)):
    a = db.get(Agreement, agreement_id)
    if a is None:
        raise not_found("Convenio no encontrado")
    return ApiResponse(data=_save_agreement(db, a, body))


# ---------- registros eliminados ----------
class DeletedRow(BaseModel):
    kind: str  # credit | sale | buy
    id: int
    document: str
    date: date_
    party: str | None
    amount: Decimal
    by: str | None
    at: datetime | None
    reason: str | None


def _doc(series: int | None, num: int | None) -> str:
    """Al eliminar un contrato se libera su número (queda en la nota)."""
    return f"{series or 0:03d}-{num:06d}" if num else "(número liberado)"


@router.get("/deleted", response_model=ApiList[DeletedRow])
def deleted_records(
    kind: str = Query("all", pattern="^(all|credit|sale|buy)$"),
    q: str | None = Query(None, description="Documento, cliente o proveedor, quién lo eliminó o motivo"),
    party: str | None = Query(None, description="Cliente o proveedor (contiene)"),
    by: str | None = Query(None, description="Eliminado por (contiene)"),
    date_from: date_ | None = None,
    date_to: date_ | None = None,
    at_from: date_ | None = Query(None, description="Eliminado desde"),
    at_to: date_ | None = Query(None, description="Eliminado hasta"),
    amount_min: Decimal | None = None,
    amount_max: Decimal | None = None,
    sort: str = Query("-at", pattern="^-?(kind|document|date|party|amount|by|at)$"),
    page: int = Query(1, ge=1),
    take: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    # Créditos, ventas y compras se leen A LA VEZ (ver database.parallel), solo con las columnas que se muestran.
    def credits(s: Session) -> list[DeletedRow]:
        return [DeletedRow(kind="credit", id=i, document=f"Contrato {_doc(ser, num)}", date=d, party=cus, amount=amt,
                           by=by, at=at, reason=note)
                for i, ser, num, d, cus, amt, by, at, note in s.execute(
                    select(Credit.id, Credit.voucher_series, Credit.voucher_num, Credit.date, Credit.cus_name,
                           Credit.amount, Credit.upd_by, Credit.upd_time, Credit.note).where(Credit.deleted.is_(True)))]

    def sales(s: Session) -> list[DeletedRow]:
        out = []
        for i, vt, ser, num, d, cus, total, by, at, note in s.execute(
                select(Sale.id, Sale.voucher_type, Sale.voucher_series, Sale.voucher_num, Sale.date, Sale.cus_name,
                       Sale.total, Sale.upd_by, Sale.upd_time, Sale.note).where(Sale.deleted.is_(True))):
            label = {"T": "Boleta", "I": "Factura", "C": "Contrato"}.get(vt, "Venta")
            out.append(DeletedRow(kind="sale", id=i, document=f"{label} {_doc(ser, num)}", date=d, party=cus,
                                  amount=total, by=by, at=at, reason=note))
        return out

    def buys(s: Session) -> list[DeletedRow]:
        reverser = aliased(Employee)
        out = []
        for b, supplier, who in s.execute(
                select(Buy, Supplier.name, reverser).join(Supplier, Supplier.id == Buy.supplier_id)
                .outerjoin(reverser, reverser.id == Buy.reversed_by).where(Buy.status == "REVERSED")):
            label = {"I": "Factura", "T": "Boleta"}.get(b.voucher_type, "Compra")
            out.append(DeletedRow(kind="buy", id=b.id, document=f"{label} {_doc(b.voucher_series, b.voucher_num)}",
                                  date=b.date, party=supplier, amount=b.total,
                                  by=(who.fullname if who else None) if b.reversed_by else b.upd_by,
                                  at=b.reversed_at or b.upd_time, reason=b.reversal_reason))
        return out

    jobs = [j for k, j in (("credit", credits), ("sale", sales), ("buy", buys)) if kind in ("all", k)]
    rows: list[DeletedRow] = [r for part in parallel(db, *jobs) for r in part]
    has = lambda text, *values: all(any(w in (v or "").lower() for v in values) for w in (text or "").lower().split())  # noqa: E731
    inside = lambda v, lo, hi: (lo is None or v is not None and v >= lo) and (hi is None or v is not None and v <= hi)  # noqa: E731
    rows = [r for r in rows if has(q, r.document, r.party, r.by, r.reason) and has(party, r.party) and has(by, r.by) and inside(r.date, date_from, date_to)
            and inside(r.at and r.at.date(), at_from, at_to) and inside(r.amount, amount_min, amount_max)]
    key, empty = sort.lstrip("-"), {"at": datetime.min, "date": date_.min, "amount": Decimal(0)}
    value = lambda r: v.lower() if isinstance(v := getattr(r, key), str) else v if v is not None else empty.get(key, "")  # noqa: E731
    rows.sort(key=lambda r: (value(r), r.id), reverse=sort.startswith("-"))
    return ApiList(data=rows[(page - 1) * take:page * take], total=len(rows))


# ---------- solicitudes de eliminación (aprobar / rechazar) ----------
class DecisionIn(BaseModel):
    note: str | None = Field(None, max_length=500)


_Q = DeletionRequest
REQUESTS = Table([], _Q.id, kind=Sort(_Q.entity_type), document=Text(_Q.document), party=Text(_Q.party), amount=Number(_Q.amount), requested_by=Text(_Q.requested_by_name),
                 requested=Day(_Q.requested_at), reason=Text(_Q.reason), state=Sort(_Q.status), decided_by=Text(_Q.decided_by_name), decided=Day(_Q.decided_at))


@router.get("/deletion-requests", response_model=ApiList[DeletionRequestOut])
def deletion_requests(
    t: Listing = Depends(REQUESTS),
    q: str | None = Query(None, description="Documento, socio o proveedor, o motivo"),
    status_: str = Query("PENDING", alias="status", pattern="^(PENDING|APPROVED|REJECTED|DONE|all)$"),
    kind: str = Query("all", pattern="^(all|credit|buy|ploan)$"),
    page: int = Query(1, ge=1),
    take: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    """PENDING: por decidir. DONE: historial (aprobadas y rechazadas)."""
    stmt = select(DeletionRequest)
    if status_ == "DONE":
        stmt = stmt.where(DeletionRequest.status.in_(("APPROVED", "REJECTED")))
    elif status_ != "all":
        stmt = stmt.where(DeletionRequest.status == status_)
    if kind != "all":
        stmt = stmt.where(DeletionRequest.entity_type == kind)
    for w in (q or "").split():
        stmt = stmt.where(or_(*[c.ilike(f"%{w}%") for c in (_Q.document, _Q.party, _Q.reason, _Q.requested_by_name)]))
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    if t.values["sort"]:
        stmt = t.order(stmt)
    else:  # por decidir: la que más espera primero; historial: lo último que se decidió
        stmt = stmt.order_by(_Q.requested_at.asc() if status_ == "PENDING" else func.coalesce(_Q.decided_at, _Q.requested_at).desc(), _Q.id.desc())
    rows = db.scalars(stmt.offset((page - 1) * take).limit(take)).all()
    return ApiList(data=[deletion_out(r) for r in rows], total=total)


def _pending_request(db: Session, request_id: int) -> DeletionRequest:
    req = db.scalar(select(DeletionRequest).where(DeletionRequest.id == request_id).with_for_update())
    if req is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Solicitud no encontrada")
    if req.status != "PENDING":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Esta solicitud ya fue {'aprobada' if req.status == 'APPROVED' else 'rechazada'}")
    return req


@router.post("/deletion-requests/{request_id}/approve", response_model=ApiResponse[DeletionRequestOut])
def approve_deletion(request_id: int, body: DecisionIn, db: Session = Depends(get_db),
                     user: Employee = Depends(get_current_user)):
    """Ejecuta la eliminación (contrato) o la anulación (compra) pedida. Si ya no se puede, no cambia nada."""
    from app.routers.buys import execute_buy_reversal
    from app.routers.contracts import execute_contract_deletion
    from app.routers.ploans import execute_loan_deletion

    with realtime.lock([f"deletion-request:{request_id}"], "Otro administrador está decidiendo esta solicitud ahora"):
        req = _pending_request(db, request_id)
        if req.entity_type == "credit":
            execute_contract_deletion(db, req.entity_id, req.reason, req.requested_by_name or "", user)
        elif req.entity_type == "ploan":
            execute_loan_deletion(db, req.entity_id, req.reason, req.requested_by_name or "", user)
        else:
            execute_buy_reversal(db, req.entity_id, req.reason, req.requested_by, req.requested_at, user)
        _decide(req, "APPROVED", body.note, user)
        db.commit()
    _notify_decision(req, user)
    return ApiResponse(data=deletion_out(req))


@router.post("/deletion-requests/{request_id}/reject", response_model=ApiResponse[DeletionRequestOut])
def reject_deletion(request_id: int, body: DecisionIn, db: Session = Depends(get_db),
                    user: Employee = Depends(get_current_user)):
    """Rechaza la solicitud: el contrato o la compra quedan como estaban."""
    if not (body.note or "").strip() or len(body.note.strip()) < 3:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Escribe el motivo del rechazo (mínimo 3 caracteres)")
    with realtime.lock([f"deletion-request:{request_id}"], "Otro administrador está decidiendo esta solicitud ahora"):
        return _reject(request_id, body, db, user)


def _reject(request_id: int, body: DecisionIn, db: Session, user: Employee):
    req = _pending_request(db, request_id)
    _decide(req, "REJECTED", body.note, user)
    if req.entity_type == "credit" and (c := db.get(Credit, req.entity_id)):
        db.add(CreditAudit(credit_id=c.id, agreement_id=c.agreement_id, paymentmethod_id=c.paymentmethod_id,
                           customer_id=c.customer_id, upd_by=user.fullname,
                           note=f"ELIMINACIÓN RECHAZADA {date_.today():%d/%m/%Y} por {user.fullname}: {req.decision_note}"))
    elif req.entity_type == "buy" and (b := db.get(Buy, req.entity_id)) and b.status == "POSTED":
        b.reversal_requested_at = b.reversal_requested_by = None
    db.commit()
    _notify_decision(req, user)
    return ApiResponse(data=deletion_out(req))


def _notify_decision(req: DeletionRequest, user: Employee) -> None:
    ok = req.status == "APPROVED"
    what = "anulación de la" if req.entity_type == "buy" else "eliminación del"
    realtime.notify(f"Solicitud {'aprobada' if ok else 'rechazada'}",
                    f"{user.fullname} {'aprobó' if ok else 'rechazó'} la {what} {req.document.lower()}"
                    + (f": «{req.decision_note}»" if req.decision_note else ""),
                    users=[req.requested_by], exclude=[user.id], tone="ok" if ok else "bad")


def _decide(req: DeletionRequest, decision: str, note: str | None, user: Employee) -> None:
    req.status = decision
    req.decided_by, req.decided_by_name, req.decided_at = user.id, user.fullname[:128], datetime.now()
    req.decision_note = (note or "").strip() or None
