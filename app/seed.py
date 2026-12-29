"""Carga datos de prueba en una base SQLite LOCAL (nunca en MySQL).

Uso:  DATABASE_URL=sqlite:///./gnsis.db uv run python -m app.seed
El usuario se toma de SEED_ADMIN_USERNAME / SEED_ADMIN_PASSWORD (.env).
"""

from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.config import get_settings
from app.database import Base, SessionLocal, engine
from app.models import (
    Agreement, Category, CombinationGroup, Configuration, Credit, CreditUnion, Currency, Customer, Employee, Installment, Manufacturer,
    OrgLocation, OrgLocationType, Payment, PaymentMethod, Product, Sale, SaleDetail, Store, Supplier, Ubigeo,
    UnitTrackingTemplate, UnitTrackingTemplateLine, VoucherPack, Warehouse, Workcenter,
    Access, Permission, Profile, UserInterface,
)
from app.security import hash_password

# Igual que en Gnsis: una categoría raíz (id_parent = 0) de la que cuelga todo.
CATEGORIES = {
    "Línea hogar": ["Electrodomésticos", "Menaje"],
    "Tecnología": ["Celulares", "Laptops", "Televisores"],
    "Útiles escolares": [],
}
MANUFACTURERS = ["Oster", "Samsung", "Lenovo", "LG", "Faber-Castell", "Genérico"]
PRODUCTS = [
    # code, name, model, categoría, fabricante, tracking
    ("HOG-001", "Licuadora 1.5 L", "BLST3A", "Electrodomésticos", "Oster", "NONE"),
    ("HOG-002", "Hervidor eléctrico 1.7 L", "HE-17", "Electrodomésticos", "Oster", "NONE"),
    ("HOG-003", "Juego de ollas x5", "CLASSIC", "Menaje", "Genérico", "NONE"),
    ("TEC-001", "Celular Galaxy A16 128 GB", "SM-A165", "Celulares", "Samsung", "UNIT"),
    ("TEC-002", "Laptop IdeaPad 15\" Core i5", "IP3-15", "Laptops", "Lenovo", "UNIT"),
    ("TEC-003", "Televisor 50\" 4K UHD", "50UT80", "Televisores", "LG", "UNIT"),
    ("ESC-001", "Colores x24", "ECOLAPIZ", "Útiles escolares", "Faber-Castell", "NONE"),
]


