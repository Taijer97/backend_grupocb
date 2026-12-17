"""Cobranzas: procesar pagos de cuotas y reporte de créditos por cobrar (corre al final: agrega créditos).

Se registra un contrato propio con cuotas en 2031 para no depender de los créditos del seed."""

from datetime import date
from decimal import Decimal
from io import BytesIO

from app.database import SessionLocal
from app.models import Credit, Discount, Installment, InstallmentComp, Payment

TODAY = date.today().isoformat()
DATES = ["2031-01-06", "2031-02-06", "2031-03-06"]


def _new_credit(client, auth, num):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    body = {"store_id": 1, "voucherpack_id": 1, "voucher_series": 7, "voucher_num": num, "date": TODAY,
            "customer_id": 1, "agreement_id": 1, "paymentmethod_id": 1, "salesman_id": 1, "note": "cobranza",
            "lines": [{"product_id": prods["O-100"]["id"], "quantity": 1, "price": "900.00", "description": "OTROS"}],
            "refinance": [], "installments": [{"date": d, "amount": "300.00"} for d in DATES]}
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    return r.json()["data"]["id"]


def _pending(client, auth, month, **params):
    r = client.get("/api/collections/pending", headers=auth, params={"year": 2031, "month": month, **params})
    assert r.status_code == 200, r.json()
    return r.json()


def _inst(credit_id):
    with SessionLocal() as db:
        return {i.num: i for i in db.query(Installment).filter_by(credit_id=credit_id).order_by(Installment.num)}


def test_pending_lists_open_installments_of_the_month(client, auth):
    cid = _new_credit(client, auth, 9001)
    res = _pending(client, auth, 1, agreement_id=1, paymentmethod_id=1)
    rows = [r for r in res["data"] if r["credit_id"] == cid]
    assert len(rows) == 1
    r = rows[0]
    assert (r["num"], r["amount"], r["pending"], r["contract"], r["num_installments"]) == (1, "300.00", "300.00", "007-009001", 3)
    assert res["summary"]["count"] >= 1
    # búsqueda por número de contrato y por nombre
    assert any(x["credit_id"] == cid for x in _pending(client, auth, 1, q="9001")["data"])
    assert not _pending(client, auth, 1, q="nadie-se-llama-asi")["data"]


def test_process_full_partial_carry_and_discount(client, auth):
    cid = _new_credit(client, auth, 9002)
    inst = _inst(cid)
    i1, i2, i3 = inst[1].id, inst[2].id, inst[3].id

    # Cuota 1: pago completo → se cierra. Cuota 2: pago parcial y cerrar → saldo a cuota adicional.
    # Cuota 3: pago parcial sin cerrar → queda abierta.
    r = client.post("/api/collections/process", headers=auth, json={"items": [
        {"installment_id": i1, "payment": "300.00", "date": DATES[0]},
        {"installment_id": i2, "payment": "120.50", "date": DATES[1], "close": True, "note": "planilla feb"},
        {"installment_id": i3, "payment": "100.00", "date": DATES[2], "close": False},
    ]})
    assert r.status_code == 200, r.json()
    res = r.json()
    assert res["processed"] == 3 and res["payments"] == 3 and res["closed"] == 2
    assert res["carried_over"] == 1 and Decimal(res["carried_amount"]) == Decimal("179.50")
    assert Decimal(res["payment_amount"]) == Decimal("520.50") and res["credits_paid"] == 0
    # Detalle para el reporte final: qué pasó con cada cuota
    lines = {l["num"]: l for l in res["lines"]}
    assert [(lines[n]["outcome"], lines[n]["shortfall"]) for n in (1, 2, 3)] == [
        ("paid", "0.00"), ("carried", "179.50"), ("open", "200.00")]
    assert (lines[2]["pending_before"], lines[2]["payment"]) == ("300.00", "120.50")
    assert lines[2]["carried_to"] == [{"num": 4, "date": "2031-04-06", "amount": "179.50", "new": True, "total": "179.50"}]
    assert lines[1]["contract"] and lines[1]["customer"] and lines[2]["note"] == "planilla feb"
    assert not any(l["credit_paid"] for l in res["lines"])

    inst = _inst(cid)
    assert inst[1].closed and inst[2].closed and not inst[3].closed
    extra = inst[4]
    assert extra.additional and not extra.closed and extra.amount == Decimal("179.50")
    assert extra.date == date(2031, 4, 6) and (extra.year, extra.month, extra.day) == (2031, 4, 6)
    with SessionLocal() as db:
        comp = db.query(InstallmentComp).filter_by(origin_id=i2).one()
        assert comp.target_id == extra.id and comp.amount == Decimal("179.50")
        pay = db.query(Payment).filter_by(installment_id=i2).one()
        assert (pay.amount, pay.paymentmethod_id, pay.agreement_id, pay.customer_id, pay.note) == (
            Decimal("120.50"), 1, 1, 1, "planilla feb")

    # Saldos en el detalle del crédito: 200 (cuota 3) + 179.50 (adicional)
    c = client.get(f"/api/credits/{cid}", headers=auth).json()["data"]
    assert Decimal(c["debt"]) == Decimal("379.50")

    # Ya cerrada → error; más de lo pendiente → error; nada que hacer → error. Nada se guarda.
    for items, msg in [
        ([{"installment_id": i1, "payment": "1", "date": DATES[0]}], "ya está cerrada"),
        ([{"installment_id": i3, "payment": "250", "date": DATES[2]}], "supera lo pendiente"),
        ([{"installment_id": i3, "date": DATES[2], "close": False}], "nada que registrar"),
        ([{"installment_id": i3, "payment": "1", "date": DATES[2]}, {"installment_id": i3, "payment": "1", "date": DATES[2]}], "repetidas"),
    ]:
        r = client.post("/api/collections/process", headers=auth, json={"items": items})
        assert r.status_code == 422 and msg in r.json()["message"], r.json()

    # Cuota 3: 150 de pago + 50 de descuento → cubierta y cerrada. Adicional: se paga → crédito cancelado.
    r = client.post("/api/collections/process", headers=auth, json={"items": [
        {"installment_id": i3, "payment": "150", "discount": "50", "date": DATES[2]},
        {"installment_id": extra.id, "payment": "179.50", "date": "2031-04-06"},
    ]})
    assert r.status_code == 200, r.json()
    assert r.json()["credits_paid"] == 1 and Decimal(r.json()["discount_amount"]) == Decimal("50")
    assert all(l["credit_paid"] and l["outcome"] == "paid" for l in r.json()["lines"])
    with SessionLocal() as db:
        assert db.get(Credit, cid).paid is True
        assert db.query(Discount).filter_by(installment_id=i3).one().amount == Decimal("50.00")
    c = client.get(f"/api/credits/{cid}", headers=auth).json()["data"]
    assert Decimal(c["debt"]) == 0 and c["status"] == "PAID"
    cuota3 = next(i for i in c["installments"] if i["num"] == 3)
    assert (cuota3["paid_amount"], cuota3["discounted_amount"], cuota3["debt"]) == ("250.00", "50.00", "0.00")
    assert not [r for r in _pending(client, auth, 3)["data"] if r["credit_id"] == cid]


