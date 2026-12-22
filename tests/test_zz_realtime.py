"""Tiempo real (sin Redis en las pruebas: modo memoria): WebSocket, avisos, bloqueos y caché."""

import asyncio

import pytest
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.realtime import realtime
from app.routers import analytics, live
from tests.test_zz_collections import DATES, _inst, _new_credit


def _until(ws, pred, limit=20):
    for _ in range(limit):
        msg = ws.receive_json()
        if pred(msg):
            return msg
    raise AssertionError("no llegó el evento esperado")


def _me(client, auth):
    return client.get("/api/auth/me", headers=auth).json()["data"]["id"]


def test_ws_rejects_invalid_token(client):
    with client.websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "auth", "token": "no-es-un-token"})
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 4401


@pytest.mark.parametrize("first", [None, '{"type": "auth", "token": "no-es-un-token"}'])
def test_ws_client_gone_before_auth_is_not_an_error(first):
    """Recargar o cerrar la pestaña antes de terminar de identificarse no debe dejar un error en el servidor."""
    inbox = [{"type": "websocket.connect"}]
    if first:
        inbox.append({"type": "websocket.receive", "text": first})
    inbox.append({"type": "websocket.disconnect", "code": 1001})

    async def receive():
        return inbox.pop(0)

    async def send(msg):
        if msg["type"] != "websocket.accept":
            raise OSError("cliente desconectado")  # lo que hace uvicorn; Starlette lo vuelve WebSocketDisconnect

    asyncio.run(live.ws(WebSocket({"type": "websocket"}, receive, send)))


def test_ws_pushes_invalidations_and_notifications(client, auth):
    token = auth["Authorization"].split()[1]
    me = _me(client, auth)
    with client.websocket_connect("/api/ws") as ws:
        ws.send_json({"type": "auth", "token": token})
        assert ws.receive_json() == {"type": "ready", "mode": "memoria"}
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        # Registrar un contrato refresca créditos, stock y análisis en las pantallas abiertas
        _new_credit(client, auth, 9101)
        ev = _until(ws, lambda m: m["type"] == "invalidate")
        assert {"credits", "stock", "analytics-sales"} <= set(ev["keys"]) and ev["by_id"] == me

        # Aviso para mí sí llega; para otro usuario no
        realtime.notify("Para otro", users=[me + 999])
        realtime.notify("Hola", "mensaje de prueba", users=[me], tone="ok")
        n = _until(ws, lambda m: m["type"] == "notification")
        assert (n["title"], n["body"], n["tone"]) == ("Hola", "mensaje de prueba", "ok")

    r = client.get("/api/notifications", headers=auth).json()
    titles = [x["title"] for x in r["data"]]
    assert "Hola" in titles and "Para otro" not in titles and r["unread"] >= 1 and r["mode"] == "memoria"
    assert client.post("/api/notifications/seen", headers=auth).status_code == 200
    assert client.get("/api/notifications", headers=auth).json()["unread"] == 0


def test_processing_same_installments_twice_at_once_is_refused(client, auth):
    cid = _new_credit(client, auth, 9102)
    i1 = _inst(cid)[1].id
    with realtime.lock([f"installment:{i1}"], "ocupado"):
        r = client.post("/api/collections/process", headers=auth,
                        json={"items": [{"installment_id": i1, "payment": "300.00", "date": DATES[0]}]})
        assert r.status_code == 409 and "Otra persona está procesando" in r.json()["message"]
    # Libre de nuevo: ahora sí se procesa
    r = client.post("/api/collections/process", headers=auth,
                    json={"items": [{"installment_id": i1, "payment": "300.00", "date": DATES[0]}]})
    assert r.status_code == 200, r.json()


def test_same_contract_number_at_once_is_refused(client, auth):
    with realtime.lock(["contract:1:7:9103"], "x"):
        with pytest.raises(AssertionError):
            _new_credit(client, auth, 9103)


def test_sales_analysis_is_cached_until_a_sale_changes(client, auth, monkeypatch):
    calls = []
    real = analytics._sales_analysis
    monkeypatch.setattr(analytics, "_sales_analysis", lambda *a: calls.append(1) or real(*a))
    q = {"date_from": "2030-01-01", "date_to": "2030-12-31"}
    first = client.get("/api/analytics/sales", headers=auth, params=q).json()
    assert client.get("/api/analytics/sales", headers=auth, params=q).json() == first
    assert len(calls) == 1
    _new_credit(client, auth, 9104)  # una venta nueva invalida la caché
    client.get("/api/analytics/sales", headers=auth, params=q)
    assert len(calls) == 2


@pytest.mark.skipif(not __import__("os").environ.get("TEST_REDIS_URL"), reason="sin TEST_REDIS_URL (Redis real)")
def test_redis_mode_end_to_end(monkeypatch):
    """Con Redis real: eventos por pub/sub entre «procesos», avisos guardados, bloqueos y caché compartidos."""
    import asyncio
    import os

    from app.config import get_settings
    from app.realtime import Client, Realtime

    monkeypatch.setattr(get_settings(), "redis_url", os.environ["TEST_REDIS_URL"])

    class FakeSocket:
        def __init__(self):
            self.got = []

        async def send_text(self, data):
            self.got.append(__import__("json").loads(data))

    class Perms:
        def allows(self, screens, action):
            return 24 in screens

    async def run():
        a, b = Realtime(), Realtime()  # dos procesos de la API
        await a.start(), await b.start()
        assert a.mode == b.mode == "redis"
        sock = FakeSocket()
        b.sockets[sock] = Client(7, Perms())
        await asyncio.sleep(0.3)  # suscripción lista
        a.invalidate(["credits"], by_id=1, cache=["t-analytics"])
        a.notify("Pagos procesados", screens=[24])
        a.notify("Solo admins", screens=[30])
        for _ in range(30):
            if len(sock.got) >= 2:
                break
            await asyncio.sleep(0.1)
        assert [e["type"] for e in sock.got] == ["invalidate", "notification"]
        assert sock.got[1]["title"] == "Pagos procesados"
        assert any(n["title"] == "Solo admins" for n in b.notifications())
        # bloqueo compartido
        with a.lock(["prueba-redis"], "ocupado"):
            with pytest.raises(Exception):
                with b.lock(["prueba-redis"], "ocupado"):
                    pass
        with b.lock(["prueba-redis"], "ocupado"):
            pass
        # caché compartida e invalidación
        calls = []
        assert a.cached("t-analytics", {"x": 1}, 60, lambda: calls.append(1) or {"v": 1}) == {"v": 1}
        assert b.cached("t-analytics", {"x": 1}, 60, lambda: calls.append(1) or {"v": 2}) == {"v": 1}
        b.cache_clear("t-analytics")
        assert a.cached("t-analytics", {"x": 1}, 60, lambda: calls.append(1) or {"v": 3}) == {"v": 3}
        assert len(calls) == 2
        await a.stop(), await b.stop()

    asyncio.run(run())
