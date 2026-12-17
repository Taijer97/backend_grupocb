from decimal import Decimal

import pytest

from app.services.inventory import line_amounts

IGV = Decimal("0.18")


@pytest.mark.parametrize(
    "price,qty,taxed,free,expected",
    [
        # Casos reales tomados de la BD de Gnsis
        ("1450.00", 4, True, False, ("5800.00", "4915.25", "884.75", "5800.00")),
        ("7200.00", 1, False, False, ("7200.00", "7200.00", "1296.00", "8496.00")),
        ("989.00", 1, False, True, ("989.00", "989.00", "0.00", "989.00")),
    ],
)
def test_line_amounts_match_legacy(price, qty, taxed, free, expected):
    a = line_amounts(Decimal(price), qty, taxed, free, IGV)
    assert (a["amount"], a["subtotal"], a["tax"], a["total"]) == tuple(Decimal(x) for x in expected)


def _ids(client, auth):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    sup = client.get("/api/suppliers", headers=auth).json()["data"][0]
    locs = {l["type_code"]: l for l in client.get("/api/locations", headers=auth).json()["data"]}
    return prods, sup, locs


def _stock(client, auth, location_id, code):
    rows = client.get(f"/api/stock?q={code}&location_id={location_id}&only_available=false", headers=auth).json()["data"]
    return rows[0] if rows else None


