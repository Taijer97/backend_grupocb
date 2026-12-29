"""Todas las tablas de listado: cada columna ordena en los dos sentidos y cada filtro responde, sin perder ni repetir filas."""

from datetime import date
from decimal import Decimal

import pytest

from app.database import SessionLocal
from app.models import PLoanPayment, Supplier
from app.routers import admin, deductions, expenses, people, ploan_debt, ploans, products, stock, suppliers

LISTS = {
    "/api/stock": stock.TABLE, "/api/suppliers": suppliers.TABLE, "/api/products": products.TABLE, "/api/workcenters": people.WORKCENTERS,
    "/api/teachers": people.TEACHERS, "/api/ploans": ploans.LOANS, "/api/ploans/payments": ploans.PAYMENTS, "/api/ploans/debt/loans": ploan_debt.LOANS,
    "/api/ploans/debt/history": ploan_debt.HISTORY, "/api/deduction-batches": deductions.BATCHES, "/api/expenses": expenses.EXPENSES,
    "/api/admin/deletion-requests": admin.REQUESTS,
}


def _get(http, auth, path, **params):
    r = http.get(path, headers=auth, params=params)
    assert r.status_code == 200, (path, params, r.text[:300])
    return r.json()


@pytest.mark.parametrize("path", LISTS)
def test_every_column(client, auth, path):
    extra = {"status": "all"} if "deletion" in path else {}
    base = _get(client, auth, path, take=200, **extra)
    whole = base["total"] <= 200
    for key, col in LISTS[path].columns.items():
        for sort in (key, f"-{key}"):
            d = _get(client, auth, path, take=200, sort=sort, **extra)
            assert d["total"] == base["total"]
            if whole:
                assert sorted(x["id"] for x in d["data"]) == sorted(x["id"] for x in base["data"]), (path, sort)
        for name, (kind, _) in col.params(key).items():
            value = {str: "zzz no existe", date: "1990-01-01" if name.endswith("_to") else "2999-01-01"}.get(kind, -99999999 if name.endswith("_max") else 99999999)
            assert _get(client, auth, path, **{name: value}, **extra)["total"] == 0, (path, name)
    assert client.get(path, headers=auth, params={"sort": "nada"}).status_code == 422


def test_filters_match_what_is_seen(client, auth):
    s = _get(client, auth, "/api/suppliers", take=200)["data"][0]
    word = s["name"].split()[-1].lower()
    found = _get(client, auth, "/api/suppliers", name=word, take=200)["data"]
    assert s["id"] in {x["id"] for x in found} and all(word in x["name"].lower() for x in found)
    rows = _get(client, auth, "/api/stock", quantity_min=2, quantity_max=5, sort="-quantity", take=200)["data"]
    assert [x["quantity"] for x in rows] == sorted((x["quantity"] for x in rows), reverse=True) and all(2 <= x["quantity"] <= 5 for x in rows)
    units = _get(client, auth, "/api/products", tracking_type="UNIT", take=200)["data"]
    assert units and all(p["tracking_type"] == "UNIT" for p in units)
    t = _get(client, auth, "/api/teachers", credits_min=1, sort="-credits", take=200)["data"]
    assert t and [x["credits"] for x in t] == sorted((x["credits"] for x in t), reverse=True) and t[-1]["credits"] >= 1
    with SessionLocal() as db:  # sin ciudad escrita se ve la del ubigeo, y por ella se busca
        x = db.query(Supplier).filter(Supplier.id == s["id"]).one()
        city, x.city = x.city, ""
        db.commit()
    try:
        label = _get(client, auth, f"/api/suppliers/{s['id']}")["data"]["ubigeo"]
        district = label["district"] if "district" in label else label["label"].split()[0]
        assert s["id"] in {x["id"] for x in _get(client, auth, "/api/suppliers", city=district, take=200)["data"]}
    finally:
        with SessionLocal() as db:
            db.get(Supplier, s["id"]).city = city
            db.commit()


def test_day_filter_includes_the_whole_day(client, auth):
    from datetime import datetime

    with SessionLocal() as db:
        db.add(PLoanPayment(id=987654321, loan_code="TABLA-1", amount=Decimal("50"), status="Pago total", record_date=datetime(2026, 11, 5, 23, 30), deleted=False))
        db.commit()
    try:
        q = {"loan_code": "tabla-1"}
        assert _get(client, auth, "/api/ploans/payments", **q, date_from="2026-11-05", date_to="2026-11-05")["total"] == 1
        assert _get(client, auth, "/api/ploans/payments", **q, date_to="2026-11-04")["total"] == 0 == _get(client, auth, "/api/ploans/payments", **q, date_from="2026-11-06")["total"]
        assert _get(client, auth, "/api/ploans/payments", **q, payment_status="Pago total", amount_min=50, amount_max=50)["total"] == 1
        assert _get(client, auth, "/api/ploans/payments", **q, payment_status="Pago parcial")["total"] == 0
    finally:
        with SessionLocal() as db:
            db.query(PLoanPayment).filter(PLoanPayment.id == 987654321).delete()
            db.commit()


def test_deleted_records_and_edocs(client, auth):
    base = _get(client, auth, "/api/admin/deleted", take=500)
    key = lambda x: (x["kind"], x["id"])  # noqa: E731
    for col in ("kind", "document", "date", "party", "amount", "by", "at"):
        for sort in (col, f"-{col}"):
            assert sorted(map(key, _get(client, auth, "/api/admin/deleted", take=500, sort=sort)["data"])) == sorted(map(key, base["data"]))
    for q in ({"q": "zzz no"}, {"party": "zzz"}, {"by": "zzz"}, {"date_from": "2999-01-01"}, {"at_from": "2999-01-01"}, {"amount_min": 99999999}):
        assert _get(client, auth, "/api/admin/deleted", **q)["total"] == 0
    if base["total"] > 1:
        first, second = (_get(client, auth, "/api/admin/deleted", take=1, page=p)["data"] for p in (1, 2))
        assert key(first[0]) != key(second[0])
    for col in ("date", "label", "client", "total"):
        for sort in (col, f"-{col}"):
            assert _get(client, auth, "/api/edocs", sort=sort)["total"] == _get(client, auth, "/api/edocs")["total"]
    assert _get(client, auth, "/api/edocs", client="zzz no existe")["total"] == 0 == _get(client, auth, "/api/edocs", total_min=99999999)["total"]
