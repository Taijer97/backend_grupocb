"""Roles y permisos del sistema anterior aplicados a la API.

- Un usuario tiene accesos (tienda + rol); sus permisos son la unión de los de sus roles activos.
- El rol «Desarrollador» puede todo, siempre. El rol «Administrador», todo menos el apartado Desarrollador.
- El apartado Desarrollador es solo de ese rol: no se puede dar a otros desde Permisos.
- Cada pantalla es una fila de `userinterface`; las acciones son ver / agregar / editar / eliminar.
- Las escrituras de cada módulo y toda la sección de Administración exigen el permiso de su pantalla.
- Las consultas exigen «ver» en alguna de las pantallas que usan esos datos (READS). Solo quedan abiertas las listas
  de referencia de los formularios (tiendas, convenios, categorías, formas de pago…).
"""

from dataclasses import dataclass, field

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Access, Permission, Profile, UserInterface
from app.security import bearer, get_current_user

ADMIN_ROLE = "Administrador"
DEV_ROLE = "Desarrollador"
FULL_ROLES = (ADMIN_ROLE, DEV_ROLE)
ACTIONS = ("view", "add", "edit", "delete")
ACTION_LABEL = {"view": "ver", "add": "agregar", "edit": "editar", "delete": "eliminar"}

# Pantallas (id de userinterface, los mismos del sistema anterior)
UI = {
    "categorias": 4, "productos": 5, "fabricantes": 7,
    "compras": 9, "stock_compras": 10, "proveedores": 11, "movimientos": 37,
    "analisis": 65, "ventas": 13, "creditos": 14, "contrato": 33, "venta_boleta": 31, "venta_factura": 32,
    "docentes": 16, "instituciones": 17,
    "registros_eliminados": 30, "importar": 40, "menu_inicio": 2, "comisiones": 60, "gastos": 61, "usuarios": 21, "roles": 27, "permisos": 29, "convenios": 34,
    "estado_apartados": 63, "auditoria": 64,
    "boleta": 19, "factura": 41, "comprobantes": 43, "emision_config": 51,
    "tiendas_admin": 25, "almacenes_admin": 26,
    "procesar_pagos": 24, "rep_por_cobrar": 23, "periodos": 39,
    "stock_almacenes": 35, "stock_tiendas": 36, "monitoreo": 38,
    "prestamos": 48, "prestamos_pagos": 49, "prestamos_cobro": 49, "prestamos_deuda": 52, "prestamos_aplazamiento": 53,
}
DEV_SCREENS = (62, UI["estado_apartados"], UI["auditoria"])  # 62: el módulo
# La lista de pantallas viene del sistema anterior. En Permisos no se muestran las que aquí no controlan nada:
# resúmenes diarios (se envían solos al dar de baja una boleta), notas de crédito y débito (van con «comprobantes»), atributos
# de producto, procesar reporte de pagos y el grupo «Restructuración de deuda» (sus dos pantallas se muestran en Préstamos).
HIDDEN_SCREENS = (42, 44, 45, 6, 46, 50)
SCREEN_PARENTS = {UI["prestamos_deuda"]: 47, UI["prestamos_aplazamiento"]: 47}
SCREEN_NAMES = {UI["comprobantes"]: "Comprobantes y notas", UI["emision_config"]: "Configuración de emisión", 47: "Préstamos personales",
                UI["prestamos"]: "Gestión de préstamos", UI["prestamos_pagos"]: "Procesar y gestionar pagos",
                UI["prestamos_deuda"]: "Gestionar deuda (aplazar, reprogramar, refinanciar)"}
# Módulos que se controlan enteros con su propia fila. Los demás no la muestran: vale lo marcado en cada pantalla.
MODULE_ROWS = {UI["analisis"]: "Análisis de ventas", UI["comisiones"]: "Reporte y porcentajes de comisión", UI["gastos"]: "Gastos, rendiciones, caja chica y categorías"}
ADMIN_SCREENS = (UI["usuarios"], UI["roles"], UI["permisos"], UI["convenios"], UI["registros_eliminados"])


