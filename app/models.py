"""Modelos mapeados sobre el esquema EXISTENTE de Gnsis (MySQL, migraciones Flyway).

No se crean ni alteran tablas en MySQL: los nombres de tabla y columna son los originales.
En Python se exponen con nombres más claros (p. ej. Product.id -> columna id_product).
"""

from datetime import date as date_, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _add_time() -> Mapped[datetime]:
    return mapped_column("add_time", DateTime, server_default=func.now())


def _upd_time() -> Mapped[datetime]:
    return mapped_column("upd_time", DateTime, server_default=func.now(), onupdate=func.now())


class Employee(Base):
    __tablename__ = "employee"

    id: Mapped[int] = mapped_column("id_employee", Integer, primary_key=True)
    id_ubigeo: Mapped[int] = mapped_column(Integer, default=0)
    id_lang: Mapped[int] = mapped_column(Integer, default=1)
    firstname: Mapped[str] = mapped_column(String(32))
    lastpatname: Mapped[str] = mapped_column(String(32), default="")
    lastmatname: Mapped[str] = mapped_column(String(32), default="")
    fullname_db: Mapped[str | None] = mapped_column("fullname", String(128))
    nickname: Mapped[str | None] = mapped_column(String(64))
    email: Mapped[str] = mapped_column(String(128), unique=True)
    idn: Mapped[str | None] = mapped_column(String(8))  # DNI
    city: Mapped[str] = mapped_column(String(32), default="")
    address: Mapped[str] = mapped_column(String(256), default="")
    phone_mobile: Mapped[str | None] = mapped_column(String(16))
    passwd: Mapped[str] = mapped_column(String(255))  # scrypt, o MD5 heredado (ver security.py)
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(45))
    upd_by: Mapped[str | None] = mapped_column(String(45))

    @property
    def lastname(self) -> str:
        return f"{self.lastpatname} {self.lastmatname}".strip()

    @property
    def fullname(self) -> str:
        return self.fullname_db or f"{self.firstname} {self.lastname}".strip()

    @property
    def username(self) -> str:
        return self.nickname or self.email


class Category(Base):
    """Árbol de categorías. La raíz tiene id_parent = 0 (no NULL)."""

    __tablename__ = "category"

    id: Mapped[int] = mapped_column("id_category", Integer, primary_key=True)
    parent_id: Mapped[int] = mapped_column("id_parent", Integer, default=0, index=True)
    name: Mapped[str] = mapped_column(String(128), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()


class Manufacturer(Base):
    __tablename__ = "manufacturer"

    id: Mapped[int] = mapped_column("id_manufacturer", Integer, primary_key=True)
    id_image: Mapped[str | None] = mapped_column(String(36), default="0")
    name: Mapped[str] = mapped_column(String(64), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()


class CombinationGroup(Base):
    """Cada producto pertenece a un grupo de combinaciones (variantes)."""

    __tablename__ = "combinationgroup"

    id: Mapped[int] = mapped_column("id_combinationgroup", Integer, primary_key=True)


class Product(Base):
    """Producto. No tiene precio: el precio/costo vive en la tabla stock por ubicación."""

    __tablename__ = "product"

    id: Mapped[int] = mapped_column("id_product", Integer, primary_key=True)
    category_id: Mapped[int] = mapped_column("id_category", ForeignKey("category.id_category"), index=True)
    manufacturer_id: Mapped[int] = mapped_column("id_manufacturer", ForeignKey("manufacturer.id_manufacturer"), index=True)
    combinationgroup_id: Mapped[int] = mapped_column("id_combinationgroup", ForeignKey("combinationgroup.id_combinationgroup"))
    unit_tracking_template_id: Mapped[int | None] = mapped_column(Integer)
    is_combination: Mapped[bool] = mapped_column(Boolean, default=False)
    type: Mapped[str | None] = mapped_column(String(1), default="G")  # ENUM G (bien) / S (servicio)
    tracking_type: Mapped[str] = mapped_column(String(10), default="NONE")  # ENUM NONE / UNIT
    code: Mapped[str] = mapped_column(String(32), default="")
    ean13: Mapped[str] = mapped_column(String(13), default="")
    upc: Mapped[str] = mapped_column(String(12), default="")
    unspsc: Mapped[str | None] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(String(128), default="")
    name2: Mapped[str] = mapped_column(String(128), default="")
    model: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)  # papelera
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()

    category: Mapped[Category] = relationship()
    manufacturer: Mapped[Manufacturer] = relationship()


# ---------------------------------------------------------------------------
# Ubicaciones, monedas y proveedores
# ---------------------------------------------------------------------------
class Ubigeo(Base):
    __tablename__ = "ubigeo"

    id: Mapped[int] = mapped_column("id_ubigeo", Integer, primary_key=True)
    codeubigeo: Mapped[int] = mapped_column(Integer, default=0)
    id_region: Mapped[int] = mapped_column(Integer, default=0)
    id_province: Mapped[int] = mapped_column(Integer, default=0)
    id_district: Mapped[int] = mapped_column(Integer, default=0)
    region: Mapped[str] = mapped_column(String(64))
    province: Mapped[str] = mapped_column(String(64))
    district: Mapped[str] = mapped_column(String(64))
    visible: Mapped[bool] = mapped_column(Boolean, default=False)

    @property
    def label(self) -> str:
        return f"{self.district} - {self.province} - {self.region}"


class Currency(Base):
    __tablename__ = "currency"

    id: Mapped[int] = mapped_column("id_currency", Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(32))
    iso_code: Mapped[str] = mapped_column(String(3))
    sign: Mapped[str] = mapped_column(String(8))
    conversion_rate: Mapped[Decimal] = mapped_column(Numeric(13, 6), default=1)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Warehouse(Base):
    __tablename__ = "warehouse"

    id: Mapped[int] = mapped_column("id_warehouse", Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()


class Store(Base):
    __tablename__ = "store"

    id: Mapped[int] = mapped_column("id_store", Integer, primary_key=True)
    id_ubigeo: Mapped[int] = mapped_column(Integer, default=0)
    name: Mapped[str] = mapped_column(String(128))
    address: Mapped[str] = mapped_column(String(128), default="")
    city: Mapped[str] = mapped_column(String(64), default="")
    phone: Mapped[str | None] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(Boolean, default=False)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()


class OrgLocationType(Base):
    __tablename__ = "org_location_type"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(64))  # WAREHOUSE | STORE
    name: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    updated_by: Mapped[int] = mapped_column(Integer, default=0)


class OrgLocation(Base):
    """Ubicación de inventario: un almacén (warehouse) o una tienda (store)."""

    __tablename__ = "org_location"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    location_type_id: Mapped[int] = mapped_column(ForeignKey("org_location_type.id"))
    warehouse_id: Mapped[int | None] = mapped_column(ForeignKey("warehouse.id_warehouse"))
    store_id: Mapped[int | None] = mapped_column(ForeignKey("store.id_store"))
    code: Mapped[str] = mapped_column(String(64))
    short_name: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    updated_by: Mapped[int] = mapped_column(Integer, default=0)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)

    location_type: Mapped[OrgLocationType] = relationship(lazy="joined")

    @property
    def type_code(self) -> str:
        return self.location_type.code


class Supplier(Base):
    __tablename__ = "supplier"

    id: Mapped[int] = mapped_column("id_supplier", Integer, primary_key=True)
    ubigeo_id: Mapped[int] = mapped_column("id_ubigeo", ForeignKey("ubigeo.id_ubigeo"))
    id_image: Mapped[str | None] = mapped_column(String(36), default="0")
    name: Mapped[str] = mapped_column(String(45))
    idn: Mapped[str] = mapped_column(String(11))  # RUC / DNI
    city: Mapped[str] = mapped_column(String(32), default="")
    address: Mapped[str | None] = mapped_column(String(256))
    phone: Mapped[str | None] = mapped_column(String(16))
    phonemobile: Mapped[str | None] = mapped_column(String(16))
    email: Mapped[str | None] = mapped_column(String(128))
    web: Mapped[str | None] = mapped_column(String(256))
    other: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    add_time: Mapped[datetime | None] = _add_time()
    upd_time: Mapped[datetime | None] = _upd_time()

    ubigeo: Mapped[Ubigeo] = relationship(lazy="joined")


