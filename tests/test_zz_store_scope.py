"""Tienda designada: un usuario sin rol de administración solo ve stock, ventas y créditos de su tienda."""
from sqlalchemy import select

from app.database import SessionLocal
from app.models import Access, Employee, Store
from app.security import hash_password


def _seller(client):
    with SessionLocal() as db:
        if db.get(Store, 2) is None:
            db.add(Store(id=2, id_ubigeo=2, name="TIENDA CB - PUCALLPA", active=True))
        e = db.scalar(select(Employee).where(Employee.nickname == "vende2"))
        if e is None:
            e = Employee(firstname="Vende", lastpatname="Dos", nickname="vende2", email="vende2@test.pe",
                         passwd=hash_password("clave-123"), active=True)
            db.add(e)
            db.flush()
            db.add_all([Access(employee_id=e.id, store_id=1, profile_id=5, is_default=True, active=True),
                        Access(employee_id=e.id, store_id=2, profile_id=5, is_default=False, active=True)])
        db.commit()
    r = client.post("/api/auth/login", json={"username": "vende2", "password": "clave-123"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}


def test_designated_store_limits_what_a_seller_sees(client, auth):
    me = _seller(client)
    info = client.get("/api/auth/store", headers=me).json()["data"]
    assert info["can_all"] is False and info["active"] == 1 and {s["id"] for s in info["stores"]} == {1, 2}

    # Créditos > Créditos muestra todas las sedes, aunque trabaje en una tienda
    admin_all = client.get("/api/credits", headers=auth).json()["total"]
    assert admin_all > 0
    assert client.get("/api/credits", headers=me).json()["total"] == admin_all
    credit_id = client.get("/api/credits", headers=me).json()["data"][0]["id"]
    assert client.get(f"/api/credits/{credit_id}", headers=me).status_code == 200
    # el selector de tienda de las ventas sigue limitado; el filtro de créditos ofrece todas
    assert [s["id"] for s in client.get("/api/stores", headers=me).json()["data"]] == [1]
    assert {s["id"] for s in client.get("/api/stores", headers=me, params={"all": "true"}).json()["data"]} >= {1, 2}

    # cambia a su otra tienda: los créditos se siguen viendo; el stock de la tienda 1 no
    assert client.put("/api/auth/store", headers=me, json={"store_id": 2}).json()["data"]["active"] == 2
    assert client.get("/api/credits", headers=me).json()["total"] == admin_all
    assert client.get(f"/api/credits/{credit_id}", headers=me).status_code == 200
    assert all(r["location_name"] != "TIENDA CB - ATALAYA" for r in client.get("/api/stock", headers=me).json()["data"])

    # no puede ver todas ni elegir una tienda que no tiene
    assert client.put("/api/auth/store", headers=me, json={"store_id": None}).status_code == 403
    assert client.put("/api/auth/store", headers=me, json={"store_id": 99}).status_code == 403
    client.put("/api/auth/store", headers=me, json={"store_id": 1})


def test_admin_sees_all_stores_by_default(client, auth):
    info = client.get("/api/auth/store", headers=auth).json()["data"]
    assert info["can_all"] is True and info["active"] is None
    assert client.put("/api/auth/store", headers=auth, json={"store_id": 1}).json()["data"]["active"] == 1
    assert client.put("/api/auth/store", headers=auth, json={"store_id": None}).json()["data"]["active"] is None


def test_stock_search_by_serial(client, auth):
    units = client.get("/api/stock-monitor/products/4/units", headers=auth).json()
    imei = next(v for u in units for v in (u.get("identifiers") or {}).values() if v) if units and isinstance(units[0].get("identifiers"), dict) else None
    if imei is None:
        imei = "356000000000011"
    r = client.get("/api/stock", headers=auth, params={"serial": imei[-6:]}).json()
    assert r["total"] >= 1 and any(imei in row["serials"] for row in r["data"])
    assert client.get("/api/stock", headers=auth, params={"serial": "zzz-no-existe"}).json()["total"] == 0


def test_transfers_filter_by_origin_and_destination(client, auth):
    all_ = client.get("/api/transfers", headers=auth, params={"take": 200}).json()
    assert all_["total"] >= 1
    t = all_["data"][0]
    assert t["items"] >= 1 and t["units"] >= 1
    by_from = client.get("/api/transfers", headers=auth, params={"from_location_id": t["from_location_id"], "take": 200}).json()["data"]
    assert by_from and all(x["from_location_id"] == t["from_location_id"] for x in by_from)
    by_to = client.get("/api/transfers", headers=auth, params={"to_location_id": t["to_location_id"], "take": 200}).json()["data"]
    assert by_to and all(x["to_location_id"] == t["to_location_id"] for x in by_to)
    swapped = client.get("/api/transfers", headers=auth, params={"from_location_id": t["to_location_id"], "to_location_id": t["to_location_id"]}).json()
    assert swapped["total"] == 0


def test_sales_analysis_ignores_the_chosen_store(client, auth):
    q = {"date_from": "2000-01-01", "date_to": "2099-12-31"}

    def get(who, **extra):
        r = client.get("/api/analytics/sales", headers=who, params={**q, **extra})
        assert r.status_code == 200, r.text
        return r.json()["data"]

    whole = get(auth)
    client.put("/api/auth/store", headers=auth, json={"store_id": 2})
    try:
        assert get(auth) == whole
        assert get(auth, store_id=1)["kpis"]["count"] == next(s["count"] for s in whole["by_store"] if s["id"] == 1)
    finally:
        client.put("/api/auth/store", headers=auth, json={"store_id": None})

    # quien no ve todas: suma sus tiendas asignadas, trabaje en la que trabaje, y nunca las demás
    me = _seller(client)
    mine = sum(s["count"] for s in whole["by_store"] if s["id"] in (1, 2))
    for store in (2, 1):
        client.put("/api/auth/store", headers=me, json={"store_id": store})
        assert get(me)["kpis"]["count"] == mine
    with SessionLocal() as db:
        a = db.scalar(select(Access).join(Employee, Employee.id == Access.employee_id).where(Employee.nickname == "vende2", Access.store_id == 1))
        aid = a.id
        a.active = False
        db.commit()
    try:
        assert 1 not in {s["id"] for s in get(me)["by_store"]} and get(me, store_id=1)["kpis"]["count"] == 0
    finally:
        with SessionLocal() as db:
            db.get(Access, aid).active = True
            db.commit()
