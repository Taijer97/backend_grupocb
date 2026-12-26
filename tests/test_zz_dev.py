"""Desarrollador: estado de los apartados y auditoría."""
import json

import pytest
from sqlalchemy import select

from app import audit
from app.database import SessionLocal
from app.models import Access, AuditLog, Employee, Profile
from app.permissions import RULES, UserPerms
from app.routers.auth import throttle
from app.security import create_access_token, forget_auth, hash_password
from tests.test_zz_permissions import _user


def _last(**where):
    with SessionLocal() as db:
        stmt = select(AuditLog).order_by(AuditLog.id.desc())
        for k, v in where.items():
            stmt = stmt.where(getattr(AuditLog, k) == v)
        return db.scalar(stmt.limit(1))


@pytest.fixture(autouse=True)
def _clean():
    throttle._fails.clear()
    yield
    throttle._fails.clear()


@pytest.fixture
def admin(client):
    """El Administrador de siempre."""
    r = client.post("/api/auth/login", json={"username": "admin", "password": "test-pass"})
    return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}


@pytest.fixture
def auth(client):
    """En este archivo, «auth» es alguien con el rol Desarrollador."""
    with SessionLocal() as db:
        e = db.scalar(select(Employee).where(Employee.nickname == "soydev"))
        if e is None:
            e = Employee(firstname="Dev", lastpatname="Prueba", nickname="soydev", email="dev@test.pe", passwd=hash_password("clave-123"), active=True)
            db.add(e)
            db.flush()
            role = db.scalar(select(Profile.id).where(Profile.name == "Desarrollador"))
            db.add(Access(employee_id=e.id, store_id=1, profile_id=role, is_default=True, active=True))
        e.active = True
        db.commit()
        db.refresh(e)
        token = create_access_token(e)
    forget_auth()
    yield {"Authorization": f"Bearer {token}"}
    with SessionLocal() as db:  # las demás pruebas no esperan a otro con todos los permisos
        db.scalar(select(Employee).where(Employee.nickname == "soydev")).active = False
        db.commit()
    forget_auth()


def test_modules_state(client, auth):
    before = client.get("/api/dev/modules", headers=auth).json()
    labels = {"/compras": "Mis compras"}
    client.put("/api/admin/menu", headers=auth, json={"hidden": [], "labels": labels, "order": []})
    body = {"dev": {"/creditos/evaluacion": "  Vuelve   el lunes ", "/": "x", "/desarrollador/apartados": "x", "malo": "x"},
            "hidden": ["/stock/monitoreo", "/desarrollador/auditoria", "/admin/menu"]}
    r = client.put("/api/dev/modules", headers=auth, json=body)
    assert r.status_code == 200 and r.json() == {"dev": {"/creditos/evaluacion": "Vuelve el lunes"}, "hidden": ["/stock/monitoreo"]}
    cfg = client.get("/api/menu-config", headers=auth).json()  # lo que leen todos
    assert cfg["dev"] == r.json()["dev"] and cfg["hidden"] == ["/stock/monitoreo"] and cfg["labels"] == labels
    row = _last(path="/api/dev/modules")
    assert row.title == "Cambió el estado de los apartados" and "Vuelve el lunes" in row.changes
    client.put("/api/dev/modules", headers=auth, json=before)
    client.put("/api/admin/menu", headers=auth, json={"hidden": before["hidden"], "labels": {}, "order": []})


def test_only_the_developer_role(client, admin):
    me, role = _user(client, {"auditoria": "vaed", "estado_apartados": "vaed", "permisos": "ve"})  # aunque el rol lo tenga marcado
    for who in (me, admin):
        for p in ("modules", "audit", "audit/options", "audit/export.xlsx", "audit/1"):
            r = client.get(f"/api/dev/{p}", headers=who)
            assert r.status_code == 403 and "solo para el rol Desarrollador" in r.json()["message"], p
        assert client.put("/api/dev/modules", headers=who, json={"dev": {}, "hidden": []}).status_code == 403
        assert not {62, 63, 64} & {s["id"] for s in client.get("/api/admin/screens", headers=who).json()["data"]}
    denied = _last(kind="denied")
    assert denied.user_name and denied.path == "/api/dev/modules" and denied.changes is None