# ---------------------------------------------------------------------------
# Compras e inventario
# ---------------------------------------------------------------------------
class Buy(Base):
    """Compra (cabecera). type STANDARD | REVERSAL; status POSTED | REVERSED."""

    __tablename__ = "buy"

    id: Mapped[int] = mapped_column("id_buy", Integer, primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("org_location.id"))
    recorder_id: Mapped[int] = mapped_column("id_recorder", ForeignKey("employee.id_employee"))
    supplier_id: Mapped[int] = mapped_column("id_supplier", ForeignKey("supplier.id_supplier"))
    currency_id: Mapped[int] = mapped_column("id_currency", ForeignKey("currency.id_currency"))
    type: Mapped[str] = mapped_column(String(32), default="STANDARD")
    conversionrate: Mapped[Decimal] = mapped_column(Numeric(4, 2), default=1)
    voucher_type: Mapped[str] = mapped_column(String(1))  # ENUM I (factura) / T (boleta)
    voucher_series: Mapped[int | None] = mapped_column(Integer)
    voucher_num: Mapped[int | None] = mapped_column(Integer)
    date: Mapped[date_] = mapped_column(Date)
    remission_guides: Mapped[str | None] = mapped_column(String(7), default="000-000")
    remission_guidec: Mapped[str | None] = mapped_column(String(7), default="000-000")
    buypricetaxed: Mapped[bool] = mapped_column(Boolean)
    tax_free: Mapped[bool] = mapped_column(Boolean)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    subtotal: Mapped[Decimal | None] = mapped_column(Numeric(9, 2), default=0)
    tax: Mapped[Decimal | None] = mapped_column(Numeric(9, 2), default=0)
    total: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    note: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[str] = mapped_column("_detail", Text)  # copia JSON del detalle (formato del sistema anterior)
    add_time: Mapped[datetime] = _add_time()
    reverses_id: Mapped[int | None] = mapped_column(ForeignKey("buy.id_buy"))
    reversal_requested_at: Mapped[datetime | None] = mapped_column(DateTime)
    reversal_requested_by: Mapped[int | None] = mapped_column(Integer)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime)
    reversed_by: Mapped[int | None] = mapped_column(Integer)
    reversal_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="POSTED")
    version: Mapped[int] = mapped_column(Integer, default=0)
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))

    location: Mapped[OrgLocation] = relationship()
    supplier: Mapped[Supplier] = relationship()
    currency: Mapped[Currency] = relationship()
    lines: Mapped[list["BuyDetail"]] = relationship(back_populates="buy", order_by="BuyDetail.id")


class BuyDetail(Base):
    __tablename__ = "buydetail"

    id: Mapped[int] = mapped_column("id_buydetail", Integer, primary_key=True)
    buy_id: Mapped[int] = mapped_column("id_buy", ForeignKey("buy.id_buy"))
    product_id: Mapped[int] = mapped_column("id_product", ForeignKey("product.id_product"))
    quantity: Mapped[int] = mapped_column(Integer)
    description: Mapped[str | None] = mapped_column(Text)
    buyprice: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    buypricetaxed: Mapped[bool] = mapped_column(Boolean)
    tax_free: Mapped[bool] = mapped_column(Boolean)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    subtotal: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    tax: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    total: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))

    buy: Mapped[Buy] = relationship(back_populates="lines")
    product: Mapped[Product] = relationship()


class Stock(Base):
    """Existencias por producto y ubicación. type W (almacén) / S (tienda)."""

    __tablename__ = "stock"

    id: Mapped[int] = mapped_column("id_stock", Integer, primary_key=True)
    location_id: Mapped[int] = mapped_column(ForeignKey("org_location.id"))
    type: Mapped[str] = mapped_column(String(1))
    warehouse_id: Mapped[int | None] = mapped_column("id_warehouse", ForeignKey("warehouse.id_warehouse"))
    store_id: Mapped[int | None] = mapped_column("id_store", ForeignKey("store.id_store"))
    product_id: Mapped[int] = mapped_column("id_product", ForeignKey("product.id_product"))
    quantity: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[Decimal] = mapped_column(Numeric(9, 2), default=0)
    price: Mapped[Decimal] = mapped_column(Numeric(9, 2), default=0)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()


class StockMvt(Base):
    """Movimiento de stock. type I (ingreso) / O (salida)."""

    __tablename__ = "stockmvt"

    id: Mapped[int] = mapped_column("id_stockmvt", Integer, primary_key=True)
    stock_id: Mapped[int] = mapped_column("id_stock", ForeignKey("stock.id_stock"))
    type: Mapped[str] = mapped_column(String(1))
    transferencedetail_id: Mapped[int | None] = mapped_column("id_stocktransferencedetail", ForeignKey("stocktransferencedetail.id_stocktransferencedetail"))
    buydetail_id: Mapped[int | None] = mapped_column("id_buydetail", ForeignKey("buydetail.id_buydetail"))
    saledetail_id: Mapped[int | None] = mapped_column("id_saledetail", Integer)
    quantity: Mapped[int] = mapped_column(Integer)
    add_time: Mapped[datetime | None] = _add_time()


class StockAudit(Base):
    """Foto de cantidad/costo/precio de un stock después de cada cambio."""

    __tablename__ = "stock_audit"

    id: Mapped[int] = mapped_column("id_stock_audit", Integer, primary_key=True)
    stock_id: Mapped[int] = mapped_column("id_stock", ForeignKey("stock.id_stock"))
    quantity: Mapped[int | None] = mapped_column(Integer)
    cost: Mapped[Decimal] = mapped_column(Numeric(9, 2), default=0)
    price: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    add_time: Mapped[datetime] = _add_time()


class UnitTrackingTemplate(Base):
    __tablename__ = "inv_unit_tracking_template"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    updated_by: Mapped[int] = mapped_column(Integer, default=0)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)

    lines: Mapped[list["UnitTrackingTemplateLine"]] = relationship(order_by="UnitTrackingTemplateLine.id")


class UnitTrackingTemplateLine(Base):
    """Campo que identifica una unidad (Nº serie, IMEI, VIN…)."""

    __tablename__ = "inv_unit_tracking_template_line"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template_id: Mapped[int] = mapped_column("unit_tracking_template_id", ForeignKey("inv_unit_tracking_template.id"))
    identifier_type_id: Mapped[int] = mapped_column(Integer, default=0)
    field_label: Mapped[str] = mapped_column(String(255))
    is_required: Mapped[bool] = mapped_column(Boolean, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(Integer, default=0)
    updated_by: Mapped[int] = mapped_column(Integer, default=0)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)


class InvUnit(Base):
    """Unidad física de un producto con control por unidad (una fila por equipo)."""

    __tablename__ = "inv_unit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("product.id_product"))
    location_id: Mapped[int] = mapped_column(ForeignKey("org_location.id"))
    purchase_order_line_id: Mapped[int | None] = mapped_column(ForeignKey("buydetail.id_buydetail"))
    sales_order_line_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    created_by: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_by: Mapped[int] = mapped_column(Integer)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_by: Mapped[int | None] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer, default=1)

    identifiers: Mapped[list["InvUnitIdentifier"]] = relationship(order_by="InvUnitIdentifier.id")


class InvUnitIdentifier(Base):
    __tablename__ = "inv_unit_identifier"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("inv_unit.id"))
    product_id: Mapped[int] = mapped_column(Integer)
    template_line_id: Mapped[int] = mapped_column("unit_tracking_template_line_id", ForeignKey("inv_unit_tracking_template_line.id"))
    value: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    created_by: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_by: Mapped[int] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer, default=1)


class InvUnitHistory(Base):
    __tablename__ = "inv_unit_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("inv_unit.id"))
    action_type: Mapped[str] = mapped_column(String(64))
    changes: Mapped[str | None] = mapped_column(Text)
    # En MySQL es NOT NULL sin valor por defecto: la fecha la pone la aplicación
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, server_default=func.now())
    changed_by: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())


