from decimal import Decimal


def _ctx(client, auth):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    sup = client.get("/api/suppliers", headers=auth).json()["data"][0]
    locs = {l["type_code"]: l["id"] for l in client.get("/api/locations", headers=auth).json()["data"]}
    return prods, sup, locs["WAREHOUSE"], locs["STORE"]


def _stock(client, auth, loc, code):
    rows = client.get(f"/api/stock?q={code}&location_id={loc}&only_available=false", headers=auth).json()["data"]
    return rows[0] if rows else None


def _buy(client, auth, sup, loc, num, lines):
    body = {"location_id": loc, "supplier_id": sup["id"], "voucher_type": "I", "voucher_series": 77, "voucher_num": num,
            "date": "2026-12-15", "tax_free": True, "lines": lines}
    r = client.post("/api/buys", headers=auth, json=body)
    assert r.status_code == 201, r.json()


def test_transfer_moves_stock_cost_and_units(client, auth):
    prods, sup, wh, st = _ctx(client, auth)
    tv, colors = prods["TEC-003"], prods["ESC-001"]
    _buy(client, auth, sup, wh, 1, [
        {"product_id": colors["id"], "quantity": 10, "buyprice": "20.00"},
        {"product_id": tv["id"], "quantity": 2, "buyprice": "1700.00",
         "units": [{"identifiers": [{"template_line_id": 1, "value": "TV-001"}]},
                   {"identifiers": [{"template_line_id": 1, "value": "TV-002"}]}]},
    ])
    units = client.get(f"/api/inv/units/available?product_id={tv['id']}&location_id={wh}", headers=auth).json()["data"]
    assert [u["identifiers"]["Nº Serie"] for u in units] == ["TV-001", "TV-002"]

    body = {"from_location_id": wh, "to_location_id": st, "date": "2026-12-15", "note": "Reposición tienda",
            "lines": [{"product_id": colors["id"], "quantity": 4},
                      {"product_id": tv["id"], "quantity": 1, "unit_ids": [units[1]["id"]]}]}
    r = client.post("/api/transfers", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    t = r.json()["data"]
    assert t["from_location_name"] and t["to_location_name"]
    assert t["lines"][1]["units"] == [{"Nº Serie": "TV-002"}]

    assert _stock(client, auth, wh, "ESC-001")["quantity"] == 6
    dest = _stock(client, auth, st, "ESC-001")
    assert dest["quantity"] >= 4 and Decimal(dest["cost"]) == Decimal("20.00")  # destino toma el costo del origen
    assert _stock(client, auth, wh, "TEC-003")["quantity"] == 1
    assert _stock(client, auth, st, "TEC-003")["quantity"] == 1

    # El equipo movido ya está en la tienda y no en el almacén
    at_store = client.get(f"/api/inv/units/available?product_id={tv['id']}&location_id={st}", headers=auth).json()["data"]
    assert [u["identifiers"]["Nº Serie"] for u in at_store] == ["TV-002"]

    lst = client.get(f"/api/transfers?location_id={st}&q=Reposición", headers=auth).json()
    assert lst["total"] == 1


def test_transfer_validations(client, auth):
    prods, sup, wh, st = _ctx(client, auth)
    tv, colors = prods["TEC-003"], prods["ESC-001"]
    base = {"from_location_id": wh, "to_location_id": st, "date": "2026-12-15"}
    # Mismo origen y destino
    r = client.post("/api/transfers", headers=auth, json={**base, "to_location_id": wh, "lines": [{"product_id": colors["id"], "quantity": 1}]})
    assert r.status_code == 422
    # Más de lo disponible
    r = client.post("/api/transfers", headers=auth, json={**base, "lines": [{"product_id": colors["id"], "quantity": 999}]})
    assert r.status_code == 409 and "stock suficiente" in r.json()["message"]
    # Producto con serie sin elegir equipos
    r = client.post("/api/transfers", headers=auth, json={**base, "lines": [{"product_id": tv["id"], "quantity": 1}]})
    assert r.status_code == 422
    # Equipo que no está en el origen (TV-002 ya está en la tienda)
    in_store = client.get(f"/api/inv/units/available?product_id={tv['id']}&location_id={st}", headers=auth).json()["data"][0]
    r = client.post("/api/transfers", headers=auth, json={**base, "lines": [{"product_id": tv["id"], "quantity": 1, "unit_ids": [in_store["id"]]}]})
    assert r.status_code == 409
    # Un fallo no deja cambios a medias: el stock del almacén sigue igual
    assert _stock(client, auth, wh, "ESC-001")["quantity"] == 6


def test_buy_reversal_blocked_after_unit_moved(client, auth):
    """La compra del TV no se puede anular porque uno de sus equipos se movió a la tienda."""
    buys = client.get("/api/buys?status=POSTED", headers=auth).json()["data"]
    buy = next(b for b in buys if b["voucher_series"] == 77 and b["voucher_num"] == 1)
    r = client.post(f"/api/buys/{buy['id']}/reverse", headers=auth, json={"reason": "prueba"})
    assert r.status_code == 409
