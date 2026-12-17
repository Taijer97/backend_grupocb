"""Periodos de pago (planilla de descuento). Corre al final: registra créditos propios con cuotas en 2032."""

from datetime import date
from decimal import Decimal
from io import BytesIO

TODAY = date.today().isoformat()


def _credit(client, auth, num, customer_id, amounts, agreement_id=1, method_id=1):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    total = sum(Decimal(a) for a in amounts)
    dates = [f"2032-{m:02d}-06" for m in range(1, len(amounts) + 1)]
    body = {"store_id": 1, "voucherpack_id": 1, "voucher_series": 8, "voucher_num": num, "date": TODAY,
            "customer_id": customer_id, "agreement_id": agreement_id, "paymentmethod_id": method_id, "salesman_id": 1,
            "lines": [{"product_id": prods["O-100"]["id"], "quantity": 1, "price": str(total), "description": "OTROS"}],
            "refinance": [], "installments": [{"date": d, "amount": a} for d, a in zip(dates, amounts)]}
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    return r.json()["data"]["id"]


def test_generate_refresh_close_and_files(client, auth):
    _credit(client, auth, 1, 1, ["250.00", "250.00"])
    _credit(client, auth, 2, 1, ["100.50"])
    _credit(client, auth, 3, 2, ["80.00"], method_id=2)  # otra forma de pago (OFICINA): no entra

    r = client.post("/api/deduction-batches", headers=auth, json={"year": 2032, "month": 1, "agreement_id": 1, "paymentmethod_id": 1, "include_loans": False})
    assert r.status_code == 201, r.json()
    b = r.json()["data"]
    assert b["includes_loan_deductions"] is False
    assert (b["credit_customer_count"], b["credit_amount"], b["total_amount"], b["closed"], b["version"]) == (2, "350.50", "350.50", False, 1)
    assert b["agreement"] == "CP" and b["paymentmethod"] == "PLANILLA"

    dup = client.post("/api/deduction-batches", headers=auth, json={"year": 2032, "month": 1, "agreement_id": 1, "paymentmethod_id": 1})
    assert dup.status_code == 409 and "Ya existe" in dup.json()["message"]

    # Detalle por socio: Ana con dos contratos
    lines = client.get(f"/api/deduction-batches/{b['id']}/lines", headers=auth).json()["data"]
    assert [(l["customer"], l["credits"], l["installments"], l["amount"]) for l in lines] == [
        ("ANA MARIA TORRES VELA", ["008-000001", "008-000002"], 2, "350.50")]

    # Nuevo crédito del convenio → «Actualizar» recalcula
    _credit(client, auth, 4, 2, ["99.50", "99.50"])
    r = client.post(f"/api/deduction-batches/{b['id']}/refresh", headers=auth)
    assert r.status_code == 200 and (r.json()["data"]["credit_customer_count"], r.json()["data"]["credit_amount"], r.json()["data"]["version"]) == (3, "450.00", 2)

    # Archivos
    txt = client.get(f"/api/deduction-batches/{b['id']}/file.txt", headers=auth)
    assert txt.status_code == 200 and "planilla-CP-2032-01.txt" in txt.headers["content-disposition"]
    rows = txt.text.strip().split("\r\n")
    assert len(rows) == 2 and rows[0].endswith("|ANA MARIA TORRES VELA|350.50")

    from openpyxl import load_workbook
    x = client.get(f"/api/deduction-batches/{b['id']}/file.xlsx", headers=auth)
    wb = load_workbook(BytesIO(x.content))
    assert wb.sheetnames == ["Planilla", "Por crédito"]
    plan = [[c.value for c in row] for row in wb["Planilla"].iter_rows()]
    assert plan[0] == ["N°", "CodMod", "Pad_Apepat", "Pad_Apemat", "Pad_Nombre", "Finicre", "TotalCre", "Cuotas", "Montodesc"]
    ana = plan[2]  # ordenado por apellidos: RAMOS, luego TORRES
    assert [r[0] for r in plan[1:]] == [1, 2] and ana[2:5] == ["TORRES", "VELA", "ANA MARIA"] and ana[8] == 350.5
    assert ana[6] == round(350.5 * ana[7], 2) and isinstance(ana[5], int) and len(str(ana[5])) == 8
    assert len([r for r in wb["Por crédito"].iter_rows(min_row=5) if r[4].value]) == 3

    assert client.get(f"/api/deduction-batches/{b['id']}", headers=auth).json()["data"]["version"] == 2

    # Listado y filtros
    lst = client.get("/api/deduction-batches?year=2032", headers=auth).json()
    assert lst["total"] == 1 and lst["data"][0]["id"] == b["id"]

    # Cerrar: ya no se actualiza ni elimina
    assert client.post(f"/api/deduction-batches/{b['id']}/close", headers=auth).json()["data"]["closed"] is True
    assert client.post(f"/api/deduction-batches/{b['id']}/refresh", headers=auth).status_code == 409
    assert client.delete(f"/api/deduction-batches/{b['id']}", headers=auth).status_code == 409


