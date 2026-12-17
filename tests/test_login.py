"""Login contra employee.passwd (MD5 del sistema anterior), bloqueo por intentos y acceso de desarrollo."""

import hashlib

import pytest

from app.config import get_settings
from app.database import SessionLocal
from app.models import Employee
from app.routers.auth import throttle
from app.security import legacy_hash


@pytest.fixture(autouse=True)
def _clean_throttle():
    throttle._fails.clear()
    yield
    throttle._fails.clear()


@pytest.fixture
def maria(client):
    """Empleada con clave guardada como md5(sal + clave), como el sistema anterior."""
    s = get_settings()
    with SessionLocal() as db:
        e = db.query(Employee).filter_by(email="maria@example.test").one_or_none()
        if e is None:
            e = Employee(firstname="MARIA", lastpatname="LOPEZ", nickname="", email="maria@example.test",
                         passwd=hashlib.md5((s.legacy_password_salt + "Clave#2026").encode()).hexdigest(), active=True)
            db.add(e)
            db.commit()
        return e.id


def _login(client, user, pw):
    return client.post("/api/auth/login", json={"username": user, "password": pw})


def test_login_with_legacy_md5_email_case_insensitive(client, maria):
    r = _login(client, "  MARIA@example.test ", "Clave#2026")
    assert r.status_code == 200, r.json()
    assert r.json()["data"]["user"]["id"] == maria
    # Apodo vacío: escribir "" no debe encontrar a nadie
    assert _login(client, " ", "x").status_code in (401, 422)


def test_inactive_user_gets_clear_message_only_with_right_password(client, maria):
    with SessionLocal() as db:
        db.get(Employee, maria).active = False
        db.commit()
    try:
        assert _login(client, "maria@example.test", "mala").status_code == 401
        r = _login(client, "maria@example.test", "Clave#2026")
        assert r.status_code == 403 and "desactivado" in r.json()["message"]
    finally:
        with SessionLocal() as db:
            db.get(Employee, maria).active = True
            db.commit()


def test_lockout_after_repeated_failures(client, maria):
    for _ in range(get_settings().login_max_attempts):
        assert _login(client, "maria@example.test", "mala").status_code == 401
    r = _login(client, "maria@example.test", "Clave#2026")  # incluso con la clave buena
    assert r.status_code == 429 and "Demasiados intentos" in r.json()["message"]


def test_legacy_formats():
    assert legacy_hash("abc", "password", "") == hashlib.md5(b"abc").hexdigest()
    assert legacy_hash("abc", "salt+password", "S") == hashlib.md5(b"Sabc").hexdigest()
    assert legacy_hash("abc", "password+salt", "S") == hashlib.md5(b"abcS").hexdigest()


def test_dev_login_only_in_development(client, maria, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "dev_login_user", "maria@example.test")
    monkeypatch.setattr(s, "dev_login_password", "solo-dev")
    monkeypatch.setattr(s, "app_env", "production")
    assert _login(client, "maria@example.test", "solo-dev").status_code == 401
    assert client.get("/api/auth/info").json()["data"]["dev_login"] is False

    monkeypatch.setattr(s, "app_env", "development")
    assert client.get("/api/auth/info").json()["data"]["dev_login"] is True
    assert _login(client, "maria@example.test", "solo-dev").status_code == 200
    # La clave de desarrollo no sirve para otro usuario
    assert _login(client, "admin", "solo-dev").status_code == 401