class StockTransference(Base):
    """Movimiento de stock entre ubicaciones (almacén/tienda)."""

    __tablename__ = "stocktransference"

    id: Mapped[int] = mapped_column("id_stocktransference", Integer, primary_key=True)
    from_location_id: Mapped[int] = mapped_column(ForeignKey("org_location.id"))
    to_location_id: Mapped[int] = mapped_column(ForeignKey("org_location.id"))
    date: Mapped[date_ | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[str] = mapped_column("_detail", Text)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    from_location: Mapped[OrgLocation] = relationship(foreign_keys=[from_location_id])
    to_location: Mapped[OrgLocation] = relationship(foreign_keys=[to_location_id])
    lines: Mapped[list["StockTransferenceDetail"]] = relationship(order_by="StockTransferenceDetail.id")


class StockTransferenceDetail(Base):
    __tablename__ = "stocktransferencedetail"

    id: Mapped[int] = mapped_column("id_stocktransferencedetail", Integer, primary_key=True)
    transference_id: Mapped[int] = mapped_column("id_stocktransference", ForeignKey("stocktransference.id_stocktransference"))
    product_id: Mapped[int] = mapped_column("id_product", ForeignKey("product.id_product"))
    quantity: Mapped[int | None] = mapped_column(Integer)

    product: Mapped[Product] = relationship()


class InvUnitTransfer(Base):
    __tablename__ = "inv_unit_transfer"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("inv_unit.id"))
    inventory_transfer_line_id: Mapped[int] = mapped_column(ForeignKey("stocktransferencedetail.id_stocktransferencedetail"))


# ---------------------------------------------------------------------------
# Créditos y ventas
# ---------------------------------------------------------------------------
class PaymentMethod(Base):
    """PLANILLA (descuento por planilla), OFICINA, JUDICIAL."""

    __tablename__ = "paymentmethod"

    id: Mapped[int] = mapped_column("id_paymentmethod", Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(64))
    shortname: Mapped[str | None] = mapped_column(String(32))
    description: Mapped[str | None] = mapped_column(String(128))


class Agreement(Base):
    """Convenio de descuento por planilla (UGEL, DRE…)."""

    __tablename__ = "agreement"

    id: Mapped[int] = mapped_column("id_agreement", Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(1), default="E")
    name: Mapped[str] = mapped_column(String(64))
    shortname: Mapped[str] = mapped_column(String(24))
    start_date: Mapped[date_ | None] = mapped_column(Date)
    end_date: Mapped[date_ | None] = mapped_column(Date)
    companycode: Mapped[str] = mapped_column(String(3), default="")
    discountcode: Mapped[str] = mapped_column(String(4), default="")
    discountday: Mapped[int] = mapped_column(Integer, default=1)
    collection_format: Mapped[str] = mapped_column(String(3), default="ME")
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class VoucherPack(Base):
    """Talonario de contratos/comprobantes."""

    __tablename__ = "voucherpack"

    id: Mapped[int] = mapped_column("id_voucherpack", Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(64))
    shortname: Mapped[str | None] = mapped_column(String(32))
    description: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool | None] = mapped_column(Boolean)


class Workcenter(Base):
    __tablename__ = "workcenter"

    id: Mapped[int] = mapped_column("id_workcenter", Integer, primary_key=True)
    ubigeo_id: Mapped[int | None] = mapped_column("id_ubigeo", ForeignKey("ubigeo.id_ubigeo"))
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    name: Mapped[str] = mapped_column(String(256))
    address: Mapped[str | None] = mapped_column(String(256))
    reference: Mapped[str | None] = mapped_column(String(256))
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()

    agreement: Mapped[Agreement | None] = relationship()
    ubigeo: Mapped[Ubigeo | None] = relationship()


class Customer(Base):
    """Socio/cliente. Los campos ``ca_*`` son de la planilla (código modular, condición…)."""

    __tablename__ = "customer"

    id: Mapped[int] = mapped_column("id_customer", Integer, primary_key=True)
    ubigeo_id: Mapped[int | None] = mapped_column("id_ubigeo", ForeignKey("ubigeo.id_ubigeo"))
    workcenter_id: Mapped[int | None] = mapped_column("id_workcenter", ForeignKey("workcenter.id_workcenter"))
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    id_group: Mapped[int] = mapped_column(Integer, default=1)
    sex: Mapped[str] = mapped_column("id_sex", String(1), default="U")
    lastpatname: Mapped[str] = mapped_column(String(40))
    lastmatname: Mapped[str] = mapped_column(String(40), default="")
    firstname: Mapped[str] = mapped_column(String(35))
    fullname1: Mapped[str | None] = mapped_column(String(128))  # APELLIDOS NOMBRES
    fullname2: Mapped[str | None] = mapped_column(String(128))  # NOMBRES APELLIDOS
    birthday: Mapped[date_ | None] = mapped_column(Date)
    email: Mapped[str | None] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(1), default="N")
    dni: Mapped[str | None] = mapped_column(String(8))
    address: Mapped[str | None] = mapped_column(String(256))
    phone: Mapped[str | None] = mapped_column(String(16))
    phonemobile: Mapped[str | None] = mapped_column(String(16))
    ca_codofin: Mapped[str | None] = mapped_column(String(9))
    ca_cip: Mapped[str | None] = mapped_column(String(8))
    ca_modularcode: Mapped[str | None] = mapped_column(String(10))
    ca_appointmentcode: Mapped[str | None] = mapped_column(String(6))
    ca_conditioncode: Mapped[str | None] = mapped_column(String(1))
    ca_income: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    ca_netincome: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    ca_creditlimit: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    cw_appointment: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool | None] = mapped_column(Boolean, default=False)
    has_late_paymentes: Mapped[bool | None] = mapped_column(Boolean)
    is_customer: Mapped[bool | None] = mapped_column(Boolean, default=False)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))

    agreement: Mapped[Agreement | None] = relationship()
    workcenter: Mapped[Workcenter | None] = relationship()
    ubigeo: Mapped[Ubigeo | None] = relationship()


class Credit(Base):
    __tablename__ = "credit"

    id: Mapped[int] = mapped_column("id_credit", Integer, primary_key=True)
    store_id: Mapped[int] = mapped_column("id_store", ForeignKey("store.id_store"))
    recorder_id: Mapped[int] = mapped_column("id_recorder", ForeignKey("employee.id_employee"))
    salesman_id: Mapped[int | None] = mapped_column("id_salesman", ForeignKey("employee.id_employee"))
    contract_id: Mapped[int | None] = mapped_column("id_contract", ForeignKey("contract.id_contract"))
    paymentmethod_id: Mapped[int] = mapped_column("id_paymentmethod", ForeignKey("paymentmethod.id_paymentmethod"))
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    customer_id: Mapped[int] = mapped_column("id_customer", ForeignKey("customer.id_customer"))
    voucherpack_id: Mapped[int] = mapped_column("id_voucherpack", ForeignKey("voucherpack.id_voucherpack"))
    voucher_series: Mapped[int | None] = mapped_column(Integer)
    voucher_num: Mapped[int | None] = mapped_column(Integer)
    cus_name: Mapped[str] = mapped_column(String(128))
    cus_idn: Mapped[str | None] = mapped_column(String(45))
    cus_address: Mapped[str | None] = mapped_column(String(128))
    date: Mapped[date_] = mapped_column(Date)
    as_date: Mapped[date_ | None] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    downpayment: Mapped[Decimal] = mapped_column(Numeric(9, 2), default=Decimal(0))
    remaining_amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    payment_frequency: Mapped[str | None] = mapped_column(String(1))
    num_installments: Mapped[int | None] = mapped_column(Integer)
    installment_amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    uniforminstallments: Mapped[bool | None] = mapped_column(Boolean)
    salesman: Mapped[str | None] = mapped_column(String(128))
    note: Mapped[str | None] = mapped_column(Text)
    paid: Mapped[bool | None] = mapped_column(Boolean, default=False)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool | None] = mapped_column(Boolean, default=False)

    store: Mapped[Store] = relationship()
    paymentmethod: Mapped[PaymentMethod] = relationship()
    agreement: Mapped[Agreement | None] = relationship()
    voucherpack: Mapped[VoucherPack] = relationship()
    customer: Mapped[Customer] = relationship()
    installments: Mapped[list["Installment"]] = relationship(order_by="Installment.num")


