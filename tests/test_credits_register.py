"""Registro de contratos. Corre después de test_credits.py (que cuenta los créditos del seed)."""

from calendar import monthrange
from datetime import date

from app.database import SessionLocal
from app.models import Contract, CreditAudit, InvUnitHistory, Sale, SaleDetail, Stock, StockMvt

TODAY = date.today().isoformat()


def _ctx(client, auth):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    sup = client.get("/api/suppliers", headers=auth).json()["data"][0]
    locs = {l["type_code"]: l["id"] for l in client.get("/api/locations", headers=auth).json()["data"]}
    return prods, sup, locs["STORE"]


def _buy_into_store(client, auth, num, lines):
    prods, sup, st = _ctx(client, auth)
    body = {"location_id": st, "supplier_id": sup["id"], "voucher_type": "I", "voucher_series": 88, "voucher_num": num,
            "date": TODAY, "tax_free": True, "lines": lines}
    r = client.post("/api/buys", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    return prods, st


def _stock_qty(product_id, location_id):
    with SessionLocal() as db:
        s = db.query(Stock).filter_by(product_id=product_id, location_id=location_id).one_or_none()
        return s.quantity if s else None


def _contract(**over):
    # Sin talonario: el formulario ya no lo pide y se usa el de contratos vigente (1 en el seed)
    body = {"store_id": 1, "voucher_series": 1, "voucher_num": 500, "date": TODAY,
            "customer_id": 1, "agreement_id": 1, "paymentmethod_id": 1, "salesman_id": 1, "note": "Prueba",
            "lines": [], "refinance": [], "installments": []}
    body.update(over)
    return body


def _months(n):
    d = date.today()
    out = []
    for k in range(n):
        y, m = divmod(d.month - 1 + k, 12)
        out.append(date(d.year + y, m + 1, min(d.day, monthrange(d.year + y, m + 1)[1])).isoformat())
    return out


def test_customer_search_and_refinanceable(client, auth):
    rows = client.get("/api/customers?q=torres", headers=auth).json()["data"]
    assert [c["name"] for c in rows] == ["ANA MARIA TORRES VELA"]
    assert rows[0]["codmod"] == "1044556677" and rows[0]["agreement"] == "CP"
    assert client.get("/api/customers?q=4455", headers=auth).json()["data"][0]["id"] == 1  # por DNI

    # El crédito 1 ya fue refinanciado y el 2 es de otro socio: solo queda el 3, con saldo 2200
    ref = client.get("/api/customers/1/refinanceable", headers=auth).json()["data"]
    assert [(r["id"], r["debt"], r["description"]) for r in ref] == [(3, "2200.00", "CONTRATO N°001-000103 - CP")]
    assert client.get("/api/voucherpacks", headers=auth).json()["data"][0]["shortname"] == "UGELCP"
    assert client.get("/api/employees", headers=auth).json()["total"] >= 1


def test_register_contract_with_refinance_stock_and_units(client, auth):
    prods, st = _buy_into_store(client, auth, 1, [
        {"product_id": _ctx(client, auth)[0]["HOG-003"]["id"], "quantity": 5, "buyprice": "80.00"},
        {"product_id": _ctx(client, auth)[0]["TEC-002"]["id"], "quantity": 1, "buyprice": "1500.00",
         "units": [{"identifiers": [{"template_line_id": 1, "value": "LAP-900"}]}]},
    ])
    ollas, laptop, deuda = prods["HOG-003"], prods["TEC-002"], prods["O-001"]
    ollas_before = _stock_qty(ollas["id"], st)
    unit = client.get(f"/api/inv/units/available?product_id={laptop['id']}&location_id={st}", headers=auth).json()["data"][0]
    dates = _months(4)
    body = _contract(
        refinance=[{"credit_id": 3, "amount": "2200.00"}],
        lines=[{"product_id": laptop["id"], "quantity": 1, "price": "1900.00", "unit_ids": [unit["id"]]},
               {"product_id": ollas["id"], "quantity": 2, "price": "150.00", "description": "JUEGO DE OLLAS X5"}],
        installments=[{"date": dates[0], "amount": "1100.00"}, {"date": dates[1], "amount": "1100.00"},
                      {"date": dates[2], "amount": "1100.00"}, {"date": dates[3], "amount": "1100.00"}],
    )
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    c = r.json()["data"]
    assert (c["contract"], c["amount"], c["debt"], c["status"]) == ("001-000500", "4400.00", "4400.00", "PENDING")
    assert c["refinances"] == [3] and c["num_installments"] == 4 and c["installment_amount"] == "1100.00"
    assert [(l["product_code"], l["total"], l["refinanced_credit_id"]) for l in c["lines"]] == [
        ("O-001", "2200.00", 3), ("TEC-002", "1900.00", None), ("HOG-003", "300.00", None)]
    assert c["lines"][1]["units"] == [{"Nº Serie": "LAP-900"}]
    assert c["cus_name"] == "ANA MARIA TORRES VELA" and c["salesman"]

    # El crédito refinanciado no se toca, pero ahora figura como refinanciado
    old = client.get("/api/credits/3", headers=auth).json()["data"]
    assert old["status"] == "REFINANCED" and old["refinanced_into"] == c["id"] and old["debt"] == "2200.00"
    # Solo queda refinanciable el crédito nuevo
    assert [x["id"] for x in client.get("/api/customers/1/refinanceable", headers=auth).json()["data"]] == [c["id"]]

    # Stock: salen de la tienda; la DEUDA queda en negativo; el equipo queda vendido
    assert _stock_qty(ollas["id"], st) == ollas_before - 2 and _stock_qty(deuda["id"], st) == -1
    assert client.get(f"/api/inv/units/available?product_id={laptop['id']}&location_id={st}", headers=auth).json()["data"] == []

    with SessionLocal() as db:
        ct = db.query(Contract).filter_by(voucher_num=500).one()
        assert (ct.cus_employeecode, ct.cus_employeesubcode, ct.cus_lastname) == ("1044556677", "10445566", "TORRES VELA")
        assert ct.cus_workcenter_location == "UCAYALI - CORONEL PORTILLO - CALLERIA"
        assert ct.remaining_amount == ct.amount and ct.fixedinstallments is True and ct.payment_freq == "M"
        sale = db.query(Sale).filter_by(credit_id=c["id"]).one()
        assert sale.voucher_type == "C" and sale.subtotal == 0 and str(sale.total) == "4400.00"
        lines = db.query(SaleDetail).filter_by(sale_id=sale.id).all()
        assert all(db.query(StockMvt).filter_by(saledetail_id=l.id, type="O").count() == 1 for l in lines)
        hist = db.query(InvUnitHistory).filter_by(unit_id=unit["id"], action_type="UNIT_SOLD").one()
        assert f'"salesOrderLineId": {lines[1].id}' in hist.changes
        assert db.query(CreditAudit).filter_by(credit_id=c["id"]).count() == 1

    # Mismo número de talonario → conflicto; refinanciar otra vez el 3 → conflicto
    assert client.post("/api/contracts", headers=auth, json=body).status_code == 409
    again = _contract(voucher_num=501, refinance=[{"credit_id": 3, "amount": "100.00"}],
                      installments=[{"date": dates[0], "amount": "100.00"}])
    assert client.post("/api/contracts", headers=auth, json=again).status_code == 409


def test_contract_validations(client, auth):
    prods, _sup, st = _ctx(client, auth)
    ollas, tv = prods["HOG-003"], prods["TEC-003"]
    d = _months(2)
    post = lambda **kw: client.post("/api/contracts", headers=auth, json=_contract(voucher_num=600, **kw))  # noqa: E731
    one_line = [{"product_id": ollas["id"], "quantity": 1, "price": "150.00"}]

    # Las cuotas deben sumar el monto
    r = post(lines=one_line, installments=[{"date": d[0], "amount": "100.00"}])
    assert r.status_code == 422 and "deben sumar 150.00" in r.json()["message"]
    # Fechas en orden
    r = post(lines=one_line, installments=[{"date": d[1], "amount": "75.00"}, {"date": d[0], "amount": "75.00"}])
    assert r.status_code == 422
    # Sin stock suficiente en la tienda
    r = post(lines=[{"product_id": ollas["id"], "quantity": 99, "price": "1.00"}], installments=[{"date": d[0], "amount": "99.00"}])
    assert r.status_code == 409 and "No hay stock suficiente" in r.json()["message"]
    # Equipo con serie sin elegir
    r = post(lines=[{"product_id": tv["id"], "quantity": 1, "price": "10.00"}], installments=[{"date": d[0], "amount": "10.00"}])
    assert r.status_code == 422
    # Crédito de otro socio
    r = post(refinance=[{"credit_id": 2, "amount": "1.00"}], installments=[{"date": d[0], "amount": "1.00"}])
    assert r.status_code == 422
    # Nada que vender
    assert post(installments=[{"date": d[0], "amount": "1.00"}]).status_code == 422
    # Nada quedó registrado
    with SessionLocal() as db:
        assert db.query(Contract).filter_by(voucher_num=600).count() == 0


def test_downpayment_creates_payment_without_installment(client, auth):
    prods, _sup, _st = _ctx(client, auth)
    d = _months(2)
    body = _contract(voucher_num=700, customer_id=2, downpayment="50.00",
                     lines=[{"product_id": prods["HOG-003"]["id"], "quantity": 1, "price": "150.00"}],
                     installments=[{"date": d[0], "amount": "50.00"}, {"date": d[1], "amount": "50.00"}])
    r = client.post("/api/contracts", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    c = r.json()["data"]
    assert (c["amount"], c["downpayment"], c["paid_amount"], c["debt"]) == ("150.00", "50.00", "0.00", "100.00")  # la inicial no cuenta como «pagado»
    assert c["payments"][0]["installment_num"] is None and c["payments"][0]["note"] == "DOWNPAYMENT"


def test_sales_list_boletas_y_facturas_by_default(client, auth):
    """«Ventas» del sistema anterior lista boletas y facturas; los contratos se ven en Créditos."""
    ti = client.get("/api/sales?voucher_type=TI&take=200", headers=auth).json()
    every = client.get("/api/sales?take=200", headers=auth).json()
    contracts = client.get("/api/sales?voucher_type=C&take=200", headers=auth).json()
    assert {s["voucher_type"] for s in ti["data"]} <= {"T", "I"}
    assert ti["total"] + contracts["total"] == every["total"] and contracts["total"] > 0


def test_contract_product_search_only_in_stock(client, auth):
    """Registrar contrato solo ofrece productos con stock en la tienda elegida, sin los conceptos (DEUDA, OTROS)."""
    _prods, _sup, st = _ctx(client, auth)
    data = client.get(f"/api/products?take=200&active=true&in_stock_at={st}", headers=auth).json()["data"]
    from app.models import Stock
    with SessionLocal() as db:
        stock = {x.product_id: x.quantity for x in db.query(Stock).filter_by(location_id=st)}
    assert data
    for p in data:
        assert p["category_name"] != "OTROS CONCEPTOS" and p["stock"] > 0, p["code"]
        assert p["stock"] == stock.get(p["id"])
    with_stock = {pid for pid, q in stock.items() if q > 0}
    assert with_stock <= {p["id"] for p in data}
    deuda = client.get("/api/products?q=O-001", headers=auth).json()["data"][0]["id"]
    with SessionLocal() as db:  # aunque un concepto tuviera stock positivo, no se ofrece
        db.query(Stock).filter_by(location_id=st, product_id=deuda).update({"quantity": 5})
        db.commit()
    assert deuda not in [p["id"] for p in client.get(f"/api/products?take=200&in_stock_at={st}", headers=auth).json()["data"]]
