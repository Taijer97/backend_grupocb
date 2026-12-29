"""Facturas al crédito: cuotas de la venta, cobros y lo que se informa a SUNAT (con SUNAT simulado)."""

from datetime import date, timedelta
from decimal import Decimal as D

from sqlalchemy import select

from app.database import SessionLocal
from app.models import EDocInstallment, Payment
from app.services import sale_terms
from tests.test_zz_edocs import CLIENT_RUC, NS, _cdr, _doc, _env, _fault, _sale, _verify, folder, sunat  # noqa: F401
from tests.test_zz_edocs_notes import _get, prod  # noqa: F401


def day(n):
    return (date.today() + timedelta(days=n)).isoformat()


def _credit(client, auth, point=None, rows=((30, "50.00"), (60, "38.00")), **over):
    return _sale(client, auth, point, **{"voucher_type": "I", "cus_idn": CLIENT_RUC, "cus_address": "AV. X 1",
                                         "installments": [{"date": day(n), "amount": a} for n, a in rows], **over})


def _terms(xml):
    return [(t.findtext("cbc:PaymentMeansID", namespaces=NS), t.findtext("cbc:Amount", namespaces=NS), t.findtext("cbc:PaymentDueDate", namespaces=NS))
            for t in _verify(xml).findall("cac:PaymentTerms", NS)]


def test_credit_invoice_and_collections(client, auth, sunat, prod):  # noqa: F811
    for rows in (((0, "50.00"),), ((30, "50.00"), (30, "10.00")), ((30, "118.01"),), ((30, "-1"),)):
        assert _credit(client, auth, prod, rows).status_code == 422, rows
    assert _sale(client, auth, prod, installments=[{"date": day(30), "amount": "50"}]).status_code == 422  # una boleta no
    r = _credit(client, auth, prod)
    assert r.status_code == 201, r.json()
    s = r.json()["data"]
    assert (D(s["paid_amount"]), D(s["due_amount"]), s["due_date"], len(s["installments"])) == (30, 88, day(30), 2)  # solo la inicial está cobrada
    d = _doc(client, auth, s["id"])
    assert _terms(sunat.xml()[1]) == [("Credito", "88.00", None), ("Cuota001", "50.00", day(30)), ("Cuota002", "38.00", day(60))]
    assert [(t["num"], t["amount"]) for t in d["installments"]] == [(1, "50.00"), (2, "38.00")]
    url = f"/api/sales/{s['id']}/installments/{s['installments'][0]['id']}/pay"
    pay = {"date": day(0), "paymentmethod_id": 2}
    assert client.post(url, json=pay).status_code == 401
    assert client.post(url, headers=auth, json={**pay, "date": day(1)}).status_code == client.post(url, headers=auth, json={**pay, "date": day(-1)}).status_code == 422
    assert client.delete(url, headers=auth).status_code == 409
    r = client.post(url, headers=auth, json=pay)
    assert r.status_code == 201, r.json()
    now = r.json()["data"]
    assert (D(now["paid_amount"]), D(now["due_amount"]), now["installments"][0]["paid_date"]) == (80, 38, day(0))
    assert client.post(url, headers=auth, json=pay).status_code == 409
    ids = lambda due: [x["id"] for x in client.get(f"/api/sales?due={due}&take=100", headers=auth).json()["data"]]  # noqa: E731
    assert s["id"] in ids("PENDIENTE") and s["id"] not in ids("VENCIDA")
    now = client.delete(url, headers=auth).json()["data"]
    assert (D(now["paid_amount"]), D(now["due_amount"])) == (30, 88)
    with SessionLocal() as db:
        assert sorted((p.amount, bool(p.deleted)) for p in db.scalars(select(Payment).where(Payment.sale_id == s["id"]))) == [(30, False), (50, True)]
    assert client.get("/api/sales/export.xlsx?voucher_type=I", headers=auth).status_code == 200


def test_reissue_keeps_the_debt(client, auth, sunat, prod):  # noqa: F811
    sunat.answer = _cdr("2335", "rechazado")
    s = _credit(client, auth, prod).json()["data"]
    sunat.answer = _cdr()
    client.post(f"/api/sales/{s['id']}/installments/{s['installments'][0]['id']}/pay", headers=auth, json={"date": day(0), "paymentmethod_id": 2})
    body = {"sale_id": s["id"], "issuer_id": prod}
    for rows in ([], [{"date": day(5), "amount": "88.00"}]):  # debe decir lo que falta cobrar: 38
        assert client.post("/api/edocs/emit", headers=auth, json={**body, "installments": rows}).status_code == 422
    r = client.post("/api/edocs/emit", headers=auth, json={**body, "installments": [{"date": day(10), "amount": "20.00"}, {"date": day(20), "amount": "18.00"}]})
    assert r.status_code == 201, r.json()
    now = client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]
    assert [(q["num"], q["date"], bool(q["paid_date"])) for q in now["installments"]] == [(1, day(30), True), (2, day(10), False), (3, day(20), False)]
    cash = _credit(client, auth, prod, rows=()).json()["data"]
    assert D(cash["paid_amount"]) == 118 and cash["due_date"] is None and _terms(sunat.xml()[1]) == [("Contado", None, None)]


def test_error_can_move_dates(client, auth, sunat, prod):  # noqa: F811
    sunat.answer = _fault("2017", "dato no válido")
    s = _credit(client, auth, prod, rows=((1, "118.00"),)).json()["data"]
    assert D(s["paid_amount"]) == 0  # sin inicial no hay pago
    d = _doc(client, auth, s["id"])
    assert d["status"] == "ERROR"
    with SessionLocal() as db:  # pasó el tiempo y la cuota venció sin poder enviarla
        db.get(EDocInstallment, (d["id"], 1)).date = date.today()
        from app.models import SaleInstallment
        db.scalar(select(SaleInstallment).where(SaleInstallment.sale_id == s["id"])).date = date.today()
        db.commit()
    sunat.answer = _cdr()
    assert client.post(f"/api/edocs/{d['id']}/send", headers=auth, json={}).status_code == 422
    r = client.post(f"/api/edocs/{d['id']}/send", headers=auth, json={"dates": [day(15)]})
    assert r.json()["data"]["status"] == "ACEPTADO" and _terms(sunat.xml()[1])[1] == ("Cuota001", "118.00", day(15))
    assert client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]["due_date"] == day(15)


def test_beta_and_paper(client, auth, sunat, prod, monkeypatch):  # noqa: F811
    assert _env(client, auth, "BETA").status_code == 200
    s = _credit(client, auth, voucher_series=77, voucher_num=601).json()["data"]  # del talonario, también al crédito
    assert D(s["due_amount"]) == 88
    t = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": prod, "installments": [{"date": day(3), "amount": "10"}]}).json()["data"]
    assert len(t["installments"]) == 1 and len(client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]["installments"]) == 2  # la prueba no toca la venta
    assert client.delete(f"/api/edocs/{t['id']}", headers=auth).status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(EDocInstallment).where(EDocInstallment.edoc_id == t["id"])) is None
    monkeypatch.setattr(sale_terms, "ready", lambda: False)  # antes de ejecutar el SQL, lo demás funciona igual
    r = _credit(client, auth, voucher_series=77, voucher_num=602)
    assert r.status_code == 422 and sale_terms.SQL in r.json()["message"]
    assert _credit(client, auth, rows=(), voucher_series=77, voucher_num=602).status_code == 201
    assert client.get("/api/sales", headers=auth).status_code == 200 and client.get("/api/sales?due=VENCIDA", headers=auth).json()["data"] == []
