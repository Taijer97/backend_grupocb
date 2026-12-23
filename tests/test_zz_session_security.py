"""Cambiar la contraseña cierra las sesiones, y solo un Administrador puede tocar a otro o dar ese rol."""
import pytest

from app.database import SessionLocal
from app.models import Access, Employee, Permission, Profile, Store
from app.permissions import UI
from app.security import forget_auth, hash_password


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _login(client, user, pw):
    r = client.post("/api/auth/login", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return _h(r.json()["data"]["access_token"])


@pytest.fixture
def people(client, auth):
    """Alguien que edita usuarios sin ser Administrador, y un usuario común."""
    with SessionLocal() as db:
        role = db.query(Profile).filter(Profile.name == "Edita usuarios").first()
        if role is None:
            role = Profile(name="Edita usuarios")
            db.add(role)
            db.flush()
            db.add(Permission(profile_id=role.id, ui_id=UI["usuarios"], view=True, add=True, edit=True, delete=False))
        ub, store = db.query(Employee).first().id_ubigeo, db.query(Store).first().id
        ids = {}
        for nick in ("editor9", "comun9"):
            e = db.query(Employee).filter(Employee.nickname == nick).first()
            if e is None:
                e = Employee(id_lang=1, id_ubigeo=ub, firstname=nick, lastpatname="", lastmatname="", nickname=nick,
                             email=f"{nick}@example.test", city="", address="", fullname_db=nick, passwd="")
                db.add(e)
            e.active, e.passwd = True, hash_password("clave-123")
            db.flush()
            db.query(Access).filter(Access.employee_id == e.id).delete()
            if nick == "editor9":
                db.add(Access(employee_id=e.id, store_id=store, profile_id=role.id, is_default=True, active=True))
            ids[nick] = e.id
        ids |= {"role": role.id, "store": store, "admin_role": db.query(Profile).filter(Profile.name == "Administrador").first().id}
        db.commit()
    forget_auth()
    ids["admin"] = client.get("/api/auth/me", headers=auth).json()["data"]["id"]
    return ids


def test_own_change_closes_other_sessions(client, people):
    here, other = _login(client, "comun9", "clave-123"), _login(client, "comun9", "clave-123")
    r = client.put("/api/auth/password", headers=here, json={"current": "clave-123", "new": "clave-456"})
    assert client.get("/api/auth/me", headers=_h(r.json()["data"]["access_token"])).status_code == 200
    assert client.get("/api/auth/me", headers=here).status_code == 401
    assert client.get("/api/auth/me", headers=other).status_code == 401


def test_temporary_session_changes_it_only_once(client, auth, people):
    before = _login(client, "comun9", "clave-123")
    url = f"/api/admin/users/{people['comun9']}/password"
    assert client.put(url, headers=auth, json={"password": "Prov-1234", "temporary": True}).status_code == 200
    assert client.get("/api/auth/me", headers=before).status_code == 401  # la sesión que tenía abierta
    tmp = _login(client, "comun9", "Prov-1234")
    assert client.put("/api/auth/password", headers=tmp, json={"new": "nueva-111"}).status_code == 200
    assert client.put("/api/auth/password", headers=tmp, json={"new": "nueva-222"}).status_code == 401


def test_editing_the_profile_keeps_the_session(client, people):
    h = _login(client, "comun9", "clave-123")
    r = client.put("/api/auth/profile", headers=h, json={"firstname": "Otro", "email": "comun9@example.test"})
    assert r.status_code == 200 and client.get("/api/auth/me", headers=h).status_code == 200


def test_token_without_stamp_is_rejected(client, people):
    from datetime import UTC, datetime, timedelta

    import jwt

    from app.security import settings
    old = jwt.encode({"sub": str(people["comun9"]), "exp": datetime.now(UTC) + timedelta(hours=1)}, settings.jwt_secret, algorithm="HS256")
    assert client.get("/api/auth/me", headers=_h(old)).status_code == 401


def test_only_an_admin_touches_admins(client, auth, people):
    h = _login(client, "editor9", "clave-123")
    row = {"store_id": people["store"], "profile_id": people["admin_role"], "is_default": True, "active": True}
    for uid in (people["editor9"], people["comun9"]):  # ni a sí mismo ni a otro
        assert client.put(f"/api/admin/users/{uid}/access", headers=h, json=[row]).status_code == 403
        assert client.put(f"/api/admin/users/{uid}/access", headers=h, json=[row | {"active": False}]).status_code == 403
    adm = f"/api/admin/users/{people['admin']}"
    assert client.put(f"{adm}/password", headers=h, json={"password": "robada-1"}).status_code == 403
    assert client.put(f"{adm}/access", headers=h, json=[row | {"profile_id": people["role"]}]).status_code == 403
    d = client.get(adm, headers=h).json()["data"]
    body = {k: d.get(k) for k in ("firstname", "lastpatname", "lastmatname", "nickname", "email", "idn", "phone_mobile", "city", "address", "active")}
    assert client.put(adm, headers=h, json=body | {"lastpatname": body["lastpatname"] or "X"}).status_code == 403

    # Lo demás sigue igual: cuentas comunes y otros roles
    common = f"/api/admin/users/{people['comun9']}"
    assert client.put(f"{common}/password", headers=h, json={"password": "clave-789"}).status_code == 200
    assert client.put(f"{common}/access", headers=h, json=[row | {"profile_id": people["role"]}]).status_code == 200
    assert client.put(f"{common}/access", headers=auth, json=[row]).status_code == 200  # un Administrador sí puede
    assert client.put(f"{common}/password", headers=h, json={"password": "clave-000"}).status_code == 403  # y ya queda protegida


def test_own_password_only_from_the_profile(client, auth, people):
    assert client.put(f"/api/admin/users/{people['admin']}/password", headers=auth, json={"password": "x-123456"}).status_code == 400


def test_socket_closes_when_the_password_changes(client, auth, people):
    from starlette.websockets import WebSocketDisconnect

    token = _login(client, "comun9", "clave-123")["Authorization"][7:]
    with client.websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "auth", "token": token})
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
        client.put(f"/api/admin/users/{people['comun9']}/password", headers=auth, json={"password": "clave-abc"})
        ws.send_json({"type": "ping"})
        with pytest.raises(WebSocketDisconnect) as e:
            while True:
                ws.receive_json()
        assert e.value.code == 4000
