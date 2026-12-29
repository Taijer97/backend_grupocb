"""Evaluación crediticia: reglas de liquidez de la boleta MINEDU y lectura por QR (API simulada)."""

import json
from datetime import date
from decimal import Decimal

from app.services import boleta as B

BOLETA = {
    "periodo": "NOVIEMBRE 2026", "dni": "44556677", "ugel": "UGEL CORONEL PORTILLO", "apellidos": "PEREZ", "nombres": "ANA",
    "situacion": "ACTIVO", "numero_cuenta": "00-123-456789",
    "ingresos": [
        {"concepto": "Rem. Integra", "monto": 3000},
        {"concepto": "Bonif. Especial", "monto": 500},
        {"concepto": "Aguinaldo", "monto": 300},
    ],
    "descuentos": [
        {"concepto": "AFP Integra", "monto": 400},
        {"concepto": "Derrama Magisterial", "monto": 100},
        {"concepto": "Caja Huancayo prestamo", "monto": 150},
        {"concepto": "Banco Pichincha", "monto": 200},
        {"concepto": "MULTIPLESCB", "monto": 250},
        {"concepto": "Financiera X", "monto": 80},
    ],
    "total_ingresos": 3800, "total_descuentos": 1180,
}


def test_priority_rules():
    ev = B.evaluate(BOLETA)
    assert ev.excluded_income == Decimal("800.00")  # bonificación + aguinaldo
    assert ev.valid_income == Decimal("3000.00")
    assert ev.legal_discounts == Decimal("650.00")  # AFP, Derrama, Caja
    assert ev.base_capacity == Decimal("1175.00")  # 50 % de 2350
    assert ev.prior_discounts == Decimal("200.00")  # Banco, antes del CB
    assert ev.ignored_discounts == Decimal("80.00")  # después del CB
    assert ev.capacity == Decimal("975.00") and ev.cb_discount == Decimal("250.00")
    assert ev.available == Decimal("725.00") and B.status_of(ev) == "APROBADO"

    ev2 = B.evaluate(BOLETA, subtract_ignored=True)
    assert ev2.capacity == Decimal("895.00")

    normal = B.evaluate(BOLETA, priority_mode=False)  # 50 % de 3800 − (1180 − 250)
    assert normal.capacity == Decimal("970.00") and normal.available == Decimal("720.00")


def test_status_and_age():
    tight = {**BOLETA, "descuentos": [{"concepto": "Banco", "monto": 1100}, {"concepto": "COOPMULT", "monto": 200}]}
    ev = B.evaluate(tight)  # capacidad 1500 − 1100 = 400 ≥ 0, menos CB 200 → 200
    assert B.status_of(ev) == "APROBADO"
    tighter = {**BOLETA, "descuentos": [{"concepto": "Banco", "monto": 1400}, {"concepto": "MULTIPLES CB", "monto": 200}]}
    assert B.status_of(B.evaluate(tighter)) == "REDUCIR"  # capacidad 100 < CB 200
    none = {**BOLETA, "descuentos": [{"concepto": "Banco", "monto": 1600}]}
    assert B.status_of(B.evaluate(none)) == "SIN_LIQUIDEZ"

    assert B.period_age_months("NOVIEMBRE 2026", date(2026, 12, 18)) == 1
    assert B.period_age_months("SETIEMBRE-2026", date(2026, 12, 18)) == 3
    assert B.period_age_months("raro", date(2026, 12, 18)) is None
    assert "numero_cuenta" not in B.clean_boleta(BOLETA)