def test_delete_open_batch_allows_regenerating(client, auth):
    body = {"year": 2032, "month": 2, "agreement_id": 1, "paymentmethod_id": 1}
    first = client.post("/api/deduction-batches", headers=auth, json=body).json()["data"]
    assert first["credit_customer_count"] == 2 and first["credit_amount"] == "349.50"  # 250 + 99.50
    assert client.delete(f"/api/deduction-batches/{first['id']}", headers=auth).status_code == 204
    assert client.get(f"/api/deduction-batches/{first['id']}/lines", headers=auth).status_code == 404
    again = client.post("/api/deduction-batches", headers=auth, json=body)
    assert again.status_code == 201 and again.json()["data"]["id"] != first["id"]


def _loan(loan_id, code, customer_id, amount, status="Pendiente", record_status="En curso", agreement_id=1):
    from app.database import SessionLocal
    from app.models import PLoan, PLoanInstallment
    with SessionLocal() as db:
        db.add(PLoan(id=loan_id, code=code, customer_id=customer_id, doc_number="00000000", agreement_id=agreement_id,
                     paymentmethod_id=1, granted_amount=Decimal(amount), installment_count=1, total_amount=Decimal(amount),
                     record_status=record_status, loan_status="Al día"))
        db.add(PLoanInstallment(id=loan_id, loan_id=loan_id, num=1, due_date=date(2032, 3, 15), total_amount=Decimal(amount),
                                amount_to_pay=Decimal(amount), status=status))
        db.commit()


def test_payroll_includes_personal_loans(client, auth):
    """Como «Generar Planillas» de Gnsis 2: créditos + préstamos del mes, por socio, en pantalla y archivos."""
    _credit(client, auth, 12, 1, ["0.01", "0.01", "300.00"])  # cuota de marzo 2032: 300
    _loan(910001, "PP-9001", 1, "120.00")                     # Ana: crédito + préstamo
    _loan(910002, "PP-9002", 2, "80.00")                      # otro socio, solo préstamo
    _loan(910003, "PP-9003", 2, "55.00", status="Aplazada")   # aplazada: no entra
    _loan(910004, "PP-9004", 2, "40.00", record_status="Rechazado")

    r = client.post("/api/deduction-batches", headers=auth, json={"year": 2032, "month": 3, "agreement_id": 1, "paymentmethod_id": 1})
    assert r.status_code == 201, r.json()
    b = r.json()["data"]
    assert b["includes_loan_deductions"] is True
    assert (b["credit_customer_count"], b["credit_amount"], b["loan_customer_count"], b["loan_amount"]) == (1, "300.00", 2, "200.00")
    assert (b["total_customer_count"], b["total_amount"]) == (3, "500.00")

    lines = {l["customer_id"]: l for l in client.get(f"/api/deduction-batches/{b['id']}/lines", headers=auth).json()["data"]}
    assert (lines[1]["credits"], lines[1]["loans"], lines[1]["credit_amount"], lines[1]["loan_amount"], lines[1]["amount"]) == (
        ["008-000012"], ["PP-9001"], "300.00", "120.00", "420.00")
    assert (lines[2]["credits"], lines[2]["loans"], lines[2]["amount"]) == ([], ["PP-9002"], "80.00")

    txt = client.get(f"/api/deduction-batches/{b['id']}/file.txt", headers=auth).text
    assert sorted(r.rsplit("|", 1)[1] for r in txt.strip().split("\r\n")) == ["420.00", "80.00"]

    from openpyxl import load_workbook
    wb = load_workbook(BytesIO(client.get(f"/api/deduction-batches/{b['id']}/file.xlsx", headers=auth).content))
    assert wb.sheetnames == ["Planilla", "Por crédito", "Por préstamo"]
    plan = [[c.value for c in row] for row in wb["Planilla"].iter_rows(min_row=2)]
    assert sorted(r[8] for r in plan) == [80.0, 420.0]
    solo_prestamo = next(r for r in plan if r[8] == 80.0)
    assert solo_prestamo[7] >= 1 and solo_prestamo[6] == round(80.0 * solo_prestamo[7], 2)
    assert len([r for r in wb["Por préstamo"].iter_rows(min_row=5) if r[4].value]) == 2

    # Limpieza: estos préstamos no deben afectar a las pruebas de préstamos personales
    from sqlalchemy import delete
    from app.database import SessionLocal
    from app.models import PLoan, PLoanInstallment
    ids = (910001, 910002, 910003, 910004)
    with SessionLocal() as db:
        db.execute(delete(PLoanInstallment).where(PLoanInstallment.loan_id.in_(ids)))
        db.execute(delete(PLoan).where(PLoan.id.in_(ids)))
        db.commit()