def test_previous_debt_and_overdue_option(client, auth):
    cid = _new_credit(client, auth, 9003)
    feb = [r for r in _pending(client, auth, 2)["data"] if r["credit_id"] == cid]
    assert len(feb) == 1 and feb[0]["previous_debt"] == "300.00"  # la cuota de enero sigue impaga
    both = [r for r in _pending(client, auth, 2, include_overdue="true")["data"] if r["credit_id"] == cid]
    assert [r["num"] for r in both] == [1, 2]


def test_report_xlsx(client, auth):
    from openpyxl import load_workbook

    r = client.get("/api/collections/report.xlsx", headers=auth, params={"year": 2031, "month": 2, "agreement_id": 1})
    assert r.status_code == 200
    assert "creditos-por-cobrar-2031-02" in r.headers["content-disposition"]
    ws = load_workbook(BytesIO(r.content)).active
    values = [[c.value for c in row] for row in ws.iter_rows()]
    assert values[0][0] == "CRÉDITOS POR COBRAR — FEBRERO 2031"
    assert values[3][:4] == ["N°", "Cód. modular", "DNI", "Socio"]
    assert any(v and v[5] == "007-009003" for v in values[4:])
    assert str(values[-1][3]).startswith("TOTAL")


def test_process_report_xlsx(client, auth):
    from openpyxl import load_workbook

    body = {"title": "Reporte de proceso de pagos", "subtitle": "Febrero 2031", "summary": [{"label": "Total cobrado", "value": 520.5, "money": True}, {"label": "Cuotas", "value": 3}],
            "sections": [{"title": "Faltantes", "columns": ["Socio", "Faltante"], "money_columns": [1],
                          "rows": [["ANA", 179.5], ["LUIS", 200]], "total_row": ["TOTAL", 379.5]},
                         {"title": "Excesos: [UGEL]", "columns": ["Socio", "Exceso"], "money_columns": [1], "rows": []}]}
    r = client.post("/api/collections/process-report.xlsx", headers=auth, json=body)
    assert r.status_code == 200 and "reporte-proceso-pagos" in r.headers["content-disposition"]
    wb = load_workbook(BytesIO(r.content))
    assert wb.sheetnames == ["Resumen", "Faltantes", "Excesos UGEL"]
    assert [c.value for c in wb["Resumen"]["A4:B4"][0]] == ["Total cobrado", 520.5]
    assert [[c.value for c in row] for row in wb["Faltantes"].iter_rows(min_row=2)] == [
        ["Socio", "Faltante"], ["ANA", 179.5], ["LUIS", 200], ["TOTAL", 379.5]]


