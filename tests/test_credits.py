from datetime import date


def _credit(client, auth, cid):
    r = client.get(f"/api/credits/{cid}", headers=auth)
    assert r.status_code == 200, r.json()
    return r.json()["data"]


def test_credit_balances_follow_legacy_rules(client, auth):
    # Crédito 1: 6 cuotas de 200, 3 pagadas y cerradas → pagado 600, saldo 600 (lo que se refinanció)
    c1 = _credit(client, auth, 1)
    assert (c1["paid_amount"], c1["debt"]) == ("600.00", "600.00")
    assert c1["status"] == "REFINANCED" and c1["refinanced_into"] == 3
    assert c1["overdue_count"] == 0 and not any(i["overdue"] for i in c1["installments"])
    assert [i["debt"] for i in c1["installments"]] == ["0.00"] * 3 + ["200.00"] * 3
    assert c1["contract"] == "001-000101" and c1["agreement"] == "CP" and c1["paymentmethod"] == "PLANILLA"
    assert c1["cus_codmod"] == "1044556677" and c1["workcenter"] == "IE 65139 LA PAZ"

    # Crédito 3: refinancia el 1; la línea del contrato anterior apunta al crédito 1
    c3 = _credit(client, auth, 3)
    assert c3["refinances"] == [1]
    assert c3["lines"][0]["refinanced_credit_id"] == 1 and c3["lines"][0]["total"] == "600.00"
    assert (c3["amount"], c3["paid_amount"], c3["debt"]) == ("2400.00", "200.00", "2200.00")
    # Empezó hace 2 meses: la 1.ª está pagada, la 2.ª vencida; la 3.ª vence este mes
    # (vencida solo si su fecha ya pasó: el seed limita el día a 28)
    third_overdue = c3["installments"][2]["date"] < date.today().isoformat()
    assert [i["overdue"] for i in c3["installments"][:3]] == [False, True, third_overdue]
    assert c3["overdue_count"] == 1 + third_overdue and c3["status"] == "PENDING"
    assert len(c3["payments"]) == 1 and c3["payments"][0]["installment_num"] == 1

    c2 = _credit(client, auth, 2)
    assert c2["status"] == "PAID" and c2["debt"] == "0.00"


def test_closed_installment_has_no_debt_even_if_unpaid(client, auth):
    """Cuota cerrada sin pago: la cuota ya no muestra saldo. El saldo del crédito, como en el sistema anterior, es
    monto − inicial − pagado − descontado, así que no cambia (en el flujo real el saldo pasó a una adicional)."""
    from app.database import SessionLocal
    from app.models import Installment

    with SessionLocal() as db:
        inst = db.query(Installment).filter_by(credit_id=3, num=12).one()
        inst.closed = True
        db.commit()
    try:
        c3 = _credit(client, auth, 3)
        assert c3["installments"][11]["debt"] == "0.00"
        assert c3["debt"] == "2200.00"
    finally:
        with SessionLocal() as db:
            db.query(Installment).filter_by(credit_id=3, num=12).one().closed = False
            db.commit()


def test_credit_list_filters(client, auth):
    get = lambda qs: client.get("/api/credits" + qs, headers=auth).json()  # noqa: E731
    assert get("")["total"] == 3
    assert [c["id"] for c in get("?state=PAID")["data"]] == [2]
    assert [c["id"] for c in get("?state=PENDING")["data"]] == [3]  # el 1 está refinanciado
    assert [c["id"] for c in get("?state=OVERDUE")["data"]] == [3]
    assert {c["id"] for c in get("?q=torres")["data"]} == {1, 3}
    assert [c["id"] for c in get("?q=40112233")["data"]] == [2]  # DNI
    assert [c["id"] for c in get("?q=1044556677")["data"]] == [3, 1]  # código modular
    assert [c["id"] for c in get("?q=001-000103")["data"]] == [3]
    assert [c["id"] for c in get("?paymentmethod_id=2")["data"]] == [2]
    row = next(c for c in get("")["data"] if c["id"] == 3)
    assert (row["paid_amount"], row["debt"]) == ("200.00", "2200.00") and row["overdue_count"] >= 1


def test_sales(client, auth):
    lst = client.get("/api/sales", headers=auth).json()
    assert lst["total"] == 4
    boletas = client.get("/api/sales?voucher_type=T", headers=auth).json()["data"]
    assert len(boletas) == 1 and boletas[0]["voucher"] == "Boleta 001-001405"
    s = client.get(f"/api/sales/{boletas[0]['id']}", headers=auth).json()["data"]
    assert s["total"] == "60.00" and s["paid_amount"] == "60.00" and s["lines"][0]["quantity"] == 2
    contrato = client.get("/api/sales?voucher_type=C&q=001-000103", headers=auth).json()["data"][0]
    assert contrato["credit_id"] == 3


def test_credit_catalogs(client, auth):
    assert [a["shortname"] for a in client.get("/api/agreements", headers=auth).json()["data"]] == ["CP"]
    assert client.get("/api/payment-methods", headers=auth).json()["total"] == 3
    assert client.get("/api/credits/999", headers=auth).status_code == 404
