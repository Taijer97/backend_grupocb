"""Venta al contado con boleta o factura (corre después de los tests de créditos)."""

from datetime import date

from app.database import SessionLocal
from app.models import InvUnitHistory, Payment, Sale, Stock, StockMvt

TODAY = date.today().isoformat()


def _ctx(client, auth):
    prods = {p["code"]: p for p in client.get("/api/products?take=100", headers=auth).json()["data"]}
    sup = client.get("/api/suppliers", headers=auth).json()["data"][0]
    locs = {l["type_code"]: l["id"] for l in client.get("/api/locations", headers=auth).json()["data"]}
    return prods, sup, locs["STORE"]


def _qty(product_id, location_id):
    with SessionLocal() as db:
        s = db.query(Stock).filter_by(product_id=product_id, location_id=location_id).one_or_none()
        return s.quantity if s else 0


def _sale(**over):
    body = {"voucher_type": "T", "store_id": 1, "voucher_series": 2, "voucher_num": 1, "date": TODAY,
            "cus_name": "clientes varios", "cus_idn": "", "lines": []}
    body.update(over)
    return body


def test_current_packs(client, auth):
    assert client.get("/api/voucherpacks/current", headers=auth).json()["data"] == {"contract": 1, "ticket": 6, "invoice": 7}


def test_boleta_moves_stock_sells_unit_and_records_payment(client, auth):
    prods, sup, st = _ctx(client, auth)
    ollas, tv = prods["HOG-003"], prods["TEC-003"]
    r = client.post("/api/buys", headers=auth, json={
        "location_id": st, "supplier_id": sup["id"], "voucher_type": "I", "voucher_series": 99, "voucher_num": 1,
        "date": TODAY, "tax_free": True, "lines": [
            {"product_id": ollas["id"], "quantity": 3, "buyprice": "80.00"},
            {"product_id": tv["id"], "quantity": 1, "buyprice": "1500.00",
             "units": [{"identifiers": [{"template_line_id": 1, "value": "TV-BOL-1"}]}]}]})
    assert r.status_code == 201, r.json()
    unit = client.get(f"/api/inv/units/available?product_id={tv['id']}&location_id={st}", headers=auth).json()["data"][0]
    before = _qty(ollas["id"], st)

    body = _sale(customer_id=1, cus_name="Ana Maria Torres Vela", cus_idn="44556677", cus_address="jr. ucayali 456",
                 lines=[{"product_id": ollas["id"], "quantity": 2, "price": "120.00"},
                        {"product_id": tv["id"], "quantity": 1, "price": "1999.90", "unit_ids": [unit["id"]]}])
    r = client.post("/api/sales", headers=auth, json=body)
    assert r.status_code == 201, r.json()
    s = r.json()["data"]
    assert (s["voucher"], s["total"], s["subtotal"], s["paid_amount"]) == ("Boleta 002-000001", "2239.90", "0.00", "2239.90")
    assert s["cus_name"] == "ANA MARIA TORRES VELA" and s["lines"][1]["units"] == [{"Nº Serie": "TV-BOL-1"}]
    assert _qty(ollas["id"], st) == before - 2
    with SessionLocal() as db:
        sale = db.get(Sale, s["id"])
        assert sale.voucherpack_id == 6 and sale.credit_id is None
        pay = db.query(Payment).filter_by(sale_id=sale.id).one()
        assert (pay.note, str(pay.amount), pay.paymentmethod_id, pay.customer_id) == ("SALE", "2239.90", 2, 1)
        assert db.query(StockMvt).filter(StockMvt.saledetail_id.in_([l.id for l in sale.lines])).count() == 2
        assert db.query(InvUnitHistory).filter_by(unit_id=unit["id"], action_type="UNIT_SOLD").count() == 1

    # Mismo número → conflicto; el equipo ya no está disponible
    assert client.post("/api/sales", headers=auth, json=body).status_code == 409
    again = _sale(voucher_num=2, lines=[{"product_id": tv["id"], "quantity": 1, "price": "1.00", "unit_ids": [unit["id"]]}])
    assert client.post("/api/sales", headers=auth, json=again).status_code == 409


def test_factura_requires_ruc_and_address(client, auth):
    prods, _sup, _st = _ctx(client, auth)
    line = [{"product_id": prods["HOG-003"]["id"], "quantity": 1, "price": "150.00"}]
    post = lambda **kw: client.post("/api/sales", headers=auth, json=_sale(voucher_type="I", voucher_num=10, lines=line, **kw))  # noqa: E731
    r = post(cus_name="EMPRESA SAC", cus_idn="44556677", cus_address="PUCALLPA")
    assert r.status_code == 422 and "RUC" in r.json()["message"]
    assert post(cus_name="EMPRESA SAC", cus_idn="20123456789").status_code == 422  # sin dirección
    r = post(cus_name="Empresa SAC", cus_idn="20123456789", cus_address="Pucallpa")
    assert r.status_code == 201, r.json()
    assert r.json()["data"]["voucher"] == "Factura 002-000010"
    with SessionLocal() as db:
        assert db.get(Sale, r.json()["data"]["id"]).voucherpack_id == 7


def test_boleta_validations(client, auth):
    prods, _sup, _st = _ctx(client, auth)
    post = lambda **kw: client.post("/api/sales", headers=auth, json=_sale(voucher_num=20, **kw))  # noqa: E731
    ok_line = [{"product_id": prods["HOG-003"]["id"], "quantity": 1, "price": "10.00"}]
    assert post(cus_idn="123", lines=ok_line).status_code == 422  # DNI de 8 dígitos
    assert post(lines=[]).status_code == 422
    r = post(lines=[{"product_id": prods["HOG-003"]["id"], "quantity": 999, "price": "1.00"}])
    assert r.status_code == 409 and "No hay stock suficiente" in r.json()["message"]
    with SessionLocal() as db:
        assert db.query(Sale).filter_by(voucher_type="T", voucher_num=20).count() == 0
