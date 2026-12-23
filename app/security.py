from datetime import UTC, datetime, timedelta

import hashlib
import hmac
import os
import threading
import time

import jwt
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session, make_transient_to_detached

from app.config import get_settings
from app.database import engine, get_db
from app.models import Employee

settings = get_settings()
bearer = HTTPBearer(auto_error=False)


LEGACY_FORMATS = ("salt+password", "password+salt", "password")


def legacy_hash(password: str, fmt: str, salt: str) -> str:
    """MD5 en hexadecimal (32 caracteres), como employee.passwd del sistema anterior."""
    raw = {"salt+password": salt + password, "password+salt": password + salt, "password": password}[fmt]
    return hashlib.md5(raw.encode()).hexdigest()


# scrypt: lento y con mucha memoria a propósito, para que quien copie la base no pueda probar millones de claves por segundo.
_N, _R, _P = 2**14, 8, 5
STRONG = "scrypt$"


def _scrypt(md5: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(md5.encode())  # unas 6 veces más rápido que hashlib.scrypt


def is_strong(stored: str | None) -> bool:
    return (stored or "").startswith(STRONG)


def strengthen(md5: str) -> str:
    """Protege con scrypt y una sal propia un MD5 del sistema anterior: no hace falta conocer la contraseña,
    así que se puede aplicar a todos los usuarios de una vez (app/tools/upgrade_passwords.py)."""
    salt = os.urandom(16)
    return f"{STRONG}{_N}${_R}${_P}${salt.hex()}${_scrypt(md5.strip().lower(), salt, _N, _R, _P).hex()}"


_wide: tuple[float, bool] | None = None


def strong_allowed() -> bool:
    """La columna employee.passwd ya se amplió (sql/2026-12-23_contrasenas.sql). Mientras no, se sigue con el MD5 de
    32 caracteres, que también es lo único que entiende el sistema anterior si comparte la base."""
    global _wide
    if engine.dialect.name == "sqlite":  # no limita el largo
        return True
    if _wide is None or (not _wide[1] and time.monotonic() - _wide[0] > 300):
        col = next(c for c in sa_inspect(engine).get_columns("employee") if c["name"] == "passwd")
        _wide = (time.monotonic(), (getattr(col["type"], "length", 0) or 0) >= 160)
    return _wide[1]


def hash_password(password: str) -> str:
    """Hash para guardar: scrypt sobre el MD5 heredado (LEGACY_PASSWORD_FORMAT y LEGACY_PASSWORD_SALT del .env)."""
    md5 = legacy_hash(password, settings.legacy_password_format, settings.legacy_password_salt)
    return strengthen(md5) if strong_allowed() else md5


def verify_password(password: str, password_hash: str) -> bool:
    stored = (password_hash or "").strip()
    md5 = legacy_hash(password, settings.legacy_password_format, settings.legacy_password_salt)
    if not is_strong(stored):  # todavía con el formato anterior: se mejora al entrar
        return hmac.compare_digest(md5.encode(), stored.lower().encode())
    try:
        _, n, r, p, salt, digest = stored.split("$")
        return hmac.compare_digest(_scrypt(md5, bytes.fromhex(salt), int(n), int(r), int(p)).hex(), digest)
    except ValueError:
        return False


def waste_time() -> None:
    """Usuario inexistente: tarda lo mismo que una contraseña equivocada, para no revelar qué usuarios existen."""
    _scrypt("0" * 32, b"0" * 16, _N, _R, _P)


MIN_PASSWORD = 8
_COMMON = frozenset("""
    12345678 123456789 1234567890 0123456789 87654321 987654321 11111111 00000000 12341234 11223344 88888888 99999999
    123456 1234567 654321 111111 000000 123123 121212 112233 666666 1234 12345
    password password1 passw0rd contraseña contrasena contraseña1 contrasena1 contrasena123 clave123 clave1234 miclave123
    qwerty qwerty123 qwertyuiop qwerty12 asdfghjk asdf1234 abc123 abcd1234 abc12345 1q2w3e4r 1qaz2wsx zxcvbnm
    admin admin123 admin1234 administrador administrador1 usuario usuario1 usuario123 user1234 test1234 prueba123
    cooperativa cooperativa1 cooperativa123 cooperativacb cultural cultural123 culturalcb grupocb grupocb1 grupocb123 gnsis gnsis123
    peru1234 peru2026 pucallpa pucallpa1 iloveyou teamo123 tequiero bienvenido bienvenido1 hola1234 holahola
""".split())


def easy_password(password: str, user: Employee | None = None) -> bool:
    """Contraseña de las primeras que probaría cualquiera: muy común, o el propio usuario, DNI, celular o correo."""
    p = password.strip().lower()
    own = (user.nickname, user.idn, user.phone_mobile, user.email, (user.email or "").split("@")[0]) if user else ()
    return p in _COMMON or len(set(p)) == 1 or p in {str(x).strip().lower() for x in own if x}


# Con una contraseña provisional, la sesión solo sirve para leer el usuario y cambiarla.
TEMP_PASSWORD_PATHS = ("/api/auth/me", "/api/auth/password", "/api/auth/info")


def _session_stamp(user: Employee) -> str:
    """Huella de la contraseña actual, que va dentro de la sesión: al cambiar la contraseña (el usuario o un
    administrador) todas las sesiones abiertas dejan de valer, también la de contraseña provisional."""
    raw = f"{user.id}:{(user.passwd or '').strip()}"
    return hmac.new(settings.jwt_secret.encode(), raw.encode(), hashlib.sha256).hexdigest()[:24]


def create_access_token(user: Employee, temporary: bool = False) -> str:
    """temporary: entró con una contraseña provisional; hasta cambiarla no puede usar el sistema."""
    minutes = 30 if temporary else settings.jwt_expire_minutes
    claims = {"sub": str(user.id), "stp": _session_stamp(user), "exp": datetime.now(UTC) + timedelta(minutes=minutes)}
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


def session_user(db: Session, token: str) -> tuple[Employee, bool] | None:
    """Usuario de una sesión válida y si entró con contraseña provisional. None: vencida, de un usuario
    desactivado o anterior a su último cambio de contraseña."""
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        user_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None
    user = _load_user(db, user_id)
    if user is None or not hmac.compare_digest(str(payload.get("stp", "")).encode(), _session_stamp(user).encode()):
        return None
    return user, payload.get("pwd") == "tmp"


def get_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> Employee:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "Sesión no válida o expirada")
    if creds is None:
        raise unauthorized
    session = session_user(db, creds.credentials)
    if session is None:
        raise unauthorized
    user, temporary = session
    request.state.temp_password = temporary
    request.state.audit_user = (user.id, user.fullname)
    if temporary and request.url.path not in TEMP_PASSWORD_PATHS:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Primero cambia tu contraseña provisional.")
    return user
