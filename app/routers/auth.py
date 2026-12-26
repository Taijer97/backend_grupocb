import hmac
import logging
import time
from threading import Lock
from typing import Annotated

import json
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_db
from app.models import Access, Employee, Profile, Store, UserPreference
from app.permissions import user_perms
from app.schemas import ApiResponse, LoginIn, TokenOut, UserOut, UserPermsOut
from app.security import (
    MIN_PASSWORD, create_access_token, easy_password, get_current_user, hash_password, is_strong, strong_allowed, verify_password,
    waste_time,
)

router = APIRouter(prefix="/auth", tags=["auth"])
log = logging.getLogger("gnsis.auth")
settings = get_settings()

WRONG = "Usuario o contraseña incorrectos"
EASY = "Esa contraseña es muy fácil de adivinar. Elige otra que no sea común ni tu usuario, DNI o celular."


class _Throttle:
    """Bloqueo temporal tras varios intentos fallidos (por usuario y por IP). En memoria del proceso."""

    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._lock = Lock()

    def _recent(self, key: str, now: float) -> list[float]:
        window = settings.login_lock_minutes * 60
        return [t for t in self._fails.get(key, []) if now - t < window]

    def retry_after(self, keys: list[str]) -> int:
        """Segundos que faltan para poder reintentar (0 = puede intentar)."""
        now = time.monotonic()
        with self._lock:
            wait = 0
            for k in keys:
                fails = self._recent(k, now)
                self._fails[k] = fails
                limit = settings.login_max_attempts_ip if k.startswith("ip:") else settings.login_max_attempts
                if len(fails) >= limit:
                    wait = max(wait, int(settings.login_lock_minutes * 60 - (now - fails[-limit])) + 1)
            return wait

    def fail(self, keys: list[str]) -> None:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                self._fails[k] = self._recent(k, now) + [now]

    def clear(self, keys: list[str]) -> None:
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)


throttle = _Throttle()


def _find_user(db: Session, username: str) -> Employee | None:
    """Busca por apodo o email, sin distinguir mayúsculas. Si hay varios, prefiere el activo."""
    name = username.strip().lower()
    if not name:
        return None
    rows = db.scalars(
        select(Employee).where(or_(func.lower(Employee.nickname) == name, func.lower(Employee.email) == name))
    ).all()
    rows = sorted(rows, key=lambda e: not e.active)
    return rows[0] if rows else None


def _dev_login_ok(username: str, password: str) -> bool:
    if not settings.dev_login_enabled:
        return False
    same_user = username.strip().lower() == settings.dev_login_user.strip().lower()
    return same_user and hmac.compare_digest(password.encode(), settings.dev_login_password.encode())


