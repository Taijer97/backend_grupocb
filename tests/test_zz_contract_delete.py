"""Eliminar contrato en dos pasos (se pide y un administrador aprueba o rechaza): al aprobarse devuelve stock y
equipos, reabre lo refinanciado y libera el número del talonario."""

from datetime import date

from sqlalchemy import text

from app.database import SessionLocal
from app.models import Contract, Credit, InvUnitHistory, Payment, Sale, StockMvt
from tests.test_credits_register import _buy_into_store, _contract, _ctx, _months, _stock_qty


def _ask(client, auth, credit_id, reason):
    return client.post(f"/api/credits/{credit_id}/delete", headers=auth, json={"reason": reason})


def _decide(client, auth, req_id, action, note=None):
    return client.post(f"/api/admin/deletion-requests/{req_id}/{action}", headers=auth, json={"note": note})


def _delete(client, auth, credit_id, reason):
    r = _ask(client, auth, credit_id, reason)
    assert r.status_code == 201, r.json()
    return _decide(client, auth, r.json()["data"]["id"], "approve")


def _avail(client, auth, product_id, st):
    return client.get(f"/api/inv/units/available?product_id={product_id}&location_id={st}", headers=auth).json()["data"]


def test_delete_contract_undoes_everything(client, auth):
    prods, st = _buy_into_store(client, auth, 9100, [
        {"product_id": _ctx(client, auth)[0]["HOG-001"]["id"], "quantity": 3, "buyprice": "50.00"},
        {"product_id": _ctx(client, auth)[0]["TEC-001"]["id"], "quantity": 1, "buyprice": "600.00",
         "units": [{"identifiers": [{"template_line_id": 2, "value": "IMEI-DEL-1"}]}]},
    ])
    licuadora, celular = prods["HOG-001"], prods["TEC-001"]
    lic_before, cel_before = _stock_qty(licuadora["id"], st), _stock_qty(celular["id"], st)
    unit = next(u for u in _avail(client, auth, celular["id"], st) if "IMEI-DEL-1" in str(u))
    d = _months(3)

    # Contrato A: celular con serie + 2 licuadoras, con cuota inicial
    a = client.post("/api/contracts", headers=auth, json=_contract(
        voucher_num=9101, customer_id=2, downpayment="100.00",
        lines=[{"product_id": celular["id"], "quantity": 1, "price": "900.00", "unit_ids": [unit["id"]]},
               {"product_id": licuadora["id"], "quantity": 2, "price": "100.00"}],
        installments=[{"date": d[0], "amount": "500.00"}, {"date": d[1], "amount": "500.00"}]))
    assert a.status_code == 201, a.json()
    a = a.json()["data"]
    # Contrato B: refinancia A
    b = client.post("/api/contracts", headers=auth, json=_contract(
        voucher_num=9102, customer_id=2, refinance=[{"credit_id": a["id"], "amount": "1000.00"}],
        installments=[{"date": d[0], "amount": "1000.00"}]))
    assert b.status_code == 201, b.json()
    b = b.json()["data"]
    assert client.get(f"/api/credits/{a['id']}", headers=auth).json()["data"]["status"] == "REFINANCED"

    # A no se puede eliminar mientras B lo refinancie; el motivo es obligatorio
    r = _ask(client, auth, a["id"], "Registrado por error")
    assert r.status_code == 409 and "001-009102" in r.json()["message"]
    assert _ask(client, auth, b["id"], "").status_code == 422

    # Pedir eliminar B: queda pendiente y el contrato sigue igual; no se puede pedir dos veces
    r = _ask(client, auth, b["id"], "Refinanciación duplicada")
    assert r.status_code == 201, r.json()
    req = r.json()["data"]
    assert (req["status"], req["document"], req["amount"]) == ("PENDING", "Contrato 001-009102", "1000.00")
    detail = client.get(f"/api/credits/{b['id']}", headers=auth).json()["data"]
    assert detail["pending_deletion"]["reason"] == "Refinanciación duplicada"
    assert _ask(client, auth, b["id"], "otra vez").status_code == 409
    pend = client.get("/api/admin/deletion-requests?status=PENDING", headers=auth).json()["data"]
    assert req["id"] in [x["id"] for x in pend]

    # Rechazar: necesita motivo; el contrato sigue vigente y queda en el historial
    assert _decide(client, auth, req["id"], "reject").status_code == 422
    r = _decide(client, auth, req["id"], "reject", "No corresponde, el socio sí firmó")
    assert r.status_code == 200 and r.json()["data"]["status"] == "REJECTED"
    assert _decide(client, auth, req["id"], "approve").status_code == 409
    detail = client.get(f"/api/credits/{b['id']}", headers=auth).json()["data"]
    assert detail["pending_deletion"] is None and detail["status"] == "PENDING"
    hist = client.get("/api/admin/deletion-requests?status=DONE", headers=auth).json()["data"]
    assert hist[0]["id"] == req["id"] and hist[0]["decided_by_name"] and hist[0]["decision_note"].startswith("No corresponde")

    # Pedirlo otra vez y aprobar: B se elimina y A vuelve a quedar abierto
    r = _delete(client, auth, b["id"], "Refinanciación duplicada")
    assert r.status_code == 200, r.json()
    assert client.get(f"/api/credits/{b['id']}", headers=auth).status_code == 404
    old = client.get(f"/api/credits/{a['id']}", headers=auth).json()["data"]
    assert old["status"] == "PENDING" and old["refinanced_into"] is None

    # Con un pago de cuota, A no se puede eliminar
    with SessionLocal() as db:
        inst_id = db.execute(text(
            "select id_installment from installment where id_credit=:c order by num limit 1"), {"c": a["id"]}).scalar()
        p = Payment(recorder_id=1, paymentmethod_id=1, agreement_id=1, customer_id=2, credit_id=a["id"], installment_id=inst_id,
                    date=date.fromisoformat(d[0]), amount=10, note="PRUEBA", deleted=False)
        db.add(p)
        db.commit()
        pid = p.id
    r = _ask(client, auth, a["id"], "Registrado por error")
    assert r.status_code == 409 and "pago" in r.json()["message"]
    with SessionLocal() as db:
        db.get(Payment, pid).deleted = True
        db.commit()

    # Pedido sin pagos, pero se registra un pago antes de aprobar: la aprobación se niega y no cambia nada
    r = _ask(client, auth, a["id"], "Registrado por error")
    assert r.status_code == 201, r.json()
    req_a = r.json()["data"]["id"]
    with SessionLocal() as db:
        db.get(Payment, pid).deleted = False
        db.commit()
    r = _decide(client, auth, req_a, "approve")
    assert r.status_code == 409 and "pago" in r.json()["message"]
    assert client.get(f"/api/credits/{a['id']}", headers=auth).status_code == 200
    with SessionLocal() as db:
        db.get(Payment, pid).deleted = True
        db.commit()

    # Aprobar A: stock y equipo vuelven, la inicial se anula, el número queda libre
    r = _decide(client, auth, req_a, "approve")
    assert r.status_code == 200, r.json()
    assert _stock_qty(licuadora["id"], st) == lic_before and _stock_qty(celular["id"], st) == cel_before
    assert any(u["id"] == unit["id"] for u in _avail(client, auth, celular["id"], st))
    with SessionLocal() as db:
        cr = db.get(Credit, a["id"])
        assert cr.deleted and cr.voucher_num is None and "001-009101" in cr.note and "Registrado por error" in cr.note
        assert db.get(Contract, cr.contract_id).deleted
        sale = db.query(Sale).filter_by(credit_id=a["id"]).one()
        assert sale.deleted and sale.voucher_num is None
        assert db.query(Payment).filter_by(credit_id=a["id"], note="DOWNPAYMENT").one().deleted
        assert db.query(StockMvt).filter(StockMvt.type == "I", StockMvt.saledetail_id.is_not(None)).count() >= 2
        assert db.query(InvUnitHistory).filter_by(unit_id=unit["id"], action_type="UNIT_REMOVED_FROM_SALES_ORDER_LINE").count() == 1
    assert _ask(client, auth, a["id"], "otra vez").status_code == 404

    # Aparece en Registros eliminados y el número se puede volver a usar
    rows = client.get("/api/admin/deleted?kind=credit", headers=auth).json()["data"]
    assert any(x["id"] == a["id"] and "Registrado por error" in (x["reason"] or "") for x in rows)
    again = client.post("/api/contracts", headers=auth, json=_contract(
        voucher_num=9101, customer_id=2, lines=[{"product_id": licuadora["id"], "quantity": 1, "price": "100.00"}],
        installments=[{"date": d[0], "amount": "100.00"}]))
    assert again.status_code == 201, again.json()