def test_customer_preview_and_save(client, auth):
    r = client.get("/api/credit-eval/customer", headers=auth, params={"dni": "44556677"})
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["customer"] and d["customer"]["name"]
    assert client.get("/api/credit-eval/customer", headers=auth, params={"dni": "123"}).status_code == 422

    body = {"dni": "44556677", "boleta": BOLETA}
    default = client.post("/api/credit-eval/preview", headers=auth, json=body).json()["data"]
    assert default["subtract_ignored"] is True and Decimal(default["capacity"]) == Decimal("895.00")  # resta también los posteriores
    body["subtract_ignored"] = False
    p = client.post("/api/credit-eval/preview", headers=auth, json=body)
    assert p.status_code == 200, p.text
    res = p.json()["data"]
    assert Decimal(res["capacity"]) == Decimal("975.00")
    assert res["status"] == ("APROBADO" if Decimal(res["available"]) > 0 else "REDUCIR")  # depende de sus contratos aquí
    assert res["checks"]["dni_match"] is True
    # Lo comprometido es el descuento CB de la boleta o la cuota registrada aquí, la mayor
    quota = Decimal(res["system_quota"])
    assert Decimal(res["committed"]) == max(Decimal("250.00"), quota)
    assert Decimal(res["available"]) == Decimal("975.00") - max(Decimal("250.00"), quota)
    assert client.post("/api/credit-eval/preview", headers=auth, json={**body, "dni": "11112222"}).json()["data"]["checks"]["dni_match"] is False

    s = client.post("/api/credit-evaluations", headers=auth, json={**body, "note": "Pide ampliación"})
    assert s.status_code == 201, s.text
    eid = s.json()["data"]["id"]
    one = client.get(f"/api/credit-evaluations/{eid}", headers=auth).json()["data"]
    assert one["note"] == "Pide ampliación" and "numero_cuenta" not in one["boleta"]
    hist = client.get("/api/credit-eval/customer", headers=auth, params={"dni": "44556677"}).json()["data"]["history"]
    assert hist[0]["id"] == eid
    assert client.get("/api/credit-eval/customer", params={"dni": "44556677"}).status_code == 401


def test_boleta_read_with_manual_captcha(client, auth, monkeypatch):
    from app.config import get_settings

    calls = []

    def fake_call(method, path, body=None, timeout=60):
        calls.append((method, path, body))
        if path == "iniciar":
            return json.dumps({"sesion_id": "s1", "captcha_img_base64": "R0lG", "expira_en_seg": 300}).encode(), "application/json"
        if path == "validar" and body["captcha"] == "MAL":
            return json.dumps({"success": False, "error": "Captcha incorrecto", "nuevo_captcha_img_base64": "R0lH"}).encode(), "application/json"
        if path == "validar":
            return json.dumps({"success": True, "pdf": "JVBER", "datos": BOLETA}).encode(), "application/json"
        return b"GIF89a", "image/gif"

    monkeypatch.setattr(B, "_call", fake_call)
    r = client.post("/api/credit-eval/boleta/start", headers=auth, json={"url": "https://boletas.minedu.gob.pe/x?c=1"})
    assert r.status_code == 200 and r.json()["data"]["session_id"] == "s1"
    assert client.post("/api/credit-eval/boleta/start", headers=auth, json={"url": "javascript:alert(1)"}).status_code == 422

    bad = client.post("/api/credit-eval/boleta/validate", headers=auth, json={"session_id": "s1", "captcha": "mal"}).json()["data"]
    assert bad["ok"] is False and bad["captcha"] == "R0lH"
    ok = client.post("/api/credit-eval/boleta/validate", headers=auth, json={"session_id": "s1", "captcha": "abcd"}).json()["data"]
    assert ok["ok"] and ok["datos"]["dni"] == "44556677" and "numero_cuenta" not in ok["datos"]
    assert client.post("/api/credit-eval/boleta/captcha", headers=auth, json={"session_id": "s1"}).json()["data"]["captcha"]
    assert [c[1] for c in calls] == ["iniciar", "validar", "validar", "captcha/s1"]

    # Sin token configurado, el error es claro (502 con mensaje)
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "boleta_api_token", "")
    r = client.post("/api/credit-eval/boleta/start", headers=auth, json={"url": "https://boletas.minedu.gob.pe/x"})
    assert r.status_code == 502 and "BOLETA_API_TOKEN" in r.json()["message"]


def test_api_retries_dropped_connections(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "boleta_api_token", "t")
    monkeypatch.setattr(B.time, "sleep", lambda s: None)
    n = {"calls": 0}

    def flaky(method, path, body, timeout):
        n["calls"] += 1
        if n["calls"] < 3:
            raise B._Dropped("conexión cortada")
        return b'{"ok": 1}', "application/json"

    monkeypatch.setattr(B, "_call_once", flaky)
    assert B._call("POST", "iniciar", {})[0] == b'{"ok": 1}' and n["calls"] == 3

    n["calls"] = -10  # siempre falla
    try:
        B._call("POST", "iniciar", {})
        raise AssertionError("debió fallar")
    except B.BoletaApiError as e:
        assert "Vuelve a intentar" in str(e)


