"""Compras: orden por columna, filtros de cada columna y exportar a Excel."""
from io import BytesIO

from openpyxl import load_workbook


def _list(client, auth, **params):
    r = client.get("/api/buys", params={"take": 250, **params}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_fields_and_default_order(client, auth):
    rows = _list(client, auth)["data"]
    assert rows
    for k in ("state", "supplier_idn", "number", "currency_id", "tax_mode"):
        assert k in rows[0]
    dates = [r["date"] for r in rows]
    assert dates == sorted(dates, reverse=True)


def test_sort_by_columns(client, auth):
    for key, field in (("total", "total"), ("id", "id"), ("supplier_name", "supplier_name"),
                       ("location_name", "location_name"), ("number", "voucher_num")):
        conv = (lambda v: float(v)) if key == "total" else (lambda v: v if v is not None else "")
        asc = [conv(r[field]) for r in _list(client, auth, sort=key)["data"]]
        desc = [conv(r[field]) for r in _list(client, auth, sort=f"-{key}")["data"]]
        assert asc == sorted(asc), key
        assert desc == sorted(desc, reverse=True), key
    assert client.get("/api/buys", params={"sort": "nope"}, headers=auth).status_code == 422


def test_column_filters(client, auth):
    rows = _list(client, auth)["data"]
    b = rows[-1]
    assert [r["id"] for r in _list(client, auth, id=b["id"])["data"]] == [b["id"]]
    assert all(r["voucher_type"] == b["voucher_type"] for r in _list(client, auth, voucher_type=b["voucher_type"])["data"])
    assert b["id"] in [r["id"] for r in _list(client, auth, number=b["number"])["data"]]
    assert _list(client, auth, number="xyz")["total"] == 0
    assert b["id"] in [r["id"] for r in _list(client, auth, supplier_idn=b["supplier_idn"][:5])["data"]]
    word = b["supplier_name"].split()[0].lower()
    assert all(word.upper() in r["supplier_name"].upper() for r in _list(client, auth, supplier_name=word)["data"])
    for state in ("POSTED", "REVERSED", "REVERSAL"):
        assert all(r["state"] == state for r in _list(client, auth, state=state)["data"])
    assert sum(_list(client, auth, state=s)["total"] for s in ("POSTED", "REVERSED", "REVERSAL")) == len(rows)
    for mode in ("TAXED", "UNTAXED", "FREE"):
        assert all(r["tax_mode"] == mode for r in _list(client, auth, tax_mode=mode)["data"])
    big = _list(client, auth, total_min=1000)["data"]
    small = _list(client, auth, total_max="999.99")["data"]
    assert all(float(r["total"]) >= 1000 for r in big) and all(float(r["total"]) < 1000 for r in small)
    assert len(big) + len(small) == len(rows)
    day = b["add_time"][:10]
    assert b["id"] in [r["id"] for r in _list(client, auth, add_from=day, add_to=day)["data"]]
    assert _list(client, auth, add_from="2100-01-01")["total"] == 0


def test_export_excel(client, auth):
    r = client.get("/api/buys/export.xlsx", params={"sort": "-total"}, headers=auth)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")
    rows = list(load_workbook(BytesIO(r.content)).active.iter_rows(values_only=True))
    assert rows[0][:4] == ("ID", "Fecha", "Tipo", "Comprobante")
    assert [row[0] for row in rows[1:]] == [e["id"] for e in _list(client, auth, sort="-total")["data"]]
