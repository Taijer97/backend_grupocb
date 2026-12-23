"""Caja chica por sede: abrir, gastar del fondo, pedir reposición, observar, entregar, cambiar el fondo y cerrar."""
from datetime import date, timedelta

import pytest

from app.database import SessionLocal
from app.models import Store
from tests.test_zz_expenses import TODAY, _body, _clerk

S = 77  # sede propia, para no mezclarse con los demás tests


@pytest.fixture(scope="module", autouse=True)
def store(client):
    with SessionLocal() as db:
        if db.get(Store, S) is None:
            db.add(Store(id=S, id_ubigeo=1, name="TIENDA CB - CAJA", active=True))
            db.commit()
    yield
    with SessionLocal() as db:
        db.get(Store, S).active = False
        db.commit()


def _hand(**kw):
    return {"date": TODAY, "method": "EFECTIVO", **kw}


def _box(client, h, sid=S):
    return next(b for b in client.get("/api/petty-cash", headers=h).json()["data"] if b["store_id"] == sid)


def _spend(client, h, amount, sid=S, **kw):
    return client.post("/api/expenses", headers=h, json=_body(client, h, store_id=sid, amount=amount, **kw))


def test_full_cycle(client, auth):
    assert _box(client, auth)["mode"] == "REEMBOLSO"
    before = _spend(client, auth, "11.00").json()["data"]
    assert before["mode"] == "REEMBOLSO"
    future = (date.today() + timedelta(days=1)).isoformat()
    assert client.post(f"/api/petty-cash/{S}/open", headers=auth, json=_hand(fund="300", date=future)).status_code == 400
    assert client.post(f"/api/petty-cash/{S}/request", headers=auth, json={}).status_code == 400
    r = client.post(f"/api/petty-cash/{S}/open", headers=auth, json=_hand(fund="300"))
    assert r.status_code == 200, r.text
    assert client.post(f"/api/petty-cash/{S}/open", headers=auth, json=_hand(fund="300")).status_code == 400
    assert client.post(f"/api/petty-cash/{S}/request", headers=auth, json={}).status_code == 400  # nada que reponer

    # sale del fondo, sin pasar del saldo; lo anterior a la apertura sigue por reembolso
    e = _spend(client, auth, "100.00").json()["data"]
    assert e["mode"] == "CAJA"
    r = _spend(client, auth, "200.01")
    assert r.status_code == 400 and "200.00" in r.text
    last = _spend(client, auth, "50.00").json()["data"]
    old = _spend(client, auth, "900.00", date=(date.today() - timedelta(days=1)).isoformat())
    assert old.status_code == 201 and old.json()["data"]["mode"] == "REEMBOLSO"
    b = _box(client, auth)
    assert (float(b["balance"]), float(b["to_replenish"]), b["to_replenish_count"]) == (150, 150, 2)

    # editar respeta el saldo, y anular devuelve el dinero a la caja
    up = lambda x, amt: client.put(f"/api/expenses/{x['id']}", headers=auth, json=_body(client, auth, store_id=S, amount=amt))  # noqa: E731
    assert up(e, "250.01").status_code == 400
    assert up(e, "250.00").status_code == 200 and float(_box(client, auth)["balance"]) == 0
    assert up(e, "100.00").status_code == 200
    x = _spend(client, auth, "20.00").json()["data"]
    assert client.post(f"/api/expenses/{x['id']}/void", headers=auth, json={"reason": "Duplicado"}).status_code == 200
    assert float(_box(client, auth)["balance"]) == 150

    # reposición: bloquea sus gastos; observada los libera; entregada devuelve el fondo
    m = client.post(f"/api/petty-cash/{S}/request", headers=auth, json={"note": "Quincena"}).json()["data"]
    assert float(m["amount"]) == 150 and m["status"] == "PENDIENTE"
    assert client.post(f"/api/petty-cash/{S}/request", headers=auth, json={}).status_code == 400
    assert up(e, "90.00").status_code == 400
    assert client.post(f"/api/expenses/{last['id']}/void", headers=auth, json={"reason": "Duplicado"}).status_code == 400
    assert client.post(f"/api/petty-cash/{S}/close", headers=auth, json=_hand()).status_code == 400
    assert len(client.get(f"/api/petty-cash-moves/{m['id']}", headers=auth).json()["data"]["expenses"]) == 2
    o = client.post(f"/api/petty-cash-moves/{m['id']}/observe", headers=auth, json={"observation": "Falta la boleta"})
    assert o.status_code == 200 and _box(client, auth)["observed"]["observation"] == "Falta la boleta"
    assert up(e, "90.00").status_code == 200
    m = client.post(f"/api/petty-cash/{S}/request", headers=auth, json={}).json()["data"]
    assert float(m["amount"]) == 140 and _box(client, auth)["observed"] is None
    during = _spend(client, auth, "10.00")  # se puede seguir gastando mientras espera
    assert during.status_code == 201
    d = client.post(f"/api/petty-cash-moves/{m['id']}/deliver", headers=auth, json=_hand(method="TRANSFERENCIA", reference="OP 9"))
    assert d.status_code == 200 and d.json()["data"]["status"] == "HECHO"
    assert client.post(f"/api/petty-cash-moves/{m['id']}/deliver", headers=auth, json=_hand()).status_code == 400
    b = _box(client, auth)
    assert (float(b["balance"]), float(b["to_replenish"])) == (290, 10)

    # fondo: subir, bajar y no bajar más de lo que hay
    f = lambda v: client.post(f"/api/petty-cash/{S}/fund", headers=auth, json=_hand(fund=v))  # noqa: E731
    assert f("300").status_code == 400
    assert f("500").status_code == 200 and float(_box(client, auth)["balance"]) == 490
    assert f("5").status_code == 400
    assert f("200").status_code == 200 and float(_box(client, auth)["balance"]) == 190

    k = client.get(f"/api/petty-cash/{S}/kardex", headers=auth).json()["data"]
    assert float(k[0]["balance"]) == 190 and k[-1]["type"] == "APERTURA"

    # la rendición mensual y su reporte solo llevan lo que se reembolsa
    y = date.today()
    per = [p for p in client.get("/api/expense-periods", headers=auth, params={"year": y.year, "store_id": S}).json()["data"]]
    assert all(float(p["amount"]) in (11, 900, 911) for p in per)
    rep = lambda **q: client.get("/api/expenses/report", headers=auth, params={  # noqa: E731
        "date_from": TODAY, "date_to": TODAY, "store_id": S, **q}).json()["data"]
    assert (float(rep(mode="REEMBOLSO")["amount"]), float(rep(mode="CAJA")["amount"]), float(rep()["amount"])) == (11, 150, 161)
    assert client.get("/api/expenses", headers=auth, params={"store_id": S, "mode": "CAJA"}).json()["total"] == 3

    # cierre: devuelve el saldo, bloquea sus gastos y la sede vuelve a reembolso
    r = client.post(f"/api/petty-cash/{S}/close", headers=auth, json=_hand())
    assert r.status_code == 200 and r.json()["data"]["mode"] == "REEMBOLSO"
    assert up(during.json()["data"], "9.00").status_code == 400
    k = client.get(f"/api/petty-cash/{S}/kardex", headers=auth).json()["data"]
    assert float(k[0]["amount"]) == -190 and float(k[0]["balance"]) == 0
    assert _spend(client, auth, "5.00").json()["data"]["mode"] == "REEMBOLSO"
    # se puede volver a abrir y el saldo empieza en el fondo nuevo
    assert float(client.post(f"/api/petty-cash/{S}/open", headers=auth, json=_hand(fund="80")).json()["data"]["balance"]) == 80


