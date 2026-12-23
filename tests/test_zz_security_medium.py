"""Bloqueo por intentos sin afectar a toda la sede, textos seguros en Excel y traslados solo desde lo propio."""
import io

import pytest
from openpyxl import Workbook, load_workbook

from app.config import get_settings
from app.database import SessionLocal
from app.excel import plain
from app.models import Access, Employee, OrgLocation, Permission, Profile, Store
from app.permissions import UI
from app.routers.auth import throttle
from app.security import forget_auth, hash_password


@pytest.fixture(autouse=True)
def _clean_throttle():
    throttle._fails.clear()
    yield
    throttle._fails.clear()


def _login(client, user, pw):
    return client.post("/api/auth/login", json={"username": user, "password": pw})


def test_one_user_mistakes_do_not_lock_the_whole_office(client):
    for _ in range(get_settings().login_max_attempts):
        assert _login(client, "alguien-x", "mala").status_code == 401
    assert _login(client, "alguien-x", "mala").status_code == 429  # ese usuario sí
    assert _login(client, "admin", "test-pass").status_code == 200  # los demás de la misma conexión, no


def test_many_users_from_one_connection_are_stopped(client):
    s = get_settings()
    for i in range(s.login_max_attempts_ip):
        if i == 10:  # entrar bien en medio no reinicia la cuenta de la conexión
            assert _login(client, "admin", "test-pass").status_code == 200
        assert _login(client, f"nadie-{i}", "mala").status_code == 401
    assert _login(client, "admin", "test-pass").status_code == 429


@pytest.mark.parametrize("write_only", [False, True])
def test_text_never_becomes_a_formula(write_only):
    wb = Workbook(write_only=write_only)
    ws = wb.create_sheet("X", 0)
    ws.append(plain(ws, ["=1+1", "normal", 5, None, "="]))
    ws.append(["=SUM(C1:C1)"])  # las fórmulas propias siguen funcionando
    buf = io.BytesIO()
    wb.save(buf)
    out = load_workbook(io.BytesIO(buf.getvalue()))["X"]
    assert [(c.value, c.data_type) for c in out[1]][:3] == [("=1+1", "s"), ("normal", "s"), (5, "n")]
    assert out["A1"].quotePrefix and out["A2"].data_type == "f"


def test_downloaded_report_keeps_text_as_text(client, auth):
    evil = '=HYPERLINK("http://x.test","ver")'
    r = client.post("/api/collections/process-report.xlsx", headers=auth, json={
        "title": evil, "summary": [{"label": evil, "value": 1}],
        "sections": [{"title": "Socios", "columns": ["Socio", "Monto"], "rows": [[evil, 10.5]], "total_row": ["Total", 10.5], "money_columns": [1]}]})
    assert r.status_code == 200, r.text
    wb = load_workbook(io.BytesIO(r.content))
    cells = [c for ws in wb for row in ws.iter_rows() for c in row if c.value is not None]
    assert sum(c.value == evil for c in cells) == 3 and not [c for c in cells if c.data_type == "f"]


@pytest.fixture
def mover(client):
    """Encargado de la tienda 1 que puede registrar movimientos; la tienda 7 es de otros."""
    with SessionLocal() as db:
        if db.get(Store, 7) is None:
            db.add(Store(id=7, id_ubigeo=db.get(Store, 1).id_ubigeo, name="TIENDA AJENA", active=True))
            db.flush()
        own = db.query(OrgLocation).filter(OrgLocation.store_id == 1).first()
        wh = db.query(OrgLocation).filter(OrgLocation.warehouse_id.is_not(None), OrgLocation.is_active.is_(True)).first()
        other = db.query(OrgLocation).filter(OrgLocation.store_id == 7).first()
        if other is None:
            other = OrgLocation(id=977, location_type_id=own.location_type_id, store_id=7, code="AJENA", short_name="AJENA", name="TIENDA AJENA")
            db.add(other)
        role = db.query(Profile).filter(Profile.name == "Mueve stock").first()
        if role is None:
            role = Profile(name="Mueve stock")
            db.add(role)
            db.flush()
            for s in ("movimientos", "stock_tiendas"):
                db.add(Permission(profile_id=role.id, ui_id=UI[s], view=True, add=True, edit=False, delete=False))
        if db.query(Employee).filter(Employee.nickname == "mueve1").first() is None:
            e = Employee(firstname="Mueve", lastpatname="Uno", nickname="mueve1", email="mueve1@example.test",
                         passwd=hash_password("clave-123"), active=True)
            db.add(e)
            db.flush()
            db.add(Access(employee_id=e.id, store_id=1, profile_id=role.id, is_default=True, active=True))
        db.commit()
        ids = {"own": own.id, "wh": wh.id, "other": other.id}
    forget_auth()
    r = _login(client, "mueve1", "clave-123")
    assert r.status_code == 200, r.text
    yield ids | {"h": {"Authorization": "Bearer " + r.json()["data"]["access_token"]}}
    with SessionLocal() as db:  # que las demás pruebas no vean la ubicación extra
        db.get(OrgLocation, ids["other"]).is_active = False
        db.commit()


def test_stock_leaves_only_from_own_store_or_warehouse(client, auth, mover):
    with SessionLocal() as db:
        db.get(OrgLocation, mover["other"]).is_active = True
        db.commit()
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    pid = prods["ESC-001"]["id"]
    sup = client.get("/api/suppliers", headers=auth).json()["data"][0]["id"]
    for n, loc in enumerate((mover["wh"], mover["other"])):
        r = client.post("/api/buys", headers=auth, json={
            "location_id": loc, "supplier_id": sup, "voucher_type": "I", "voucher_series": 79, "voucher_num": 900 + n,
            "date": "2026-12-15", "tax_free": True, "lines": [{"product_id": pid, "quantity": 5, "buyprice": "20.00"}]})
        assert r.status_code == 201, r.text

    def move(a, b, h):
        return client.post("/api/transfers", headers=h, json={"from_location_id": a, "to_location_id": b, "date": "2026-12-15",
                                                              "note": "p", "lines": [{"product_id": pid, "quantity": 1}]})

    def units(loc):
        return client.get("/api/inv/units/available", headers=mover["h"], params={"product_id": pid, "location_id": loc}).status_code

    def at(loc):
        return client.get("/api/stock", headers=mover["h"], params={"product_id": pid, "location_id": loc}).json()["data"]

    r = move(mover["other"], mover["own"], mover["h"])
    assert r.status_code == 403 and "no es tuya" in r.json()["message"]
    assert move(mover["wh"], mover["own"], mover["h"]).status_code == 201  # del almacén a su tienda: lo de siempre
    assert move(mover["own"], mover["other"], mover["h"]).status_code == 201  # enviar a otra sede también
    assert move(mover["other"], mover["own"], auth).status_code == 201  # un administrador sí puede
    assert units(mover["other"]) == 403 and units(mover["wh"]) == 200 and units(mover["own"]) == 200
    assert at(mover["wh"])[0]["quantity"] >= 1 and at(mover["other"]) == []  # ve cuánto hay en el origen permitido
    everything = client.get("/api/stock", headers=mover["h"], params={"take": 500}).json()["data"]
    assert {x["location_id"] for x in everything} <= {mover["own"]}  # su lista de stock sigue siendo solo su tienda