class Installment(Base):
    """Cuota. ``additional`` = cuota creada en el cierre para arrastrar lo no pagado;
    ``closed`` = cuota cerrada (su saldo ya pasó a una adicional o se pagó)."""

    __tablename__ = "installment"

    id: Mapped[int] = mapped_column("id_installment", Integer, primary_key=True)
    credit_id: Mapped[int] = mapped_column("id_credit", ForeignKey("credit.id_credit"))
    paymentmethod_id: Mapped[int] = mapped_column("id_paymentmethod", ForeignKey("paymentmethod.id_paymentmethod"))
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    num: Mapped[int] = mapped_column(Integer)
    date: Mapped[date_] = mapped_column(Date)
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    day: Mapped[int] = mapped_column(Integer)
    amount: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    additional: Mapped[bool | None] = mapped_column(Boolean, default=False)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))


class InstallmentComp(Base):
    """Arrastre del saldo de una cuota (origen) a una cuota adicional (destino)."""

    __tablename__ = "installmentcomp"

    id: Mapped[int] = mapped_column("id_installmentcomp", Integer, primary_key=True)
    origin_id: Mapped[int] = mapped_column("id_installmentorigin", ForeignKey("installment.id_installment"))
    target_id: Mapped[int] = mapped_column("id_installmenttarget", ForeignKey("installment.id_installment"))
    amount: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    add_time: Mapped[datetime | None] = _add_time()


class CreditUnion(Base):
    """Refinanciación: el saldo del crédito origen pasó al crédito destino."""

    __tablename__ = "creditunion"

    id: Mapped[int] = mapped_column("id_creditunion", Integer, primary_key=True)
    origin_id: Mapped[int] = mapped_column("id_creditorigin", ForeignKey("credit.id_credit"))
    target_id: Mapped[int] = mapped_column("id_credittarget", ForeignKey("credit.id_credit"))


class Payment(Base):
    __tablename__ = "payment"

    id: Mapped[int] = mapped_column("id_payment", Integer, primary_key=True)
    recorder_id: Mapped[int] = mapped_column("id_recorder", ForeignKey("employee.id_employee"))
    paymentmethod_id: Mapped[int] = mapped_column("id_paymentmethod", ForeignKey("paymentmethod.id_paymentmethod"))
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    customer_id: Mapped[int | None] = mapped_column("id_customer", ForeignKey("customer.id_customer"))
    sale_id: Mapped[int | None] = mapped_column("id_sale", ForeignKey("sale.id_sale"))
    credit_id: Mapped[int | None] = mapped_column("id_credit", ForeignKey("credit.id_credit"))
    installment_id: Mapped[int | None] = mapped_column("id_installment", ForeignKey("installment.id_installment"))
    date: Mapped[date_] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    note: Mapped[str | None] = mapped_column(Text)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool | None] = mapped_column(Boolean, default=False)

    paymentmethod: Mapped[PaymentMethod] = relationship()


class Discount(Base):
    """Descuento (condonación) aplicado a una cuota: reduce lo que falta cobrar sin ser un pago."""

    __tablename__ = "discount"

    id: Mapped[int] = mapped_column("id_discount", Integer, primary_key=True)
    recorder_id: Mapped[int] = mapped_column("id_recorder", ForeignKey("employee.id_employee"))
    customer_id: Mapped[int | None] = mapped_column("id_customer", ForeignKey("customer.id_customer"))
    sale_id: Mapped[int | None] = mapped_column("id_sale", ForeignKey("sale.id_sale"))
    saledetail_id: Mapped[int | None] = mapped_column("id_saledetail", ForeignKey("saledetail.id_saledetail"))
    installment_id: Mapped[int | None] = mapped_column("id_installment", ForeignKey("installment.id_installment"))
    credit_id: Mapped[int | None] = mapped_column("id_credit", ForeignKey("credit.id_credit"))
    date: Mapped[date_] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    note: Mapped[str | None] = mapped_column(Text)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool | None] = mapped_column(Boolean, default=False)


class DeductionBatch(Base):
    """Periodo de pago / planilla de descuento: lo que se pide descontar a un convenio en un mes.
    Solo guarda los totales; el detalle (cuotas del mes) se calcula al generar los archivos."""

    __tablename__ = "pfin_deduction_batch"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agreement_id: Mapped[int] = mapped_column(ForeignKey("agreement.id_agreement"))
    paymentmethod_id: Mapped[int] = mapped_column("payment_method_id", ForeignKey("paymentmethod.id_paymentmethod"))
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    credit_customer_count: Mapped[int] = mapped_column(Integer)
    credit_amount: Mapped[Decimal] = mapped_column(Numeric(11, 2), default=0)
    loan_customer_count: Mapped[int] = mapped_column(Integer, default=0)
    loan_amount: Mapped[Decimal] = mapped_column(Numeric(11, 2), default=0)
    total_customer_count: Mapped[int] = mapped_column(Integer)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(11, 2), default=0)
    includes_loan_deductions: Mapped[bool] = mapped_column(Boolean, default=False)
    closed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    created_by: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    updated_by: Mapped[int] = mapped_column(Integer)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime)
    deleted_by: Mapped[int | None] = mapped_column(Integer)
    version: Mapped[int] = mapped_column(Integer, default=1)

    agreement: Mapped[Agreement] = relationship()
    paymentmethod: Mapped[PaymentMethod] = relationship()


class Sale(Base):
    """Venta. voucher_type: C = contrato de crédito, T = boleta, I = factura."""

    __tablename__ = "sale"

    id: Mapped[int] = mapped_column("id_sale", Integer, primary_key=True)
    store_id: Mapped[int] = mapped_column("id_store", ForeignKey("store.id_store"))
    recorder_id: Mapped[int] = mapped_column("id_recorder", ForeignKey("employee.id_employee"))
    salesman_id: Mapped[int | None] = mapped_column("id_salesman", ForeignKey("employee.id_employee"))
    paymentmethod_id: Mapped[int] = mapped_column("id_paymentmethod", ForeignKey("paymentmethod.id_paymentmethod"))
    credit_id: Mapped[int | None] = mapped_column("id_credit", ForeignKey("credit.id_credit"))
    customer_id: Mapped[int | None] = mapped_column("id_customer", ForeignKey("customer.id_customer"))
    voucherpack_id: Mapped[int | None] = mapped_column("id_voucherpack", ForeignKey("voucherpack.id_voucherpack"))
    voucher_type: Mapped[str] = mapped_column(String(1))
    voucher_series: Mapped[int | None] = mapped_column(Integer)
    voucher_num: Mapped[int | None] = mapped_column(Integer)
    date: Mapped[date_] = mapped_column(Date)
    cus_name: Mapped[str] = mapped_column(String(128))
    cus_idn: Mapped[str | None] = mapped_column(String(11))
    cus_address: Mapped[str | None] = mapped_column(String(128))
    subtotal: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    charge: Mapped[Decimal] = mapped_column(Numeric(9, 2), default=Decimal(0))
    discount: Mapped[Decimal] = mapped_column(Numeric(9, 2), default=Decimal(0))
    total: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    note: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[str] = mapped_column("_detail", Text)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    store: Mapped[Store] = relationship()
    paymentmethod: Mapped[PaymentMethod] = relationship()
    voucherpack: Mapped[VoucherPack | None] = relationship()
    lines: Mapped[list["SaleDetail"]] = relationship(order_by="SaleDetail.id")


class SaleDetail(Base):
    __tablename__ = "saledetail"

    id: Mapped[int] = mapped_column("id_saledetail", Integer, primary_key=True)
    sale_id: Mapped[int] = mapped_column("id_sale", ForeignKey("sale.id_sale"))
    product_id: Mapped[int] = mapped_column("id_product", ForeignKey("product.id_product"))
    credit_id: Mapped[int | None] = mapped_column("id_credit", ForeignKey("credit.id_credit"))  # crédito refinanciado
    quantity: Mapped[int | None] = mapped_column(Integer)
    description: Mapped[str | None] = mapped_column(String(128))
    price: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    total: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))

    product: Mapped[Product] = relationship()