def run() -> None:
    settings = get_settings()
    if engine.dialect.name != "sqlite":
        raise SystemExit("El seed solo se ejecuta contra SQLite local, nunca contra MySQL.")
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        if not db.scalar(select(Employee).where(Employee.nickname == settings.seed_admin_username)):
            db.add(
                Employee(
                    nickname=settings.seed_admin_username,
                    email=f"{settings.seed_admin_username}@example.test",
                    firstname="Administrador",
                    passwd=hash_password(settings.seed_admin_password),
                    active=True,
                )
            )

        if db.scalar(select(Currency).limit(1)) is None:
            db.add_all([
                Currency(id=1, name="Sol", iso_code="PEN", sign="S/.", conversion_rate=1),
                Currency(id=2, name="Dólar", iso_code="USD", sign="$", conversion_rate=3.7),
            ])
            ub = Ubigeo(id=1, codeubigeo=250101, region="UCAYALI", province="CORONEL PORTILLO", district="CALLERIA", visible=True)
            ub2 = Ubigeo(id=2, codeubigeo=250401, region="UCAYALI", province="ATALAYA", district="RAYMONDI", visible=True)
            db.add_all([ub, ub2])
            t_wh = OrgLocationType(id=1, code="WAREHOUSE", name="Almacén")
            t_st = OrgLocationType(id=2, code="STORE", name="Tienda")
            wh = Warehouse(id=1, name="ALMACEN CENTRAL")
            st = Store(id=1, id_ubigeo=2, name="TIENDA CB - ATALAYA", active=True)
            db.add_all([t_wh, t_st, wh, st])
            db.flush()
            db.add_all([
                OrgLocation(id=1, location_type_id=1, warehouse_id=1, code="ALMACEN CENTRAL", short_name="ALMACEN CENTRAL", name="ALMACEN CENTRAL"),
                OrgLocation(id=2, location_type_id=2, store_id=1, code="TIENDA ATALAYA", short_name="TIENDA ATALAYA", name="TIENDA CB - ATALAYA"),
                Supplier(ubigeo_id=1, name="DISTRIBUIDORA DEMO SAC", idn="20123456789", city="PUCALLPA"),
                Supplier(ubigeo_id=2, name="IMPORTACIONES PRUEBA EIRL", idn="20987654321", city="ATALAYA"),
            ])
            sn = UnitTrackingTemplate(id=1, code="SERIAL_NUMBER", name="Nº Serie")
            imei = UnitTrackingTemplate(id=2, code="IMEI", name="IMEI")
            db.add_all([sn, imei])
            db.flush()
            db.add_all([
                UnitTrackingTemplateLine(id=1, template_id=1, field_label="Nº Serie"),
                UnitTrackingTemplateLine(id=2, template_id=2, field_label="IMEI"),
            ])

        if db.scalar(select(Category).limit(1)) is None:
            root = Category(name="Inicio", parent_id=0)
            db.add(root)
            db.flush()
            by_name: dict[str, Category] = {}
            for parent, children in CATEGORIES.items():
                p = Category(name=parent, parent_id=root.id)
                db.add(p)
                db.flush()
                by_name[parent] = p
                for child in children:
                    c = Category(name=child, parent_id=p.id)
                    db.add(c)
                    by_name[child] = c
            mans = {n: Manufacturer(name=n) for n in MANUFACTURERS}
            db.add_all(mans.values())
            db.flush()
            for code, name, model, cat, man, tracking in PRODUCTS:
                group = CombinationGroup()
                db.add(group)
                db.flush()
                db.add(
                    Product(
                        code=code,
                        name=name,
                        name2=f"{name} {man} {model}".upper(),
                        model=model,
                        category_id=by_name[cat].id,
                        manufacturer_id=mans[man].id,
                        combinationgroup_id=group.id,
                        tracking_type=tracking,
                        # celulares con IMEI, resto de equipos con Nº de serie
                        unit_tracking_template_id=(2 if code == "TEC-001" else 1) if tracking == "UNIT" else None,
                    )
                )
        db.commit()
        seed_concepts(db)
        seed_credits(db)
        seed_config(db)
        seed_roles(db)
        db.commit()
    print("Datos de prueba cargados.")


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, min(d.day, 28))


def seed_concepts(db) -> None:
    """Conceptos sin existencias físicas, como en Gnsis: O-001 DEUDA (línea de refinanciación) y O-100 OTROS."""
    if db.scalar(select(Product.id).where(Product.code == "O-001")):
        return
    root = db.scalar(select(Category).where(Category.parent_id == 0))
    cat = Category(name="OTROS CONCEPTOS", parent_id=root.id if root else 0)
    man = db.scalar(select(Manufacturer).where(Manufacturer.name == "Genérico")) or db.scalar(select(Manufacturer).limit(1))
    db.add(cat)
    db.flush()
    for code, name in (("O-001", "DEUDA"), ("O-100", "OTROS")):
        group = CombinationGroup()
        db.add(group)
        db.flush()
        db.add(Product(code=code, name=name, name2=name, category_id=cat.id, manufacturer_id=man.id,
                       combinationgroup_id=group.id, tracking_type="NONE"))
    db.commit()


def seed_config(db) -> None:
    """Talonarios vigentes, como en la tabla configuration del sistema actual."""
    if db.scalar(select(Configuration.id).where(Configuration.name == "CURRENT_TICKET_VOUCHERPACK_ID")):
        return
    if db.get(VoucherPack, 7) is None:
        db.add(VoucherPack(id=7, name="FACTURA", shortname="FACTURA"))
    db.add_all([Configuration(name="CURRENT_CONTRACT_VOUCHERPACK_ID", value="1"),
                Configuration(name="CURRENT_TICKET_VOUCHERPACK_ID", value="6"),
                Configuration(name="CURRENT_INVOICE_VOUCHERPACK_ID", value="7")])
    db.flush()


