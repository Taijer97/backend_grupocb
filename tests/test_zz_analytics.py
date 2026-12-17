"""Análisis de ventas: por sede, por vendedor y por periodo."""
from datetime import date


def _get(client, auth, **params):
    r = client.get("/api/analytics/sales", params={"date_from": "2000-01-01", "date_to": date.today().isoformat(), **params}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_totals_add_up(client, auth):
    d = _get(client, auth)
    total = float(d["kpis"]["total"])
    assert total > 0 and d["kpis"]["count"] > 0
    assert round(sum(float(s["total"]) for s in d["by_store"]), 2) == round(total, 2)
    assert round(sum(float(s["total"]) for s in d["by_salesman"]), 2) == round(total, 2)
    assert sum(p["count"] for p in d["by_period"]) == d["kpis"]["count"]
    assert d["granularity"] == "month" and d["last_sale_date"]
    totals = [float(s["total"]) for s in d["by_store"]]
    assert totals == sorted(totals, reverse=True)
    # cuadra con el listado de ventas
    r = client.get("/api/sales", params={"take": 250, "date_from": "2000-01-01"}, headers=auth).json()
    assert r["total"] == d["kpis"]["count"]


def test_filters_and_short_period(client, auth):
    d = _get(client, auth)
    store = d["by_store"][0]
    only = _get(client, auth, store_id=store["id"])
    assert only["kpis"]["total"] == store["total"]
    assert only["by_store"] == d["by_store"]  # el ranking de sedes no se filtra por sede
    assert round(sum(float(s["total"]) for s in only["by_salesman"]), 2) == float(store["total"])
    seller = d["by_salesman"][0]
    by_seller = _get(client, auth, salesman_id=seller["id"])
    assert by_seller["kpis"]["total"] == seller["total"]
    assert by_seller["by_salesman"] == d["by_salesman"]
    assert round(sum(float(s["total"]) for s in by_seller["by_store"]), 2) == float(seller["total"])
    ti = _get(client, auth, voucher_type="TI")
    c = _get(client, auth, voucher_type="C")
    assert round(float(ti["kpis"]["total"]) + float(c["kpis"]["total"]), 2) == round(float(d["kpis"]["total"]), 2)
    today = date.today()
    short = _get(client, auth, date_from=today.replace(day=1).isoformat())
    assert short["granularity"] == "day" and len(short["by_period"]) == today.day
    r = client.get("/api/analytics/sales", params={"date_from": "2026-02-01", "date_to": "2026-01-01"}, headers=auth)
    assert r.status_code == 422
