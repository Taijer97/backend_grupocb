"""Créditos › Créditos: orden por columna, campos de la tabla y exportar a Excel."""
from io import BytesIO

from openpyxl import load_workbook


def _list(client, auth, **params):
    r = client.get("/api/credits", params={"take": 250, **params}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_sort_by_columns(client, auth):
    base = _list(client, auth)
    assert base["total"] >= 1
    for key, field in (("cus_name", "cus_name"), ("amount", "amount"), ("debt", "debt"), ("id", "id"),
                       ("paid_amount", "paid_amount"), ("agreement", "agreement")):
        asc = [r[field] for r in _list(client, auth, sort=key)["data"]]
        desc = [r[field] for r in _list(client, auth, sort=f"-{key}")["data"]]
        conv = (lambda v: float(v)) if key in ("amount", "debt", "paid_amount") else (lambda v: v or "")
        assert [conv(v) for v in asc] == sorted(conv(v) for v in asc), key
        assert [conv(v) for v in desc] == sorted((conv(v) for v in desc), reverse=True), key
    assert client.get("/api/credits", params={"sort": "nope"}, headers=auth).status_code == 422


def test_list_fields_and_paid_filter(client, auth):
    row = _list(client, auth)["data"][0]
    for k in ("downpayment", "discounted_amount", "paid", "add_time", "add_by", "store_name", "contract"):
        assert k in row
    paid = _list(client, auth, paid=True)["data"]
    unpaid = _list(client, auth, paid=False)["data"]
    assert all(r["paid"] for r in paid) and not any(r["paid"] for r in unpaid)
    assert len(paid) + len(unpaid) == _list(client, auth)["total"]


def test_search_by_id(client, auth):
    first = _list(client, auth)["data"][0]
    found = _list(client, auth, q=str(first["id"]))["data"]
    assert any(r["id"] == first["id"] for r in found)


def test_export_excel(client, auth):
    r = client.get("/api/credits/export.xlsx", params={"sort": "cus_name"}, headers=auth)
    assert r.status_code == 200
    assert "spreadsheetml" in r.headers["content-type"]
    ws = load_workbook(BytesIO(r.content)).active
    header = [c.value for c in ws[1]]
    assert header[:6] == ["ID", "Tienda", "Contrato", "DNI", "CODMOD", "Cliente"]
    names = [row[5] for row in ws.iter_rows(min_row=2, values_only=True)]
    assert len(names) == _list(client, auth)["total"] and names == sorted(names)


def test_column_filters(client, auth):
    rows = _list(client, auth)["data"]
    c = rows[0]
    one = lambda **p: [r["id"] for r in _list(client, auth, **p)["data"]]  # noqa: E731
    assert one(id=c["id"]) == [c["id"]]
    assert c["id"] in one(contract=c["contract"])
    assert c["id"] in one(contract=c["contract"].split("-")[1].lstrip("0"))
    assert c["id"] in one(cus_idn=c["cus_idn"][:4])
    assert c["id"] in one(cus_name=" ".join(reversed(c["cus_name"].lower().split()[:2])))
    amt = float(c["amount"])
    got = _list(client, auth, amount_min=amt, amount_max=amt)["data"]
    assert got and all(float(r["amount"]) == amt for r in got)
    debt = float(c["debt"])
    got = _list(client, auth, debt_min=debt, debt_max=debt)
    assert got["total"] >= 1 and all(float(r["debt"]) == debt for r in got["data"])
    got = _list(client, auth, paid_amount_min=0.01)["data"]
    assert all(float(r["paid_amount"]) > 0 for r in got)
    assert _list(client, auth, amount_min=10**8)["total"] == 0
    day = c["add_time"][:10]
    assert c["id"] in one(add_from=day, add_to=day)
    assert one(contract="abc") == []
    # Excel con los mismos filtros
    r = client.get("/api/credits/export.xlsx", params={"debt_min": debt, "debt_max": debt}, headers=auth)
    from io import BytesIO
    from openpyxl import load_workbook
    assert load_workbook(BytesIO(r.content)).active.max_row - 1 == _list(client, auth, debt_min=debt, debt_max=debt)["total"]
