"""Préstamos personales (consulta): bandeja, resumen, detalle y pagos."""

from datetime import date, datetime
from decimal import Decimal

from app.database import SessionLocal
from app.models import PLoan, PLoanInstallment, PLoanPayment, PLoanRestructuring


def _seed():
    with SessionLocal() as db:
        if db.get(PLoan, 900001):
            return
        db.add(PLoan(id=900001, code="PP-0001", customer_id=1, doc_number="44556677", agreement_id=1, paymentmethod_id=1,
                     requested_amount=Decimal("300"), granted_amount=Decimal("300"), interest_rate=Decimal("17"),
                     interest_type="Simple", installment_count=3, monthly_installment=Decimal("117"),
                     total_amount=Decimal("351"), record_status="En curso", loan_status="Al día",
                     approval_date=datetime(2026, 12, 1, 10), responsible_name="Prueba", synced_at=datetime(2026, 12, 16)))
        db.add(PLoan(id=900002, code=None, doc_number="00000000", granted_amount=Decimal("200"),
                     record_status="Rechazado", loan_status="Al día", record_date=datetime(2026, 12, 2)))
        for n in (1, 2, 3):
            db.add(PLoanInstallment(id=900100 + n, loan_id=900001, num=n, due_date=date(2027, n, 28),
                                    capital_amount=Decimal("100"), interest_amount=Decimal("17"), total_amount=Decimal("117"),
                                    amount_to_pay=Decimal(0) if n == 1 else Decimal("117"), paid_amount=Decimal("117") if n == 1 else Decimal(0),
                                    status="Pagado" if n == 1 else "Pendiente"))
        db.add(PLoanPayment(id=900201, loan_id=900001, loan_code="PP-0001", receipt_number="R-1", amount=Decimal("117"),
                            paymentmethod_id=1, installments="1", status="Registrado", record_date=datetime(2027, 1, 30)))
        db.add(PLoanRestructuring(id=900301, loan_id=900001, loan_code="PP-0001", type="Reprogramación",
                                  restructured_amount=Decimal("117"), new_amount=Decimal("117"), installments="3"))
        db.commit()


def test_ploans_list_summary_detail_and_payments(client, auth):
    _seed()
    r = client.get("/api/ploans", headers=auth, params={"q": "PP-0001"}).json()
    assert r["total"] == 1
    row = r["data"][0]
    assert (row["paid_amount"], row["pending_amount"], row["record_status"]) == ("117.00", "234.00", "En curso")

    assert client.get("/api/ploans", headers=auth, params={"record_status": "Rechazado"}).json()["total"] >= 1

    s = client.get("/api/ploans/summary", headers=auth).json()["data"]
    assert s["active_count"] >= 1 and {"value": "Rechazado", "count": 1} in s["record_statuses"]

    d = client.get("/api/ploans/900001", headers=auth).json()["data"]
    assert [i["num"] for i in d["installments"]] == [1, 2, 3]
    assert d["interest_total"] == "51.00" and len(d["payments"]) == 1 and d["restructurings"][0]["type"] == "Reprogramación"
    assert client.get("/api/ploans/123456789", headers=auth).status_code == 404

    p = client.get("/api/ploans/payments", headers=auth, params={"q": "R-1"}).json()
    assert p["total"] == 1 and p["data"][0]["amount"] == "117.00"


def test_schedule_matches_legacy_rule():
    from app.services.ploan_calc import schedule
    rows = schedule(Decimal("400"), Decimal("17"), 2, 30, date(2026, 11, 14))
    assert [(r.due_date, r.capital, r.interest, r.total) for r in rows] == [
        (date(2026, 12, 30), Decimal("200.00"), Decimal("34.00"), Decimal("234.00")),
        (date(2027, 1, 30), Decimal("200.00"), Decimal("34.00"), Decimal("234.00"))]
    rows = schedule(Decimal("200"), Decimal("17"), 17, 30, date(2027, 1, 5))
    assert sum(r.total for r in rows) == Decimal("234.00")  # la última absorbe el redondeo
    assert rows[0].total == Decimal("13.76") and rows[0].due_date == date(2027, 2, 28)  # febrero no tiene 30


