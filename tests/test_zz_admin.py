"""Administración: usuarios, accesos, roles, permisos aplicados a la API, convenios y eliminados."""

VENDOR = {"firstname": "Lucía", "lastpatname": "Ramos", "lastmatname": "Soto", "nickname": "lramos",
          "email": "lramos@example.test", "idn": "44556677", "password": "clave-vendedor", "active": True}


def _login(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.json()
    return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}, r.json()["data"]["user"]


def test_admin_me_has_full_permissions(client, auth):
    me = client.get("/api/auth/me", headers=auth).json()["data"]
    assert me["permissions"]["is_admin"] is True and me["permissions"]["roles"] == ["Administrador"]


def test_summary_and_roles(client, auth):
    s = client.get("/api/admin/summary", headers=auth).json()["data"]
    assert s["users_active"] >= 1 and {r["name"] for r in s["roles"]} >= {"Administrador", "Vendedor de campo"}
    roles = client.get("/api/admin/roles", headers=auth).json()["data"]
    assert [r["name"] for r in roles if r["is_admin"]] == ["Administrador", "Desarrollador"]


def test_vendor_permissions_are_enforced(client, auth):
    r = client.post("/api/admin/users", headers=auth, json=VENDOR)
    assert r.status_code == 201, r.json()
    uid = r.json()["data"]["id"]
    assert r.json()["data"]["fullname"] == "LUCÍA RAMOS SOTO"
    assert client.post("/api/admin/users", headers=auth, json=VENDOR).status_code == 409  # email repetido

    # Sin rol: inicia sesión pero no puede registrar contratos
    vh, vu = _login(client, "lramos", "clave-vendedor")
    assert vu["permissions"] == {"is_admin": False, "is_dev": False, "roles": [], "screens": {}}
    r = client.post("/api/contracts", headers=vh, json={})
    assert r.status_code == 403 and "Reg. Contrato" in r.json()["message"]

    # Con el rol Vendedor de campo en la tienda 1
    r = client.put(f"/api/admin/users/{uid}/access", headers=auth,
                   json=[{"store_id": 1, "profile_id": 5, "is_default": True, "active": True}])
    assert r.status_code == 200 and r.json()["data"]["roles"] == ["Vendedor de campo"]
    vu = client.get("/api/auth/me", headers=vh).json()["data"]
    assert vu["permissions"]["screens"]["33"] == ["add", "view"]
    assert client.post("/api/contracts", headers=vh, json={}).status_code == 422  # pasa el permiso; falla la validación
    r = client.post("/api/products", headers=vh, json={})
    assert r.status_code == 403 and "Productos" in r.json()["message"]
    assert client.get("/api/admin/users", headers=vh).status_code == 403
    assert client.get("/api/products", headers=vh).status_code == 200  # consultas de referencia, abiertas

    # Darle permiso de agregar productos desde la matriz del rol
    perms = client.get("/api/admin/roles/5/permissions", headers=auth).json()["data"]
    perms.append({"ui_id": 5, "view": True, "add": True, "edit": False, "delete": False})
    r = client.put("/api/admin/roles/5/permissions", headers=auth, json=perms)
    assert r.status_code == 200, r.json()
    assert client.post("/api/products", headers=vh, json={}).status_code == 422
    assert client.delete("/api/products/1", headers=vh).status_code == 403

    # Contraseña nueva
    assert client.put(f"/api/admin/users/{uid}/password", headers=auth, json={"password": "otra-clave"}).status_code == 200
    _login(client, "lramos", "otra-clave")

    # Desactivado: ya no entra
    body = {k: v for k, v in VENDOR.items() if k != "password"} | {"active": False}
    assert client.put(f"/api/admin/users/{uid}", headers=auth, json=body).status_code == 200
    assert client.get("/api/auth/me", headers=vh).status_code == 401


def test_admin_safeguards(client, auth):
    me = client.get("/api/auth/me", headers=auth).json()["data"]
    detail = client.get(f"/api/admin/users/{me['id']}", headers=auth).json()["data"]
    body = {k: detail[k] for k in ("firstname", "lastpatname", "lastmatname", "nickname", "email", "idn", "city", "address")}
    r = client.put(f"/api/admin/users/{me['id']}", headers=auth, json=body | {"active": False})
    assert r.status_code == 422 and "propio" in r.json()["message"]
    r = client.put(f"/api/admin/users/{me['id']}/access", headers=auth,
                   json=[{"store_id": 1, "profile_id": 5, "is_default": True, "active": True}])
    assert r.status_code == 422 and "administrador" in r.json()["message"].lower()
    assert client.put("/api/admin/roles/1/permissions", headers=auth, json=[]).status_code == 422
    assert client.delete("/api/admin/roles/1", headers=auth).status_code == 422
    assert client.delete("/api/admin/roles/5", headers=auth).status_code == 409  # asignado


def test_role_create_copy_rename_delete(client, auth):
    r = client.post("/api/admin/roles?copy_from=5", headers=auth, json={"name": "Cajero"})
    assert r.status_code == 201, r.json()
    rid = r.json()["data"]["id"]
    copied = client.get(f"/api/admin/roles/{rid}/permissions", headers=auth).json()["data"]
    assert any(p["ui_id"] == 33 and p["add"] for p in copied)
    assert client.post("/api/admin/roles", headers=auth, json={"name": "cajero"}).status_code == 409
    assert client.put(f"/api/admin/roles/{rid}", headers=auth, json={"name": "Caja"}).json()["data"]["name"] == "Caja"
    assert client.delete(f"/api/admin/roles/{rid}", headers=auth).status_code == 200
    screens = client.get("/api/admin/screens", headers=auth).json()["data"]
    assert any(s["id"] == 33 and s["parent_id"] == 12 for s in screens)


def test_agreements_and_deleted(client, auth):
    r = client.post("/api/admin/agreements", headers=auth, json={"name": "UGEL Purús", "shortname": "ugelpu"})
    assert r.status_code == 201, r.json()
    a = r.json()["data"]
    assert a["shortname"] == "UGELPU" and a["incomplete"] is True
    r = client.put(f"/api/admin/agreements/{a['id']}", headers=auth,
                   json={"name": "UGEL Purús", "shortname": "UGELPU", "companycode": "123", "discountcode": "4567"})
    assert r.json()["data"]["incomplete"] is False
    rows = client.get("/api/admin/agreements", headers=auth).json()["data"]
    assert any(x["shortname"] == "UGELPU" for x in rows)
    d = client.get("/api/admin/deleted", headers=auth)
    assert d.status_code == 200 and d.json()["total"] == len(d.json()["data"])
