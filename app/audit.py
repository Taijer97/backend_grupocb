"""Auditoría: quién hizo qué, cuándo y desde dónde (tabla audit_log, sql/2026-12-23_auditoria.sql).

Se registra sola, sin tocar cada módulo:
- las escrituras correctas, con los campos que cambiaron (antes → después), tomados de la sesión de SQLAlchemy;
- los ingresos y los intentos fallidos, los accesos denegados, las descargas y los errores del servidor.
Nunca se guardan contraseñas ni números de cuenta. No hay forma de editar ni borrar registros desde el sistema.
Si la tabla todavía no existe, el sistema funciona igual y no registra nada.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import datetime

from fastapi import Request
from sqlalchemy import event
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from app.database import SessionLocal, engine
from app.models import AuditLog

log = logging.getLogger("gnsis.audit")

KINDS = {"login": "Ingreso", "login_failed": "Ingreso fallido", "add": "Creación", "edit": "Cambio", "delete": "Eliminación",
         "download": "Descarga", "denied": "Acceso denegado", "error": "Error del sistema"}

# Prefijo de la ruta → apartado (gana el primero)
MODULES = [
    ("/api/auth", "Sesión y perfil"), ("/api/contracts", "Contratos"), ("/api/sales", "Ventas"), ("/api/edocs", "Emisión electrónica"), ("/api/credit-eval", "Evaluación crediticia"),
    ("/api/credits", "Créditos"), ("/api/collections", "Procesar pagos"), ("/api/deduction-batches", "Planillas"), ("/api/buys", "Compras"),
    ("/api/transfers", "Movimientos de stock"), ("/api/stock", "Stock"), ("/api/products", "Productos"), ("/api/categories", "Categorías"),
    ("/api/manufacturers", "Fabricantes"), ("/api/suppliers", "Proveedores"), ("/api/locations/warehouses", "Almacenes"), ("/api/locations", "Tiendas"),
    ("/api/teachers", "Docentes"), ("/api/workcenters", "Ins. educativas"), ("/api/expense-categories", "Categorías de gasto"),
    ("/api/expense-periods", "Rendiciones"), ("/api/expenses", "Gastos de oficina"), ("/api/petty-cash", "Caja chica"),
    ("/api/ploans/collect", "Cobro de préstamos"), ("/api/ploans", "Préstamos"), ("/api/icm", "Comisiones"),
    ("/api/admin/users", "Usuarios"), ("/api/admin/roles", "Roles y permisos"), ("/api/admin/agreements", "Convenios"),
    ("/api/admin/import", "Importar datos"), ("/api/admin/menu", "Menú de inicio"), ("/api/admin/occasions", "Fechas especiales"),
    ("/api/admin/deletion-requests", "Registros eliminados"), ("/api/admin", "Administración"),
    ("/api/dev/audit", "Auditoría"), ("/api/dev", "Desarrollador"),
]
OTHER = "Otros"

# Rutas cuyo nombre dice más que «creó / cambió / eliminó»: (método, ruta con {id}) → (tipo, texto)
TITLES = {
    ("POST", "/api/contracts"): ("add", "Registró un contrato"),
    ("POST", "/api/sales"): ("add", "Registró una venta"),
    ("POST", "/api/sales/{id}/installments/{id}/pay"): ("add", "Cobró una cuota de una factura al crédito"),
    ("DELETE", "/api/sales/{id}/installments/{id}/pay"): ("delete", "Deshizo el cobro de una cuota de una factura"),
    ("POST", "/api/edocs/emit"): ("add", "Emitió un comprobante electrónico"),
    ("POST", "/api/edocs/{id}/send"): ("edit", "Envió un comprobante a SUNAT"),
    ("POST", "/api/edocs/{id}/notes"): ("add", "Emitió una nota de crédito o débito"),
    ("POST", "/api/edocs/{id}/void"): ("delete", "Dio de baja un comprobante ante SUNAT"),
    ("POST", "/api/edocs/{id}/void/check"): ("edit", "Consultó la baja de un comprobante"),
    ("DELETE", "/api/edocs/{id}"): ("delete", "Eliminó un comprobante de prueba"),
    ("POST", "/api/edocs/external/import"): ("add", "Importó comprobantes de Unify"),
    ("POST", "/api/edocs/external/{id}/notes"): ("add", "Emitió una nota de crédito o débito"),
    ("POST", "/api/edocs/external/match"): ("edit", "Cruzó los comprobantes de Unify con las ventas"),
    ("PUT", "/api/edocs/external/{id}/link"): ("edit", "Corrigió el cruce de un comprobante de Unify"),
    ("DELETE", "/api/edocs/external/issuer/{id}"): ("delete", "Quitó los comprobantes importados de Unify"),
    ("PUT", "/api/edocs/issuers/{id}"): ("edit", "Cambió la configuración de una empresa emisora"),
    ("PUT", "/api/edocs/issuers/{id}/logo"): ("edit", "Cambió el logo de una empresa emisora"),
    ("POST", "/api/edocs/points"): ("add", "Creó un punto de emisión"),
    ("PUT", "/api/edocs/points/{id}"): ("edit", "Cambió un punto de emisión"),
    ("PUT", "/api/edocs/warehouses/{id}"): ("edit", "Cambió la empresa de un almacén"),
    ("DELETE", "/api/credit-evaluations/{id}"): ("delete", "Eliminó una evaluación crediticia"),
    ("POST", "/api/buys"): ("add", "Registró una compra"),
    ("POST", "/api/buys/{id}/reverse"): ("delete", "Pidió anular una compra"),
    ("PUT", "/api/credits/{id}/note"): ("edit", "Cambió la nota de un crédito"),
    ("PUT", "/api/credits/{id}/payment-options"): ("edit", "Cambió las opciones de pago de un crédito"),
    ("POST", "/api/credits/{id}/delete"): ("delete", "Pidió eliminar un contrato"),
    ("POST", "/api/ploans/{id}/delete"): ("delete", "Pidió eliminar un préstamo"),
    ("POST", "/api/ploans/{id}/approve"): ("edit", "Aprobó un préstamo"),
    ("POST", "/api/ploans/{id}/reject"): ("edit", "Rechazó un préstamo"),
    ("POST", "/api/ploans/debt/defer"): ("edit", "Aplazó cuotas de un préstamo"),
    ("POST", "/api/ploans/debt/restructure"): ("edit", "Reprogramó o refinanció un préstamo"),
    ("POST", "/api/ploans/debt/mass-defer"): ("edit", "Aplazó cuotas de préstamos en grupo"),
    ("POST", "/api/ploans/debt/mass-undo"): ("delete", "Deshizo un aplazamiento masivo"),
    ("POST", "/api/ploans/debt/{id}/undo"): ("delete", "Deshizo la reestructuración de un préstamo"),
    ("POST", "/api/transfers"): ("add", "Registró un movimiento de stock"),
    ("POST", "/api/collections/process"): ("add", "Procesó pagos de cuotas"),
    ("POST", "/api/ploans/collect/process"): ("add", "Procesó pagos de préstamos"),
    ("POST", "/api/deduction-batches"): ("add", "Generó una planilla"),
    ("POST", "/api/deduction-batches/{id}/refresh"): ("edit", "Actualizó una planilla"),
    ("POST", "/api/deduction-batches/{id}/close"): ("edit", "Cerró una planilla"),
    ("POST", "/api/expenses/{id}/void"): ("delete", "Anuló un gasto"),
    ("POST", "/api/expense-periods/send"): ("edit", "Envió una rendición"),
    ("POST", "/api/expense-periods/{id}/observe"): ("edit", "Observó una rendición"),
    ("POST", "/api/expense-periods/{id}/reimburse"): ("edit", "Marcó una rendición como reembolsada"),
    ("POST", "/api/petty-cash/{id}/open"): ("add", "Abrió una caja chica"),
    ("POST", "/api/petty-cash/{id}/close"): ("edit", "Cerró una caja chica"),
    ("POST", "/api/petty-cash/{id}/fund"): ("edit", "Cambió el fondo de caja chica"),
    ("POST", "/api/petty-cash/{id}/request"): ("add", "Pidió reposición de caja chica"),
    ("POST", "/api/petty-cash/{id}/count"): ("add", "Registró un arqueo"),
    ("POST", "/api/petty-cash-counts/{id}/resolve"): ("edit", "Resolvió la diferencia de un arqueo"),
    ("POST", "/api/petty-cash-moves/{id}/deliver"): ("edit", "Entregó dinero de caja chica"),
    ("POST", "/api/petty-cash-moves/{id}/observe"): ("edit", "Observó una reposición de caja chica"),
    ("POST", "/api/admin/deletion-requests/{id}/approve"): ("delete", "Aprobó una eliminación"),
    ("POST", "/api/admin/deletion-requests/{id}/reject"): ("edit", "Rechazó una eliminación"),
    ("PUT", "/api/admin/users/{id}/password"): ("edit", "Cambió la contraseña de un usuario"),
    ("PUT", "/api/admin/users/{id}/access"): ("edit", "Cambió las tiendas o roles de un usuario"),
    ("PUT", "/api/admin/roles/{id}/permissions"): ("edit", "Cambió los permisos de un rol"),
    ("PUT", "/api/auth/password"): ("edit", "Cambió su contraseña"),
    ("PUT", "/api/auth/profile"): ("edit", "Cambió sus datos"),
    ("PUT", "/api/auth/store"): ("edit", "Cambió su tienda activa"),
    ("PUT", "/api/dev/modules"): ("edit", "Cambió el estado de los apartados"),
}
# Escrituras que no son actividad del negocio: preferencias propias, cálculos y vistas previas
SKIP = re.compile(r"^/api/(auth/(pins|tour|steps)|notifications)|/(quote|preview|import-ugel|boleta/\w+)$")
FILES = (".xlsx", ".csv", ".txt", ".pdf", ".xml")


# ---------------------------------------------------------------- Qué cambió
_changes: ContextVar[list | None] = ContextVar("audit_changes", default=None)
SKIP_TABLES = {"audit_log", "stock_audit", "credit_audit", "inv_unit_history"}  # ya son historiales
SKIP_FIELDS = {"add_time", "upd_time", "xml", "cdr", "items_json"}
SECRET = {"passwd", "deposit_account"}
MAX_ROWS = 25  # por tabla y pedido; del resto solo se cuenta cuántos son
MASK = "•••"


def _short(v):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    s = v.isoformat(sep=" ", timespec="seconds") if isinstance(v, datetime) else str(v)
    return s if len(s) <= 300 else s[:300] + "…"


def _json_diff(old, new) -> dict:
    """Configuración guardada como JSON: solo las claves que cambiaron."""
    def load(x):
        try:
            v = json.loads(x) if x else {}
        except (ValueError, TypeError):
            v = {}
        return v if isinstance(v, dict) else {"valor": v}
    a, b = load(old), load(new)
    text = lambda v: _short(v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False))  # noqa: E731
    return {k: [text(a.get(k)), text(b.get(k))] for k in sorted({*a, *b}) if a.get(k) != b.get(k)}


def _fields(obj, op: str) -> dict:
    state, out = sa_inspect(obj), {}
    if obj.__tablename__ == "user_preference" and obj.employee_id != 0:
        return {}  # preferencias personales y contraseña provisional
    for attr in state.mapper.column_attrs:
        col = attr.columns[0]
        if col.name in SKIP_FIELDS or col.primary_key:
            continue
        hist = state.attrs[attr.key].history
        if op == "edit":
            if not hist.has_changes():
                continue
            old, new = (hist.deleted or [None])[0], (hist.added or [None])[0]
            if old == new:
                continue
        else:
            value = state.dict.get(attr.key)
            if value in (None, ""):
                continue
            old, new = (None, value) if op == "add" else (value, None)
        if col.name in SECRET:
            old, new = (MASK if old else None), (MASK if new else None)
        if col.name == "value_json":
            out.update(_json_diff(old, new))
        else:
            out[col.name] = [_short(old), _short(new)]
    return out


@event.listens_for(Session, "after_flush")
def _collect(session: Session, _ctx) -> None:
    rows = _changes.get()
    if rows is None:
        return
    for op, objects in (("add", session.new), ("edit", session.dirty), ("delete", session.deleted)):
        for obj in objects:
            try:
                if obj.__tablename__ in SKIP_TABLES:
                    continue
                if f := _fields(obj, op):
                    pk = sa_inspect(obj).mapper.primary_key_from_instance(obj)
                    rows.append({"table": obj.__tablename__, "id": pk[0] if len(pk) == 1 else None, "op": op, "fields": f})
            except Exception:  # noqa: BLE001 — la auditoría nunca debe impedir un registro
                log.exception("No se pudo leer el cambio de %s", type(obj).__name__)


def note(table: str, row_id: int, fields: dict[str, list]) -> None:
    """Agrega al registro de este pedido un cambio que no se ve en las filas: {campo: [antes, después]}."""
    rows = _changes.get()
    if rows is not None and fields:
        rows.append({"table": table, "id": row_id, "op": "edit", "fields": {k: [_short(a), _short(b)] for k, (a, b) in fields.items()}})


def _pack(rows: list[dict]) -> str | None:
    if not rows:
        return None
    seen, kept = Counter(), []
    for r in rows:
        seen[r["table"]] += 1
        if seen[r["table"]] <= MAX_ROWS:
            kept.append(r)
    more = {t: n - MAX_ROWS for t, n in seen.items() if n > MAX_ROWS}
    return json.dumps({"rows": kept, "more": more}, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- Guardar
_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audit")
_ready: tuple[float, bool] = (0.0, False)


def ready() -> bool:
    """La tabla ya existe (con MySQL la crea el administrador). Si no, se vuelve a mirar cada minuto."""
    global _ready
    if not _ready[1] and (not _ready[0] or time.monotonic() - _ready[0] > 60):
        try:
            _ready = (time.monotonic(), sa_inspect(engine).has_table("audit_log"))
        except Exception:  # noqa: BLE001
            _ready = (time.monotonic(), False)
    return _ready[1]


def _save(values: dict) -> None:
    try:
        if ready():
            with SessionLocal() as db:
                db.add(AuditLog(**values))
                db.commit()
    except Exception:  # noqa: BLE001
        log.exception("No se pudo guardar el registro de auditoría")


def flush() -> None:
    """Espera a que se guarde lo pendiente (al apagar el servidor)."""
    _writer.submit(lambda: None).result(timeout=20)


def _device(ua: str) -> str:
    system = next((n for k, n in (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"), ("Mac OS", "Mac"), ("Linux", "Linux")) if k in ua), "")
    browser = next((n for k, n in (("Edg/", "Edge"), ("OPR/", "Opera"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari")) if k in ua), "")
    return " · ".join(x for x in (browser, system) if x) or "Otro"


def _describe(method: str, path: str, status: int) -> tuple[str, str] | None:
    """(tipo, texto) de lo que hay que registrar; None si no interesa."""
    route = re.sub(r"/\d+(?=/|$)", "/{id}", path)
    module = module_of(path)
    if route == "/api/auth/login":
        if status < 400:
            return "login", "Ingresó al sistema"
        return "login_failed", {429: "Ingreso bloqueado por demasiados intentos", 403: "Ingreso rechazado (usuario desactivado o contraseña vencida)"}.get(status, "Usuario o contraseña incorrectos")
    if status >= 500:
        return "error", f"Error en {module}"
    if status == 403:
        return "denied", f"Sin permiso en {module}"
    if status >= 400:
        return None
    if path.endswith(FILES):
        return "download", f"Descargó un archivo de {module}"
    if method not in ("POST", "PUT", "PATCH", "DELETE") or SKIP.search(route):
        return None
    if known := TITLES.get((method, route)):
        return known
    kind = {"POST": "add", "DELETE": "delete"}.get(method, "edit")
    return kind, f"{ {'add': 'Creó', 'edit': 'Cambió', 'delete': 'Eliminó'}[kind]} un registro en {module}"


def module_of(path: str) -> str:
    return next((name for prefix, name in MODULES if path.startswith(prefix)), OTHER)


async def middleware(request: Request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)
    rows: list[dict] = []
    token = _changes.set(rows)
    try:
        response = await call_next(request)
    except Exception as e:
        _record(request, 500, [], error=type(e).__name__)
        raise
    finally:
        _changes.reset(token)
    _record(request, response.status_code, rows)
    return response


def _record(request: Request, status: int, rows: list[dict], error: str | None = None) -> None:
    try:
        path = request.url.path
        what = _describe(request.method, path, status)
        if what is None or getattr(request.state, "temp_password", False) and status == 403:
            return
        kind, title = what
        user_id, name = getattr(request.state, "audit_user", (None, None))
        if kind == "login_failed" and user_id is None:
            name = "Usuario inexistente"  # no se guarda lo escrito: a veces es la contraseña
        number = re.search(r"/(\d+)(?=/|$)", path)
        entity = int(number[1]) if number else next((r["id"] for r in rows if r["op"] == "add" and isinstance(r["id"], int)), None)
        values = dict(
            at=datetime.now().replace(microsecond=0), employee_id=user_id, user_name=(name or "")[:128] or None, kind=kind, module=module_of(path),
            title=(f"{title} ({error})" if error else title)[:160], method=request.method, path=path[:200], status=status,
            entity_id=entity if entity is not None and entity < 2**31 else None, ip=(request.client.host if request.client else None),
            device=_device(request.headers.get("user-agent", "")), changes=_pack(rows) if status < 400 else None)
        if engine.dialect.name == "sqlite":
            _save(values)
        else:  # en segundo plano: con la base remota serían ~400 ms más de espera en cada registro
            _writer.submit(_save, values)
    except Exception:  # noqa: BLE001
        log.exception("No se pudo registrar la auditoría")
