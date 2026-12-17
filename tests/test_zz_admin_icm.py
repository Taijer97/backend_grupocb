"""Administración (importar datos, menú) y Comisiones e Incentivos."""
import base64
from datetime import date, timedelta


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode()


def test_import_schools_and_teachers(client, auth):
    r = client.get("/api/admin/import/docentes/format.csv", headers=auth)
    assert r.status_code == 200 and "AP. PATERNO" in r.text

    schools = "NOMBRE;ID CONVENIO;ID DISTRITO;DIRECCIÓN;REFERENCIA\nIE 99001 PRUEBA;1;250101;JR. UNO 1;\nIE MALA;999;250101;;\n"
    body = {"filename": "ie.csv", "content_b64": _b64(schools)}
    prev = client.post("/api/admin/import/instituciones/preview", headers=auth, json=body).json()
    assert prev["create"] == 1 and prev["errors"] == 1 and not prev["applied"]
    done = client.post("/api/admin/import/instituciones", headers=auth, json=body).json()
    assert done["applied"] and done["create"] == 1
    again = client.post("/api/admin/import/instituciones/preview", headers=auth, json=body).json()
    assert again["update"] == 1  # ya existe: se actualiza, no se duplica

    teachers = ("DNI,AP. PATERNO,AP. MATERNO,NOMBRES,SEXO,F. NAC,CENTRO DE TRABAJO,ID CONVENIO,ID DISTRITO,LIQUIDEZ (S/.)\n"
                "77665544,ROJAS,DIAZ,ANA MARIA,F,15/03/1985,IE 99001 PRUEBA,1,250101,850.50\n"
                "123,MAL,DNI,X,M,,,1,,\n")
    body = {"filename": "doc.csv", "content_b64": _b64(teachers)}
    prev = client.post("/api/admin/import/docentes/preview", headers=auth, json=body).json()
    assert prev["create"] == 1 and prev["errors"] == 1, prev
    client.post("/api/admin/import/docentes", headers=auth, json=body)
    found = client.get("/api/teachers", headers=auth, params={"q": "77665544"}).json()
    assert found["total"] == 1 and found["data"][0]["workcenter"]

    bad = client.post("/api/admin/import/docentes/preview", headers=auth, json={"filename": "x.pdf", "content_b64": _b64("x")})
    assert bad.status_code == 422


def test_menu_config(client, auth):
    r = client.put("/api/admin/menu", headers=auth, json={"hidden": ["/compras/proveedores", "x"], "labels": {"/creditos": "Mis créditos"}})
    assert r.status_code == 200 and r.json()["hidden"] == ["/compras/proveedores"]
    assert client.get("/api/menu-config", headers=auth).json()["labels"]["/creditos"] == "Mis créditos"
    client.put("/api/admin/menu", headers=auth, json={})


def test_commission_statement(client, auth):
    workers = client.get("/api/icm/workers", headers=auth).json()
    assert workers
    wid = workers[0]["id"]
    rules = client.put("/api/icm/rules", headers=auth, json={"rules": [
        {"agreement_id": None, "rate_percent": "3", "valid_from": "2000-01-01"},
        {"agreement_id": 1, "rate_percent": "5", "valid_from": "2000-01-01"},
    ]}).json()
    assert len(rules) == 2
    params = {"startDate": "2000-01-01", "endDate": date.today().isoformat()}
    params["startDate"] = (date.today() - timedelta(days=395)).isoformat()
    st = client.get(f"/api/icm/workers/{wid}/statement", headers=auth, params=params).json()
    assert st["items"]
    for i in st["items"]:
        assert float(i["commissionable"]) == round(float(i["transaction_amount"]) - float(i["non_commissionable"]), 2)
        rate = 0.05 if i["agreement"] == "CP" else 0.03
        assert abs(float(i["commission"]) - round(float(i["commissionable"]) * rate, 2)) < 0.011
    assert abs(float(st["total_commission"]) - sum(float(i["commission"]) for i in st["items"])) < 0.02
    x = client.get(f"/api/icm/workers/{wid}/statement.xlsx", headers=auth, params=params)
    assert x.status_code == 200 and x.content[:2] == b"PK"
    summ = client.get("/api/icm/summary", headers=auth, params=params).json()
    assert any(s["worker_id"] == wid for s in summ)
    assert client.get(f"/api/icm/workers/{wid}/statement", headers=auth,
                      params={"startDate": "2026-12-10", "endDate": "2026-01-01"}).status_code == 422


def test_occasions(client, auth):
    from datetime import date

    from app.routers.occasions import OccasionsConfig, _out

    cfg = OccasionsConfig()
    assert _out(cfg, date(2026, 12, 17)).active.key == "navidad"
    assert _out(cfg, date(2026, 12, 31)).active.key == "anio_nuevo"  # coincide con Navidad: gana la más específica
    a = _out(cfg, date(2027, 1, 2)).active
    assert a.key == "anio_nuevo" and a.start == date(2026, 12, 30) and a.end == date(2027, 1, 3)
    assert _out(cfg, date(2027, 5, 9)).active.key == "dia_madre"  # 2.º domingo de mayo de 2027
    assert _out(cfg, date(2027, 3, 10)).active is None
    assert _out(OccasionsConfig(enabled=False), date(2026, 12, 17)).active is None

    body = cfg.model_dump()
    body["items"] = [i for i in body["items"] if i["key"] != "patrias"]  # no se puede borrar una de fábrica
    body["items"][0]["mode"] = "off"
    body["items"].append({"key": "aniv", "name": "Aniversario", "theme": "fiesta", "start": "03-10", "end": "03-10", "mode": "on", "custom": True})
    r = client.put("/api/admin/occasions", headers=auth, json=body)
    assert r.status_code == 200
    d = client.get("/api/occasions", headers=auth).json()
    assert d["active"]["key"] == "aniv" and any(i["key"] == "patrias" for i in d["items"])
    assert client.put("/api/admin/occasions", headers=auth, json={"items": [{"key": "x", "name": "X", "start": "13-01", "end": "01-01"}]}).status_code == 422
    client.put("/api/admin/occasions", headers=auth, json={})