def seed_credits(db) -> None:
    """Créditos de ejemplo: uno refinanciado, su refinanciación (con atraso), uno cancelado y una boleta."""
    if db.scalar(select(Credit.id).limit(1)):
        return
    admin = db.scalar(select(Employee).limit(1))
    who = admin.fullname
    db.add_all([PaymentMethod(id=1, name="PLANILLA", shortname="PLANILLA"), PaymentMethod(id=2, name="OFICINA", shortname="OFICINA"),
                PaymentMethod(id=3, name="JUDICIAL", shortname="JUDICIAL")])
    db.add(Agreement(id=1, name="UNIDAD DE GESTION EDUCATIVA LOCAL CORONEL PORTILLO", shortname="CP", companycode="001",
                     discountcode="0001", discountday=6))
    db.add_all([VoucherPack(id=1, name="UGELCP", shortname="UGELCP", active=True),
                VoucherPack(id=6, name="BOLETA", shortname="BOLETA")])
    seed_config(db)
    db.add(Workcenter(id=1, ubigeo_id=1, agreement_id=1, name="IE 65139 LA PAZ", address="JR. LOS PINOS 123"))
    ana = Customer(id=1, ubigeo_id=1, workcenter_id=1, agreement_id=1, sex="F", lastpatname="TORRES", lastmatname="VELA",
                   firstname="ANA MARIA", fullname1="TORRES VELA ANA MARIA", fullname2="ANA MARIA TORRES VELA", type="T",
                   dni="44556677", address="JR. UCAYALI 456", phonemobile="987654321", ca_modularcode="1044556677",
                   ca_conditioncode="A", cw_appointment="DOCENTE", is_customer=True, add_by=who)
    luis = Customer(id=2, ubigeo_id=1, agreement_id=1, sex="M", lastpatname="RAMOS", lastmatname="PINEDO", firstname="LUIS",
                    fullname1="RAMOS PINEDO LUIS", fullname2="LUIS RAMOS PINEDO", type="T", dni="40112233",
                    ca_modularcode="1040112233", ca_conditioncode="A", is_customer=True, add_by=who)
    db.add_all([ana, luis])
    db.flush()
    prods = {p.code: p for p in db.scalars(select(Product))}
    today = date.today()

    def credit(cid, cust, voucher_num, start, lines, n, amount_each, paid_n, method=1, paid=False, last=None):
        amount = sum(t for _, _, t, _ in lines)
        c = Credit(id=cid, store_id=1, recorder_id=admin.id, salesman_id=admin.id, paymentmethod_id=method, agreement_id=1,
                   customer_id=cust.id, voucherpack_id=1, voucher_series=1, voucher_num=voucher_num,
                   cus_name=cust.fullname1, cus_idn=cust.dni, cus_address=cust.address, date=start, as_date=start,
                   amount=amount, downpayment=Decimal(0), remaining_amount=amount, payment_frequency="M",
                   num_installments=n, installment_amount=amount_each, uniforminstallments=True, salesman=who,
                   paid=paid, add_by=who, upd_by=who)
        db.add(c)
        sale = Sale(store_id=1, recorder_id=admin.id, salesman_id=admin.id, paymentmethod_id=method, credit_id=cid,
                    customer_id=cust.id, voucherpack_id=1, voucher_type="C", voucher_series=1, voucher_num=voucher_num,
                    date=start, cus_name=cust.fullname1, cus_idn=cust.dni, subtotal=Decimal(0), total=amount,
                    detail_json="[]", add_by=who, upd_by=who)
        db.add(sale)
        db.flush()
        for code, desc, total, refin in lines:
            db.add(SaleDetail(sale_id=sale.id, product_id=prods[code].id, credit_id=refin, quantity=1, description=desc,
                              price=total, total=total))
        for k in range(1, n + 1):
            d = _add_months(start, k - 1)
            amt = last if (k == n and last is not None) else amount_each
            inst = Installment(credit_id=cid, paymentmethod_id=method, agreement_id=1, num=k, date=d, year=d.year,
                               month=d.month, day=d.day, amount=amt, closed=k <= paid_n, add_by=who)
            db.add(inst)
            db.flush()
            if k <= paid_n:
                db.add(Payment(recorder_id=admin.id, paymentmethod_id=method, agreement_id=1, customer_id=cust.id,
                               credit_id=cid, installment_id=inst.id, date=d, amount=amt, note="", add_by=who))
        return c

    # 1) Crédito de Ana: 6 cuotas de 200, pagó 3 y luego lo refinanció en el crédito 3
    credit(1, ana, 101, _add_months(today, -8), [("HOG-001", "LICUADORA 1.5 L OSTER", Decimal("1200.00"), None)],
           6, Decimal("200.00"), 3)
    # 2) Crédito de Luis: cancelado
    credit(2, luis, 102, _add_months(today, -6), [("ESC-001", "COLORES X24 FABER-CASTELL", Decimal("300.00"), None)],
           3, Decimal("100.00"), 3, method=2, paid=True)
    # 3) Refinanciación de Ana: saldo del crédito 1 (600) + televisor (1800) en 12 cuotas; pagó 1, debe la 2.ª
    credit(3, ana, 103, _add_months(today, -2), [
        ("O-001", "CONTRATO N°001-000101 - CP", Decimal("600.00"), 1),
        ("TEC-003", 'TELEVISOR 50" 4K UHD LG 50UT80', Decimal("1800.00"), None),
    ], 12, Decimal("200.00"), 1)
    db.add(CreditUnion(origin_id=1, target_id=3))
    # 4) Boleta al contado
    sale = Sale(store_id=1, recorder_id=admin.id, paymentmethod_id=2, voucher_type="T", voucherpack_id=6, voucher_series=1,
                voucher_num=1405, date=today, cus_name="CLIENTES VARIOS", subtotal=Decimal(0), total=Decimal("60.00"),
                detail_json="[]", add_by=who, upd_by=who)
    db.add(sale)
    db.flush()
    db.add(SaleDetail(sale_id=sale.id, product_id=prods["ESC-001"].id, quantity=2, description="COLORES X24",
                      price=Decimal("30.00"), total=Decimal("60.00")))
    db.add(Payment(recorder_id=admin.id, paymentmethod_id=2, sale_id=sale.id, date=today, amount=Decimal("60.00"),
                   note="SALE", add_by=who))
    db.commit()