class Contract(Base):
    """Contrato de crédito (talonario físico). Guarda una copia de los datos del socio
    tal como estaban al firmar (``cus_*``) y del detalle y cronograma en JSON."""

    __tablename__ = "contract"

    id: Mapped[int] = mapped_column("id_contract", Integer, primary_key=True)
    recorder_id: Mapped[int] = mapped_column("id_recorder", ForeignKey("employee.id_employee"))
    voucherpack_id: Mapped[int] = mapped_column("id_voucherpack", ForeignKey("voucherpack.id_voucherpack"))
    voucher_series: Mapped[int | None] = mapped_column(Integer)
    voucher_num: Mapped[int | None] = mapped_column(Integer)
    customer_id: Mapped[int] = mapped_column("id_customer", ForeignKey("customer.id_customer"))
    paymentmethod_id: Mapped[int] = mapped_column("id_paymentmethod", ForeignKey("paymentmethod.id_paymentmethod"))
    agreement_id: Mapped[int] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    salesman_id: Mapped[int | None] = mapped_column("id_salesman", ForeignKey("employee.id_employee"))
    date: Mapped[date_] = mapped_column(Date)
    cus_firstname: Mapped[str | None] = mapped_column(String(64))
    cus_lastname: Mapped[str | None] = mapped_column(String(64))
    cus_address: Mapped[str | None] = mapped_column(String(128))
    cus_idn: Mapped[str | None] = mapped_column(String(8))
    cus_phone: Mapped[str | None] = mapped_column(String(16))
    cus_phonemobile: Mapped[str | None] = mapped_column(String(16))
    cus_email: Mapped[str | None] = mapped_column(String(128))
    cus_employeecode: Mapped[str] = mapped_column(String(10))  # código modular
    cus_employeesubcode: Mapped[str] = mapped_column(String(8))  # primeros 8 dígitos del código modular
    cus_conditioncode: Mapped[str] = mapped_column(String(1))
    cus_workcenter: Mapped[str | None] = mapped_column(String(128))
    cus_workcenter_address: Mapped[str] = mapped_column(String(128))
    cus_workcenter_location: Mapped[str] = mapped_column(String(128))  # REGIÓN - PROVINCIA - DISTRITO
    amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    downpayment: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    remaining_amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    payment_freq: Mapped[str | None] = mapped_column(String(1))
    num_installments: Mapped[int | None] = mapped_column(Integer)
    ins_amount: Mapped[Decimal | None] = mapped_column(Numeric(9, 2))
    fixedinstallments: Mapped[bool | None] = mapped_column(Boolean)
    paymentmethod: Mapped[str | None] = mapped_column(String(128))
    agreement: Mapped[str | None] = mapped_column(String(128))
    salesman: Mapped[str | None] = mapped_column(String(128))
    note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(String(7))
    detail_json: Mapped[str | None] = mapped_column("_detail", Text)
    installments_json: Mapped[str | None] = mapped_column("_installments", Text)
    add_time: Mapped[datetime] = _add_time()
    upd_time: Mapped[datetime] = _upd_time()
    add_by: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool | None] = mapped_column(Boolean, default=False)


class CreditAudit(Base):
    """Historial de cambios de convenio / forma de pago / socio / nota de un crédito."""

    __tablename__ = "credit_audit"

    id: Mapped[int] = mapped_column("id_credit_audit", Integer, primary_key=True)
    credit_id: Mapped[int] = mapped_column("id_credit", ForeignKey("credit.id_credit"))
    agreement_id: Mapped[int] = mapped_column("id_agreement", ForeignKey("agreement.id_agreement"))
    paymentmethod_id: Mapped[int] = mapped_column("id_paymentmethod", ForeignKey("paymentmethod.id_paymentmethod"))
    customer_id: Mapped[int] = mapped_column("id_customer", ForeignKey("customer.id_customer"))
    note: Mapped[str | None] = mapped_column(Text)
    add_time: Mapped[datetime] = _add_time()
    upd_by: Mapped[str | None] = mapped_column(String(128))


class Configuration(Base):
    """Parámetros del sistema (p. ej. CURRENT_TICKET_VOUCHERPACK_ID = talonario de boletas vigente)."""

    __tablename__ = "configuration"

    id: Mapped[int] = mapped_column("id_configuration", Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    value: Mapped[str | None] = mapped_column(Text)


class StoreEstablishmentLink(Base):
    """Establecimiento anexo SUNAT vinculado a una tienda (solo lectura en el clon)."""

    __tablename__ = "tax_store_reporting_establishment_link"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    store_id: Mapped[int] = mapped_column(ForeignKey("store.id_store"))
    legal_entity_name: Mapped[str | None] = mapped_column(String(255))
    registration_number: Mapped[str | None] = mapped_column(String(64))
    establishment_number: Mapped[str | None] = mapped_column(String(64))
    establishment_name: Mapped[str | None] = mapped_column(String(255))
    establishment_address: Mapped[str | None] = mapped_column(String(255))
    establishment_city: Mapped[str | None] = mapped_column(String(255))
    terminated_at: Mapped[datetime | None] = mapped_column(DateTime)


# ---------- roles, permisos y accesos (esquema del sistema anterior) ----------
class Profile(Base):
    """Rol («perfil» en el sistema anterior): Administrador, Adm. Sucursal, Vendedor de campo…"""

    __tablename__ = "profile"

    id: Mapped[int] = mapped_column("id_profile", Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)


class UserInterface(Base):
    """Pantalla o grupo del menú; los permisos se dan por pantalla."""

    __tablename__ = "userinterface"

    id: Mapped[int] = mapped_column("id_userinterface", Integer, primary_key=True)
    parent_id: Mapped[int | None] = mapped_column("id_parent", ForeignKey("userinterface.id_userinterface"))
    viewpath: Mapped[str | None] = mapped_column(String(128))
    accesstoken: Mapped[str | None] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer, default=0)
    visible: Mapped[bool | None] = mapped_column(Boolean, default=True)
    active: Mapped[bool | None] = mapped_column(Boolean, default=True)


class Permission(Base):
    """Qué puede hacer un rol en una pantalla (ver / agregar / editar / eliminar)."""

    __tablename__ = "permission"

    id: Mapped[int] = mapped_column("id_permission", Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column("id_profile", ForeignKey("profile.id_profile"))
    ui_id: Mapped[int] = mapped_column("id_userinterface", ForeignKey("userinterface.id_userinterface"))
    view: Mapped[bool | None] = mapped_column(Boolean, default=False)
    add: Mapped[bool | None] = mapped_column(Boolean, default=False)
    edit: Mapped[bool | None] = mapped_column(Boolean, default=False)
    delete: Mapped[bool | None] = mapped_column(Boolean, default=False)


class Access(Base):
    """Acceso de un usuario a una tienda con un rol (un usuario puede tener varios)."""

    __tablename__ = "access"

    id: Mapped[int] = mapped_column("id_access", Integer, primary_key=True)
    employee_id: Mapped[int] = mapped_column("id_employee", ForeignKey("employee.id_employee"))
    store_id: Mapped[int] = mapped_column("id_store", ForeignKey("store.id_store"))
    profile_id: Mapped[int] = mapped_column("id_profile", ForeignKey("profile.id_profile"))
    is_default: Mapped[bool | None] = mapped_column(Boolean, default=False)
    active: Mapped[bool | None] = mapped_column(Boolean, default=True)


class DeletionRequest(Base):
    """Solicitud de eliminar un contrato o anular una compra; un administrador la aprueba o rechaza.
    Tabla del sistema nuevo (sql/2026-12-16_deletion_request.sql)."""

    __tablename__ = "deletion_request"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(16))  # credit | buy
    entity_id: Mapped[int] = mapped_column(Integer)
    document: Mapped[str] = mapped_column(String(64))
    party: Mapped[str | None] = mapped_column(String(128))
    amount: Mapped[Decimal] = mapped_column(Numeric(11, 2), default=Decimal(0))
    entity_date: Mapped[date_ | None] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="PENDING")  # PENDING | APPROVED | REJECTED
    requested_by: Mapped[int] = mapped_column(Integer)
    requested_by_name: Mapped[str | None] = mapped_column(String(128))
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    decided_by: Mapped[int | None] = mapped_column(Integer)
    decided_by_name: Mapped[str | None] = mapped_column(String(128))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    decision_note: Mapped[str | None] = mapped_column(Text)


# ---------------------------------------------------------------------------------------------------------------
# Préstamos personales (antes en GNSIS NEXT). Tablas del sistema nuevo: sql/2026-12-16_prestamos_personales.sql.
# Los id son los del sistema de préstamos, para volver a sincronizar sin duplicar.
# ---------------------------------------------------------------------------------------------------------------
M = Numeric(11, 2)


