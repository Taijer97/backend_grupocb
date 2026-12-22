"""Contraseña provisional: el administrador la pone y el usuario debe cambiarla al entrar."""

import json
from datetime import datetime, timedelta

USER = {"firstname": "Rosa", "lastpatname": "Temporal", "lastmatname": "", "nickname": "rtemporal",
        "email": "rtemporal@example.test", "idn": "41234567", "password": "clave-inicial", "active": True}


def _uid(client, auth):
    r = client.post("/api/admin/users", headers=auth, json=USER)
    assert r.status_code in (200, 201), r.text
    return r.json()["data"]["id"]


def test_temporary_password_flow(client, auth):
    uid = _uid(client, auth)
    r = client.put(f"/api/admin/users/{uid}/password", headers=auth, json={"password": "Prov-4821", "temporary": True})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["temporary"] and r.json()["data"]["expires"]
    assert client.get(f"/api/admin/users/{uid}", headers=auth).json()["data"]["temp_password"]["expires"]

    # La anterior ya no sirve; con la provisional entra, pero solo para cambiarla
    assert client.post("/api/auth/login", json={"username": "rtemporal", "password": "clave-inicial"}).status_code == 401
    r = client.post("/api/auth/login", json={"username": "rtemporal", "password": "Prov-4821"})
    assert r.status_code == 200 and r.json()["data"]["user"]["must_change_password"] is True
    tmp = {"Authorization": f"Bearer {r.json()['data']['access_token']}"}
    me = client.get("/api/auth/me", headers=tmp)
    assert me.status_code == 200 and me.json()["data"]["must_change_password"] is True
    assert client.get("/api/expenses", headers=tmp).status_code == 403
    assert client.get("/api/auth/profile", headers=tmp).status_code == 403

    # No puede repetir la provisional; no se le pide la actual
    assert client.put("/api/auth/password", headers=tmp, json={"new": "Prov-4821"}).status_code == 400
    r = client.put("/api/auth/password", headers=tmp, json={"new": "mi-clave-nueva"})
    assert r.status_code == 200, r.text
    ok = {"Authorization": f"Bearer {r.json()['data']['access_token']}"}
    assert client.get("/api/auth/me", headers=ok).json()["data"]["must_change_password"] is False
    assert client.get(f"/api/admin/users/{uid}", headers=auth).json()["data"]["temp_password"] is None

    # Ya entra normal, y una sesión normal sí exige la contraseña actual
    r = client.post("/api/auth/login", json={"username": "rtemporal", "password": "mi-clave-nueva"})
    assert r.status_code == 200 and r.json()["data"]["user"]["must_change_password"] is False
    assert client.put("/api/auth/password", headers=ok, json={"new": "otra-clave-1"}).status_code == 400


def test_temporary_password_expires_and_rules(client, auth):
    from app.database import SessionLocal
    from app.models import UserPreference

    uid = client.get("/api/admin/users", headers=auth, params={"q": "rtemporal"}).json()["data"][0]["id"]
    assert client.put(f"/api/admin/users/{uid}/password", headers=auth, json={"password": "Prov-9999", "temporary": True}).status_code == 200
    with SessionLocal() as db:
        p = db.get(UserPreference, (uid, "pwd_temp"))
        v = json.loads(p.value_json)
        v["expires"] = (datetime.now() - timedelta(minutes=1)).isoformat(timespec="seconds")
        p.value_json = json.dumps(v)
        db.commit()
    r = client.post("/api/auth/login", json={"username": "rtemporal", "password": "Prov-9999"})
    assert r.status_code == 403 and "venció" in r.json()["message"]

    # Una contraseña normal (no provisional) quita la marca
    assert client.put(f"/api/admin/users/{uid}/password", headers=auth, json={"password": "clave-fija"}).status_code == 200
    r = client.post("/api/auth/login", json={"username": "rtemporal", "password": "clave-fija"})
    assert r.status_code == 200 and r.json()["data"]["user"]["must_change_password"] is False

    # El administrador no se pone una provisional a sí mismo
    me = client.get("/api/auth/me", headers=auth).json()["data"]["id"]
    assert client.put(f"/api/admin/users/{me}/password", headers=auth, json={"password": "x-123456", "temporary": True}).status_code == 400
