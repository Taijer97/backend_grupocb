"""Préstamos personales: aplazar, reprogramar, refinanciar, aplazamiento masivo y deshacer."""

from datetime import date
from decimal import Decimal as D

import pytest

from app.database import SessionLocal
from app.models import PLoan, PLoanInstallment, PLoanRestructuring
from app.services.ploan_calc import add_months, split

URL = "/api/ploans/debt"
TODAY = date.today()
NEXT = add_months(TODAY, 1, 1)


@pytest.fixture
def loan():
    """S/ 200 al 17 % en 2 cuotas de 117 (100 + 17); de la primera se pagaron 50."""
    made = []

    def make(lid: int, **kw):
        with SessionLocal() as db:
            db.add(PLoan(id=lid, code=f"RD{lid}", customer_id=1, doc_number="44556677", agreement_id=1, paymentmethod_id=1,
                         granted_amount=D(200), interest_rate=D(17), installment_count=2, monthly_installment=D(117),
                         total_amount=D(234), payment_day=30, record_status="En curso", loan_status="Al día", **kw))
            for n in (1, 2):
                paid = D(50) if n == 1 else D(0)
                db.add(PLoanInstallment(id=lid * 10 + n, loan_id=lid, num=n, due_date=add_months(TODAY, n - 1, 30), capital_amount=D(100),
                                        interest_amount=D(17), total_amount=D(117), amount_to_pay=D(117) - paid, paid_amount=paid,
                                        status="Pagada parcialmente" if n == 1 else "Pendiente"))
            db.commit()
        made.append(lid)
        return lid

    yield make
    with SessionLocal() as db:
        for m in (PLoanInstallment, PLoanRestructuring):
            db.query(m).filter(m.loan_id.in_(made)).delete()
        db.query(PLoan).filter(PLoan.id.in_(made)).delete()
        db.commit()


def _get(client, auth, lid):
    return client.get(f"/api/ploans/{lid}", headers=auth).json()["data"]


def _rows(d):
    return [(i["num"], i["amount_to_pay"], i["status"]) for i in d["installments"] if i["active"]]


def test_split_never_exceeds_the_total():
    rows = split(D("0.10"), D("0.13"), 17, 30, date(2026, 12, 1))
    assert sum(r.capital for r in rows) == D("0.10") and sum(r.interest for r in rows) == D("0.13")
    assert min(min(r.capital, r.interest) for r in rows) >= 0
    rows = split(D("149.95"), D("25.49"), 17, 30, date(2026, 1, 1))  # un caso real del sistema anterior
    assert (rows[0].capital, rows[0].interest) == (D("8.82"), D("1.50")) and rows[0].due_date == date(2026, 2, 28)


def test_defer_and_undo(client, auth, loan):
    lid = loan(910001)
    before = _get(client, auth, lid)
    body = {"loan_id": lid, "installment_ids": [lid * 10 + 1], "months": 2, "note": "Sin descuento"}
    r = client.post(f"{URL}/defer", headers=auth, json=body)
    assert r.status_code == 200, r.text
    rid = r.json()["data"]["id"]
    d = _get(client, auth, lid)
    assert _rows(d) == [(1, "67.00", "Aplazada"), (2, "117.00", "Pendiente"), (3, "67.00", "Pendiente")]
    assert d["record_status"] == "Aplazado" and d["pending_amount"] == before["pending_amount"] == "184.00"
    assert d["paid_amount"] == "50.00" and d["interest_total"] == "34.00"  # el interés no se cuenta dos veces
    assert d["installments"][2]["due_date"] == add_months(TODAY, 2, 30).isoformat()
    assert d["restructurings"][0]["type"] == "Aplazamiento" and d["restructurings"][0]["installments"] == "1 → 3"
    assert client.post(f"{URL}/defer", headers=auth, json=body).status_code == 409  # ya está aplazada

    assert client.post(f"{URL}/{rid}/undo", headers=auth, json={"reason": ""}).status_code == 422
    assert client.post(f"{URL}/{rid}/undo", headers=auth, json={"reason": "Fue un error"}).status_code == 200
    d = _get(client, auth, lid)
    assert _rows(d) == _rows(before) and d["record_status"] == "En curso" and d["pending_amount"] == "184.00"
    assert client.post(f"{URL}/{rid}/undo", headers=auth, json={"reason": "Otra vez"}).status_code == 409
    h = client.get(f"{URL}/history", headers=auth, params={"q": f"RD{lid}"}).json()["data"][0]
    assert not h["active"] and h["note"] == "Sin descuento" and h["undone_reason"] == "Fue un error"


def test_reprogram_keeps_the_debt(client, auth, loan):
    lid = loan(910002)
    plan = {"loan_id": lid, "kind": "reprogram", "installment_count": 4, "payment_day": 15, "first_month": NEXT.isoformat()}
    q = client.post(f"{URL}/quote", headers=auth, json=plan).json()["data"]
    assert (q["balance"], q["new_total"], q["replaced"]) == ("184.00", "184.00", [1, 2]) and len(q["rows"]) == 4
    assert q["rows"][0]["due_date"] == NEXT.replace(day=15).isoformat()
    assert client.post(f"{URL}/restructure", headers=auth, json={**plan, "expected_balance": "200"}).status_code == 409
    assert client.post(f"{URL}/quote", headers=auth, json={**plan, "first_month": "2020-01-01"}).status_code == 422
    r = client.post(f"{URL}/restructure", headers=auth, json={**plan, "expected_balance": q["balance"]})
    assert r.status_code == 200, r.text
    d = _get(client, auth, lid)
    assert [x[2] for x in _rows(d)] == ["Reprogramada"] * 2 + ["Pendiente"] * 4
    assert (d["pending_amount"], d["installment_count"], d["monthly_installment"], d["total_amount"]) == ("184.00", 4, "46.01", "234.00")  # la última absorbe el redondeo