class PLoan(Base):
    __tablename__ = "ploan"

    id: Mapped[int] = mapped_column("id_ploan", Integer, primary_key=True, autoincrement=False)
    code: Mapped[str | None] = mapped_column(String(20))
    customer_id: Mapped[int | None] = mapped_column("id_customer", Integer)
    doc_number: Mapped[str | None] = mapped_column(String(15))
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", Integer)
    paymentmethod_id: Mapped[int | None] = mapped_column("id_paymentmethod", Integer)
    currency: Mapped[str] = mapped_column(String(3), default="PEN")
    requested_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    granted_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    interest_rate: Mapped[Decimal] = mapped_column(Numeric(7, 3), default=Decimal(0))
    interest_type: Mapped[str | None] = mapped_column(String(20))
    installment_count: Mapped[int] = mapped_column(Integer, default=0)
    monthly_installment: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    total_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    tcea: Mapped[Decimal | None] = mapped_column(Numeric(7, 3))
    grace_period: Mapped[int] = mapped_column(Integer, default=0)
    payment_day: Mapped[int | None] = mapped_column(Integer)
    deposit_bank: Mapped[str | None] = mapped_column(String(80))
    deposit_account: Mapped[str | None] = mapped_column(String(40))
    observation: Mapped[str | None] = mapped_column(String(1000))
    record_status: Mapped[str | None] = mapped_column(String(30))
    loan_status: Mapped[str | None] = mapped_column(String(30))
    is_refinanced: Mapped[bool] = mapped_column(Boolean, default=False)
    restructuring_capital: Mapped[Decimal | None] = mapped_column(M)
    restructuring_total: Mapped[Decimal | None] = mapped_column(M)
    record_date: Mapped[datetime | None] = mapped_column(DateTime)
    approval_date: Mapped[datetime | None] = mapped_column(DateTime)
    recorder_id: Mapped[int | None] = mapped_column(Integer)
    approver_id: Mapped[int | None] = mapped_column(Integer)
    responsible_name: Mapped[str | None] = mapped_column(String(128))
    approver_name: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime)


class PLoanInstallment(Base):
    __tablename__ = "ploan_installment"

    id: Mapped[int] = mapped_column("id_ploan_installment", Integer, primary_key=True, autoincrement=False)
    loan_id: Mapped[int] = mapped_column("id_ploan", Integer)
    num: Mapped[int] = mapped_column(Integer)
    due_date: Mapped[date_] = mapped_column(Date)
    capital_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    interest_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    additional_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    total_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    amount_to_pay: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    paid_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    paid_date: Mapped[date_ | None] = mapped_column(Date)
    status: Mapped[str | None] = mapped_column(String(30))
    restructured: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class PLoanPayment(Base):
    __tablename__ = "ploan_payment"

    id: Mapped[int] = mapped_column("id_ploan_payment", Integer, primary_key=True, autoincrement=False)
    loan_id: Mapped[int | None] = mapped_column("id_ploan", Integer)
    loan_code: Mapped[str | None] = mapped_column(String(20))
    receipt_number: Mapped[str | None] = mapped_column(String(40))
    amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    paymentmethod_id: Mapped[int | None] = mapped_column("id_paymentmethod", Integer)
    installments: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str | None] = mapped_column(String(30))
    note: Mapped[str | None] = mapped_column(String(1000))
    record_date: Mapped[datetime | None] = mapped_column(DateTime)
    recorder_id: Mapped[int | None] = mapped_column(Integer)
    responsible_name: Mapped[str | None] = mapped_column(String(128))
    deleted: Mapped[bool] = mapped_column(Boolean, default=False)


class PLoanRestructuring(Base):
    __tablename__ = "ploan_restructuring"

    id: Mapped[int] = mapped_column("id_ploan_restructuring", Integer, primary_key=True, autoincrement=False)
    loan_id: Mapped[int | None] = mapped_column("id_ploan", Integer)
    loan_code: Mapped[str | None] = mapped_column(String(20))
    type: Mapped[str | None] = mapped_column(String(40))
    correlative: Mapped[str | None] = mapped_column(String(20))
    restructured_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    new_amount: Mapped[Decimal] = mapped_column(M, default=Decimal(0))
    installments: Mapped[str | None] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    record_date: Mapped[datetime | None] = mapped_column(DateTime)
    recorder_id: Mapped[int | None] = mapped_column(Integer)
    approver_id: Mapped[int | None] = mapped_column(Integer)
    responsible_name: Mapped[str | None] = mapped_column(String(128))
    # JSON para deshacer (sql/2026-12-29_reestructuracion_prestamos.sql). Diferido: el resto funciona sin la columna.
    detail: Mapped[str | None] = mapped_column(Text, deferred=True)


class PLoanCustomerInfo(Base):
    __tablename__ = "ploan_customer_info"

    customer_id: Mapped[int] = mapped_column("id_customer", Integer, primary_key=True, autoincrement=False)
    income: Mapped[Decimal | None] = mapped_column(M)
    net_income: Mapped[Decimal | None] = mapped_column(M)
    credit_limit: Mapped[Decimal | None] = mapped_column(M)
    condition_code: Mapped[str | None] = mapped_column(String(30))
    is_client: Mapped[bool | None] = mapped_column(Boolean)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)


class CreditEvaluation(Base):
    """Evaluación crediticia de un socio con su boleta MINEDU (sql/2026-12-18_credit_evaluation.sql)."""

    __tablename__ = "credit_evaluation"

    id: Mapped[int] = mapped_column("id_credit_evaluation", Integer, primary_key=True)
    dni: Mapped[str] = mapped_column(String(8), index=True)
    customer_id: Mapped[int | None] = mapped_column("id_customer", Integer)
    customer_name: Mapped[str] = mapped_column(String(128), default="")
    period: Mapped[str] = mapped_column(String(32), default="")
    ugel: Mapped[str] = mapped_column(String(128), default="")
    boleta_json: Mapped[str] = mapped_column(Text)  # datos de la boleta, sin el número de cuenta; «_plan»: crédito propuesto
    priority_mode: Mapped[bool] = mapped_column(Boolean, default=True)
    subtract_ignored: Mapped[bool] = mapped_column(Boolean, default=False)
    capacity: Mapped[Decimal] = mapped_column(Numeric(10, 2))  # cuota CB máxima que soporta la boleta
    cb_discount: Mapped[Decimal] = mapped_column(Numeric(10, 2))  # descuento CB que ya figura en la boleta
    available: Mapped[Decimal] = mapped_column(Numeric(10, 2))  # cuota adicional posible (capacidad − descuento CB)
    system_quota: Mapped[Decimal] = mapped_column(Numeric(10, 2))  # cuota mensual de sus créditos vigentes aquí
    status: Mapped[str] = mapped_column(String(16))  # APROBADO, REDUCIR, SIN_LIQUIDEZ
    note: Mapped[str | None] = mapped_column(String(500))
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_by_id: Mapped[int | None] = mapped_column("id_add_by", Integer)
    add_time: Mapped[datetime] = _add_time()


class UserPreference(Base):
    """Preferencias por usuario guardadas en el servidor (sql/2026-12-17_user_preference.sql)."""

    __tablename__ = "user_preference"

    employee_id: Mapped[int] = mapped_column("id_employee", Integer, primary_key=True)
    key: Mapped[str] = mapped_column("pref_key", String(32), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text)
    upd_time: Mapped[datetime] = mapped_column(DateTime)