def test_shortfall_tops_up_last_additional_installment(client, auth):
    """Como el sistema anterior: el faltante completa la última cuota adicional hasta la cuota normal y lo que
    sobra pasa a una adicional nueva (caso real: cuota 516.66, descontaron 130.48 y luego 95.67)."""
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    dates = ["2034-01-06", "2034-02-06", "2034-03-06"]
    body = {"store_id": 1, "voucher_series": 7, "voucher_num": 9100, "date": TODAY, "customer_id": 2, "agreement_id": 1,
            "paymentmethod_id": 1, "salesman_id": 1,
            "lines": [{"product_id": prods["O-100"]["id"], "quantity": 1, "price": "1549.98", "description": "OTROS"}],
            "refinance": [], "installments": [{"date": d, "amount": "516.66"} for d in dates]}
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    cid = r.json()["data"]["id"]
    inst = _inst(cid)
    process = lambda i, pay, d: client.post("/api/collections/process", headers=auth, json={"items": [  # noqa: E731
        {"installment_id": inst[i].id, "payment": pay, "date": d, "close": True}]})

    # Cuota 1: descontaron 130.48 → faltante 386.18 a una adicional nueva (la última cuota no es adicional)
    r = process(1, "130.48", dates[0])
    assert r.status_code == 200, r.json()
    assert r.json()["lines"][0]["carried_to"] == [{"num": 4, "date": "2034-04-06", "amount": "386.18", "new": True, "total": "386.18"}]
    # Cuota 2: descontaron 95.67 → faltante 420.99: 130.48 completan la cuota 4 (516.66) y 290.51 van a la cuota 5
    r = process(2, "95.67", dates[1])
    assert r.status_code == 200, r.json()
    assert r.json()["lines"][0]["carried_to"] == [
        {"num": 4, "date": "2034-04-06", "amount": "130.48", "new": False, "total": "516.66"},
        {"num": 5, "date": "2034-05-06", "amount": "290.51", "new": True, "total": "290.51"}]
    inst = _inst(cid)
    assert [(n, i.amount, i.additional) for n, i in inst.items() if n >= 4] == [
        (4, Decimal("516.66"), True), (5, Decimal("290.51"), True)]
    with SessionLocal() as db:
        comps = sorted((c.target_id, c.amount) for c in db.query(InstallmentComp).filter_by(origin_id=inst[2].id))
        assert comps == [(inst[4].id, Decimal("130.48")), (inst[5].id, Decimal("290.51"))]
    # La deuda total no cambia: 3 × 516.66 − lo cobrado
    c = client.get(f"/api/credits/{cid}", headers=auth).json()["data"]
    assert Decimal(c["debt"]) == Decimal("1549.98") - Decimal("130.48") - Decimal("95.67")

    # Una adicional que ya está completa no se toca: el faltante va a otra nueva
    r = process(3, "500.00", dates[2])
    assert r.json()["lines"][0]["carried_to"] == [
        {"num": 5, "date": "2034-05-06", "amount": "16.66", "new": False, "total": "307.17"}]


def test_refinanced_in_process_installment_accepts_its_own_date(client, auth):
    """Contrato de hoy cuya cuota 1 es de antes (cuota en proceso traída de la refinanciación): se cobra con la
    fecha de esa cuota; antes de la cuota sigue sin aceptarse."""
    from datetime import timedelta
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    before = (date.today() - timedelta(days=10)).isoformat()
    body = {"store_id": 1, "voucherpack_id": 1, "voucher_series": 7, "voucher_num": 9201, "date": TODAY,
            "customer_id": 1, "agreement_id": 1, "paymentmethod_id": 1, "salesman_id": 1, "note": "en proceso",
            "lines": [{"product_id": prods["O-100"]["id"], "quantity": 1, "price": "200.00", "description": "OTROS"}],
            "refinance": [], "installments": [{"date": TODAY, "amount": "100.00"}, {"date": "2035-01-06", "amount": "100.00"}]}
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    i1 = _inst(r.json()["data"]["id"])[1].id
    with SessionLocal() as db:  # así la deja la opción «cuota en proceso» de la refinanciación
        db.get(Installment, i1).date = date.fromisoformat(before)
        db.commit()
    too_early = (date.today() - timedelta(days=11)).isoformat()
    r = client.post("/api/collections/process", headers=auth, json={"items": [{"installment_id": i1, "payment": "100.00", "date": too_early}]})
    assert r.status_code == 422 and "anterior al crédito y a la cuota" in r.json()["message"]
    r = client.post("/api/collections/process", headers=auth, json={"items": [{"installment_id": i1, "payment": "100.00", "date": before}]})
    assert r.status_code == 200, r.json()