def test_register_approve_and_reject(client, auth):
    from app.models import PLoanInstallment as I
    q = client.post("/api/ploans/quote", headers=auth, json={"amount": "300", "interest_rate": "17", "installment_count": 2,
                                                              "payment_day": 20}).json()["data"]
    assert (q["interest_total"], q["total_amount"], q["monthly_installment"]) == ("51.00", "351.00", "175.50")

    info = client.get("/api/ploans/customer/1", headers=auth).json()["data"]
    assert info["customer_id"] == 1 and info["suggested_payment_day"] in range(1, 32)

    body = {"customer_id": 1, "paymentmethod_id": 1, "amount": "300", "interest_rate": "17", "installment_count": 2,
            "payment_day": 20, "observation": "prueba"}
    r = client.post("/api/ploans", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    loan = r.json()["data"]
    assert loan["record_status"] == "Pendiente" and loan["code"] is None and loan["installments"] == []
    assert loan["interest_total"] == "51.00"  # antes de aprobar, el interés sale del total
    assert loan["id"] > 1_000_000

    r = client.post(f"/api/ploans/{loan['id']}/approve", headers=auth, json={})
    assert r.status_code == 200, r.json()
    ok = r.json()["data"]
    assert ok["record_status"] == "En curso" and ok["code"] and len(ok["installments"]) == 2
    assert ok["pending_amount"] == "351.00"
    with SessionLocal() as db:
        assert all(i.id > 100_000_000 for i in db.query(I).filter_by(loan_id=loan["id"]))
    # ya no está pendiente
    assert client.post(f"/api/ploans/{loan['id']}/approve", headers=auth, json={}).status_code == 409

    loan2 = client.post("/api/ploans", headers=auth, json=body).json()["data"]
    assert client.post(f"/api/ploans/{loan2['id']}/reject", headers=auth, json={"note": ""}).status_code == 422
    r = client.post(f"/api/ploans/{loan2['id']}/reject", headers=auth, json={"note": "Sin capacidad de pago"})
    assert r.status_code == 200 and r.json()["data"]["record_status"] == "Rechazado"
    assert "Sin capacidad de pago" in r.json()["data"]["observation"]


def test_personal_loans_have_their_own_payment_processor(client, auth):
    from app.models import PLoanInstallment as I, PLoanPayment as P
    with SessionLocal() as db:
        db.add(PLoan(id=900010, code="PP-0010", customer_id=1, doc_number="44556677", agreement_id=1, paymentmethod_id=1,
                     granted_amount=Decimal("200"), interest_rate=Decimal("17"), installment_count=2, payment_day=28,
                     monthly_installment=Decimal("117"), total_amount=Decimal("234"), record_status="En curso",
                     loan_status="Al día", approval_date=datetime(2028, 1, 5)))
        for n in (1, 2):
            db.add(I(id=900110 + n, loan_id=900010, num=n, due_date=date(2028, n + 1, 28), capital_amount=Decimal("100"),
                     interest_amount=Decimal("17"), total_amount=Decimal("117"), amount_to_pay=Decimal("117"),
                     paid_amount=Decimal(0), status="Pendiente"))
        db.commit()
    rows = client.get("/api/ploans/collect/pending", headers=auth, params={"year": 2028, "month": 2}).json()["data"]
    assert [(r["id"], r["kind"], r["contract"], r["pending"]) for r in rows] == [(-900111, "loan", "PP PP-0010", "117.00")]
    # la pantalla de créditos ya no los muestra ni los procesa
    rows = client.get("/api/collections/pending", headers=auth, params={"year": 2028, "month": 2}).json()["data"]
    assert all(r["kind"] == "credit" for r in rows)
    item = {"installment_id": -900111, "payment": "17", "date": "2028-02-28"}
    assert client.post("/api/collections/process", headers=auth, json={"items": [item]}).status_code == 422
    assert client.post("/api/ploans/collect/process", headers=auth, json={"items": [{**item, "installment_id": 1}]}).status_code == 422

    # descuento no permitido en préstamos
    bad = client.post("/api/ploans/collect/process", headers=auth, json={"items": [
        {"installment_id": -900111, "payment": "17", "discount": "5", "date": "2028-02-28"}]})
    assert bad.status_code == 422

    # cobra 17 de 117 y cierra: 100 pasan a una cuota nueva un mes después de la última
    r = client.post("/api/ploans/collect/process", headers=auth, json={"items": [
        {"installment_id": -900111, "payment": "17", "date": "2028-02-28", "close": True}]})
    assert r.status_code == 200, r.json()
    out = r.json()
    assert out["carried_over"] == 1 and out["payment_amount"] == "17.00"
    line = out["lines"][0]
    assert line["kind"] == "loan" and line["shortfall"] == "100.00" and line["carried_to"][0]["date"] == "2028-04-28"
    with SessionLocal() as db:
        first = db.get(I, 900111)
        assert (first.status, first.amount_to_pay, first.paid_amount) == ("Aplazada", Decimal("100.00"), Decimal("17.00"))
        new = db.query(I).filter_by(loan_id=900010, num=3).one()
        assert new.amount_to_pay == Decimal("100.00") and new.id > 100_000_000
        assert db.query(P).filter_by(loan_id=900010).one().status == "Pago parcial"
    d = client.get("/api/ploans/900010", headers=auth).json()["data"]
    assert d["pending_amount"] == "217.00"  # 234 - 17

    # cobrar el resto lo finaliza
    with SessionLocal() as db:
        ids = [-i.id for i in db.query(I).filter(I.loan_id == 900010, I.status == "Pendiente")]
        amounts = {-i.id: str(i.amount_to_pay) for i in db.query(I).filter(I.loan_id == 900010, I.status == "Pendiente")}
    r = client.post("/api/ploans/collect/process", headers=auth, json={"items": [
        {"installment_id": i, "payment": amounts[i], "date": "2028-05-30"} for i in ids]})
    assert r.status_code == 200 and r.json()["loans_paid"] == 1
    d = client.get("/api/ploans/900010", headers=auth).json()["data"]
    assert (d["record_status"], d["loan_status"], d["pending_amount"]) == ("Pagado", "Finalizado", "0.00")
    assert {i["status"] for i in d["installments"]} == {"Aplazada", "Pagada con retraso"}
    assert all(i["amount_to_pay"] == "0.00" for i in d["installments"] if i["status"] != "Aplazada")


def test_loan_processor_can_list_every_active_loan(client, auth):
    """«Todos los préstamos vigentes»: la próxima cuota de cada préstamo, aunque no venza en el mes elegido."""
    with SessionLocal() as db:
        db.add(PLoan(id=900020, code="PP-0020", customer_id=2, agreement_id=1, paymentmethod_id=1, granted_amount=Decimal("100"),
                     interest_rate=Decimal("17"), installment_count=2, total_amount=Decimal("117"), record_status="En curso",
                     loan_status="Al día", approval_date=datetime(2029, 5, 2)))
        for n in (1, 2):
            db.add(PLoanInstallment(id=900120 + n, loan_id=900020, num=n, due_date=date(2029, 5 + n, 30),
                                    capital_amount=Decimal("50"), interest_amount=Decimal("8.50"), total_amount=Decimal("58.50"),
                                    amount_to_pay=Decimal("58.50"), status="Pendiente"))
        db.commit()
    month = client.get("/api/ploans/collect/pending", headers=auth, params={"year": 2029, "month": 5}).json()["data"]
    assert -900121 not in {r["id"] for r in month}  # vence en junio
    allr = client.get("/api/ploans/collect/pending", headers=auth, params={"year": 2029, "month": 5, "next_only": True}).json()["data"]
    mine = [r for r in allr if r["credit_id"] == 900020]
    assert [r["id"] for r in mine] == [-900121]  # solo su próxima cuota
    assert len({r["credit_id"] for r in allr}) == len(allr)  # una fila por préstamo



def test_partially_paid_legacy_installment_shows_its_balance(client, auth):
    """En los datos copiados «a pagar» es el saldo: 234 = 23 por pagar + 211 pagado → se cobran 23."""
    with SessionLocal() as db:
        db.add(PLoan(id=900030, code="PP-0030", customer_id=2, agreement_id=1, paymentmethod_id=1, granted_amount=Decimal("200"),
                     interest_rate=Decimal("17"), installment_count=1, total_amount=Decimal("234"), record_status="En curso",
                     loan_status="Al día", approval_date=datetime(2030, 1, 4)))
        db.add(PLoanInstallment(id=900130, loan_id=900030, num=1, due_date=date(2030, 2, 28), capital_amount=Decimal("200"),
                                interest_amount=Decimal("34"), total_amount=Decimal("234"), amount_to_pay=Decimal("23"),
                                paid_amount=Decimal("211"), status="Pagada parcialmente"))
        db.commit()
    rows = client.get("/api/ploans/collect/pending", headers=auth, params={"year": 2030, "month": 2}).json()["data"]
    row = next(r for r in rows if r["id"] == -900130)
    assert (row["amount"], row["paid_amount"], row["pending"]) == ("234.00", "211.00", "23.00")
    assert client.get("/api/ploans/900030", headers=auth).json()["data"]["pending_amount"] == "23.00"
    r = client.post("/api/ploans/collect/process", headers=auth, json={"items": [
        {"installment_id": -900130, "payment": "23", "date": "2030-02-28"}]})
    assert r.status_code == 200 and r.json()["loans_paid"] == 1
    d = client.get("/api/ploans/900030", headers=auth).json()["data"]
    assert (d["record_status"], d["pending_amount"], d["paid_amount"]) == ("Pagado", "0.00", "234.00")


def test_delete_loan_with_admin_approval(client, auth):
    body = {"customer_id": 1, "paymentmethod_id": 1, "amount": "150", "interest_rate": "17", "installment_count": 1,
            "payment_day": 30}
    loan = client.post("/api/ploans", headers=auth, json=body).json()["data"]
    lid = loan["id"]
    assert client.post(f"/api/ploans/{lid}/approve", headers=auth, json={}).status_code == 200

    assert client.post(f"/api/ploans/{lid}/delete", headers=auth, json={"reason": ""}).status_code == 422
    r = client.post(f"/api/ploans/{lid}/delete", headers=auth, json={"reason": "Monto mal ingresado"})
    assert r.status_code == 201, r.json()
    req = r.json()["data"]
    assert req["entity_type"] == "ploan" and req["document"].startswith("Préstamo ") and req["amount"] == "150.00"
    assert client.post(f"/api/ploans/{lid}/delete", headers=auth, json={"reason": "otra vez"}).status_code == 409
    assert client.get(f"/api/ploans/{lid}", headers=auth).json()["data"]["deletion_pending"]["reason"] == "Monto mal ingresado"

    pend = client.get("/api/admin/deletion-requests", headers=auth, params={"status": "PENDING", "kind": "ploan"}).json()["data"]
    assert req["id"] in {x["id"] for x in pend}
    r = client.post(f"/api/admin/deletion-requests/{req['id']}/approve", headers=auth, json={})
    assert r.status_code == 200, r.json()
    assert client.get(f"/api/ploans/{lid}", headers=auth).status_code == 404
    rows = client.get("/api/ploans/collect/pending", headers=auth, params={"year": 2026, "month": 12, "next_only": True}).json()["data"]
    assert lid not in {x["credit_id"] for x in rows}
    with SessionLocal() as db:
        assert db.get(PLoan, lid).deleted and "Monto mal ingresado" in db.get(PLoan, lid).observation
        assert not any(i.active for i in db.query(PLoanInstallment).filter_by(loan_id=lid))


def test_loan_with_payments_cannot_be_deleted(client, auth):
    r = client.post("/api/ploans/900001/delete", headers=auth, json={"reason": "Prueba"})
    assert r.status_code == 409 and "pago" in r.json()["message"]


def test_credits_show_customer_personal_loans(client, auth):
    """En Créditos se ve si el socio también debe un préstamo personal."""
    rows = client.get("/api/credits", headers=auth, params={"customer_id": 1, "take": 5}).json()["data"]
    assert rows, "el socio 1 tiene créditos en las pruebas"
    r = rows[0]
    assert r["ploan_count"] >= 1 and float(r["ploan_debt"]) > 0  # PP-0001 sigue con cuotas por pagar
    d = client.get(f"/api/credits/{r['id']}", headers=auth).json()["data"]
    assert {x["code"] for x in d["ploans"]} >= {"PP-0001"}
    assert sum(float(x["debt"]) for x in d["ploans"]) == float(r["ploan_debt"])


def test_credits_excel_has_loans_column(client, auth):
    from io import BytesIO

    from openpyxl import load_workbook
    r = client.get("/api/credits/export.xlsx", headers=auth)
    assert r.status_code == 200
    ws = load_workbook(BytesIO(r.content)).active
    head = [c.value for c in ws[1]]
    col = head.index("Préstamos")
    assert head[col - 1] == "Deuda"
    api = {c["id"]: c for c in client.get("/api/credits", headers=auth, params={"take": 250}).json()["data"]}
    for row in ws.iter_rows(min_row=2):
        c = api.get(row[head.index("ID")].value)
        if c is None:
            continue
        v = row[col].value
        if c["ploan_count"]:
            assert v == float(c["ploan_debt"])
        else:
            assert v is None  # sin préstamo: celda vacía
