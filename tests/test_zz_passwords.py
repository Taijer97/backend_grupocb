"""Contraseñas: scrypt sobre el MD5 heredado, mejora al entrar, claves fáciles y documentación cerrada."""
import pytest

from app import security as S
from app.database import SessionLocal
from app.models import Employee
from app.routers.auth import throttle
from app.tools.upgrade_passwords import run


def _md5(pw):
    s = S.settings
    return S.legacy_hash(pw, s.legacy_password_format, s.legacy_password_salt)


@pytest.fixture
def person(client):
    throttle._fails.clear()

    def make(stored):
        with SessionLocal() as db:
            e = db.query(Employee).filter(Employee.nickname == "clave9").first()
            if e is None:
                e = Employee(firstname="Clave", lastpatname="Nueve", nickname="clave9", email="clave9@example.test", idn="40404040", passwd="")
                db.add(e)
            e.passwd, e.active = stored, True
            db.commit()
            S.forget_auth()
            return e.id
    yield make
    throttle._fails.clear()


def _login(client, pw):
    return client.post("/api/auth/login", json={"username": "clave9", "password": pw})


def _stored(uid):
    with SessionLocal() as db:
        return db.get(Employee, uid).passwd


def test_hash_and_verify():
    h = S.hash_password("Una clave Ñ 1")
    assert len(h) <= 255 and S.is_strong(h) and S.verify_password("Una clave Ñ 1", h) and not S.verify_password("una clave ñ 1", h)
    assert S.verify_password("x1", _md5("x1").upper()) and not S.verify_password("x2", _md5("x1"))
    for broken in ("", None, "scrypt$", "scrypt$a$b$c$d$e", "scrypt$16384$8$5$zz$00"):
        assert not S.verify_password("x", broken)


def test_real_cost(monkeypatch):
    from conftest import REAL_COST
    n, r, p = REAL_COST
    assert n * r * p >= 2**14 * 8 * 5  # mínimo recomendado para scrypt
    monkeypatch.setattr(S, "_N", n)
    monkeypatch.setattr(S, "_P", p)
    assert S.verify_password("clave", S.hash_password("clave"))


def test_old_password_is_upgraded_on_login(client, person):
    uid = person(_md5("mi clave vieja"))
    r = _login(client, "mi clave vieja")
    assert r.status_code == 200 and r.json()["data"]["user"]["must_change_password"] is False
    assert S.is_strong(_stored(uid))
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer " + r.json()["data"]["access_token"]}).status_code == 200
    assert _login(client, "mi clave vieja").status_code == 200 and _login(client, "otra").status_code == 401


def test_without_the_wider_column_it_keeps_the_old_format(client, person, monkeypatch):
    import app.routers.auth as A
    monkeypatch.setattr(S, "strong_allowed", lambda: False)
    monkeypatch.setattr(A, "strong_allowed", lambda: False)
    uid = person(_md5("mi clave vieja"))
    r = _login(client, "mi clave vieja")
    assert r.status_code == 200 and _stored(uid) == _md5("mi clave vieja")
    h = {"Authorization": "Bearer " + r.json()["data"]["access_token"]}
    assert client.put("/api/auth/password", headers=h, json={"current": "mi clave vieja", "new": "otra clave 77"}).status_code == 200
    assert _stored(uid) == _md5("otra clave 77")


def test_tool_protects_everyone_keeping_their_password(client, person):
    uid = person(_md5("mi clave vieja"))
    assert run(False)["por_proteger"] >= 1 and _stored(uid) == _md5("mi clave vieja")  # sin --aplicar no toca nada
    done = run(True)
    assert done["protegidos_ahora"] == done["por_proteger"] and run(False)["por_proteger"] == 0
    assert S.is_strong(_stored(uid)) and _login(client, "mi clave vieja").status_code == 200


def test_easy_password_must_be_changed_on_login(client, person):
    person(_md5("Admin123"))
    r = _login(client, "Admin123")
    assert r.status_code == 200 and r.json()["data"]["user"]["must_change_password"] is True
    h = {"Authorization": "Bearer " + r.json()["data"]["access_token"]}
    assert client.get("/api/auth/profile", headers=h).status_code == 403
    for easy in ("password1", "40404040", "clave9@example.test", "zzzzzzzzz"):
        r = client.put("/api/auth/password", headers=h, json={"new": easy})
        assert r.status_code == 400 and "fácil" in r.json()["message"], easy
    assert client.put("/api/auth/password", headers=h, json={"new": "corta-1"}).status_code == 422
    assert client.put("/api/auth/password", headers=h, json={"new": "lluvia-en-selva"}).status_code == 200
    assert _login(client, "lluvia-en-selva").json()["data"]["user"]["must_change_password"] is False


def test_admin_cannot_give_an_easy_password(client, auth, person):
    uid = person(_md5("mi clave vieja"))
    for pw in ("12345678", "40404040"):
        assert client.put(f"/api/admin/users/{uid}/password", headers=auth, json={"password": pw}).status_code == 422
    new = {"firstname": "N", "lastpatname": "N", "nickname": "nuevo-facil", "email": "nuevo-facil@example.test", "password": "nuevo-facil"}
    assert client.post("/api/admin/users", headers=auth, json=new).status_code == 422


def test_api_docs_are_closed(client):
    for p in ("/api/docs", "/api/openapi.json", "/redoc", "/docs", "/openapi.json"):
        assert client.get(p).status_code == 404, p


def test_short_jwt_secret_stops_the_server():
    import os
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-c", "import app.main"], capture_output=True, text=True, encoding="utf-8",
                       env=os.environ | {"JWT_SECRET": "change-me", "PYTHONIOENCODING": "utf-8"}, timeout=60)
    assert r.returncode != 0 and "JWT_SECRET" in r.stderr