@dataclass
class UserPerms:
    is_admin: bool = False  # Administrador o Desarrollador
    is_dev: bool = False
    roles: list[str] = field(default_factory=list)
    screens: dict[int, set[str]] = field(default_factory=dict)  # pantalla → acciones permitidas

    def allows(self, screens: tuple[int, ...], action: str) -> bool:
        if self.is_dev:
            return True
        if self.is_admin:
            return not screens or any(s not in DEV_SCREENS for s in screens)
        return any(action in self.screens.get(s, ()) for s in screens)


_perms: dict[int, tuple[float, UserPerms]] = {}
PERMS_TTL = 60  # se olvidan antes ante cualquier escritura (forget_perms, desde main.py)


def forget_perms() -> None:
    _perms.clear()


def user_perms(db: Session, employee_id: int) -> UserPerms:
    """Roles y permisos del usuario; se recuerdan PERMS_TTL s para no consultar la BD en cada pedido."""
    import time

    hit = _perms.get(employee_id)
    if hit and time.monotonic() - hit[0] < PERMS_TTL:
        return hit[1]
    perms = _load_perms(db, employee_id)
    _perms[employee_id] = (time.monotonic(), perms)
    return perms


def _load_perms(db: Session, employee_id: int) -> UserPerms:
    roles = db.execute(
        select(Profile.id, Profile.name).join(Access, Access.profile_id == Profile.id)
        .where(Access.employee_id == employee_id, Access.active.is_(True)).distinct()
    ).all()
    perms = UserPerms(roles=sorted({name for _, name in roles}))
    perms.is_dev = DEV_ROLE in perms.roles
    perms.is_admin = perms.is_dev or ADMIN_ROLE in perms.roles
    ids = [rid for rid, _ in roles]
    if ids and not perms.is_admin:
        for p in db.scalars(select(Permission).where(Permission.profile_id.in_(ids),
                                                       Permission.ui_id.not_in(DEV_SCREENS))):
            acts = perms.screens.setdefault(p.ui_id, set())
            acts.update(a for a in ACTIONS if getattr(p, a))
    return perms