def test_refinance_charges_interest_on_the_capital_only(client, auth, loan):
    lid = loan(910003)
    plan = {"loan_id": lid, "kind": "refinance", "installment_count": 2, "payment_day": 30, "first_month": NEXT.isoformat()}
    q = client.post(f"{URL}/quote", headers=auth, json=plan).json()["data"]
    assert (q["capital"], q["new_total"]) == ("157.26", "183.99")  # a la misma tasa, la misma deuda (salvo un céntimo)
    q = client.post(f"{URL}/quote", headers=auth, json={**plan, "interest_rate": "20"}).json()["data"]
    assert (q["interest"], q["new_total"]) == ("31.45", "188.71")
    r = client.post(f"{URL}/restructure", headers=auth, json={**plan, "interest_rate": "20", "expected_balance": q["balance"]})
    assert r.status_code == 200, r.text
    d = _get(client, auth, lid)
    assert d["is_refinanced"] and d["pending_amount"] == "188.71" and d["total_amount"] == "238.71"
    client.post(f"{URL}/{r.json()['data']['id']}/undo", headers=auth, json={"reason": "Fue un error"})
    d = _get(client, auth, lid)
    assert not d["is_refinanced"] and (d["pending_amount"], d["total_amount"], d["installment_count"]) == ("184.00", "234.00", 2)


def test_mass_deferral_and_undo_skips_the_collected(client, auth, loan):
    a, b = loan(910004), loan(910005)
    due = client.get(f"{URL}/due", headers=auth, params={"year": TODAY.year, "month": TODAY.month, "q": "RD91000"}).json()["data"]
    ids = [x["id"] for x in due if x["loan_id"] in (a, b)]
    assert sorted(ids) == [a * 10 + 1, b * 10 + 1]
    same = client.post(f"{URL}/mass-defer", headers=auth, json={"installment_ids": ids, "target": TODAY.isoformat()})
    assert same.status_code == 422  # al mismo mes no
    assert all(len(_rows(_get(client, auth, x))) == 2 for x in (a, b))
    r = client.post(f"{URL}/mass-defer", headers=auth, json={"installment_ids": ids, "target": NEXT.isoformat()})
    assert r.status_code == 200, r.text
    m = r.json()["data"]
    assert (m["loans"], m["installments"], m["amount"]) == (2, 2, "134.00")
    new = next(i for i in _get(client, auth, a)["installments"] if i["num"] == 3)
    assert new["due_date"] == add_months(NEXT, 0, 30).isoformat()
    pay = {"items": [{"installment_id": -new["id"], "payment": "10.00", "discount": "0", "close": False, "date": TODAY.isoformat()}]}
    assert client.post("/api/ploans/collect/process", headers=auth, json=pay).status_code == 200

    listed = client.get(f"{URL}/history", headers=auth, params={"mass": True}).json()["batches"]
    assert next(x for x in listed if x["batch"] == m["batch"])["active_loans"] == 2
    u = client.post(f"{URL}/mass-undo", headers=auth, json={"batch": m["batch"], "reason": "Mes equivocado"}).json()["data"]
    assert u["undone"] == 1 and len(u["failed"]) == 1 and f"RD{a}" in u["failed"][0]
    assert _get(client, auth, a)["pending_amount"] == "174.00" and _get(client, auth, b)["record_status"] == "En curso"
    with SessionLocal() as db:
        from app.models import PLoanPayment
        db.query(PLoanPayment).filter_by(loan_id=a).delete()
        db.commit()


def test_only_the_latest_can_be_undone_and_closed_loans_are_rejected(client, auth, loan):
    lid = loan(910006)
    ask = lambda n: client.post(f"{URL}/defer", headers=auth, json={"loan_id": lid, "installment_ids": [n]})  # noqa: E731
    first = ask(lid * 10 + 1).json()["data"]["id"]
    assert ask(lid * 10 + 2).status_code == 200
    r = client.post(f"{URL}/{first}/undo", headers=auth, json={"reason": "Fue un error"})
    assert r.status_code == 409 and "posterior" in r.json()["message"]
    listed = client.get(f"{URL}/loans", headers=auth, params={"q": f"RD{lid}"}).json()["data"][0]
    assert (listed["balance"], listed["open_count"], listed["deferred_count"]) == ("184.00", 2, 2)
    with SessionLocal() as db:
        db.get(PLoan, lid).record_status = "Pagado"
        db.commit()
    assert ask(lid * 10 + 1).status_code == 409
    assert client.get(f"{URL}/loans", headers=auth, params={"q": f"RD{lid}"}).json()["total"] == 0