def test_saved_evaluation_does_not_change_when_reopened(client, auth):
    from app.database import SessionLocal
    from app.models import CreditEvaluation

    s = client.post("/api/credit-evaluations", headers=auth, json={"dni": "44556677", "boleta": BOLETA})
    eid = s.json()["data"]["id"]
    with SessionLocal() as db:  # como si se hubiera guardado cuando su cuota aquí era otra
        r = db.get(CreditEvaluation, eid)
        r.system_quota, r.available, r.status = Decimal("900.00"), Decimal("75.00"), "APROBADO"
        r.add_time = r.add_time.replace(year=2026, month=12, day=5)
        db.commit()
    res = client.get(f"/api/credit-evaluations/{eid}", headers=auth).json()["data"]["result"]
    assert Decimal(res["system_quota"]) == Decimal("900") == Decimal(res["committed"]) and res["committed_source"] == "sistema"
    assert Decimal(res["available"]) == Decimal("75") and res["status"] == "APROBADO" and res["checks"]["age_months"] == 1


def test_cannot_save_with_another_persons_payslip(client, auth):
    r = client.post("/api/credit-evaluations", headers=auth, json={"dni": "11112222", "boleta": BOLETA})
    assert r.status_code == 422 and "44556677" in r.json()["message"]
    # escrita a mano también se guarda, y queda marcada
    s = client.post("/api/credit-evaluations", headers=auth, json={"dni": "44556677", "boleta": {**BOLETA, "origen": "manual"}})
    assert s.status_code == 201
    assert client.get(f"/api/credit-evaluations/{s.json()['data']['id']}", headers=auth).json()["data"]["boleta"]["origen"] == "manual"


def test_recent_list_search_and_scope(client, auth):
    from tests.test_zz_permissions import _user

    client.post("/api/credit-evaluations", headers=auth, json={"dni": "44556677", "boleta": BOLETA})
    rows = client.get("/api/credit-evaluations", headers=auth, params={"q": "445566"}).json()["data"]
    assert rows and all(r["dni"] == "44556677" and r["customer_name"] for r in rows)
    assert client.get("/api/credit-evaluations", headers=auth, params={"q": rows[0]["customer_name"].split()[0].lower()}).json()["data"]
    assert client.get("/api/credit-evaluations", headers=auth, params={"q": "%"}).json()["total"] == 0
    seller, _ = _user(client, {"creditos": "v"})
    assert client.get("/api/credit-evaluations", headers=seller).json()["total"] == 0  # solo las suyas
    client.post("/api/credit-evaluations", headers=seller, json={"dni": "44556677", "boleta": BOLETA})
    assert client.get("/api/credit-evaluations", headers=seller).json()["total"] == 1


def test_saves_the_proposed_credit(client, auth):
    cust = client.get("/api/credit-eval/customer", headers=auth, params={"dni": "44556677"}).json()["data"]
    debt = Decimal(cust["total_debt"])

    def saved(**plan):
        r = client.post("/api/credit-evaluations", headers=auth, json={"dni": "44556677", "boleta": BOLETA, "plan": plan})
        assert r.status_code == 201, r.text
        return client.get(f"/api/credit-evaluations/{r.json()['data']['id']}", headers=auth).json()["data"]

    # Plazo corto: 25% menos en los productos, no en el saldo
    e = saved(amount=1000, months=6, refinance=True)
    p = e["plan"]
    assert "_plan" not in e["boleta"]
    assert (Decimal(p["net"]), Decimal(p["discount"])) == (750, 250) and Decimal(p["carried"]) == debt
    assert Decimal(p["total"]) == debt + 750 == sum(Decimal(c["debt"]) for c in p["credits"]) + 750
    assert 0 <= Decimal(p["quota"]) * 6 - Decimal(p["total"]) < Decimal("0.06")
    assert p["refinance"] is (debt > 0)
    assert Decimal(p["limit"]) == max(Decimal(e["capacity"] if debt > 0 else e["available"]), 0)
    assert p["fits"] is (Decimal(p["quota"]) <= Decimal(p["limit"]))

    p = saved(amount=1000, months=7)["plan"]  # sin rebaja ni refinanciación: el límite es lo disponible
    assert Decimal(p["net"]) == 1000 and Decimal(p["quota"]) == Decimal("142.86") and p["credits"] == [] and p["refinance"] is False
    assert saved(amount=1_000_000, months=12)["plan"]["fits"] is False
    assert saved(amount=0, months=12)["plan"] is None
    for bad in ({"amount": 100, "months": 0}, {"amount": 100, "months": 121}, {"amount": -1, "months": 12}):
        assert client.post("/api/credit-evaluations", headers=auth, json={"dni": "44556677", "boleta": BOLETA, "plan": bad}).status_code == 422


