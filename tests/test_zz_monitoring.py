"""Stock › Monitoreo (vista de águila y recorrido de producto). Corre al final: solo lee."""


def test_overview_invariants(client, auth):
    r = client.get("/api/stock-monitor/overview", headers=auth)
    assert r.status_code == 200
    d = r.json()
    keys = [l["key"] for l in d["locations"]]
    assert keys and keys == sorted(keys, key=lambda k: (k[0] != "W", int(k[1:])))  # almacenes primero
    assert d["rows"], "el demo tiene existencias"
    names = [row["name"] for row in d["rows"]]
    assert names == sorted(names)
    for row in d["rows"]:
        assert row["stock"] == sum(row["quantities"].values())
        assert row["ok"] == (row["stock"] == row["input"] - row["output"])
        assert row["quantities"] or not row["ok"]
        assert set(row["quantities"]) <= set(keys)


def test_flow_matches_movements(client, auth):
    rows = client.get("/api/stock-monitor/overview", headers=auth).json()["rows"]
    row = max(rows, key=lambda r: r["input"])  # un producto comprado
    f = client.get(f"/api/stock-monitor/products/{row['product_id']}/flow", headers=auth).json()
    assert f["name"] == row["name"] and f["rows"]
    ids = [m["id"] for m in f["rows"]]
    assert ids == sorted(ids)
    buys = sum(m["quantity"] for m in f["rows"] if m["kind"] == "BUY")
    sales = -sum(m["quantity"] for m in f["rows"] if m["kind"] == "SALE")
    assert (buys, sales) == (row["input"], row["output"])
    assert all(m["reference"] for m in f["rows"] if m["kind"] == "BUY")  # proveedor
    # cada traslado sale de una ubicación y entra en otra
    by_transfer: dict[int, int] = {}
    for m in f["rows"]:
        if m["kind"] == "TRANSFER":
            by_transfer[m["parent_id"]] = by_transfer.get(m["parent_id"], 0) + m["quantity"]
    assert all(v == 0 for v in by_transfer.values())
    if row["ok"]:
        assert f["totals"] == row["quantities"] == f["stock"]


def test_units_and_missing_product(client, auth):
    rows = client.get("/api/stock-monitor/overview", headers=auth).json()["rows"]
    unit = next((r for r in rows if r["tracking_type"] == "UNIT" and r["stock"] > 0), None)
    if unit:
        units = client.get(f"/api/stock-monitor/products/{unit['product_id']}/units", headers=auth).json()
        assert len(units) == unit["stock"] and all(u["identifiers"] for u in units)
    assert client.get("/api/stock-monitor/products/999999/flow", headers=auth).status_code == 404