@router.post("/login", response_model=ApiResponse[TokenOut])
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    user = _find_user(db, body.username)
    if user:
        request.state.audit_user = (user.id, user.fullname)  # para la auditoría, entre o no
    ip = request.client.host if request.client else "?"
    keys = [f"user:{body.username.strip().lower()}", f"ip:{ip}"]
    wait = throttle.retry_after(keys)
    if wait:
        minutes = max(1, round(wait / 60))
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Demasiados intentos fallidos. Vuelve a intentar en {minutes} min.",
                            headers={"Retry-After": str(wait)})

    dev = user is not None and _dev_login_ok(body.username, body.password)
    if user is None or not (dev or verify_password(body.password, user.passwd)):
        if user is None or not is_strong(user.passwd):
            waste_time()
        throttle.fail(keys)
        log.info("Login fallido para %r desde %s", body.username, ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, WRONG)
    if not user.active:
        # Solo se revela a quien ya dio la contraseña correcta
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu usuario está desactivado. Pide a un administrador que lo active.")

    temp = None if dev else temp_password(db, user.id)
    if temp and temp["expires"] < datetime.now().isoformat(timespec="seconds"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tu contraseña provisional venció. Pide otra al administrador.")
    throttle.clear(keys[:1])  # solo los del usuario: entrar bien no borra los intentos contra otros desde la misma conexión
    if dev:
        log.warning("ACCESO DE DESARROLLO: %s (id %s) entró con DEV_LOGIN_PASSWORD desde %s", user.fullname, user.id, ip)
    must_change = bool(temp) or (not dev and easy_password(body.password, user))  # muy fácil: la cambia antes de seguir
    if not dev and not is_strong(user.passwd) and strong_allowed():  # formato anterior: se mejora sin que lo note
        user.passwd = hash_password(body.password)
        db.commit()
        db.refresh(user)
    token = create_access_token(user, temporary=must_change)
    return ApiResponse(data=TokenOut(access_token=token, user=_user_out(db, user, must_change=must_change)))


def _user_out(db: Session, user: Employee, must_change: bool = False) -> UserOut:
    p = user_perms(db, user.id)
    out = UserOut.model_validate(user)
    out.permissions = UserPermsOut(is_admin=p.is_admin, is_dev=p.is_dev, roles=p.roles,
                                   screens={k: sorted(v) for k, v in p.screens.items() if v})
    out.must_change_password = must_change
    return out


@router.get("/me", response_model=ApiResponse[UserOut])
def me(request: Request, user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApiResponse(data=_user_out(db, user, must_change=getattr(request.state, "temp_password", False)))


# ---------------------------------------------------------------- Contraseña provisional
# La pone un administrador (Usuarios › Contraseña provisional). Se guarda en user_preference
# (clave "pwd_temp") mientras el usuario no la cambie; al entrar con ella solo puede cambiarla.

TEMP_KEY = "pwd_temp"
TEMP_HOURS = 48


def temp_password(db: Session, employee_id: int) -> dict | None:
    pref = db.get(UserPreference, (employee_id, TEMP_KEY))
    if pref is None:
        return None
    try:
        return json.loads(pref.value_json)
    except ValueError:
        return {"expires": ""}


def set_temp_password(db: Session, employee_id: int, by: str | None) -> datetime | None:
    """Marca (by != None) o quita (by = None) la contraseña del usuario como provisional. No hace commit."""
    pref = db.get(UserPreference, (employee_id, TEMP_KEY))
    if by is None:
        if pref is not None:
            db.delete(pref)
        return None
    now = datetime.now().replace(microsecond=0)
    expires = now + timedelta(hours=TEMP_HOURS)
    if pref is None:
        pref = UserPreference(employee_id=employee_id, key=TEMP_KEY)
        db.add(pref)
    pref.value_json = json.dumps({"by": by, "at": now.isoformat(), "expires": expires.isoformat()})
    pref.upd_time = now
    return expires


@router.get("/info")
def login_info():
    """Datos públicos para la pantalla de login (sin secretos)."""
    return {"success": True, "data": {"dev_login": settings.dev_login_enabled}}


# ---------------------------------------------------------------- Mi perfil (cualquier usuario, sobre sí mismo)


class ProfileAccess(BaseModel):
    store: str
    role: str
    is_default: bool


class ProfileOut(BaseModel):
    id: int
    username: str
    nickname: str | None
    firstname: str
    lastpatname: str
    lastmatname: str
    fullname: str
    email: str
    idn: str | None
    phone_mobile: str | None
    city: str
    address: str
    active: bool
    add_time: datetime | None
    upd_time: datetime | None
    is_admin: bool
    roles: list[str]
    access: list[ProfileAccess]


class ProfileIn(BaseModel):
    firstname: str = Field(min_length=1, max_length=32)
    lastpatname: str = Field("", max_length=32)
    lastmatname: str = Field("", max_length=32)
    email: str = Field(min_length=3, max_length=128, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone_mobile: str | None = Field(None, max_length=16)
    city: str = Field("", max_length=32)
    address: str = Field("", max_length=256)


class OwnPasswordIn(BaseModel):
    current: str = Field(default="", max_length=64)  # no se pide si entró con contraseña provisional
    new: str = Field(min_length=MIN_PASSWORD, max_length=64)


def _profile(db: Session, user: Employee) -> ProfileOut:
    p = user_perms(db, user.id)
    rows = db.execute(
        select(Store.name, Profile.name, Access.is_default)
        .join(Store, Store.id == Access.store_id).join(Profile, Profile.id == Access.profile_id)
        .where(Access.employee_id == user.id, Access.active.is_not(False))
        .order_by(Access.is_default.desc(), Store.name)
    ).all()
    return ProfileOut(
        id=user.id, username=user.username, nickname=user.nickname, firstname=user.firstname,
        lastpatname=user.lastpatname or "", lastmatname=user.lastmatname or "", fullname=user.fullname,
        email=user.email, idn=user.idn, phone_mobile=user.phone_mobile, city=user.city or "", address=user.address or "",
        active=bool(user.active), add_time=user.add_time, upd_time=user.upd_time, is_admin=p.is_admin, roles=p.roles,
        access=[ProfileAccess(store=s, role=r, is_default=bool(d)) for s, r, d in rows],
    )


@router.get("/profile", response_model=ApiResponse[ProfileOut])
def get_profile(user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApiResponse(data=_profile(db, user))


@router.put("/profile", response_model=ApiResponse[ProfileOut])
def update_profile(body: ProfileIn, user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    """Datos de contacto propios. Usuario, DNI, roles y tiendas los cambia un administrador."""
    email = body.email.strip().lower()
    taken = db.scalar(select(Employee.id).where(func.lower(Employee.email) == email, Employee.id != user.id).limit(1))
    if taken:
        raise HTTPException(status.HTTP_409_CONFLICT, "Ese email ya lo usa otro usuario.")
    user.firstname = body.firstname.strip()
    user.lastpatname = body.lastpatname.strip()
    user.lastmatname = body.lastmatname.strip()
    user.fullname_db = " ".join(f"{user.firstname} {user.lastpatname} {user.lastmatname}".split())[:128]
    user.email = email
    user.phone_mobile = (body.phone_mobile or "").strip() or None
    user.city = body.city.strip()
    user.address = body.address.strip()
    user.upd_by = user.fullname[:45]
    db.commit()
    db.refresh(user)
    return ApiResponse(data=_profile(db, user))


class PasswordChanged(BaseModel):
    access_token: str  # sesión normal, que reemplaza a la de contraseña provisional


@router.put("/password", response_model=ApiResponse[PasswordChanged])
def change_own_password(body: OwnPasswordIn, request: Request, user: Employee = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    """Cambiar la contraseña propia: exige la actual (con el mismo bloqueo por intentos que el login),
    salvo si acaba de entrar con una contraseña provisional."""
    temporary = getattr(request.state, "temp_password", False)
    keys = [f"pwd:{user.id}"]
    wait = throttle.retry_after(keys)
    if wait:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Demasiados intentos. Vuelve a intentar en {max(1, round(wait / 60))} min.")
    if not temporary and not verify_password(body.current, user.passwd):
        throttle.fail(keys)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La contraseña actual no es correcta.")
    if verify_password(body.new, user.passwd):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "La nueva contraseña debe ser distinta de la provisional." if temporary
                            else "La nueva contraseña debe ser distinta de la actual.")
    if easy_password(body.new, user):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, EASY)
    throttle.clear(keys)
    user.passwd = hash_password(body.new)
    user.upd_by = user.fullname[:45]
    set_temp_password(db, user.id, None)
    db.commit()
    return ApiResponse(data=PasswordChanged(access_token=create_access_token(user)))


# ---------------------------------------------------------------- Apartados anclados en Inicio (por usuario)

MAX_PINS = 12


class PinsIn(BaseModel):
    paths: list[str] = Field(max_length=MAX_PINS)


@router.get("/pins", response_model=ApiResponse[list[str]])
def get_pins(user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    pref = db.get(UserPreference, (user.id, "pins"))
    try:
        paths = json.loads(pref.value_json) if pref else []
    except ValueError:
        paths = []
    return ApiResponse(data=[p for p in paths if isinstance(p, str)][:MAX_PINS])


@router.put("/pins", response_model=ApiResponse[list[str]])
def set_pins(body: PinsIn, user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    paths: list[str] = []
    for p in body.paths:
        p = p.strip()
        if not p.startswith("/") or len(p) > 120:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Ruta no válida: {p[:40]}")
        if p not in paths:
            paths.append(p)
    pref = db.get(UserPreference, (user.id, "pins"))
    if pref is None:
        pref = UserPreference(employee_id=user.id, key="pins")
        db.add(pref)
    pref.value_json = json.dumps(paths)
    pref.upd_time = datetime.now()
    db.commit()
    return ApiResponse(data=paths)


# ---------------------------------------------------------------- Recorrido de bienvenida (una vez por usuario)

class TourOut(BaseModel):
    seen: bool  # ya lo terminó o lo saltó, en cualquier equipo
    newcomer: bool  # nunca usó el sistema (no ancló nada ni eligió tienda): el recorrido empieza solo


@router.get("/tour", response_model=ApiResponse[TourOut])
def get_tour(user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    keys = set(db.scalars(select(UserPreference.key).where(
        UserPreference.employee_id == user.id, UserPreference.key.in_(("tour", "pins", "store")))))
    return ApiResponse(data=TourOut(seen="tour" in keys, newcomer=not keys))


@router.put("/tour", response_model=ApiResponse[TourOut])
def set_tour_seen(user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    pref = db.get(UserPreference, (user.id, "tour"))
    if pref is None:
        pref = UserPreference(employee_id=user.id, key="tour", value_json="1")
        db.add(pref)
    pref.upd_time = datetime.now()
    db.commit()
    return ApiResponse(data=TourOut(seen=True, newcomer=False))


# ---------------------------------------------------------------- Primeros pasos en Inicio (avance por usuario)

class StepsState(BaseModel):
    done: list[Annotated[str, Field(pattern=r"^[a-z0-9-]{1,24}$")]] = Field(default=[], max_length=40)  # tareas vistas
    hidden: bool = False  # quitó la tarjeta


@router.get("/steps", response_model=ApiResponse[StepsState])
def get_steps(user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    pref = db.get(UserPreference, (user.id, "steps"))
    try:
        return ApiResponse(data=StepsState.model_validate_json(pref.value_json) if pref else StepsState())
    except ValueError:  # guardado ilegible: empieza de nuevo
        return ApiResponse(data=StepsState())


@router.put("/steps", response_model=ApiResponse[StepsState])
def set_steps(body: StepsState, user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    body.done = list(dict.fromkeys(body.done))
    pref = db.get(UserPreference, (user.id, "steps"))
    if pref is None:
        pref = UserPreference(employee_id=user.id, key="steps")
        db.add(pref)
    pref.value_json = body.model_dump_json()
    pref.upd_time = datetime.now()
    db.commit()
    return ApiResponse(data=body)


# ---------------------------------------------------------------- Tienda designada (con la que trabaja el usuario)

from app.store_scope import StoreScopeOut, scope_info, set_active_store  # noqa: E402


class ActiveStoreIn(BaseModel):
    store_id: int | None = None  # None: todas (solo Administrador / Adm. General)


@router.get("/store", response_model=ApiResponse[StoreScopeOut])
def get_store(user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApiResponse(data=scope_info(db, user))


@router.put("/store", response_model=ApiResponse[StoreScopeOut])
def put_store(body: ActiveStoreIn, user: Employee = Depends(get_current_user), db: Session = Depends(get_db)):
    return ApiResponse(data=set_active_store(db, user, body.store_id))