def test_developer_equals_admin_plus_its_module(client, auth, admin):
    perms = {k: client.get("/api/auth/me", headers=h).json()["data"]["permissions"] for k, h in (("dev", auth), ("admin", admin))}
    assert perms["dev"]["is_admin"] and perms["dev"]["is_dev"] and perms["admin"]["is_admin"] and not perms["admin"]["is_dev"]
    dev, adm = UserPerms(is_admin=True, is_dev=True), UserPerms(is_admin=True)
    for (method, path), (screens, action) in RULES.items():
        assert dev.allows(screens, action)
        assert adm.allows(screens, action) is not path.startswith("/api/dev/"), path
    assert client.get("/api/auth/store", headers=auth).json()["data"]["can_all"] is True


def test_role_is_fixed_and_given_by_developers(client, auth, admin):
    roles = {r["name"]: r for r in client.get("/api/admin/roles", headers=admin).json()["data"]}
    dev_role = roles["Desarrollador"]
    assert dev_role["is_admin"] and not dev_role["assignable"] and roles["Administrador"]["assignable"]
    rid = dev_role["id"]
    assert client.put(f"/api/admin/roles/{rid}", headers=auth, json={"name": "Otro"}).status_code == 422
    assert client.delete(f"/api/admin/roles/{rid}", headers=auth).status_code == 422
    assert client.put(f"/api/admin/roles/{rid}/permissions", headers=auth, json=[]).status_code == 422
    _, custom = _user(client, {})
    assert client.put(f"/api/admin/roles/{custom}", headers=auth, json={"name": "desarrollador"}).status_code == 422
    with SessionLocal() as db:
        target = db.scalar(select(Employee.id).where(Employee.nickname == "rolprueba"))
        dev_id = db.scalar(select(Employee.id).where(Employee.nickname == "soydev"))
    old = [{"store_id": 1, "profile_id": custom, "is_default": True, "active": True}]
    new = [{**old[0], "profile_id": rid}]
    # habiendo un Desarrollador, un Administrador no puede dar el rol ni tomar su cuenta
    assert client.put(f"/api/admin/users/{target}/access", headers=admin, json=new).status_code == 403
    assert client.put(f"/api/admin/users/{dev_id}/access", headers=admin, json=old).status_code == 403
    assert client.put(f"/api/admin/users/{dev_id}/password", headers=admin, json={"password": "otra-larga-55"}).status_code == 403
    assert client.put(f"/api/admin/users/{target}/access", headers=auth, json=new).status_code == 200
    assert client.put(f"/api/admin/users/{target}/access", headers=auth, json=old).status_code == 200


def test_admin_names_the_first_developer(client, auth, admin):
    with SessionLocal() as db:
        db.scalar(select(Employee).where(Employee.nickname == "soydev")).active = False
        db.commit()
        target = db.scalar(select(Employee.id).where(Employee.nickname == "rolprueba"))
    forget_auth()
    me, custom = _user(client, {"usuarios": "ve"})
    roles = {r["name"]: r for r in client.get("/api/admin/roles", headers=admin).json()["data"]}
    assert roles["Desarrollador"]["assignable"]
    row = {"store_id": 1, "profile_id": roles["Desarrollador"]["id"], "is_default": True, "active": True}
    assert client.put(f"/api/admin/users/{target}/access", headers=me, json=[row]).status_code == 403  # solo un Administrador
    with SessionLocal() as db:
        mine = db.scalar(select(Employee.id).where(Employee.nickname == "admin"))
        before = [{"store_id": a.store_id, "profile_id": a.profile_id, "is_default": bool(a.is_default), "active": bool(a.active)}
                  for a in db.scalars(select(Access).where(Access.employee_id == mine))]
    # puede pasarse él mismo de Administrador a Desarrollador, y volver
    assert client.put(f"/api/admin/users/{mine}/access", headers=admin, json=[row]).status_code == 200
    assert client.get("/api/dev/audit", headers=admin).status_code == 200
    assert client.put(f"/api/admin/users/{mine}/access", headers=admin, json=before).status_code == 200
    assert client.get("/api/dev/audit", headers=admin).status_code == 403