class AuditLog(Base):
    """Desarrollador › Auditoría: quién hizo qué (sql/2026-12-23_auditoria.sql). Solo se agregan filas (ver audit.py)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, index=True)
    employee_id: Mapped[int | None] = mapped_column("id_employee", Integer)
    user_name: Mapped[str | None] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    module: Mapped[str] = mapped_column(String(48))
    title: Mapped[str] = mapped_column(String(160))
    method: Mapped[str] = mapped_column(String(8))
    path: Mapped[str] = mapped_column(String(200))
    status: Mapped[int] = mapped_column(Integer)
    entity_id: Mapped[int | None] = mapped_column(Integer)
    ip: Mapped[str | None] = mapped_column(String(45))
    device: Mapped[str | None] = mapped_column(String(80))
    changes: Mapped[str | None] = mapped_column(Text)


class CommissionRule(Base):
    """Comisiones e Incentivos: % de comisión sobre lo comisionable (monto − deuda refinanciada).
    Sin convenio = regla general; con convenio, vale solo para ese convenio. Rige desde «valid_from»
    (sql/2026-12-16_commission_rule.sql)."""

    __tablename__ = "commission_rule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agreement_id: Mapped[int | None] = mapped_column("id_agreement", Integer)
    rate: Mapped[Decimal] = mapped_column(Numeric(6, 4))  # 0.0300 = 3 %
    valid_from: Mapped[date_] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(128))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime] = mapped_column(DateTime)


class ExpenseCategory(Base):
    """Gastos › categorías de los gastos de oficina (útiles, servicios, limpieza…) (sql/2026-12-17_gastos.sql)."""

    __tablename__ = "expense_category"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Expense(Base):
    """Gastos de oficina de cada sede (tienda). Se anulan con motivo, no se borran (sql/2026-12-17_gastos.sql)."""

    __tablename__ = "expense"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int] = mapped_column("id_store", Integer, index=True)
    category_id: Mapped[int] = mapped_column("id_expense_category", Integer)
    date: Mapped[date_] = mapped_column(Date, index=True)
    description: Mapped[str] = mapped_column(String(255))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    voucher_type: Mapped[str] = mapped_column(String(16), default="SIN")  # BOLETA, FACTURA, RECIBO, TICKET, SIN
    voucher_number: Mapped[str | None] = mapped_column(String(32))
    payee: Mapped[str | None] = mapped_column(String(128))  # a quién se pagó
    payee_doc: Mapped[str | None] = mapped_column(String(16))  # su RUC o DNI
    payment_method: Mapped[str] = mapped_column(String(16), default="EFECTIVO")
    note: Mapped[str | None] = mapped_column(String(255))
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_time: Mapped[datetime] = mapped_column(DateTime)
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime | None] = mapped_column(DateTime)
    voided: Mapped[bool] = mapped_column(Boolean, default=False)
    void_reason: Mapped[str | None] = mapped_column(String(255))
    void_by: Mapped[str | None] = mapped_column(String(128))
    void_time: Mapped[datetime | None] = mapped_column(DateTime)
    mode: Mapped[str] = mapped_column(String(16), default="REEMBOLSO", server_default="REEMBOLSO")  # REEMBOLSO o CAJA
    move_id: Mapped[int | None] = mapped_column("id_petty_cash_move", Integer)  # reposición o cierre que lo incluye


class PettyCash(Base):
    """Caja chica de una sede (sql/2026-12-22_caja_chica.sql). Sin fila o inactiva: la sede trabaja con reembolso."""

    __tablename__ = "petty_cash"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int] = mapped_column("id_store", Integer, unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    fund: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    opened_on: Mapped[date_] = mapped_column(Date)  # los gastos desde esta fecha salen de la caja
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime | None] = mapped_column(DateTime)


class PettyCashMove(Base):
    """Dinero que entra o sale de la caja sin ser un gasto: APERTURA, AUMENTO, REDUCCION, REPOSICION, AJUSTE, CIERRE."""

    __tablename__ = "petty_cash_move"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int] = mapped_column("id_store", Integer, index=True)
    type: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="HECHO")  # PENDIENTE, HECHO, OBSERVADO
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))  # positivo entra, negativo sale
    date: Mapped[date_ | None] = mapped_column(Date)
    method: Mapped[str | None] = mapped_column(String(16))
    reference: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(String(500))
    observation: Mapped[str | None] = mapped_column(String(500))
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_by_id: Mapped[int | None] = mapped_column("id_add_by", Integer)
    add_time: Mapped[datetime] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(128))
    decided_time: Mapped[datetime | None] = mapped_column(DateTime)


class PettyCashCount(Base):
    """Arqueo: dinero contado en la caja frente al saldo (sql/2026-12-22_arqueo_caja.sql).

    CUADRADO: sin diferencia. PENDIENTE: el gerente debe decidir. AJUSTADO: el saldo pasó a lo contado.
    MANTENIDO: el saldo no cambió (la sede repone o aclara). REEMPLAZADO: se volvió a contar antes de decidir.
    """

    __tablename__ = "petty_cash_count"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int] = mapped_column("id_store", Integer, index=True)
    status: Mapped[str] = mapped_column(String(16))
    expected: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    counted: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    difference: Mapped[Decimal] = mapped_column(Numeric(12, 2))  # positivo sobra, negativo falta
    digital: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    detail: Mapped[str | None] = mapped_column(String(500))  # JSON: billete o moneda → cantidad
    note: Mapped[str | None] = mapped_column(String(500))
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_by_id: Mapped[int | None] = mapped_column("id_add_by", Integer)
    add_time: Mapped[datetime] = mapped_column(DateTime)
    decision_note: Mapped[str | None] = mapped_column(String(500))
    decided_by: Mapped[str | None] = mapped_column(String(128))
    decided_time: Mapped[datetime | None] = mapped_column(DateTime)
    move_id: Mapped[int | None] = mapped_column("id_petty_cash_move", Integer)


class ExpensePeriod(Base):
    """Rendición mensual de gastos de una sede (sql/2026-12-18_rendiciones.sql). Sin fila = mes abierto.

    ENVIADA: el encargado la envió al gerente (los gastos del mes quedan bloqueados).
    OBSERVADA: el gerente la devolvió con un comentario (se puede corregir y reenviar).
    CERRADA: el gerente registró el reembolso; el mes queda cerrado.
    """

    __tablename__ = "expense_period"
    __table_args__ = (UniqueConstraint("id_store", "year", "month", name="uq_expense_period"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int] = mapped_column("id_store", Integer)
    year: Mapped[int] = mapped_column(Integer)
    month: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)  # total rendido al enviar
    count: Mapped[int] = mapped_column(Integer, default=0)
    sent_by: Mapped[str | None] = mapped_column(String(128))
    sent_by_id: Mapped[int | None] = mapped_column("id_sent_by", Integer)  # para avisarle la respuesta del gerente
    sent_time: Mapped[datetime | None] = mapped_column(DateTime)
    observation: Mapped[str | None] = mapped_column(String(500))
    observed_by: Mapped[str | None] = mapped_column(String(128))
    observed_time: Mapped[datetime | None] = mapped_column(DateTime)
    reimbursed_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    reimbursed_date: Mapped[date_ | None] = mapped_column(Date)
    reimbursed_method: Mapped[str | None] = mapped_column(String(16))
    reimbursed_ref: Mapped[str | None] = mapped_column(String(64))
    closed_by: Mapped[str | None] = mapped_column(String(128))
    closed_time: Mapped[datetime | None] = mapped_column(DateTime)
    note: Mapped[str | None] = mapped_column(String(500))


# ---------- emisión electrónica (sql/2026-12-28_emision_electronica.sql) ----------
class EDocIssuer(Base):
    """Empresa emisora. environment: OFF, BETA (pruebas, sin valor legal) o PRODUCCION."""

    __tablename__ = "edoc_issuer"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ruc: Mapped[str] = mapped_column(String(11), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    trade_name: Mapped[str | None] = mapped_column(String(255))
    address: Mapped[str | None] = mapped_column(String(255))
    environment: Mapped[str] = mapped_column(String(16), default="OFF")
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime | None] = mapped_column(DateTime)


class EDocPoint(Base):
    """Punto de emisión: con qué empresa, establecimiento, series e IGV emite una tienda."""

    __tablename__ = "edoc_point"
    __table_args__ = (UniqueConstraint("id_issuer", "ticket_series", name="uq_edoc_point_ticket"),
                      UniqueConstraint("id_issuer", "invoice_series", name="uq_edoc_point_invoice"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issuer_id: Mapped[int] = mapped_column("id_issuer", ForeignKey("edoc_issuer.id"))
    store_id: Mapped[int] = mapped_column("id_store", Integer, index=True)
    establishment_code: Mapped[str] = mapped_column(String(4), default="0000")
    address: Mapped[str] = mapped_column(String(255))
    ubigeo: Mapped[str | None] = mapped_column(String(6))
    igv_mode: Mapped[str] = mapped_column(String(16))  # GRAVADO | EXONERADO
    ticket_series: Mapped[str] = mapped_column(String(4))
    ticket_start: Mapped[int] = mapped_column(Integer, default=1)
    invoice_series: Mapped[str] = mapped_column(String(4))
    invoice_start: Mapped[int] = mapped_column(Integer, default=1)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime | None] = mapped_column(DateTime)

    issuer: Mapped[EDocIssuer] = relationship()


class EDocWarehouse(Base):
    """A qué empresa pertenece cada almacén: ella emite el comprobante de lo que salió de ahí."""

    __tablename__ = "edoc_warehouse"

    location_id: Mapped[int] = mapped_column("id_location", ForeignKey("org_location.id"), primary_key=True, autoincrement=False)
    issuer_id: Mapped[int] = mapped_column("id_issuer", ForeignKey("edoc_issuer.id"))
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime | None] = mapped_column(DateTime)


class EDoc(Base):
    """Comprobante electrónico.

    PENDIENTE: firmado, SUNAT aún no responde (se reintenta solo). ENVIANDO: envío en curso.
    ACEPTADO / OBSERVADO (aceptado con observaciones): válido. RECHAZADO: el número queda usado y se emite otro.
    ERROR: SUNAT no lo recibió; se corrige y se reenvía con el mismo número.
    """

    __tablename__ = "edoc"
    __table_args__ = (UniqueConstraint("id_issuer", "environment", "kind", "series", "number", name="uq_edoc_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issuer_id: Mapped[int] = mapped_column("id_issuer", ForeignKey("edoc_issuer.id"))
    point_id: Mapped[int] = mapped_column("id_point", ForeignKey("edoc_point.id"))
    store_id: Mapped[int] = mapped_column("id_store", Integer)
    sale_id: Mapped[int | None] = mapped_column("id_sale", ForeignKey("sale.id_sale"), index=True)  # None: nota sobre uno importado sin venta
    environment: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(2))  # 01 factura, 03 boleta, 07 nota de crédito, 08 nota de débito (ver EDocNote)
    series: Mapped[str] = mapped_column(String(4))
    number: Mapped[int] = mapped_column(Integer)
    issued_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    client_doc_type: Mapped[str] = mapped_column(String(1))
    client_doc: Mapped[str] = mapped_column(String(15))
    client_name: Mapped[str] = mapped_column(String(255))
    client_address: Mapped[str | None] = mapped_column(String(255))
    igv_mode: Mapped[str] = mapped_column(String(16))
    taxable: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    exempt: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    igv: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    items_json: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16))
    sunat_code: Mapped[str | None] = mapped_column(String(8))
    sunat_message: Mapped[str | None] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    xml: Mapped[str] = mapped_column(Text)
    cdr: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_time: Mapped[datetime] = mapped_column(DateTime)

    issuer: Mapped[EDocIssuer] = relationship()
    point: Mapped[EDocPoint] = relationship()

    @property
    def label(self) -> str:
        return f"{self.series}-{self.number:06d}"


class EDocNote(Base):
    """Qué boleta o factura modifica una nota de crédito o débito, y por qué. La nota misma es un EDoc (kind 07 u 08)."""

    __tablename__ = "edoc_note"

    edoc_id: Mapped[int] = mapped_column("id_edoc", ForeignKey("edoc.id", ondelete="CASCADE"), primary_key=True, autoincrement=False)
    ref_id: Mapped[int | None] = mapped_column("id_ref", ForeignKey("edoc.id"), index=True)  # del sistema, o…
    external_id: Mapped[int | None] = mapped_column("id_external", ForeignKey("edoc_external.id"), index=True)  # …importada de Unify
    code: Mapped[str] = mapped_column(String(2))
    reason: Mapped[str] = mapped_column(String(250))


class EDocInstallment(Base):
    """Cuota de una factura al crédito, como se informó a SUNAT (services/sale_terms.py). Sin cuotas: al contado."""

    __tablename__ = "edoc_installment"

    edoc_id: Mapped[int] = mapped_column("id_edoc", ForeignKey("edoc.id", ondelete="CASCADE"), primary_key=True, autoincrement=False)
    num: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    date: Mapped[date_] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))


class SaleInstallment(Base):
    """Cuota por cobrar de una venta con factura al crédito. ``payment_id``: su cobro, o None si falta."""

    __tablename__ = "sale_installment"
    __table_args__ = (UniqueConstraint("id_sale", "num", name="uq_sale_installment"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sale_id: Mapped[int] = mapped_column("id_sale", ForeignKey("sale.id_sale"))
    num: Mapped[int] = mapped_column(Integer)
    date: Mapped[date_] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Numeric(9, 2))
    payment_id: Mapped[int | None] = mapped_column("id_payment", ForeignKey("payment.id_payment"), index=True)


class EDocVoid(Base):
    """Baja de un comprobante ante SUNAT (services/edoc_voids.py). Solo ACEPTADO lo deja sin efecto."""

    __tablename__ = "edoc_void"
    __table_args__ = (UniqueConstraint("id_issuer", "environment", "kind", "day", "number", name="uq_edoc_void_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    edoc_id: Mapped[int] = mapped_column("id_edoc", ForeignKey("edoc.id", ondelete="CASCADE"), index=True)
    issuer_id: Mapped[int] = mapped_column("id_issuer", ForeignKey("edoc_issuer.id"))
    environment: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(2))  # RA comunicación de baja, RC resumen diario
    day: Mapped[date_] = mapped_column(Date)
    number: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(16))  # PENDIENTE, ENVIANDO, PROCESO (hay ticket), ACEPTADO, RECHAZADO, ERROR
    ticket: Mapped[str | None] = mapped_column(String(64))
    sunat_code: Mapped[str | None] = mapped_column(String(8))
    sunat_message: Mapped[str | None] = mapped_column(Text)
    xml: Mapped[str] = mapped_column(Text)
    cdr: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_time: Mapped[datetime] = mapped_column(DateTime)

    issuer: Mapped[EDocIssuer] = relationship()

    @property
    def label(self) -> str:
        return f"{self.kind}-{self.day:%Y%m%d}-{self.number}"


class EDocExternal(Base):
    """Comprobante emitido en Unify, importado de su reporte en Excel. Cuenta como emitido en el contrato (ver EDocExternalLine)."""

    __tablename__ = "edoc_external"
    __table_args__ = (UniqueConstraint("id_issuer", "kind", "series", "number", name="uq_edoc_external_number"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    issuer_id: Mapped[int] = mapped_column("id_issuer", ForeignKey("edoc_issuer.id"))
    kind: Mapped[str] = mapped_column(String(2))  # 01 factura, 03 boleta, 07 nota de crédito, 08 nota de débito
    series: Mapped[str] = mapped_column(String(4))
    number: Mapped[int] = mapped_column(Integer)
    issue_date: Mapped[date_] = mapped_column(Date, index=True)
    client_doc_type: Mapped[str] = mapped_column(String(1))
    client_doc: Mapped[str] = mapped_column(String(15), index=True)
    client_name: Mapped[str] = mapped_column(String(255))
    taxable: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    exempt: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    igv: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=0)
    total: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    description: Mapped[str | None] = mapped_column(Text)
    point: Mapped[str | None] = mapped_column(String(64))
    ref: Mapped[str | None] = mapped_column(String(64))
    add_by: Mapped[str | None] = mapped_column(String(128))
    add_time: Mapped[datetime] = mapped_column(DateTime)

    issuer: Mapped[EDocIssuer] = relationship()

    @property
    def label(self) -> str:
        return f"{self.series}-{self.number:06d}"


class EDocExternalLine(Base):
    """Producto vendido que ya salió en un comprobante de Unify (lo calcula services/unify_match.py)."""

    __tablename__ = "edoc_external_line"

    external_id: Mapped[int] = mapped_column("id_external", ForeignKey("edoc_external.id"), primary_key=True, autoincrement=False)
    saledetail_id: Mapped[int] = mapped_column("id_saledetail", Integer, primary_key=True, autoincrement=False, index=True)
    rule: Mapped[str] = mapped_column(String(1))  # S número de serie, I DNI e importe
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)  # una persona dijo que no corresponde
    upd_by: Mapped[str | None] = mapped_column(String(128))
    upd_time: Mapped[datetime | None] = mapped_column(DateTime)