# (método, ruta) → (pantallas, acción). Basta con tener la acción en una de las pantallas.
_A = "/api/admin"
RULES: dict[tuple[str, str], tuple[tuple[int, ...], str]] = {
    # Catálogo
    ("POST", "/api/categories"): ((UI["categorias"],), "add"),
    ("PUT", "/api/categories/{category_id}"): ((UI["categorias"],), "edit"),
    ("DELETE", "/api/categories/{category_id}"): ((UI["categorias"],), "delete"),
    ("POST", "/api/products"): ((UI["productos"],), "add"),
    ("PUT", "/api/products/{product_id}"): ((UI["productos"],), "edit"),
    ("DELETE", "/api/products/{product_id}"): ((UI["productos"],), "delete"),
    ("POST", "/api/manufacturers"): ((UI["fabricantes"],), "add"),
    ("PUT", "/api/manufacturers/{manufacturer_id}"): ((UI["fabricantes"],), "edit"),
    ("DELETE", "/api/manufacturers/{manufacturer_id}"): ((UI["fabricantes"],), "delete"),
    # Compras
    ("POST", "/api/buys"): ((UI["compras"],), "add"),
    ("POST", "/api/buys/{buy_id}/reverse"): ((UI["compras"],), "delete"),
    ("POST", "/api/suppliers"): ((UI["proveedores"],), "add"),
    ("PUT", "/api/suppliers/{supplier_id}"): ((UI["proveedores"],), "edit"),
    ("DELETE", "/api/suppliers/{supplier_id}"): ((UI["proveedores"],), "delete"),
    ("POST", "/api/transfers"): ((UI["movimientos"],), "add"),
    # Créditos
    ("POST", "/api/contracts"): ((UI["contrato"],), "add"),
    # Evaluación crediticia (boleta MINEDU por QR): quien ve créditos o registra contratos
    ("GET", "/api/credit-eval/customer"): ((UI["creditos"], UI["contrato"]), "view"),
    ("POST", "/api/credit-eval/boleta/start"): ((UI["creditos"], UI["contrato"]), "view"),
    ("POST", "/api/credit-eval/boleta/captcha"): ((UI["creditos"], UI["contrato"]), "view"),
    ("POST", "/api/credit-eval/boleta/validate"): ((UI["creditos"], UI["contrato"]), "view"),
    ("POST", "/api/credit-eval/preview"): ((UI["creditos"], UI["contrato"]), "view"),
    ("POST", "/api/credit-evaluations"): ((UI["creditos"], UI["contrato"]), "view"),
    ("GET", "/api/credit-evaluations"): ((UI["creditos"], UI["contrato"]), "view"),
    ("GET", "/api/credit-evaluations/{evaluation_id}"): ((UI["creditos"], UI["contrato"]), "view"),
    ("DELETE", "/api/credit-evaluations/{evaluation_id}"): ((UI["creditos"], UI["contrato"]), "view"),  # las propias; las de otros lo revisa la ruta
    ("POST", "/api/sales"): ((UI["venta_boleta"], UI["venta_factura"]), "add"),
    ("POST", "/api/sales/{sale_id}/installments/{quota_id}/pay"): ((UI["venta_factura"],), "add"),
    ("DELETE", "/api/sales/{sale_id}/installments/{quota_id}/pay"): ((UI["venta_factura"],), "delete"),
    # Emisión electrónica
    ("POST", "/api/edocs/emit"): ((UI["boleta"], UI["factura"]), "add"),
    ("POST", "/api/edocs/{doc_id}/send"): ((UI["boleta"], UI["factura"], UI["comprobantes"]), "add"),
    ("POST", "/api/edocs/{doc_id}/notes"): ((UI["comprobantes"],), "add"),
    ("POST", "/api/edocs/{doc_id}/void"): ((UI["comprobantes"],), "delete"),
    ("POST", "/api/edocs/{doc_id}/void/check"): ((UI["comprobantes"],), "delete"),
    ("DELETE", "/api/edocs/{doc_id}"): ((UI["comprobantes"],), "delete"),  # solo los de prueba
    ("POST", "/api/edocs/external/preview"): ((UI["comprobantes"],), "add"),
    ("POST", "/api/edocs/external/import"): ((UI["comprobantes"],), "add"),
    ("POST", "/api/edocs/external/{external_id}/notes"): ((UI["comprobantes"],), "add"),
    ("POST", "/api/edocs/external/match"): ((UI["comprobantes"],), "add"),
    ("PUT", "/api/edocs/external/{external_id}/link"): ((UI["comprobantes"],), "edit"),
    ("DELETE", "/api/edocs/external/issuer/{issuer_id}"): ((UI["comprobantes"],), "delete"),
    ("POST", "/api/edocs/issuers"): ((UI["emision_config"],), "add"),
    ("PUT", "/api/edocs/issuers/{issuer_id}"): ((UI["emision_config"],), "edit"),
    ("PUT", "/api/edocs/issuers/{issuer_id}/logo"): ((UI["emision_config"],), "edit"),
    ("POST", "/api/edocs/points"): ((UI["emision_config"],), "add"),
    ("PUT", "/api/edocs/points/{point_id}"): ((UI["emision_config"],), "edit"),
    ("PUT", "/api/edocs/warehouses/{location_id}"): ((UI["emision_config"],), "edit"),
    ("PUT", "/api/credits/{credit_id}/note"): ((UI["creditos"],), "edit"),
    ("PUT", "/api/credits/{credit_id}/payment-options"): ((UI["creditos"],), "edit"),
    ("POST", "/api/credits/{credit_id}/delete"): ((UI["creditos"],), "delete"),
    # Stock
    ("POST", "/api/locations/warehouses"): ((UI["stock_almacenes"], UI["almacenes_admin"]), "add"),
    ("PUT", "/api/locations/warehouses/{warehouse_id}"): ((UI["stock_almacenes"], UI["almacenes_admin"]), "edit"),
    ("POST", "/api/locations/stores"): ((UI["stock_tiendas"], UI["tiendas_admin"]), "add"),
    ("PUT", "/api/locations/stores/{store_id}"): ((UI["stock_tiendas"], UI["tiendas_admin"]), "edit"),
    # Cobranzas
    ("POST", "/api/collections/process"): ((UI["procesar_pagos"],), "add"),
    ("POST", "/api/collections/import-ugel"): ((UI["procesar_pagos"],), "add"),
    ("POST", "/api/collections/process-report.xlsx"): ((UI["procesar_pagos"],), "view"),
    ("POST", "/api/deduction-batches"): ((UI["periodos"],), "add"),
    ("POST", "/api/deduction-batches/{batch_id}/refresh"): ((UI["periodos"],), "edit"),
    ("POST", "/api/deduction-batches/{batch_id}/close"): ((UI["periodos"],), "edit"),
    ("DELETE", "/api/deduction-batches/{batch_id}"): ((UI["periodos"],), "delete"),
    # Préstamos personales (consulta)
    ("GET", "/api/ploans"): ((UI["prestamos"],), "view"),
    ("GET", "/api/ploans/summary"): ((UI["prestamos"],), "view"),
    ("GET", "/api/ploans/{loan_id}"): ((UI["prestamos"], UI["prestamos_pagos"], UI["prestamos_deuda"], UI["prestamos_aplazamiento"]), "view"),
    ("GET", "/api/ploans/payments"): ((UI["prestamos_pagos"],), "view"),
    ("GET", "/api/ploans/customer/{customer_id}"): ((UI["prestamos"],), "add"),
    ("POST", "/api/ploans/quote"): ((UI["prestamos"],), "view"),
    ("POST", "/api/ploans"): ((UI["prestamos"],), "add"),
    ("POST", "/api/ploans/{loan_id}/delete"): ((UI["prestamos"],), "delete"),
    ("GET", "/api/ploans/collect/pending"): ((UI["prestamos_cobro"],), "view"),
    ("POST", "/api/ploans/collect/process"): ((UI["prestamos_cobro"],), "add"),
    ("POST", "/api/ploans/collect/import-ugel"): ((UI["prestamos_cobro"],), "add"),
    ("POST", "/api/ploans/collect/process-report.xlsx"): ((UI["prestamos_cobro"],), "view"),
    ("GET", "/api/ploans/debt/loans"): ((UI["prestamos_deuda"],), "view"),
    ("GET", "/api/ploans/debt/history"): ((UI["prestamos_deuda"], UI["prestamos_aplazamiento"]), "view"),
    ("GET", "/api/ploans/debt/due"): ((UI["prestamos_aplazamiento"],), "view"),
    ("POST", "/api/ploans/debt/quote"): ((UI["prestamos_deuda"],), "view"),
    ("POST", "/api/ploans/debt/defer"): ((UI["prestamos_deuda"],), "add"),
    ("POST", "/api/ploans/debt/restructure"): ((UI["prestamos_deuda"],), "add"),
    ("POST", "/api/ploans/debt/{restructuring_id}/undo"): ((UI["prestamos_deuda"],), "delete"),
    ("POST", "/api/ploans/debt/mass-defer"): ((UI["prestamos_aplazamiento"],), "add"),
    ("POST", "/api/ploans/debt/mass-undo"): ((UI["prestamos_aplazamiento"],), "delete"),
    ("POST", "/api/ploans/{loan_id}/approve"): ((UI["prestamos"],), "edit"),
    ("POST", "/api/ploans/{loan_id}/reject"): ((UI["prestamos"],), "edit"),
    # Base de datos
    ("POST", "/api/teachers"): ((UI["docentes"],), "add"),
    ("PUT", "/api/teachers/{customer_id}"): ((UI["docentes"],), "edit"),
    ("DELETE", "/api/teachers/{customer_id}"): ((UI["docentes"],), "delete"),
    ("POST", "/api/workcenters"): ((UI["instituciones"],), "add"),
    ("PUT", "/api/workcenters/{wc_id}"): ((UI["instituciones"],), "edit"),
    ("DELETE", "/api/workcenters/{wc_id}"): ((UI["instituciones"],), "delete"),
    # Administración
    ("GET", f"{_A}/summary"): (ADMIN_SCREENS, "view"),
    ("GET", f"{_A}/users"): ((UI["usuarios"],), "view"),
    ("GET", f"{_A}/users/{{user_id}}"): ((UI["usuarios"],), "view"),
    ("POST", f"{_A}/users"): ((UI["usuarios"],), "add"),
    ("PUT", f"{_A}/users/{{user_id}}"): ((UI["usuarios"],), "edit"),
    ("PUT", f"{_A}/users/{{user_id}}/password"): ((UI["usuarios"],), "edit"),
    ("PUT", f"{_A}/users/{{user_id}}/access"): ((UI["usuarios"],), "edit"),
    ("GET", f"{_A}/roles"): ((UI["roles"], UI["permisos"], UI["usuarios"]), "view"),
    ("POST", f"{_A}/roles"): ((UI["roles"],), "add"),
    ("PUT", f"{_A}/roles/{{role_id}}"): ((UI["roles"],), "edit"),
    ("DELETE", f"{_A}/roles/{{role_id}}"): ((UI["roles"],), "delete"),
    ("GET", f"{_A}/screens"): ((UI["permisos"], UI["roles"]), "view"),
    ("GET", f"{_A}/roles/{{role_id}}/permissions"): ((UI["permisos"], UI["roles"]), "view"),
    ("PUT", f"{_A}/roles/{{role_id}}/permissions"): ((UI["permisos"],), "edit"),
    ("GET", f"{_A}/agreements"): ((UI["convenios"],), "view"),
    ("POST", f"{_A}/agreements"): ((UI["convenios"],), "add"),
    ("PUT", f"{_A}/agreements/{{agreement_id}}"): ((UI["convenios"],), "edit"),
    ("GET", f"{_A}/import/stats"): ((UI["importar"],), "view"),
    ("GET", f"{_A}/import/{{kind}}/format.csv"): ((UI["importar"],), "view"),
    ("POST", f"{_A}/import/{{kind}}/preview"): ((UI["importar"],), "add"),
    ("POST", f"{_A}/import/{{kind}}"): ((UI["importar"],), "add"),
    ("GET", f"{_A}/menu"): ((UI["menu_inicio"],), "view"),
    ("PUT", f"{_A}/menu"): ((UI["menu_inicio"],), "edit"),
    ("GET", f"{_A}/occasions"): ((UI["menu_inicio"],), "view"),
    ("PUT", f"{_A}/occasions"): ((UI["menu_inicio"],), "edit"),
    # Desarrollador
    ("GET", "/api/dev/modules"): ((UI["estado_apartados"],), "view"),
    ("PUT", "/api/dev/modules"): ((UI["estado_apartados"],), "edit"),
    ("GET", "/api/dev/audit"): ((UI["auditoria"],), "view"),
    ("GET", "/api/dev/audit/options"): ((UI["auditoria"],), "view"),
    ("GET", "/api/dev/audit/export.xlsx"): ((UI["auditoria"],), "view"),
    ("GET", "/api/dev/audit/{audit_id}"): ((UI["auditoria"],), "view"),
    ("GET", "/api/icm/workers"): ((UI["comisiones"],), "view"),
    ("GET", "/api/icm/summary"): ((UI["comisiones"],), "view"),
    ("GET", "/api/icm/workers/{worker_id}/statement"): ((UI["comisiones"],), "view"),
    ("GET", "/api/icm/workers/{worker_id}/statement.xlsx"): ((UI["comisiones"],), "view"),
    ("GET", "/api/icm/rules"): ((UI["comisiones"],), "view"),
    ("PUT", "/api/icm/rules"): ((UI["comisiones"],), "edit"),
    # Gastos de oficina
    ("GET", "/api/expenses"): ((UI["gastos"],), "view"),
    ("GET", "/api/expenses/report"): ((UI["gastos"],), "view"),
    ("POST", "/api/expenses"): ((UI["gastos"],), "add"),
    ("PUT", "/api/expenses/{expense_id}"): ((UI["gastos"],), "edit"),
    ("POST", "/api/expenses/{expense_id}/void"): ((UI["gastos"],), "delete"),
    ("PUT", "/api/expense-categories"): ((UI["gastos"],), "edit"),
    ("GET", "/api/expense-periods"): ((UI["gastos"],) + ADMIN_SCREENS, "view"),
    ("POST", "/api/expense-periods/send"): ((UI["gastos"],), "add"),
    ("POST", "/api/expense-periods/{period_id}/observe"): (ADMIN_SCREENS, "view"),
    ("POST", "/api/expense-periods/{period_id}/reimburse"): (ADMIN_SCREENS, "view"),
    # Caja chica: la sede la ve y pide reposición; abrir, cambiar el fondo, entregar y cerrar es del gerente
    ("GET", "/api/petty-cash"): ((UI["gastos"],) + ADMIN_SCREENS, "view"),
    ("GET", "/api/petty-cash/{store_id}/kardex"): ((UI["gastos"],) + ADMIN_SCREENS, "view"),
    ("GET", "/api/petty-cash-moves/{move_id}"): ((UI["gastos"],) + ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash/{store_id}/request"): ((UI["gastos"],), "add"),
    ("GET", "/api/petty-cash/{store_id}/counts"): ((UI["gastos"],) + ADMIN_SCREENS, "view"),
    # el arqueo lo hace la sede (add en Gastos) o el gerente: la ruta lo comprueba
    ("POST", "/api/petty-cash/{store_id}/count"): ((UI["gastos"],) + ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash-counts/{count_id}/resolve"): (ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash/{store_id}/open"): (ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash/{store_id}/fund"): (ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash/{store_id}/close"): (ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash-moves/{move_id}/deliver"): (ADMIN_SCREENS, "view"),
    ("POST", "/api/petty-cash-moves/{move_id}/observe"): (ADMIN_SCREENS, "view"),
    ("GET", f"{_A}/deleted"): ((UI["registros_eliminados"],), "view"),
    ("GET", f"{_A}/deletion-requests"): ((UI["registros_eliminados"],), "view"),
    ("POST", f"{_A}/deletion-requests/{{request_id}}/approve"): ((UI["registros_eliminados"],), "delete"),
    ("POST", f"{_A}/deletion-requests/{{request_id}}/reject"): ((UI["registros_eliminados"],), "delete"),
}


# Consultas: basta con «ver» en alguna de las pantallas que usan esos datos (la propia y las de los formularios).
_SALE_FORMS = ("contrato", "venta_boleta", "venta_factura")
_STOCK = ("stock_compras", "stock_almacenes", "stock_tiendas", "monitoreo")
READS: dict[str, tuple[str, ...]] = {
    "/api/products": ("productos", "compras", "movimientos", *_SALE_FORMS, *_STOCK),
    "/api/products/{product_id}": ("productos", "compras", "movimientos", *_SALE_FORMS, *_STOCK),
    "/api/suppliers": ("proveedores", "compras"),
    "/api/suppliers/{supplier_id}": ("proveedores", "compras"),
    "/api/buys": ("compras",),
    "/api/buys/export.xlsx": ("compras",),
    "/api/buys/{buy_id}": ("compras",),
    "/api/transfers": ("movimientos",),
    "/api/transfers/export.xlsx": ("movimientos",),
    "/api/transfers/{transfer_id}": ("movimientos",),
    "/api/stock": (*_STOCK, "movimientos", *_SALE_FORMS),
    "/api/inv/units/available": ("movimientos", *_SALE_FORMS),
    "/api/stock-monitor/overview": ("monitoreo",),
    "/api/stock-monitor/products/{product_id}/flow": ("monitoreo",),
    "/api/stock-monitor/products/{product_id}/units": _STOCK,
    "/api/trace/units": ("monitoreo", "stock_compras", "creditos", "ventas"),
    "/api/trace/units/{unit_id}": ("monitoreo", "stock_compras", "creditos", "ventas"),
    "/api/locations/warehouses": ("stock_almacenes", "almacenes_admin"),
    "/api/locations/stores": ("stock_tiendas", "tiendas_admin"),
    "/api/credits": ("creditos",),
    "/api/credits/export.xlsx": ("creditos",),
    "/api/credits/emission": ("creditos",),
    "/api/credits/{credit_id}": ("creditos", "contrato"),  # tras registrar un contrato se imprime su reporte
    "/api/customers": (*_SALE_FORMS, "prestamos", "creditos", "docentes"),
    "/api/customers/{customer_id}/refinanceable": ("contrato",),
    "/api/sales": ("ventas",),
    "/api/sales/export.xlsx": ("ventas",),
    "/api/sales/{sale_id}": ("ventas", "venta_boleta", "venta_factura"),
    "/api/analytics/sales": ("analisis",),
    "/api/edocs": ("comprobantes", "boleta", "factura", "ventas"),
    "/api/edocs/external": ("comprobantes",),
    "/api/edocs/external/{external_id}": ("comprobantes", "boleta", "factura", "ventas"),
    "/api/edocs/points": ("boleta", "factura", *_SALE_FORMS),
    "/api/edocs/split": ("boleta", "factura", *_SALE_FORMS),
    "/api/edocs/sale/{sale_id}/split": ("comprobantes", "boleta", "factura", "ventas"),
    "/api/edocs/config": ("emision_config",),
    "/api/edocs/{doc_id}": ("comprobantes", "boleta", "factura", "ventas"),
    "/api/edocs/{doc_id}/void.xml": ("comprobantes",),
    "/api/edocs/{doc_id}/file.xml": ("comprobantes", "boleta", "factura"),
    "/api/collections/pending": ("procesar_pagos", "rep_por_cobrar"),
    "/api/collections/report.xlsx": ("rep_por_cobrar",),
    "/api/deduction-batches": ("periodos",),
    "/api/deduction-batches/{batch_id}": ("periodos",),
    "/api/deduction-batches/{batch_id}/lines": ("periodos",),
    "/api/deduction-batches/{batch_id}/file.txt": ("periodos",),
    "/api/deduction-batches/{batch_id}/file.xlsx": ("periodos",),
    "/api/teachers": ("docentes",),
    "/api/teachers/{customer_id}": ("docentes",),
    "/api/workcenters": ("instituciones", "docentes"),
}
RULES |= {("GET", path): (tuple(UI[k] for k in screens), "view") for path, screens in READS.items()}


def enforce_permissions(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> None:
    """Dependencia global: si la ruta tiene regla, exige el permiso de su pantalla."""
    path = getattr(request.scope.get("route"), "path", "") or ""
    if not path.startswith("/api/"):  # según la versión de FastAPI, la ruta llega sin el prefijo /api del include
        path = "/api" + path
    rule = RULES.get((request.method, path))
    if rule is None:
        return
    screens, action = rule
    user = get_current_user(request, creds, db)
    if not user_perms(db, user.id).allows(screens, action):
        name = db.scalar(select(UserInterface.name).where(UserInterface.id == screens[0])) or "esta pantalla"
        if screens[0] in DEV_SCREENS:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"«{name}» es solo para el rol {DEV_ROLE}.")
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            f"Tu rol no tiene permiso para {ACTION_LABEL[action]} en «{name}». Pide a un administrador que te lo dé.")
