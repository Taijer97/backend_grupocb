def test_profile_view_edit_and_password(client, auth):
    r = client.get("/api/auth/profile", headers=auth)
    assert r.status_code == 200
    p = r.json()["data"]
    assert p["username"] == "admin" and isinstance(p["access"], list)

    body = {"firstname": p["firstname"], "lastpatname": "Prueba", "lastmatname": "", "email": "perfil@test.pe",
            "phone_mobile": "987654321", "city": "Lima", "address": "Av. Siempre Viva 123"}
    r = client.put("/api/auth/profile", headers=auth, json=body)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["email"] == "perfil@test.pe" and d["phone_mobile"] == "987654321" and "Prueba" in d["fullname"]
    assert client.put("/api/auth/profile", headers=auth, json={**body, "email": "no-es-email"}).status_code == 422

    # Contraseña: exige la actual; luego se deja como estaba
    bad = client.put("/api/auth/password", headers=auth, json={"current": "mala", "new": "nueva-123"})
    assert bad.status_code == 400
    from app.database import SessionLocal
    from app.models import Employee
    from app.security import forget_auth
    me = client.get("/api/auth/me", headers=auth).json()["data"]["id"]
    with SessionLocal() as db:
        before = db.get(Employee, me).passwd
    r = client.put("/api/auth/password", headers=auth, json={"current": "test-pass", "new": "nueva-123"})
    assert r.status_code == 200
    assert client.get("/api/auth/me", headers=auth).status_code == 401  # las sesiones anteriores se cierran
    new = {"Authorization": f"Bearer {r.json()['data']['access_token']}"}
    assert client.post("/api/auth/login", json={"username": "admin", "password": "nueva-123"}).status_code == 200
    assert client.put("/api/auth/password", headers=new, json={"current": "nueva-123", "new": "test-pass"}).status_code == 200
    with SessionLocal() as db:  # la sesión «auth» la comparten las demás pruebas: vuelve a valer con el hash de antes
        db.get(Employee, me).passwd = before
        db.commit()
    forget_auth()

    # Sin sesión no se puede
    assert client.get("/api/auth/profile").status_code == 401


def test_pins_saved_per_user(client, auth):
    assert client.get("/api/auth/pins", headers=auth).json()["data"] == []
    r = client.put("/api/auth/pins", headers=auth, json={"paths": ["/creditos", "/prestamos", "/creditos"]})
    assert r.status_code == 200 and r.json()["data"] == ["/creditos", "/prestamos"]
    assert client.get("/api/auth/pins", headers=auth).json()["data"] == ["/creditos", "/prestamos"]
    assert client.put("/api/auth/pins", headers=auth, json={"paths": ["http://x"]}).status_code == 422
    assert client.put("/api/auth/pins", headers=auth, json={"paths": [f"/p{i}" for i in range(13)]}).status_code == 422
    assert client.get("/api/auth/pins").status_code == 401


def test_tour_once_per_user(client, auth):
    assert client.get("/api/auth/tour", headers=auth).json()["data"]["seen"] is False
    assert client.put("/api/auth/tour", headers=auth).json()["data"] == {"seen": True, "newcomer": False}
    assert client.put("/api/auth/tour", headers=auth).status_code == 200  # repetirlo no falla
    assert client.get("/api/auth/tour", headers=auth).json()["data"] == {"seen": True, "newcomer": False}
    assert client.get("/api/auth/tour").status_code == 401


def test_first_steps_progress(client, auth):
    assert client.get("/api/auth/steps", headers=auth).json()["data"] == {"done": [], "hidden": False}
    r = client.put("/api/auth/steps", headers=auth, json={"done": ["contrato", "por-cobrar", "contrato"], "hidden": True})
    assert r.status_code == 200 and r.json()["data"] == {"done": ["contrato", "por-cobrar"], "hidden": True}
    assert client.get("/api/auth/steps", headers=auth).json()["data"]["done"] == ["contrato", "por-cobrar"]
    assert client.put("/api/auth/steps", headers=auth, json={"done": ["<b>"]}).status_code == 422
    assert client.get("/api/auth/steps").status_code == 401