def test_count(client, auth):
    """Arqueo: cuadrado, con diferencia mantenida, reemplazada y ajustada."""
    if _box(client, auth)["mode"] == "CAJA":
        client.post(f"/api/petty-cash/{S}/close", headers=auth, json=_hand())
    count = lambda detail, expected, **kw: client.post(f"/api/petty-cash/{S}/count", headers=auth,  # noqa: E731
                                                       json={"detail": detail, "expected": expected, **kw})
    solve = lambda c, action, note=None: client.post(f"/api/petty-cash-counts/{c['id']}/resolve", headers=auth,  # noqa: E731
                                                     json={"action": action, "note": note})
    assert count({"100": 1}, "100").status_code == 400  # sin caja
    client.post(f"/api/petty-cash/{S}/open", headers=auth, json=_hand(fund="300"))
    assert _box(client, auth)["count"] is None
    _spend(client, auth, "49.80")  # saldo 250.20
    ok = count({"200": 1, "20": 2, "0.20": 1}, "250.20", digital="10")
    assert ok.status_code == 201, ok.text
    assert ok.json()["data"]["status"] == "CUADRADO" and float(ok.json()["data"]["counted"]) == 250.2
    assert solve(ok.json()["data"], "AJUSTAR").status_code == 400
    assert count({"200": 1}, "300", note="Falta").status_code == 400  # el saldo que veía ya no es el actual
    assert count({"200": 1}, "250.20").status_code == 400  # con diferencia hay que explicar
    assert count({"3": 1}, "250.20").status_code == 422 and count({"5": -1}, "250.20").status_code == 422

    a = count({"200": 1, "20": 2}, "250.20", note="Faltan monedas").json()["data"]
    assert a["status"] == "PENDIENTE" and float(a["difference"]) == -10.2
    assert float(_box(client, auth)["balance"]) == 250.2  # todavía no cambia
    assert client.post(f"/api/petty-cash/{S}/close", headers=auth, json=_hand()).status_code == 400
    b = count({"200": 1, "20": 2, "5": 1}, "250.20", note="Conté de nuevo").json()["data"]
    assert solve(a, "AJUSTAR").status_code == 400  # reemplazado
    assert solve(b, "MANTENER").status_code == 400
    assert solve(b, "MANTENER", "Repongan lo que falta").json()["data"]["status"] == "MANTENIDO"
    assert float(_box(client, auth)["balance"]) == 250.2

    c = count({"200": 1, "20": 2, "5": 1}, "250.20", note="Se perdió").json()["data"]
    assert solve(c, "AJUSTAR").json()["data"]["status"] == "AJUSTADO" and solve(c, "AJUSTAR").status_code == 400
    box = _box(client, auth)
    assert (float(box["balance"]), float(box["fund"]), box["count"]["status"]) == (245, 294.8, "AJUSTADO")
    k = client.get(f"/api/petty-cash/{S}/kardex", headers=auth).json()["data"][0]
    assert k["type"] == "AJUSTE" and float(k["amount"]) == -5.2 and float(k["balance"]) == 245
    d = count({"200": 1, "50": 1}, "245", note="Sobra").json()["data"]
    assert float(d["difference"]) == 5 and solve(d, "AJUSTAR").status_code == 200
    assert float(_box(client, auth)["balance"]) == 250
    h = client.get(f"/api/petty-cash/{S}/counts", headers=auth).json()
    assert [x["status"] for x in h["data"]] == ["AJUSTADO", "AJUSTADO", "MANTENIDO", "REEMPLAZADO", "CUADRADO"] and h["total"] == 5
    assert client.post(f"/api/petty-cash/{S}/close", headers=auth, json=_hand()).status_code == 200
    # al reabrir empieza sin arqueo
    r = client.post(f"/api/petty-cash/{S}/open", headers=auth, json=_hand(fund="80"))
    assert r.json()["data"]["count"] is None


