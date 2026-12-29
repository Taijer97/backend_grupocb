"""Los permisos del rol se respetan en las consultas y en los registros, y un cambio vale al momento."""
from sqlalchemy import select

from app.database import SessionLocal
from app.main import app
from app.models import Access, Employee, Permission, Profile
from app.permissions import ACTIONS, READS, RULES, UI
from app.security import forget_auth, hash_password

# Abiertas a propósito: la propia sesión y las listas de referencia de los formularios
OPEN = {f"/api/{p}" for p in (
    "agreements", "auth/info", "auth/me", "auth/pins", "auth/profile", "auth/steps", "auth/store", "auth/tour", "auth/login", "auth/password",
    "categories", "categories/tree", "config", "currencies", "employees", "expense-categories", "health", "locations", "manufacturers",
    "menu-config", "notifications", "notifications/seen", "occasions", "payment-methods", "stores", "ubigeo", "unit-tracking-templates",
    "voucherpacks", "voucherpacks/current", "workcenters/none")}


def _user(client, perms: dict[str, str]):
    """Usuario con un rol propio; perms: pantalla → iniciales de acciones (v, a, e, d)."""
    with SessionLocal() as db:
        role = db.scalar(select(Profile).where(Profile.name == "Rol de prueba"))
        if role is None:
            role = Profile(name="Rol de prueba")
            e = Employee(firstname="Pru", lastpatname="Eba", nickname="rolprueba", email="rol@test.pe",
                         passwd=hash_password("clave-123"), active=True)
            db.add_all([role, e])
            db.flush()
            db.add(Access(employee_id=e.id, store_id=1, profile_id=role.id, is_default=True, active=True))
        for p in db.scalars(select(Permission).where(Permission.profile_id == role.id)):
            db.delete(p)
        db.flush()
        for ui, acts in perms.items():
            db.add(Permission(profile_id=role.id, ui_id=UI[ui], **{a: a[0] in acts for a in ACTIONS}))
        db.commit()
        role_id = role.id
    forget_auth()
    r = client.post("/api/auth/login", json={"username": "rolprueba", "password": "clave-123"})
    return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}, role_id


def test_every_route_has_a_rule_or_is_open_on_purpose():
    missing = []
    for path, ops in app.openapi()["paths"].items():
        full = path if path.startswith("/api") else "/api" + path
        missing += [(m, full) for m in ops if (m.upper(), full) not in RULES and full not in OPEN]
    assert missing == []


def test_reads_need_view(client, auth):
    me, _ = _user(client, {})
    for path in READS:
        url = path
        for k in ("credit_id", "customer_id", "sale_id", "buy_id", "product_id", "supplier_id", "transfer_id", "unit_id", "batch_id"):
            url = url.replace("{" + k + "}", "1")
        assert client.get(url, headers=me).status_code == 403, path
        assert client.get(url, headers=auth).status_code != 403, path
    me, _ = _user(client, {"contrato": "va"})  # el formulario de contratos funciona sin ver las listas
    assert client.get("/api/customers", headers=me, params={"q": "ra"}).status_code == 200
    assert client.get("/api/products", headers=me).status_code == 200
    assert client.get("/api/stock", headers=me).status_code == 200
    for denied in ("/api/credits", "/api/sales", "/api/buys", "/api/teachers", "/api/deduction-batches"):
        assert client.get(denied, headers=me).status_code == 403


def test_receipt_and_invoice_are_separate(client):
    me, _ = _user(client, {"venta_boleta": "va"})
    body = {"voucher_type": "I", "store_id": 1, "voucher_series": 1, "voucher_num": 999, "date": "2026-12-22", "cus_name": "X",
            "cus_idn": "20123456789", "paymentmethod_id": 1, "lines": [{"product_id": 1, "quantity": 1, "price": "1.00"}]}
    r = client.post("/api/sales", headers=me, json=body)
    assert r.status_code == 403 and "factura" in r.json()["message"], r.text
    assert client.post("/api/sales", headers=me, json={**body, "voucher_type": "T"}).status_code != 403


def test_changes_apply_without_new_login(client, auth):
    me, role_id = _user(client, {"docentes": "v"})
    assert client.get("/api/teachers", headers=me).status_code == 200
    assert client.delete("/api/teachers/1", headers=me).status_code == 403
    rows = client.get(f"/api/admin/roles/{role_id}/permissions", headers=auth).json()["data"]
    r = client.put(f"/api/admin/roles/{role_id}/permissions", headers=auth,
                   json=[{**p, "view": False, "add": False, "edit": False, "delete": False} for p in rows])
    assert r.status_code == 200, r.text
    assert client.get("/api/teachers", headers=me).status_code == 403
    assert client.get("/api/auth/me", headers=me).json()["data"]["permissions"]["screens"].get(str(UI["docentes"]), []) == []


def test_unused_screens_are_not_listed():
    """En Permisos no salen las pantallas heredadas que no controlan nada; si alguna se empieza a usar, hay que mostrarla."""
    from app.permissions import HIDDEN_SCREENS, MODULE_ROWS, READS, RULES, SCREEN_NAMES

    used = {i for screens, _ in RULES.values() for i in screens} | {UI[k] for keys in READS.values() for k in keys}
    assert not used & set(HIDDEN_SCREENS) and set(MODULE_ROWS) <= used and set(SCREEN_NAMES) - {47} <= used


def test_hidden_screens_keep_their_permissions(client, auth):
    from app.database import SessionLocal
    from app.models import UserInterface
    from app.permissions import HIDDEN_SCREENS, SCREEN_NAMES

    hidden, named = HIDDEN_SCREENS[0], UI["comprobantes"]
    with SessionLocal() as db:
        parent = db.query(UserInterface.parent_id).filter(UserInterface.parent_id.is_not(None)).first()[0]
        added = [i for i in (hidden, named) if db.get(UserInterface, i) is None]
        for i in added:
            db.add(UserInterface(id=i, parent_id=parent, name="HEREDADA", position=99, active=True))
        role = Profile(name="Rol con pantalla oculta")
        db.add(role)
        db.commit()
        rid = role.id
    listed = {s["id"]: s["name"] for s in client.get("/api/admin/screens", headers=auth).json()["data"]}
    assert hidden not in listed and listed[named] == SCREEN_NAMES[named]
    url = f"/api/admin/roles/{rid}/permissions"
    row = {"ui_id": hidden, "view": True, "add": True, "edit": False, "delete": False}
    assert client.put(url, headers=auth, json=[row]).status_code == 200
    kept = client.get(url, headers=auth).json()["data"]  # la pantalla reenvía todo lo que recibe, también lo oculto
    assert row in kept
    assert row in client.put(url, headers=auth, json=kept).json()["data"]
    with SessionLocal() as db:
        db.query(Permission).filter_by(profile_id=rid).delete()
        db.query(Profile).filter_by(id=rid).delete()
        for i in added:
            db.query(UserInterface).filter_by(id=i).delete()
        db.commit()


def test_sales_analysis_has_its_own_permission():
    from app.permissions import RULES, UserPerms

    screens, action = RULES[("GET", "/api/analytics/sales")]
    assert UserPerms(screens={UI["analisis"]: {"view"}}).allows(screens, action)
    assert not UserPerms(screens={UI["ventas"]: {"view"}}).allows(screens, action)


def test_sales_analysis_is_listed_in_permissions(client, auth):
    row = next(s for s in client.get("/api/admin/screens", headers=auth).json()["data"] if s["id"] == UI["analisis"])
    assert row["own_row"] == "Análisis de ventas"
