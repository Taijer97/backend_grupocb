"""Stock › Almacenes y Tiendas."""


def test_warehouse_crud_keeps_location_in_sync(client, auth):
    r = client.post("/api/locations/warehouses", json={"name": "  ALMACEN   PRUEBA "}, headers=auth)
    assert r.status_code == 201, r.text
    w = r.json()
    assert w["name"] == "ALMACEN PRUEBA" and w["active"] and w["location_id"] and w["units"] == 0
    locs = {l["id"]: l for l in client.get("/api/locations", headers=auth).json()["data"]}
    assert locs[w["location_id"]]["name"] == "ALMACEN PRUEBA" and locs[w["location_id"]]["type_code"] == "WAREHOUSE"

    assert client.post("/api/locations/warehouses", json={"name": "ALMACEN PRUEBA"}, headers=auth).status_code == 409
    r = client.put(f"/api/locations/warehouses/{w['id']}", json={"name": "ALMACEN PRUEBA 2", "active": False}, headers=auth)
    assert r.status_code == 200 and r.json()["location_id"] == w["location_id"] and not r.json()["active"]
    locs = {l["id"] for l in client.get("/api/locations", headers=auth).json()["data"]}
    assert w["location_id"] not in locs  # inactiva: ya no se ofrece para mover stock
    assert client.put("/api/locations/warehouses/99999", json={"name": "X X"}, headers=auth).status_code == 404


def test_cannot_deactivate_location_with_stock(client, auth):
    rows = client.get("/api/locations/warehouses", headers=auth).json()["data"]
    full = next(w for w in rows if w["units"] > 0)
    assert full["products"] > 0
    r = client.put(f"/api/locations/warehouses/{full['id']}", json={"name": full["name"], "active": False}, headers=auth)
    assert r.status_code == 409 and "existencia" in r.json()["message"]


def test_store_crud(client, auth):
    ubigeo = client.get("/api/ubigeo", params={"q": "ATALAYA"}, headers=auth).json()["data"][0]
    body = {"name": "TIENDA PRUEBA", "ubigeo_id": ubigeo["id"], "address": "Jr. Prueba 123", "phone": "061-000000"}
    r = client.post("/api/locations/stores", json=body, headers=auth)
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["city"] == ubigeo["district"] and s["ubigeo"]["id"] == ubigeo["id"] and s["location_id"] and s["establishments"] == []
    assert client.post("/api/locations/stores", json=body, headers=auth).status_code == 409
    assert client.post("/api/locations/stores", json={**body, "name": "OTRA", "ubigeo_id": 999999}, headers=auth).status_code == 422
    r = client.put(f"/api/locations/stores/{s['id']}", json={**body, "city": "ATALAYA CENTRO"}, headers=auth)
    assert r.json()["city"] == "ATALAYA CENTRO"
    listed = client.get("/api/locations/stores", params={"q": "PRUEBA"}, headers=auth).json()["data"]
    assert [x["id"] for x in listed] == [s["id"]]