def test_clerk_requests_but_only_manager_moves_money(client, auth):
    h = _clerk(client, {"view": True, "add": True, "edit": True, "delete": False})
    assert client.post("/api/petty-cash/2/open", headers=h, json=_hand(fund="100")).status_code == 403
    assert client.post("/api/petty-cash/2/open", headers=auth, json=_hand(fund="100")).status_code == 200
    try:
        r = client.get("/api/petty-cash", headers=h).json()
        assert [b["store_id"] for b in r["data"]] == [2] and r["is_manager"] is False
        assert client.get(f"/api/petty-cash/{S}/kardex", headers=h).status_code == 404
        assert client.post(f"/api/petty-cash/{S}/request", headers=h, json={}).status_code == 404
        assert _spend(client, h, "30.00", sid=2).json()["data"]["mode"] == "CAJA"
        m = client.post("/api/petty-cash/2/request", headers=h, json={}).json()["data"]
        for path in (f"petty-cash-moves/{m['id']}/deliver", "petty-cash/2/close"):
            assert client.post(f"/api/{path}", headers=h, json=_hand()).status_code == 403
        assert client.post(f"/api/petty-cash-moves/{m['id']}/observe", headers=h, json={"observation": "nada"}).status_code == 403
        assert client.post(f"/api/petty-cash-moves/{m['id']}/deliver", headers=auth, json=_hand()).status_code == 200
        c = client.post("/api/petty-cash/2/count", headers=h, json={"detail": {"50": 1}, "expected": "100", "note": "Falta"})
        assert c.status_code == 201, c.text
        path = f"/api/petty-cash-counts/{c.json()['data']['id']}/resolve"
        assert client.post(path, headers=h, json={"action": "AJUSTAR"}).status_code == 403
        assert client.post(path, headers=auth, json={"action": "AJUSTAR"}).status_code == 200
        _clerk(client, {"view": True, "add": False, "edit": False, "delete": False})
        assert client.post("/api/petty-cash/2/count", headers=h, json={"detail": {"50": 1}, "expected": "50"}).status_code == 403
    finally:
        assert client.post("/api/petty-cash/2/close", headers=auth, json=_hand()).status_code == 200
