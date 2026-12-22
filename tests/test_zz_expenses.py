"""Gastos de oficina por sede: registro, anulación, filtro por tienda, permisos, categorías y reporte."""
from datetime import date, timedelta

from sqlalchemy import select

from app.database import SessionLocal
from app.models import Access, Employee, Permission, Store, UserInterface
from app.security import hash_password

TODAY = date.today().isoformat()


def _cat(client, auth, name="Útiles de oficina"):
    cats = client.get("/api/expense-categories", headers=auth).json()["data"]
    return next(c["id"] for c in cats if c["name"] == name)


def _body(client, auth, **kw):
    return {"store_id": 1, "category_id": _cat(client, auth), "date": TODAY, "description": "Papel bond A4 x 5 millares",
            "amount": "125.50", "voucher_type": "BOLETA", "voucher_number": "B001-123", "payee": "Librería Central",
            "payment_method": "EFECTIVO", **kw}


def _clerk(client, perms: dict[str, bool]):
    """Encargado de la tienda 2 (solo esa) con los permisos dados en la pantalla 61."""
    with SessionLocal() as db:
        if db.get(Store, 2) is None:
            db.add(Store(id=2, id_ubigeo=2, name="TIENDA CB - PUCALLPA", active=True))
        if db.get(UserInterface, 61) is None:
            db.add(UserInterface(id=61, parent_id=1, name="Gastos de oficina", position=99))
        e = db.scalar(select(Employee).where(Employee.nickname == "gasto2"))
        if e is None:
            e = Employee(firstname="Encargada", lastpatname="Gastos", nickname="gasto2", email="gasto2@test.pe",
                         passwd=hash_password("clave-123"), active=True)
            db.add(e)
            db.flush()
            db.add(Access(employee_id=e.id, store_id=2, profile_id=5, is_default=True, active=True))
        p = db.scalar(select(Permission).where(Permission.profile_id == 5, Permission.ui_id == 61))
        if p is None:
            p = Permission(profile_id=5, ui_id=61)
            db.add(p)
        for k, v in perms.items():
            setattr(p, k, v)
        db.commit()
    r = client.post("/api/auth/login", json={"username": "gasto2", "password": "clave-123"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}


def test_default_categories_exist(client, auth):
    names = [c["name"] for c in client.get("/api/expense-categories", headers=auth).json()["data"]]
    assert names[0] == "Útiles de oficina" and "Otros" in names


def test_register_list_and_void(client, auth):
    r = client.post("/api/expenses", headers=auth, json=_body(client, auth))
    assert r.status_code == 201, r.text
    e = r.json()["data"]
    assert e["store_name"] == "TIENDA CB - ATALAYA" and e["category"] == "Útiles de oficina" and e["add_by"]

    lst = client.get("/api/expenses", headers=auth, params={"store_id": 1, "q": "bond"}).json()
    assert lst["total"] >= 1 and any(x["id"] == e["id"] for x in lst["data"])
    before = float(client.get("/api/expenses", headers=auth, params={"store_id": 1}).json()["amount"])

    assert client.post(f"/api/expenses/{e['id']}/void", headers=auth, json={"reason": "x"}).status_code == 422
    v = client.post(f"/api/expenses/{e['id']}/void", headers=auth, json={"reason": "Registrado dos veces"}).json()["data"]
    assert v["voided"] and v["void_reason"] == "Registrado dos veces"
    after = client.get("/api/expenses", headers=auth, params={"store_id": 1}).json()
    assert round(before - float(after["amount"]), 2) == 125.50 and all(x["id"] != e["id"] for x in after["data"])
    shown = client.get("/api/expenses", headers=auth, params={"store_id": 1, "voided": True}).json()["data"]
    assert any(x["id"] == e["id"] for x in shown)
    assert client.put(f"/api/expenses/{e['id']}", headers=auth, json=_body(client, auth)).status_code == 400


def test_validation(client, auth):
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    assert client.post("/api/expenses", headers=auth, json=_body(client, auth, date=tomorrow)).status_code == 400
    assert client.post("/api/expenses", headers=auth, json=_body(client, auth, amount="0")).status_code == 422
    assert client.post("/api/expenses", headers=auth, json=_body(client, auth, payee_doc="123")).status_code == 422
    assert client.post("/api/expenses", headers=auth, json=_body(client, auth, category_id=9999)).status_code == 400


def test_clerk_sees_only_their_store_and_needs_permission(client, auth):
    me = _clerk(client, {"view": True, "add": False, "edit": False, "delete": False})
    assert client.post("/api/expenses", headers=me, json=_body(client, auth, store_id=2)).status_code == 403  # sin «agregar»

    me = _clerk(client, {"view": True, "add": True, "edit": False, "delete": False})
    mine = client.post("/api/expenses", headers=me, json=_body(client, auth, store_id=2, description="Agua de mesa")).json()["data"]
    assert client.post("/api/expenses", headers=me, json=_body(client, auth, store_id=1)).status_code == 403  # otra sede
    other = client.post("/api/expenses", headers=auth, json=_body(client, auth, description="Limpieza Atalaya")).json()["data"]

    seen = client.get("/api/expenses", headers=me, params={"store_id": 1, "take": 500}).json()["data"]
    assert {x["store_id"] for x in seen} == {2} and any(x["id"] == mine["id"] for x in seen)
    assert client.post(f"/api/expenses/{other['id']}/void", headers=me, json={"reason": "no es mío"}).status_code == 403
    assert client.post(f"/api/expenses/{mine['id']}/void", headers=me, json={"reason": "error de monto"}).status_code == 403
    rep = client.get("/api/expenses/report", headers=me, params={"date_from": TODAY, "date_to": TODAY}).json()["data"]
    assert [s["store_id"] for s in rep["stores"]] == [2]


def test_categories_save_keeps_used_ones(client, auth):
    cats = client.get("/api/expense-categories", headers=auth).json()["data"]
    used = _cat(client, auth)
    body = [{"id": c["id"], "name": c["name"], "active": c["active"]} for c in cats if c["id"] != used]
    body.append({"name": "Publicidad", "active": True})
    assert client.put("/api/expense-categories", headers=auth, json=body + [{"name": "publicidad"}]).status_code == 400
    saved = client.put("/api/expense-categories", headers=auth, json=body).json()["data"]
    kept = next(c for c in saved if c["id"] == used)
    assert kept["active"] is False and any(c["name"] == "Publicidad" for c in saved)
    # vuelve a dejarla activa para las otras pruebas
    client.put("/api/expense-categories", headers=auth, json=[{"id": c["id"], "name": c["name"], "active": True} for c in saved])


def test_report_groups_by_store_and_category(client, auth):
    serv = _cat(client, auth, "Limpieza")
    client.post("/api/expenses", headers=auth, json=_body(client, auth, category_id=serv, amount="40.00", description="Detergente"))
    rep = client.get("/api/expenses/report", headers=auth, params={"date_from": TODAY, "date_to": TODAY}).json()["data"]
    assert rep["store_name"] is None and rep["count"] >= 2 and rep["voided_count"] >= 1
    assert round(sum(float(s["amount"]) for s in rep["stores"]), 2) == round(float(rep["amount"]), 2)
    assert round(sum(float(c["amount"]) for c in rep["by_category"]), 2) == round(float(rep["amount"]), 2)
    atalaya = next(s for s in rep["stores"] if s["store_id"] == 1)
    assert any(c["name"] == "Limpieza" for c in atalaya["categories"]) and all(not i["voided"] for i in atalaya["items"])
    one = client.get("/api/expenses/report", headers=auth, params={"date_from": TODAY, "date_to": TODAY, "store_id": 1}).json()["data"]
    assert one["store_name"] == "TIENDA CB - ATALAYA" and [s["store_id"] for s in one["stores"]] == [1]
    assert client.get("/api/expenses/report", headers=auth, params={"date_from": TODAY, "date_to": "2000-01-01"}).status_code == 400
