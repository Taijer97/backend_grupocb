"""Base de datos › Docentes e Instituciones educativas."""


def _ubigeo(client, auth):
    return client.get("/api/ubigeo", params={"q": "ATALAYA"}, headers=auth).json()["data"][0]


def test_workcenter_crud(client, auth):
    ub = _ubigeo(client, auth)
    body = {"agreement_id": 1, "name": " ie  n° 64001 ", "ubigeo_id": ub["id"], "address": "jr. lima 100", "reference": ""}
    r = client.post("/api/workcenters", json=body, headers=auth)
    assert r.status_code == 201, r.text
    w = r.json()
    assert w["name"] == "IE N° 64001" and w["address"] == "JR. LIMA 100" and w["reference"] is None and w["agreement"]
    assert client.post("/api/workcenters", json=body, headers=auth).status_code == 409
    assert client.post("/api/workcenters", json={**body, "name": "OTRA", "agreement_id": 999}, headers=auth).status_code == 422
    found = client.get("/api/workcenters", params={"q": "64001"}, headers=auth).json()
    assert found["total"] == 1 and found["data"][0]["id"] == w["id"]
    r = client.put(f"/api/workcenters/{w['id']}", json={**body, "reference": "frente a la plaza"}, headers=auth)
    assert r.json()["reference"] == "FRENTE A LA PLAZA"


def test_teacher_create_validates_and_derives(client, auth):
    wc = client.get("/api/workcenters", params={"q": "64001"}, headers=auth).json()["data"][0]
    body = {"dni": "70112233", "lastpatname": "quispe", "lastmatname": " ramos ", "firstname": "maría  elena",
            "sex": "F", "workcenter_id": wc["id"], "ca_modularcode": "1070112233", "ca_income": "3500.50",
            "email": "Maria@Example.com", "cw_appointment": "docente"}
    r = client.post("/api/teachers", json=body, headers=auth)
    assert r.status_code == 201, r.text
    t = r.json()
    assert t["fullname"] == "QUISPE RAMOS MARÍA ELENA" and t["type"] == "T" and not t["is_customer"]
    assert t["agreement_id"] == wc["agreement_id"]  # tomado de la institución
    assert t["email"] == "maria@example.com" and t["cw_appointment"] == "DOCENTE" and t["credits"] == []
    assert t["add_by"]
    # únicos
    r = client.post("/api/teachers", json={**body, "ca_modularcode": None, "email": None}, headers=auth)
    assert r.status_code == 409 and "DNI" in r.json()["message"]
    r = client.post("/api/teachers", json={**body, "dni": "70112234", "email": None}, headers=auth)
    assert r.status_code == 409 and "código modular" in r.json()["message"]
    # formatos
    for bad in ({"dni": "123"}, {"dni": ""}, {"ca_modularcode": "12345"}, {"ca_appointmentcode": "1"}, {"sex": "X"}, {"email": "x@"}):
        assert client.post("/api/teachers", json={**body, "dni": "70999999", "ca_modularcode": None, "email": None, **bad},
                           headers=auth).status_code == 422, bad
    # búsqueda
    rows = client.get("/api/teachers", params={"q": "quispe maría"}, headers=auth).json()["data"]
    assert [x["id"] for x in rows] == [t["id"]]
    assert client.get("/api/teachers", params={"q": "1070112"}, headers=auth).json()["data"][0]["id"] == t["id"]
    # edición
    r = client.put(f"/api/teachers/{t['id']}", json={**body, "lastmatname": ""}, headers=auth)
    assert r.json()["fullname"] == "QUISPE MARÍA ELENA"
    # la institución ya no se puede borrar
    assert client.delete(f"/api/workcenters/{wc['id']}", headers=auth).status_code == 409
    assert client.delete(f"/api/teachers/{t['id']}", headers=auth).status_code == 204
    assert client.delete(f"/api/workcenters/{wc['id']}", headers=auth).status_code == 204


def test_teacher_with_credits(client, auth):
    rows = client.get("/api/teachers", params={"is_customer": True}, headers=auth).json()["data"]
    ana = next(r for r in rows if r["credits"] > 0)
    d = client.get(f"/api/teachers/{ana['id']}", headers=auth).json()
    assert len(d["credits"]) == ana["credits"] and all(c["number"] for c in d["credits"])
    assert client.delete(f"/api/teachers/{ana['id']}", headers=auth).status_code == 409
