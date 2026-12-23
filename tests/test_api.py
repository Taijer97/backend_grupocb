def test_requires_auth(client):
    r = client.get("/api/products")
    assert r.status_code == 401
    assert r.json()["success"] is False


def test_login_wrong_password(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "mala"})
    assert r.status_code == 401


def test_me(client, auth):
    r = client.get("/api/auth/me", headers=auth)
    assert r.json()["data"]["username"] == "admin"


def test_list_and_search_products(client, auth):
    r = client.get("/api/products?take=3", headers=auth).json()
    assert r["success"] and r["total"] == 9 and len(r["data"]) == 3
    r = client.get("/api/products?q=oster", headers=auth).json()
    assert r["total"] == 2
    assert all(p["manufacturer_name"] == "Oster" for p in r["data"])


def _root(client, auth):
    tree = client.get("/api/categories/tree", headers=auth).json()["data"]
    assert [n["name"] for n in tree] == ["Inicio"]  # raíz única con id_parent = 0
    return tree[0]


def test_category_tree(client, auth):
    root = _root(client, auth)
    assert root["parent_id"] is None
    hogar = next(n for n in root["children"] if n["name"] == "Línea hogar")
    assert {c["name"] for c in hogar["children"]} == {"Electrodomésticos", "Menaje"}


def test_category_cycle_rejected(client, auth):
    root = _root(client, auth)
    r = client.put(
        f"/api/categories/{root['id']}",
        headers=auth,
        json={"name": root["name"], "parent_id": root["children"][0]["id"]},
    )
    assert r.status_code == 422


def test_product_crud(client, auth):
    cat = client.get("/api/categories", headers=auth).json()["data"][-1]
    man = client.get("/api/manufacturers", headers=auth).json()["data"][0]
    body = {"code": "TST-001", "name": "Producto de prueba", "category_id": cat["id"], "manufacturer_id": man["id"]}
    r = client.post("/api/products", headers=auth, json=body)
    assert r.status_code == 201
    pid = r.json()["data"]["id"]

    assert client.post("/api/products", headers=auth, json=body).status_code == 409  # código duplicado
    assert client.post("/api/products", headers=auth, json={**body, "code": ""}).status_code == 422
    assert client.post("/api/products", headers=auth, json={"code": "X", "name": "x"}).status_code == 422  # faltan FKs

    r = client.put(f"/api/products/{pid}", headers=auth, json={**body, "name": "Editado"})
    assert r.json()["data"]["name"] == "Editado"

    assert client.delete(f"/api/products/{pid}", headers=auth).status_code == 200
    assert client.get(f"/api/products/{pid}", headers=auth).status_code == 404


def test_cannot_delete_used_manufacturer(client, auth):
    mans = client.get("/api/manufacturers?q=Samsung", headers=auth).json()["data"]
    assert client.delete(f"/api/manufacturers/{mans[0]['id']}", headers=auth).status_code == 409


def test_deleted_code_can_be_reused(client, auth):
    cat = client.get("/api/categories", headers=auth).json()["data"][-1]
    man = client.get("/api/manufacturers", headers=auth).json()["data"][0]
    body = {"code": "TST-001", "name": "Reutiliza código borrado", "category_id": cat["id"], "manufacturer_id": man["id"]}
    assert client.post("/api/products", headers=auth, json=body).status_code == 201


def test_legacy_md5_hash():
    import hashlib

    from app.security import hash_password, verify_password

    assert hash_password("clave").startswith("scrypt$") and hash_password("clave") != hash_password("clave")  # sal propia
    assert verify_password("clave", hashlib.md5(b"sal-de-pruebaclave").hexdigest().upper())
    assert not verify_password("otra", hash_password("clave"))
