"""Desarrollador: estado de los apartados y auditoría."""
import json

import pytest
from sqlalchemy import select

from app import audit
from app.database import SessionLocal
from app.models import AuditLog, Employee
from app.routers.auth import throttle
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


def test_only_with_permission(client):
    me, _ = _user(client, {"auditoria": "v"})
    assert client.get("/api/dev/audit", headers=me).status_code == 200
    assert client.get("/api/dev/modules", headers=me).status_code == 403
    me, _ = _user(client, {"estado_apartados": "v"})
    assert client.get("/api/dev/modules", headers=me).status_code == 200
    assert client.put("/api/dev/modules", headers=me, json={"dev": {}, "hidden": []}).status_code == 403
    for p in ("audit", "audit/options", "audit/export.xlsx", "audit/1"):
        assert client.get(f"/api/dev/{p}", headers=me).status_code == 403
    denied = _last(kind="denied")
    assert denied.user_name and denied.path == "/api/dev/audit/1" and denied.changes is None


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
