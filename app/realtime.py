"""Tiempo real: eventos por WebSocket, avisos (campanita), bloqueos y caché.

Con ``REDIS_URL`` todo pasa por Redis (sirve con varios procesos/servidores de la API): los eventos por un canal
pub/sub, los avisos en una lista, los bloqueos con ``SET NX PX`` y la caché con claves con vencimiento.
Sin Redis (o si no responde al arrancar) funciona igual en memoria, válido para un solo proceso: así la API y las
pruebas no dependen de tener Redis levantado.

Eventos que llegan al navegador:
- ``{"type": "invalidate", "keys": [...], "by_id": 12}``: algo cambió; la pantalla vuelve a pedir esas consultas.
- ``{"type": "notification", ...}``: un aviso para la campanita (ver ``notify``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Iterable

from fastapi import HTTPException, status
from fastapi.encoders import jsonable_encoder

from app.config import get_settings

log = logging.getLogger("gnsis.realtime")
CHANNEL = "gnsis:events"
NOTIF_KEY = "gnsis:notifications"
NOTIF_MAX = 300


class Realtime:
    def __init__(self) -> None:
        self.redis = None  # cliente síncrono (publicar, avisos, bloqueos, caché)
        self.aredis = None  # cliente asíncrono (escuchar el canal)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.sockets: dict[Any, "Client"] = {}
        self._listener: asyncio.Task | None = None
        # modo memoria
        self._mem_notifs: deque[dict] = deque(maxlen=NOTIF_MAX)
        self._mem_seen: dict[int, str] = {}
        self._mem_locks: dict[str, float] = {}
        self._mem_cache: dict[str, tuple[float, Any]] = {}
        self._mem_lock = threading.Lock()

    @property
    def mode(self) -> str:
        return "redis" if self.redis is not None else "memoria"

    # ---------- arranque ----------
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        url = get_settings().redis_url
        if not url or url.strip().lower() in ("off", "memoria", "none"):  # «off»: forzar memoria (pruebas)
            log.info("Tiempo real en memoria (sin REDIS_URL)")
            return
        try:
            import redis
            import redis.asyncio as aredis

            self.redis = redis.Redis.from_url(url, decode_responses=True, socket_timeout=3, socket_connect_timeout=3)
            self.redis.ping()
            self.aredis = aredis.Redis.from_url(url, decode_responses=True)
            pubsub = self.aredis.pubsub()
            await pubsub.subscribe(CHANNEL)  # suscrito antes de aceptar pedidos: no se pierde ningún evento
            self._listener = asyncio.create_task(self._listen(pubsub))
            log.info("Tiempo real con Redis (%s)", url.split("@")[-1])
        except Exception as e:  # noqa: BLE001 — sin Redis la API sigue funcionando
            log.warning("Redis no responde (%s): tiempo real en memoria", e)
            self.redis = self.aredis = None

    async def stop(self) -> None:
        if self._listener:
            self._listener.cancel()
        if self.aredis is not None:
            await self.aredis.aclose()

    async def _listen(self, pubsub) -> None:
        while True:
            try:
                if pubsub is None:
                    pubsub = self.aredis.pubsub()
                    await pubsub.subscribe(CHANNEL)
                async for msg in pubsub.listen():
                    if msg.get("type") == "message":
                        await self._deliver(json.loads(msg["data"]))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("Canal de Redis interrumpido (%s); reintentando", e)
                pubsub = None
                await asyncio.sleep(2)

    # ---------- publicar ----------
    def publish(self, event: dict) -> None:
        """Publica un evento. Se puede llamar desde los endpoints síncronos (otro hilo)."""
        event = jsonable_encoder(event)
        if self.redis is not None:
            try:
                self.redis.publish(CHANNEL, json.dumps(event))
                return
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo publicar en Redis (%s): solo a este proceso", e)
        if self.loop is not None and not self.loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is self.loop:
                self.loop.create_task(self._deliver(event))
            else:
                asyncio.run_coroutine_threadsafe(self._deliver(event), self.loop)

    def invalidate(self, keys: Iterable[str], by_id: int | None = None, cache: Iterable[str] = ()) -> None:
        for ns in cache:
            self.cache_clear(ns)
        self.publish({"type": "invalidate", "keys": sorted(set(keys)), "by_id": by_id})

    async def _deliver(self, event: dict) -> None:
        data = json.dumps(event)
        if event.get("type") == "invalidate" and "perms" in event.get("keys", ()):
            await asyncio.to_thread(self._reload_perms)
        for ws, client in list(self.sockets.items()):
            if client.wants(event):
                try:
                    await ws.send_text(data)
                except Exception:  # noqa: BLE001 — se desconectó: lo limpia su propio bucle
                    pass

    def _reload_perms(self) -> None:
        """Cambiaron roles o accesos: este proceso olvida lo recordado y las pestañas conectadas toman los nuevos."""
        from app.database import SessionLocal
        from app.permissions import user_perms
        from app.security import forget_auth
        from app.store_scope import forget_scopes

        forget_auth()
        forget_scopes()
        try:
            with SessionLocal() as db:
                for client in list(self.sockets.values()):
                    client.perms = user_perms(db, client.user_id)
        except Exception as e:  # noqa: BLE001
            log.warning("No se pudieron releer los permisos (%s)", e)

    # ---------- avisos (campanita) ----------
    def notify(self, title: str, body: str = "", *, users: Iterable[int] | None = None,
               screens: Iterable[int] | None = None, action: str = "view", exclude: Iterable[int] = (),
               link: str | None = None, tone: str = "info") -> dict:
        """Guarda un aviso y lo envía a quien corresponda: a usuarios concretos (``users``) o a quienes tengan
        permiso ``action`` en alguna de ``screens`` (el Administrador siempre). ``exclude``: quien hizo la acción;
        no le salta el aviso, pero lo ve en su campanita como propio (ya leído), para que sepa que se avisó."""
        n = {"id": uuid.uuid4().hex, "at": datetime.now().isoformat(timespec="seconds"), "title": title, "body": body,
             "link": link, "tone": tone, "users": list(users) if users is not None else None,
             "screens": list(screens) if screens is not None else None, "action": action, "exclude": list(exclude)}
        if self.redis is not None:
            try:
                pipe = self.redis.pipeline()
                pipe.lpush(NOTIF_KEY, json.dumps(n))
                pipe.ltrim(NOTIF_KEY, 0, NOTIF_MAX - 1)
                pipe.execute()
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo guardar el aviso en Redis (%s)", e)
        else:
            with self._mem_lock:
                self._mem_notifs.appendleft(n)
        self.publish({"type": "notification", **n})
        return n

    def notifications(self) -> list[dict]:
        if self.redis is not None:
            try:
                return [json.loads(x) for x in self.redis.lrange(NOTIF_KEY, 0, NOTIF_MAX - 1)]
            except Exception:  # noqa: BLE001
                return []
        with self._mem_lock:
            return list(self._mem_notifs)

    def last_seen(self, user_id: int) -> str | None:
        if self.redis is not None:
            try:
                return self.redis.get(f"gnsis:notif-seen:{user_id}")
            except Exception:  # noqa: BLE001
                return None
        return self._mem_seen.get(user_id)

    def mark_seen(self, user_id: int) -> str:
        now = datetime.now().isoformat(timespec="seconds")
        if self.redis is not None:
            self.redis.set(f"gnsis:notif-seen:{user_id}", now)
        else:
            self._mem_seen[user_id] = now
        return now

    # ---------- bloqueos ----------
    @contextmanager
    def lock(self, keys: Iterable[str], message: str, ttl: float = 60):
        """Toma todos los bloqueos o ninguno; si alguno está tomado responde 409 con ``message``."""
        keys = sorted({f"gnsis:lock:{k}" for k in keys})
        token = uuid.uuid4().hex
        taken: list[str] = []
        try:
            for k in keys:
                if not self._acquire(k, token, ttl):
                    raise HTTPException(status.HTTP_409_CONFLICT, message)
                taken.append(k)
            yield
        finally:
            for k in taken:
                self._release(k, token)

    def _acquire(self, key: str, token: str, ttl: float) -> bool:
        if self.redis is not None:
            return bool(self.redis.set(key, token, nx=True, px=int(ttl * 1000)))
        with self._mem_lock:
            now = time.monotonic()
            if self._mem_locks.get(key, (0, ""))[0] > now:
                return False
            self._mem_locks[key] = (now + ttl, token)
            return True

    _RELEASE = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"

    def _release(self, key: str, token: str) -> None:
        if self.redis is not None:
            try:
                self.redis.eval(self._RELEASE, 1, key, token)
            except Exception:  # noqa: BLE001 — vence solo
                pass
            return
        with self._mem_lock:
            if self._mem_locks.get(key, (0, ""))[1] == token:
                del self._mem_locks[key]

    # ---------- caché ----------
    def cached(self, ns: str, params: dict, ttl: int, compute: Callable[[], Any]) -> Any:
        """Devuelve el resultado guardado (como JSON) o lo calcula y lo guarda ``ttl`` segundos."""
        version = self._cache_version(ns)
        key = f"gnsis:cache:{ns}:{version}:{json.dumps(jsonable_encoder(params), sort_keys=True)}"
        if self.redis is not None:
            try:
                hit = self.redis.get(key)
                if hit is not None:
                    return json.loads(hit)
                value = jsonable_encoder(compute())
                self.redis.set(key, json.dumps(value), ex=ttl)
                return value
            except HTTPException:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("Caché de Redis no disponible (%s)", e)
                return jsonable_encoder(compute())
        now = time.monotonic()
        with self._mem_lock:
            hit = self._mem_cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        value = jsonable_encoder(compute())
        with self._mem_lock:
            if len(self._mem_cache) > 500:
                self._mem_cache.clear()
            self._mem_cache[key] = (now + ttl, value)
        return value

    def _cache_version(self, ns: str) -> str:
        if self.redis is not None:
            try:
                return self.redis.get(f"gnsis:cache-ver:{ns}") or "0"
            except Exception:  # noqa: BLE001
                return "0"
        return str(self._mem_cache.get(f"ver:{ns}", (0, 0))[1])

    def cache_clear(self, ns: str) -> None:
        """Invalida toda la caché de ``ns`` subiendo su versión (sin recorrer claves)."""
        if self.redis is not None:
            try:
                self.redis.incr(f"gnsis:cache-ver:{ns}")
            except Exception:  # noqa: BLE001
                pass
            return
        with self._mem_lock:
            ver = self._mem_cache.get(f"ver:{ns}", (0, 0))[1] + 1
            self._mem_cache[f"ver:{ns}"] = (float("inf"), ver)


class Client:
    """Una pestaña conectada: a quién pertenece y qué puede ver (para filtrar los avisos)."""

    def __init__(self, user_id: int, perms) -> None:
        self.user_id = user_id
        self.perms = perms

    def wants(self, event: dict) -> bool:
        if event.get("type") != "notification":
            return True
        return can_see(event, self.user_id, self.perms)


def is_own(n: dict, user_id: int) -> bool:
    """El aviso es de una acción de este usuario."""
    return user_id in (n.get("exclude") or [])


def can_see(n: dict, user_id: int, perms) -> bool:
    if is_own(n, user_id):
        return True
    if n.get("users") is not None:
        return user_id in n["users"]
    if n.get("screens") is not None:
        return perms.allows(n["screens"], n.get("action") or "view")
    return True


realtime = Realtime()


# Qué consultas de la pantalla cambian con cada escritura (prefijo de la ruta → claves de TanStack Query)
# y qué caché del servidor se invalida.
_SALES = ["credits", "credit", "sales", "sale", "stock", "stock-units", "stock-monitor", "units", "refinanceable",
          "count", "collections", "analytics-sales"]
INVALIDATION: list[tuple[str, list[str], list[str]]] = [
    ("/api/contracts", _SALES, ["analytics"]),
    ("/api/sales", _SALES + ["edocs"], ["analytics"]),
    ("/api/edocs", ["edocs", "sale", "sales", "credit", "credits"], []),
    ("/api/credits", _SALES + ["admin"], ["analytics"]),
    ("/api/collections/process", ["collections", "credits", "credit", "count", "deduction-batches"], []),
    ("/api/collections", [], []),
    ("/api/deduction-batches", ["deduction-batches", "collections"], []),
    ("/api/buys", ["buys", "buy", "stock", "stock-units", "stock-monitor", "units", "admin"], []),
    ("/api/transfers", ["transfers", "transfer", "stock", "stock-units", "stock-monitor", "units"], []),
    ("/api/products", ["products", "product-search"], []),
    ("/api/categories", ["categories", "products"], []),
    ("/api/manufacturers", ["manufacturers", "products"], []),
    ("/api/suppliers", ["suppliers", "supplier-search"], []),
    ("/api/locations", ["locations", "stores", "stores-admin", "warehouses-admin", "stock-monitor"], []),
    ("/api/teachers", ["teachers", "teacher", "customer-search"], []),
    ("/api/workcenters", ["workcenters", "teachers"], []),
    ("/api/expense-categories", ["expense-categories"], []),
    ("/api/expenses", ["expenses", "expense-report", "expense-periods", "petty-cash"], []),
    ("/api/expense-periods", ["expense-periods", "expense-report"], []),
    ("/api/petty-cash", ["petty-cash", "expenses", "expense-report", "expense-periods"], []),
    ("/api/ploans/collect/import-ugel", [], []),  # solo lee el archivo
    ("/api/ploans", ["ploans"], []),
    ("/api/admin/deletion-requests", ["admin"] + _SALES + ["buys", "buy"], ["analytics"]),
    ("/api/admin/roles", ["admin", "perms"], []),  # «perms»: el navegador vuelve a leer sus permisos
    ("/api/admin/users", ["admin", "employees", "perms"], []),
    ("/api/admin/menu", ["menu-config", "admin-menu", "dev-modules"], []),
    ("/api/dev/modules", ["menu-config", "admin-menu", "dev-modules"], []),
    ("/api/admin", ["admin", "employees", "agreements"], []),
]


def invalidation_for(path: str) -> tuple[list[str], list[str]] | None:
    if path.endswith(("/quote", ".xlsx")):  # cálculos y descargas: no cambian datos
        return None
    for prefix, keys, cache in INVALIDATION:
        if path.startswith(prefix):
            return keys, cache
    return None