def test_member_profile(client, auth):
    d = client.get("/api/credit-eval/customer", headers=auth, params={"dni": "44556677"}).json()["data"]
    c = d["customer"]
    assert c["address"] and c["phones"] and c["modular_code"] and c["condition"] == "A"
    rec = d["record"]
    assert rec["total"] == rec["open"] + rec["paid"] + rec["refinanced"] and rec["open"] == len(d["credits"])
    assert d["credits"], "el socio de prueba debe tener un contrato con saldo"
    for x in d["credits"]:
        one, p = client.get(f"/api/credits/{x['id']}", headers=auth).json()["data"], x["progress"]
        owed = [i for i in one["installments"] if Decimal(i["debt"]) > 0]
        late = [i for i in owed if i["overdue"]]
        assert p["pending"] == len(owed) and p["overdue_count"] == len(late) == one["overdue_count"]
        assert Decimal(p["overdue_amount"]) == sum((Decimal(i["debt"]) for i in late), Decimal(0))
        assert p["carried"] == sum(i["additional"] for i in one["installments"])
        assert Decimal(p["paid_amount"]) == Decimal(one["paid_amount"])
        days = [y["date"] for y in one["payments"]]
        assert p["last_payment_date"] == (max(days) if days else None)
    # Quien no es socio no tiene ficha
    none = client.get("/api/credit-eval/customer", headers=auth, params={"dni": "11112222"}).json()["data"]
    assert none["customer"] is None and none["record"] is None and none["loans"] == []


def test_delete_evaluation(client, auth):
    from app.database import SessionLocal
    from app.models import Access, CreditEvaluation, Employee, Permission, Profile, Store
    from app.permissions import UI, forget_perms
    from app.security import create_access_token

    def save(h):
        r = client.post("/api/credit-evaluations", headers=h, json={"dni": "44556677", "boleta": BOLETA})
        assert r.status_code == 201, r.text
        return r.json()["data"]["id"]

    with SessionLocal() as db:  # asesor que ve créditos y registra contratos, sin permiso de eliminar
        role = Profile(name="Asesor evaluaciones")
        who = Employee(firstname="ASESOR", nickname="asesor.eval", email="asesor.eval@example.test", passwd="x", active=True)
        db.add_all([role, who])
        db.flush()
        db.add(Permission(profile_id=role.id, ui_id=UI["creditos"], view=True, add=False, edit=False, delete=False))
        db.add(Access(employee_id=who.id, profile_id=role.id, store_id=db.query(Store.id).first()[0], active=True, is_default=True))
        db.commit()
        mine = {"Authorization": f"Bearer {create_access_token(who)}"}
    forget_perms()

    other, own, own2 = save(auth), save(mine), save(mine)
    url = "/api/credit-evaluations"
    rows = client.get(url, headers=mine).json()["data"]
    assert {r["id"] for r in rows} == {own, own2} and all(r["can_delete"] for r in rows)
    assert client.delete(f"{url}/{other}", headers=mine).status_code == 403  # no la hizo quien pide eliminar
    assert client.delete(f"{url}/{own}").status_code == 401
    assert client.delete(f"{url}/{own}", headers=mine).status_code == 200
    assert client.delete(f"{url}/{own}", headers=mine).status_code == 404
    assert client.get(f"{url}/{own}", headers=mine).status_code == 404

    assert all(r["can_delete"] for r in client.get(url, headers=auth).json()["data"])
    for eid in (own2, other):  # el administrador elimina también las de otros
        assert client.delete(f"{url}/{eid}", headers=auth).status_code == 200
    with SessionLocal() as db:
        assert not db.query(CreditEvaluation).filter(CreditEvaluation.id.in_([other, own, own2])).count()
        db.query(Access).filter_by(employee_id=who.id).delete()
        db.query(Permission).filter_by(profile_id=role.id).delete()
        db.query(Employee).filter_by(id=who.id).delete()
        db.query(Profile).filter_by(id=role.id).delete()
        db.commit()
    forget_perms()
