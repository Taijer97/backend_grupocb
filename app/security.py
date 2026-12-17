from datetime import UTC, datetime, timedelta

import hashlib
import hmac

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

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


def create_access_token(user_id: int) -> str:
    expire = datetime.now(UTC) + timedelta(minutes=settings.jwt_expire_minutes)
    return jwt.encode({"sub": str(user_id), "exp": expire}, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def get_current_user(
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
    user = db.get(Employee, user_id)
    if user is None or not user.active:
        raise unauthorized
    return user
