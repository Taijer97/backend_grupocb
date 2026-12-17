"""Importación del reporte REM009 de la UGEL en Procesar pagos. Corre al final: créditos propios con cuotas en 2033."""

from datetime import date

TODAY = date.today().isoformat()

HEADER = """MINISTERIO DE EDUCACION                                                   Pag. 1 de 1
DRE UCAYALI                            REPORTE DE UTILIDAD
                                     EN*** UGEL - CORONEL PORTILLO ***
REM009.SQR                                                           PERIODO: 02-2033
CODIGO DE PLANILLA                                                   FECHA  :13/02/2033
RZPAN       SERVIDOR          PLAZA APELLIDOS Y NOMBRES             G-S  Q TS F D NivMag  MULIPLESCB
-----------------------------------------------------------------------------------------------
"""


def line(codmod, name, amount):
    return f"EN-18-2-460 {codmod}-305008 0000 {name[:31]:<31}  00-  72 2 2 * G {amount:>11}"


def _credit(client, auth, num, customer_id, amounts):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    total = sum(float(a) for a in amounts)
    body = {"store_id": 1, "voucherpack_id": 1, "voucher_series": 9, "voucher_num": num, "date": TODAY,
            "customer_id": customer_id, "agreement_id": 1, "paymentmethod_id": 1, "salesman_id": 1,
            "lines": [{"product_id": prods["O-100"]["id"], "quantity": 1, "price": f"{total:.2f}", "description": "OTROS"}],
            "refinance": [], "installments": [{"date": f"2033-{m:02d}-06", "amount": a} for m, a in enumerate(amounts, 1)]}
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    return r.json()["data"]["id"]


def _settle_older_debts(client, auth):
    """Las pruebas anteriores dejan cuotas abiertas (2031-2032) que absorberían lo descontado: se pagan antes."""
    old = client.get("/api/collections/pending?year=2032&month=12&include_overdue=true&paymentmethod_id=1", headers=auth).json()["data"]
    if old:
        items = [{"installment_id": r["id"], "payment": r["pending"], "discount": "0", "date": TODAY, "close": True} for r in old]
        assert client.post("/api/collections/process", headers=auth, json={"items": items}).status_code == 200


def test_import_ugel_report(client, auth):
    _settle_older_debts(client, auth)
    _credit(client, auth, 1, 1, ["300.00", "300.00", "300.00"])  # Ana: enero atrasado + febrero
    _credit(client, auth, 2, 2, ["120.00", "120.00"])             # Luis: no figura en el archivo

    content = (HEADER + "\r\n".join([
        line("1044556677", "TORRES VELA ANA MARIA", "450.00"),   # enero 300 + 150 de febrero
        line("9999999999", "DESCONOCIDO PEREZ JUAN", "80.00"),
    ]) + "\r\n\f\r\n----\r\nTOTAL de Registros Procesados ...      2\r\n").replace("Ñ", "¥")

    bad = client.post("/api/collections/import-ugel", headers=auth, json={"filename": "x.txt", "content": "hola"})
    assert bad.status_code == 422 and "PERIODO" in bad.json()["message"]

    r = client.post("/api/collections/import-ugel", headers=auth, json={"filename": "1535-CB-FEB2033.txt", "content": content})
    assert r.status_code == 200, r.json()
    d = r.json()
    assert (d["year"], d["month"], d["report_date"], d["entity"], d["discountcode"]) == (2033, 2, "2033-02-13", "UGEL - CORONEL PORTILLO", "1535")
    assert d["agreements"] == ["CP"]
    assert (d["file_count"], d["declared_count"], d["file_total"], d["allocated_total"], d["excess_total"]) == (2, 2, "530.00", "450.00", "80.00")

    by = {l["codmod"]: l for l in d["lines"]}
    assert by["1044556677"]["status"] == "partial_debt" and by["1044556677"]["allocated"] == "450.00"
    assert by["9999999999"]["status"] == "not_found"

    rows = {(r["customer_id"], r["month"]): r for r in d["rows"]}
    jan, feb = rows[(1, 1)], rows[(1, 2)]
    assert d["suggested"][str(jan["id"])] == "300.00" and d["suggested"][str(feb["id"])] == "150.00"
    assert (2, 2) in rows and str(rows[(2, 2)]["id"]) not in d["suggested"]  # Luis: fila del mes, sin monto
    assert [(m["customer_id"], m["pending"]) for m in d["missing"]] == [(2, "120.00")]

    # Con lo propuesto, Procesar pagos registra todo
    items = [{"installment_id": int(i), "payment": a, "discount": "0", "date": "2033-02-13", "close": True}
             for i, a in d["suggested"].items()]
    res = client.post("/api/collections/process", headers=auth, json={"items": items}).json()
    assert (res["processed"], res["payment_amount"], res["carried_over"], res["carried_amount"]) == (2, "450.00", 1, "150.00")

    # Reimportar: ya no hay cuotas vencidas hasta febrero (la adicional vence en abril) → sin deuda, todo sobra
    again = client.post("/api/collections/import-ugel", headers=auth, json={"filename": "1535.txt", "content": content}).json()
    ana = next(l for l in again["lines"] if l["codmod"] == "1044556677")
    assert (ana["status"], ana["allocated"], ana["excess"]) == ("no_debt", "0.00", "450.00")


def test_import_ugel_in_personal_loans_screen(client, auth):
    """Cada pantalla cruza el archivo solo con sus cuotas: créditos en Cobranzas, préstamos en Préstamos personales."""
    from datetime import datetime
    from decimal import Decimal

    from app.database import SessionLocal
    from app.models import PLoan, PLoanInstallment

    with SessionLocal() as db:
        db.add(PLoan(id=900050, code="PP-0050", customer_id=1, agreement_id=1, paymentmethod_id=1,
                     granted_amount=Decimal("100"), interest_rate=Decimal("17"), installment_count=1, payment_day=28,
                     total_amount=Decimal("117"), record_status="En curso", loan_status="Al día",
                     approval_date=datetime(2033, 2, 1)))
        db.add(PLoanInstallment(id=900150, loan_id=900050, num=1, due_date=date(2033, 3, 28), capital_amount=Decimal("100"),
                                interest_amount=Decimal("17"), total_amount=Decimal("117"), amount_to_pay=Decimal("117"),
                                status="Pendiente"))
        db.commit()
    content = (HEADER.replace("02-2033", "03-2033").replace("13/02/2033", "13/03/2033")
               + line("1044556677", "TORRES VELA ANA MARIA", "417.00") + "\r\n")
    d = client.post("/api/ploans/collect/import-ugel", headers=auth, json={"filename": "1535.txt", "content": content}).json()
    assert {r["kind"] for r in d["rows"]} == {"loan"} and -900150 in {r["id"] for r in d["rows"]}
    ana = d["lines"][0]  # solo se aplica a cuotas de préstamos (las de pruebas anteriores, de la más antigua)
    assert Decimal(ana["allocated"]) == sum(Decimal(v) for v in d["suggested"].values())
    assert Decimal(ana["allocated"]) + Decimal(ana["excess"]) == Decimal("417.00")
    d = client.post("/api/collections/import-ugel", headers=auth, json={"filename": "1535.txt", "content": content}).json()
    assert all(r["kind"] == "credit" for r in d["rows"]) and "-900150" not in d["suggested"]
    assert d["lines"][0]["allocated"] == "300.00"