def test_changes_before_and_after(client, auth):
    r = client.post("/api/manufacturers", headers=auth, json={"name": "MARCA AUDITADA", "active": True})
    assert r.status_code in (200, 201), r.text
    mid = r.json()["data"]["id"]
    row = _last(kind="add", module="Fabricantes")
    assert row.entity_id == mid and row.employee_id and row.ip
    assert client.put(f"/api/manufacturers/{mid}", headers=auth, json={"name": "MARCA CORREGIDA", "active": True}).status_code == 200
    found = client.get("/api/dev/audit", headers=auth, params={"q": "CORREGIDA", "kind": "edit"}).json()
    assert found["total"] == 1 and found["ready"] and found["counts"]["edit"] == 1
    d = client.get(f"/api/dev/audit/{found['data'][0]['id']}", headers=auth).json()
    change = next(x for x in d["rows"] if x["table"] == "manufacturer")
    assert change["op"] == "edit" and change["fields"] == {"name": ["MARCA AUDITADA", "MARCA CORREGIDA"]}
    n = client.get("/api/dev/audit", headers=auth).json()["total"]
    assert client.put(f"/api/manufacturers/{mid}", headers=auth, json={"name": ""}).status_code == 422  # lo rechazado no se registra
    client.put("/api/auth/pins", headers=auth, json={"paths": []})  # ni las preferencias propias
    assert client.get("/api/dev/audit", headers=auth).json()["total"] == n
    client.delete(f"/api/manufacturers/{mid}", headers=auth)
    assert _last(module="Fabricantes").kind == "delete"


def test_logins_and_no_passwords(client, auth):
    me, _ = _user(client, {})
    ok = _last(kind="login")
    assert ok.user_name and ok.title == "Ingresó al sistema"
    client.post("/api/auth/login", json={"username": "rolprueba", "password": "secreto-mal"})
    bad = _last(kind="login_failed")
    assert bad.employee_id == ok.employee_id
    client.post("/api/auth/login", json={"username": "mi-clave-escrita-aqui", "password": "x"})
    assert _last(kind="login_failed").user_name == "Usuario inexistente"
    with SessionLocal() as db:
        old = db.get(Employee, ok.employee_id).passwd
    r = client.put(f"/api/admin/users/{ok.employee_id}/password", headers=auth, json={"password": "otra-larga-55"})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert _last(module="Usuarios").title == "Cambió la contraseña de un usuario"
        stored = db.get(Employee, ok.employee_id).passwd
        text = json.dumps([[r.changes, r.title, r.path, r.user_name] for r in db.scalars(select(AuditLog))], ensure_ascii=False)
        db.get(Employee, ok.employee_id).passwd = old  # lo usan otras pruebas
        db.commit()
    for secret in ("secreto-mal", "mi-clave-escrita-aqui", "otra-larga-55", stored, "scrypt$"):
        assert secret not in text


def test_export_and_filters(client, auth):
    r = client.get("/api/dev/audit/export.xlsx", headers=auth, params={"kind": "login"})
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert _last(kind="download").module == "Auditoría"
    assert client.get("/api/dev/audit", headers=auth, params={"date_to": "2020-01-01"}).json()["total"] == 0
    assert client.get("/api/dev/audit", headers=auth, params={"q": "100%_"}).json()["total"] == 0
    opts = client.get("/api/dev/audit/options", headers=auth).json()["data"]
    assert opts["users"] and "Contratos" in opts["modules"] and "delete" in opts["kinds"]


def test_works_without_the_table(client, auth, monkeypatch):
    monkeypatch.setattr(audit, "ready", lambda: False)
    r = client.post("/api/manufacturers", headers=auth, json={"name": "SIN AUDITORIA", "active": True})
    assert r.status_code in (200, 201)
    assert client.get("/api/dev/audit", headers=auth).json()["ready"] is False
    client.delete(f"/api/manufacturers/{r.json()['data']['id']}", headers=auth)


def test_big_changes_are_capped():
    packed = json.loads(audit._pack([{"table": "installment", "id": i, "op": "add", "fields": {"a": [None, 1]}} for i in range(60)]))
    assert len(packed["rows"]) == audit.MAX_ROWS and packed["more"] == {"installment": 60 - audit.MAX_ROWS}
