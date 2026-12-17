"""Créditos › Ventas: orden por columna, filtros de cada columna y exportar a Excel."""
from io import BytesIO

from openpyxl import load_workbook


def _list(client, auth, **params):
    r = client.get("/api/sales", params={"take": 250, **params}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_fields_and_default_order(client, auth):
    rows = _list(client, auth)["data"]
    assert rows
    for k in ("number", "subtotal", "charge", "discount", "paid_amount", "salesman", "add_time", "add_by", "store_name"):
        assert k in rows[0]
    dates = [r["date"] for r in rows]
    assert dates == sorted(dates, reverse=True)


def test_sort_by_columns(client, auth):
    for key, field in (("cus_name", "cus_name"), ("total", "total"), ("id", "id"), ("paid_amount", "paid_amount"),
                       ("store_name", "store_name"), ("paymentmethod", "paymentmethod"), ("salesman", "salesman")):
        conv = (lambda v: float(v)) if key in ("total", "paid_amount") else (lambda v: v or "")
        asc = [conv(r[field]) for r in _list(client, auth, sort=key)["data"]]
        desc = [conv(r[field]) for r in _list(client, auth, sort=f"-{key}")["data"]]
        if key != "salesman":  # se ordena por el nombre guardado del empleado
            assert asc == sorted(asc), key
            assert desc == sorted(desc, reverse=True), key
    assert client.get("/api/sales", params={"sort": "nope"}, headers=auth).status_code == 422


def test_column_filters(client, auth):
    rows = _list(client, auth)["data"]
    total = len(rows)
    boleta = next(r for r in rows if r["voucher_type"] == "T")
    assert [r["id"] for r in _list(client, auth, id=boleta["id"])["data"]] == [boleta["id"]]
    assert all(r["voucher_type"] in "TI" for r in _list(client, auth, voucher_type="TI")["data"])
    assert boleta["id"] in [r["id"] for r in _list(client, auth, number=boleta["number"])["data"]]
    assert boleta["id"] in [r["id"] for r in _list(client, auth, number=str(int(boleta["number"].split("-")[1])))["data"]]
    assert _list(client, auth, number="abc")["total"] == 0
    word = boleta["cus_name"].split()[-1].lower()
    assert all(word.upper() in r["cus_name"] for r in _list(client, auth, cus_name=word)["data"])
    big = _list(client, auth, total_min=1000)["data"]
    small = _list(client, auth, total_max="999.99")["data"]
    assert all(float(r["total"]) >= 1000 for r in big) and all(float(r["total"]) < 1000 for r in small)
    assert len(big) + len(small) == total
    paid = _list(client, auth, paid_amount_min="0.01")["data"]
    assert all(float(r["paid_amount"]) > 0 for r in paid)
    with_credit = next(r for r in rows if r["credit_id"])
    assert [r["credit_id"] for r in _list(client, auth, credit_id=with_credit["credit_id"])["data"]] == [with_credit["credit_id"]]
    day = boleta["add_time"][:10]
    assert boleta["id"] in [r["id"] for r in _list(client, auth, add_from=day, add_to=day)["data"]]
    assert _list(client, auth, add_from="2100-01-01")["total"] == 0


def test_export_excel(client, auth):
    r = client.get("/api/sales/export.xlsx", params={"voucher_type": "TI", "sort": "-total"}, headers=auth)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    ws = load_workbook(BytesIO(r.content)).active
    rows = list(ws.iter_rows(values_only=True))
    assert rows[0][:4] == ("ID", "Fecha", "Tipo", "Comprobante")
    expected = _list(client, auth, voucher_type="TI", sort="-total")["data"]
    assert [row[0] for row in rows[1:]] == [e["id"] for e in expected]
    assert all(row[2] in ("Boleta", "Factura") for row in rows[1:])


def test_detail_still_works(client, auth):
    sid = _list(client, auth, voucher_type="T")["data"][0]["id"]
    r = client.get(f"/api/sales/{sid}", headers=auth)
    assert r.status_code == 200, r.text
    d = r.json()["data"]
    assert d["lines"] and "paid_amount" in d and d["number"]