def test_buy_updates_stock_cost_and_units(client, auth):
    prods, sup, locs = _ids(client, auth)
    wh = locs["WAREHOUSE"]["id"]
    body = {
        "location_id": wh, "supplier_id": sup["id"], "voucher_type": "I", "voucher_series": 1, "voucher_num": 100,
        "date": "2026-12-15", "buypricetaxed": False, "tax_free": False,
        "lines": [
            {"product_id": prods["HOG-001"]["id"], "quantity": 3, "buyprice": "100.00"},
            {"product_id": prods["TEC-002"]["id"], "quantity": 2, "buyprice": "1500.00",
             "units": [{"identifiers": [{"template_line_id": 1, "value": "SN-AAA"}]},
                       {"identifiers": [{"template_line_id": 1, "value": "SN-BBB"}]}]},
        ],
    }
    r = client.post("/api/buys", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    buy = r.json()["data"]
    assert buy["status"] == "POSTED"
    assert Decimal(buy["subtotal"]) == Decimal("3300.00")
    assert Decimal(buy["tax"]) == Decimal("594.00")
    assert Decimal(buy["total"]) == Decimal("3894.00")
    assert [u["identifiers"]["Nº Serie"] for u in buy["lines"][1]["units"]] == ["SN-AAA", "SN-BBB"]

    s = _stock(client, auth, wh, "HOG-001")
    assert s["quantity"] == 3 and Decimal(s["cost"]) == Decimal("118.00")  # costo con IGV

    # Mismo comprobante del mismo proveedor -> rechazado
    assert client.post("/api/buys", headers=auth, json=body).status_code == 409


def test_buy_validations(client, auth):
    prods, sup, locs = _ids(client, auth)
    base = {"location_id": locs["STORE"]["id"], "supplier_id": sup["id"], "voucher_type": "T", "voucher_series": 2,
            "voucher_num": 1, "date": "2026-12-15", "tax_free": True}
    # Producto con control por unidad sin series
    r = client.post("/api/buys", headers=auth, json={**base, "lines": [{"product_id": prods["TEC-001"]["id"], "quantity": 1, "buyprice": "800"}]})
    assert r.status_code == 422
    # Serie ya registrada en otra unidad
    r = client.post("/api/buys", headers=auth, json={**base, "lines": [{"product_id": prods["TEC-002"]["id"], "quantity": 1, "buyprice": "1",
                                                                        "units": [{"identifiers": [{"template_line_id": 1, "value": "SN-AAA"}]}]}]})
    assert r.status_code == 409
    # Producto sin control por unidad con series
    r = client.post("/api/buys", headers=auth, json={**base, "lines": [{"product_id": prods["HOG-002"]["id"], "quantity": 1, "buyprice": "1",
                                                                        "units": [{"identifiers": [{"template_line_id": 1, "value": "X"}]}]}]})
    assert r.status_code == 422
    # Sin líneas
    assert client.post("/api/buys", headers=auth, json={**base, "lines": []}).status_code == 422


def test_usd_cost_uses_conversion_rate(client, auth):
    prods, sup, locs = _ids(client, auth)
    st = locs["STORE"]["id"]
    body = {"location_id": st, "supplier_id": sup["id"], "currency_id": 2, "conversionrate": "3.90", "voucher_type": "I",
            "voucher_series": 9, "voucher_num": 9, "date": "2026-12-15", "tax_free": True,
            "lines": [{"product_id": prods["HOG-003"]["id"], "quantity": 24, "buyprice": "686.00"}]}
    assert client.post("/api/buys", headers=auth, json=body).status_code == 201
    assert Decimal(_stock(client, auth, st, "HOG-003")["cost"]) == Decimal("2675.40")  # mismo caso real de la BD


def test_reverse_buy(client, auth):
    prods, sup, locs = _ids(client, auth)
    wh = locs["WAREHOUSE"]["id"]
    buys = client.get("/api/buys?status=POSTED", headers=auth).json()["data"]
    original = next(b for b in buys if b["voucher_num"] == 100)

    r = client.post(f"/api/buys/{original['id']}/reverse", headers=auth, json={"reason": "Error de digitación"})
    assert r.status_code == 201, r.json()
    req = r.json()["data"]
    assert req["status"] == "PENDING" and req["entity_type"] == "buy"
    # Hasta que un administrador lo apruebe, la compra sigue registrada
    pending = client.get(f"/api/buys/{original['id']}", headers=auth).json()["data"]
    assert pending["status"] == "POSTED" and pending["pending_deletion"]["reason"] == "Error de digitación"
    assert client.post(f"/api/buys/{original['id']}/reverse", headers=auth, json={"reason": "otra vez"}).status_code == 409
    r = client.post(f"/api/admin/deletion-requests/{req['id']}/approve", headers=auth, json={})
    assert r.status_code == 200, r.json()
    assert r.json()["data"]["status"] == "APPROVED"
    rev = next(b for b in client.get("/api/buys", headers=auth).json()["data"] if b.get("reverses_id") == original["id"])
    rev = client.get(f"/api/buys/{rev['id']}", headers=auth).json()["data"]
    assert rev["type"] == "REVERSAL" and rev["reverses_id"] == original["id"]
    assert Decimal(rev["total"]) == -Decimal(original["total"])
    assert all(l["quantity"] < 0 for l in rev["lines"])

    assert _stock(client, auth, wh, "HOG-001")["quantity"] == 0
    assert _stock(client, auth, wh, "TEC-002")["quantity"] == 0
    assert client.get(f"/api/buys/{original['id']}", headers=auth).json()["data"]["status"] == "REVERSED"
    # No se puede anular dos veces
    assert client.post(f"/api/buys/{original['id']}/reverse", headers=auth, json={"reason": "otra vez"}).status_code == 409

    # Las series anuladas quedan libres para registrarse de nuevo
    body = {"location_id": wh, "supplier_id": sup["id"], "voucher_type": "I", "voucher_series": 1, "voucher_num": 101,
            "date": "2026-12-15", "tax_free": True,
            "lines": [{"product_id": prods["TEC-002"]["id"], "quantity": 1, "buyprice": "1500",
                       "units": [{"identifiers": [{"template_line_id": 1, "value": "SN-AAA"}]}]}]}
    assert client.post("/api/buys", headers=auth, json=body).status_code == 201


def test_reverse_fails_without_stock(client, auth):
    prods, sup, locs = _ids(client, auth)
    st = locs["STORE"]["id"]
    body = {"location_id": st, "supplier_id": sup["id"], "voucher_type": "T", "voucher_series": 5, "voucher_num": 5,
            "date": "2026-12-15", "tax_free": True, "lines": [{"product_id": prods["ESC-001"]["id"], "quantity": 2, "buyprice": "10"}]}
    buy = client.post("/api/buys", headers=auth, json=body).json()["data"]
    # Simula que se vendió/movió stock: lo dejamos en 1 directamente en la BD
    from app.database import SessionLocal
    from app.models import Stock
    with SessionLocal() as db:
        s = db.query(Stock).filter_by(location_id=st, product_id=prods["ESC-001"]["id"]).one()
        s.quantity = 1
        db.commit()
    r = client.post(f"/api/buys/{buy['id']}/reverse", headers=auth, json={"reason": "prueba"})
    assert r.status_code == 409 and "stock suficiente" in r.json()["message"]
    assert client.get(f"/api/buys/{buy['id']}", headers=auth).json()["data"]["status"] == "POSTED"


def test_suppliers_crud(client, auth):
    ub = client.get("/api/ubigeo?q=calleria", headers=auth).json()["data"][0]
    body = {"ubigeo_id": ub["id"], "name": "PROVEEDOR NUEVO SAC", "idn": "20111111111", "city": "PUCALLPA"}
    r = client.post("/api/suppliers", headers=auth, json=body)
    assert r.status_code == 201
    sid = r.json()["data"]["id"]
    assert client.post("/api/suppliers", headers=auth, json=body).status_code == 409  # RUC duplicado
    assert client.post("/api/suppliers", headers=auth, json={**body, "idn": "123"}).status_code == 422
    assert client.get("/api/suppliers?q=NUEVO", headers=auth).json()["total"] == 1
    assert client.delete(f"/api/suppliers/{sid}", headers=auth).status_code == 200
    used = client.get("/api/suppliers?q=DEMO", headers=auth).json()["data"][0]
    assert client.delete(f"/api/suppliers/{used['id']}", headers=auth).status_code == 409  # tiene compras
