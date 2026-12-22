"""Rendición mensual de gastos: enviar al gerente (bloquea el mes), observar, reembolsar y cerrar."""
import calendar
from datetime import date

from tests.test_zz_expenses import _body, _clerk


def _past_month(back: int) -> tuple[int, int]:
    """Un mes ya pasado (los demás tests usan la fecha de hoy y no deben quedar bloqueados)."""
    y, m = date.today().year, date.today().month - back
    while m < 1:
        y, m = y - 1, m + 12
    return y, m


def _day(y: int, m: int, d: int = 10) -> str:
    return date(y, m, min(d, calendar.monthrange(y, m)[1])).isoformat()


def _period(client, headers, y, m, store_id):
    rows = client.get("/api/expense-periods", headers=headers, params={"year": y}).json()["data"]
    return next(r for r in rows if r["month"] == m and r["store_id"] == store_id)


def test_send_observe_resend_reimburse_and_close(client, auth):
    y, m = _past_month(2)
    e = client.post("/api/expenses", headers=auth, json=_body(client, auth, date=_day(y, m), amount="80.00")).json()["data"]
    client.post("/api/expenses", headers=auth, json=_body(client, auth, date=_day(y, m, 20), amount="20.00"))
    p = _period(client, auth, y, m, 1)
    assert p["status"] == "ABIERTA" and float(p["amount"]) == 100.0 and p["count"] == 2

    r = client.post("/api/expense-periods/send", headers=auth, json={"store_id": 1, "year": y, "month": m})
    assert r.status_code == 200, r.text
    p = r.json()["data"]
    assert p["status"] == "ENVIADA" and float(p["sent_amount"]) == 100.0 and p["sent_by"]
    assert client.post("/api/expense-periods/send", headers=auth, json={"store_id": 1, "year": y, "month": m}).status_code == 400

    # mes bloqueado: no se registra, edita ni anula
    assert client.post("/api/expenses", headers=auth, json=_body(client, auth, date=_day(y, m, 5))).status_code == 400
    assert client.put(f"/api/expenses/{e['id']}", headers=auth, json=_body(client, auth, date=_day(y, m))).status_code == 400
    assert client.post(f"/api/expenses/{e['id']}/void", headers=auth, json={"reason": "Duplicado"}).status_code == 400

    # el gerente la observa: vuelve a abrirse
    assert client.post(f"/api/expense-periods/{p['id']}/observe", headers=auth, json={"observation": "x"}).status_code == 422
    o = client.post(f"/api/expense-periods/{p['id']}/observe", headers=auth,
                    json={"observation": "Falta el comprobante del día 20"}).json()["data"]
    assert o["status"] == "OBSERVADA" and o["observation"] == "Falta el comprobante del día 20"
    assert client.post(f"/api/expense-periods/{p['id']}/reimburse", headers=auth,
                       json={"amount": "80", "date": date.today().isoformat()}).status_code == 400
    assert client.post(f"/api/expenses/{e['id']}/void", headers=auth, json={"reason": "Sin comprobante"}).status_code == 200

    # reenvía con el total corregido y el gerente reembolsa
    p = client.post("/api/expense-periods/send", headers=auth, json={"store_id": 1, "year": y, "month": m}).json()["data"]
    assert p["status"] == "ENVIADA" and float(p["sent_amount"]) == 20.0
    c = client.post(f"/api/expense-periods/{p['id']}/reimburse", headers=auth,
                    json={"amount": "20.00", "date": date.today().isoformat(), "method": "TRANSFERENCIA",
                          "reference": "OP 123456"}).json()["data"]
    assert c["status"] == "CERRADA" and float(c["reimbursed_amount"]) == 20.0 and c["reimbursed_ref"] == "OP 123456" and c["closed_by"]
    assert client.post("/api/expenses", headers=auth, json=_body(client, auth, date=_day(y, m, 3))).status_code == 400
    assert client.post(f"/api/expense-periods/{p['id']}/observe", headers=auth,
                       json={"observation": "Otra vez"}).status_code == 400

    # el reporte del mes completo trae la rendición (para el sello de reembolsado)
    last = calendar.monthrange(y, m)[1]
    rep = client.get("/api/expenses/report", headers=auth,
                     params={"date_from": date(y, m, 1).isoformat(), "date_to": date(y, m, last).isoformat(), "store_id": 1}).json()["data"]
    assert rep["period"]["status"] == "CERRADA" and float(rep["amount"]) == 20.0
    rep = client.get("/api/expenses/report", headers=auth,
                     params={"date_from": date(y, m, 2).isoformat(), "date_to": date(y, m, last).isoformat(), "store_id": 1}).json()["data"]
    assert rep["period"] is None


def test_send_rules(client, auth):
    y, m = _past_month(3)
    assert client.post("/api/expense-periods/send", headers=auth, json={"store_id": 1, "year": y, "month": m}).status_code == 400  # sin gastos
    ny, nm = (date.today().year + 1, 1)
    assert client.post("/api/expense-periods/send", headers=auth, json={"store_id": 1, "year": ny, "month": nm}).status_code == 400  # futuro


def test_clerk_sends_but_only_manager_decides(client, auth):
    y, m = _past_month(4)
    clerk = _clerk(client, {"view": True, "add": True, "edit": False, "delete": False})
    r = client.post("/api/expenses", headers=clerk, json=_body(client, clerk, store_id=2, date=_day(y, m)))
    assert r.status_code == 201, r.text
    lst = client.get("/api/expense-periods", headers=clerk, params={"year": y}).json()
    assert lst["is_manager"] is False and all(x["store_id"] == 2 for x in lst["data"])
    assert client.post("/api/expense-periods/send", headers=clerk, json={"store_id": 1, "year": y, "month": m}).status_code == 403
    p = client.post("/api/expense-periods/send", headers=clerk, json={"store_id": 2, "year": y, "month": m}).json()["data"]
    assert p["status"] == "ENVIADA"
    assert client.post(f"/api/expense-periods/{p['id']}/observe", headers=clerk, json={"observation": "Revisar"}).status_code == 403
    assert client.post(f"/api/expense-periods/{p['id']}/reimburse", headers=clerk,
                       json={"amount": "10", "date": date.today().isoformat()}).status_code == 403
    assert client.get("/api/expense-periods", headers=auth, params={"year": y}).json()["is_manager"] is True
    assert client.post(f"/api/expense-periods/{p['id']}/reimburse", headers=auth,
                       json={"amount": "125.50", "date": date.today().isoformat()}).json()["data"]["status"] == "CERRADA"
