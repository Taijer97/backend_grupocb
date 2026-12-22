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
