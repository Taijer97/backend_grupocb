from datetime import UTC, datetime, timedelta

import hashlib
import hmac
import threading
import time

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, make_transient_to_detached

from app.config import get_settings
from app.database import get_db
from app.models import Employee

settings = get_settings()
bearer = HTTPBearer(auto_error=False)


LEGACY_FORMATS = ("salt+password", "password+salt", "password")


def legacy_hash(password: str, fmt: str, salt: str) -> str:
    """MD5 en hexadecimal (32 caracteres), como employee.passwd del sistema anterior."""
    raw = {"salt+password": salt + password, "password+salt": password + salt, "password": password}[fmt]
    return hashlib.md5(raw.encode()).hexdigest()


def hash_password(password: str) -> str:
    """Hash compatible con el sistema anterior, según LEGACY_PASSWORD_FORMAT y LEGACY_PASSWORD_SALT (.env).

    La columna employee.passwd es VARCHAR(32), así que mientras convivan ambos sistemas
    se mantiene este formato.
    """
    return legacy_hash(password, settings.legacy_password_format, settings.legacy_password_salt)


def verify_password(password: str, password_hash: str) -> bool:
    return hmac.compare_digest(hash_password(password), (password_hash or "").strip().lower())


# Con una contraseña provisional, la sesión solo sirve para leer el usuario y cambiarla.
TEMP_PASSWORD_PATHS = ("/api/auth/me", "/api/auth/password", "/api/auth/info")


def create_access_token(user_id: int, temporary: bool = False) -> str:
    """temporary: entró con una contraseña provisional; hasta cambiarla no puede usar el sistema."""
    minutes = 30 if temporary else settings.jwt_expire_minutes
    claims = {"sub": str(user_id), "exp": datetime.now(UTC) + timedelta(minutes=minutes)}
    if temporary:
        claims["pwd"] = "tmp"
    return jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)


# Sesiones ya validadas: cada pedido validaba el usuario contra la BD (y con la BD remota eso son ~200 ms
# por consulta). Se recuerda al usuario activo AUTH_TTL segundos; cualquier escritura en la API lo olvida al
# instante (ver main.py), así que un cambio de clave, rol o estado se aplica enseguida en este proceso.
AUTH_TTL = 60
_users: dict[int, tuple[float, dict]] = {}
_users_lock = threading.Lock()


def forget_auth() -> None:
    """Olvida las sesiones y permisos recordados (tras cualquier escritura)."""
    with _users_lock:
        _users.clear()
    from app.permissions import forget_perms  # evita import circular

    forget_perms()


def _load_user(db: Session, user_id: int) -> Employee | None:
    now = time.monotonic()
    hit = _users.get(user_id)
    if hit and now - hit[0] < AUTH_TTL:
        user = Employee(**hit[1])
        make_transient_to_detached(user)
        return db.merge(user, load=False)  # sin consultar la BD
    user = db.get(Employee, user_id)
    if user is None or not user.active:
        return None
    values = {a.key: getattr(user, a.key) for a in sa_inspect(Employee).column_attrs}
    with _users_lock:
        _users[user_id] = (now, values)
    return user


def get_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> Employee:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Sesión no válida o expirada")
    if creds is None:
        raise unauthorized
    try:
        payload = jwt.decode(creds.credentials, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise unauthorized
    user = _load_user(db, user_id)
    if user is None:
        raise unauthorized
    temporary = payload.get("pwd") == "tmp"
    request.state.temp_password = temporary
    if temporary and request.url.path not in TEMP_PASSWORD_PATHS:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Primero cambia tu contraseña provisional.")
    return user