# Pantallas del menú con los mismos ids que el sistema anterior (userinterface)
SCREENS = [
    (1, None, "ROOT"),
    (3, 1, "Catálogo"), (8, 1, "Compras"), (12, 1, "Créditos"), (28, 1, "Stock"), (22, 1, "Cobranzas"),
    (15, 1, "Base de datos"), (20, 1, "Administración"),
    (4, 3, "Categorías"), (5, 3, "Productos"), (7, 3, "Fabricantes"),
    (9, 8, "Compras"), (10, 8, "Stock"), (37, 8, "Movimientos de Stock"), (11, 8, "Proveedores"),
    (33, 12, "Reg. Contrato"), (31, 12, "Reg. venta con Boleta"), (32, 12, "Reg. venta con Factura"),
    (14, 12, "Créditos"), (13, 12, "Ventas"),
    (16, 15, "Docentes"), (17, 15, "Ins. Educativas"),
    (30, 20, "Registros eliminados"), (21, 20, "Empleados"), (27, 20, "Roles"), (29, 20, "Permisos"),
    (34, 20, "Convenios"), (25, 20, "Tiendas"), (26, 20, "Almacenes"),
    (39, 22, "Generar Planillas"), (24, 22, "Procesar pagos"), (23, 22, "Rep. créditos por cobrar"),
    (35, 28, "Stock > Almacenes"), (36, 28, "Stock > Tiendas"), (38, 28, "Monitoreo"),
    (18, 1, "Emisión electrónica"), (19, 18, "Boleta"), (41, 18, "Factura"), (43, 18, "Comprobantes"), (51, 18, "Configuración de emisión"),
    (61, 1, "Gastos de oficina"), (65, 1, "Análisis"),
    (62, 1, "Desarrollador"), (63, 62, "Estado de apartados"), (64, 62, "Auditoría"),
]


def seed_roles(db) -> None:
    """Pantallas, roles «Administrador» y «Vendedor de campo», y acceso de administrador para el usuario del seed."""
    if db.scalar(select(Profile).limit(1)) is not None:
        return
    settings = get_settings()
    for pos, (sid, parent, name) in enumerate(SCREENS):
        db.add(UserInterface(id=sid, parent_id=parent, name=name, position=pos))
    db.flush()
    db.add_all([Profile(id=1, name="Administrador"), Profile(id=12, name="Desarrollador"), Profile(id=5, name="Vendedor de campo")])
    db.flush()
    # Vendedor: ve créditos y ventas, y registra contratos y ventas
    for ui, add in ((12, False), (14, False), (13, False), (65, False), (33, True), (31, True), (32, True), (15, False), (16, False)):
        db.add(Permission(profile_id=5, ui_id=ui, view=True, add=add, edit=False, delete=False))
    admin = db.scalar(select(Employee).where(Employee.nickname == settings.seed_admin_username))
    db.add(Access(employee_id=admin.id, store_id=1, profile_id=1, is_default=True, active=True))


if __name__ == "__main__":
    run()
