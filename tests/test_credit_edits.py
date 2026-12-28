"""Cambios en un crédito registrado: nota y opciones de pago (medio, convenio, fecha de inicio alternativa)."""

from datetime import timedelta

import pytest

from app.database import SessionLocal
from app.models import Agreement, Credit, CreditAudit, CreditUnion, Installment, PaymentMethod, Sale


@pytest.fixture
def credit():
    """Un crédito vigente; al terminar queda como estaba."""
    with SessionLocal() as db:
        c = next(c for c in db.query(Credit).filter(Credit.deleted.is_not(True), Credit.paid.is_not(True)).order_by(Credit.id)
                 if len([i for i in c.installments if not i.closed]) > 1 and c.agreement_id and not db.query(CreditUnion).filter_by(origin_id=c.id).count())
        cid = c.id
        keep = {k: getattr(c, k) for k in ("note", "as_date", "paymentmethod_id", "agreement_id", "upd_by")}
        last = max((a.id for a in db.query(CreditAudit)), default=0)
        rows = {i.id: (i.paymentmethod_id, i.agreement_id, i.closed) for i in c.installments}
    yield cid
    with SessionLocal() as db:
        c = db.get(Credit, cid)
        for k, v in keep.items():
            setattr(c, k, v)
        for i in c.installments:
            i.paymentmethod_id, i.agreement_id, i.closed = rows[i.id]
        db.flush()
        db.query(CreditAudit).filter(CreditAudit.id > last).delete()
        db.query(Agreement).filter(Agreement.shortname.in_(["NUEVO-T", "CERRADO-T"])).delete()
        db.commit()


def _audits(cid):
    with SessionLocal() as db:
        return [(a.note, a.agreement_id, a.paymentmethod_id) for a in db.query(CreditAudit).filter_by(credit_id=cid).order_by(CreditAudit.id)]


def test_note(client, auth, credit):
    url, before = f"/api/credits/{credit}/note", len(_audits(credit))
    r = client.put(url, headers=auth, json={"note": "  Llamar al socio\r\nen enero "})
    assert r.status_code == 200 and r.json()["data"]["note"] == "Llamar al socio\nen enero"
    assert client.put(url, headers=auth, json={"note": "Llamar al socio\nen enero"}).status_code == 200  # sin cambios: no suma al historial
    assert len(_audits(credit)) == before + 1 and _audits(credit)[-1][0] == "Llamar al socio\nen enero"
    with SessionLocal() as db:
        sale = db.query(Sale).filter_by(credit_id=credit).first()
        assert sale is None or sale.note != "Llamar al socio\nen enero"
    assert client.put(url, headers=auth, json={"note": ""}).json()["data"]["note"] is None
    assert client.put(url, headers=auth, json={"note": "x" * 5001}).status_code == 422
    assert client.put("/api/credits/999999/note", headers=auth, json={"note": "x"}).status_code == 404
    assert client.put(url, json={"note": "x"}).status_code == 401


def test_payment_options(client, auth, credit):
    url = f"/api/credits/{credit}/payment-options"
    with SessionLocal() as db:
        c = db.get(Credit, credit)
        first = min(c.installments, key=lambda i: i.num)
        first.closed = True
        old, start = (c.paymentmethod_id, c.agreement_id), c.date
        dates = {i.id: i.date for i in c.installments}
        method = db.query(PaymentMethod).filter(PaymentMethod.id != old[0]).first().id
        a = Agreement(name="CONVENIO NUEVO", shortname="NUEVO-T", active=True)
        off = Agreement(name="CONVENIO CERRADO", shortname="CERRADO-T", active=False)
        db.add_all([a, off])
        db.commit()
        closed, new, inactive = first.id, a.id, off.id
    ok = {"paymentmethod_id": method, "agreement_id": new, "as_date": str(start + timedelta(days=40))}
    for wrong in ({"paymentmethod_id": 999}, {"agreement_id": 99999}, {"agreement_id": inactive}, {"as_date": str(start - timedelta(days=1))}):
        assert client.put(url, headers=auth, json={**ok, **wrong}).status_code == 422
    n = len(_audits(credit))
    r = client.put(url, headers=auth, json=ok)
    assert r.status_code == 200, r.json()
    d = r.json()["data"]
    assert (d["paymentmethod_id"], d["agreement_id"], d["agreement"], d["as_date"], d["date"]) == (method, new, "NUEVO-T", ok["as_date"], str(start))
    assert client.put(url, headers=auth, json=ok).status_code == 200 and len(_audits(credit)) == n + 1
    with SessionLocal() as db:
        for i in db.query(Installment).filter_by(credit_id=credit):
            assert (i.paymentmethod_id, i.agreement_id) == (old if i.id == closed else (method, new)) and i.date == dates[i.id]
    r = client.put(url, headers=auth, json={**ok, "as_date": None})
    assert r.json()["data"]["as_date"] == str(start)
    with SessionLocal() as db:
        db.get(Credit, credit).paid = True
        db.commit()
    assert client.put(url, headers=auth, json=ok).status_code == 409
    with SessionLocal() as db:
        db.get(Credit, credit).paid = False
        db.commit()
