"""Esquemas Pydantic. Las respuestas mantienen el formato del sistema anterior:
{"success": true, "data": ..., "total": n}
"""

from datetime import date as date_, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ApiResponse[T](BaseModel):
    success: bool = True
    data: T


class ApiList[T](BaseModel):
    success: bool = True
    data: list[T]
    total: int


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------- Auth ----------
class LoginIn(BaseModel):
    username: str = Field(min_length=1, description="Usuario o email")
    password: str = Field(min_length=1)


class UserPermsOut(BaseModel):
    is_admin: bool = False
    is_dev: bool = False
    roles: list[str] = []
    screens: dict[int, list[str]] = {}  # pantalla (userinterface) → acciones: view, add, edit, delete


class UserOut(ORM):
    id: int
    username: str
    email: str
    firstname: str
    lastname: str
    fullname: str
    permissions: UserPermsOut = UserPermsOut()
    must_change_password: bool = False  # entró con una contraseña provisional


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


# ---------- Categorías ----------
class CategoryIn(BaseModel):
    parent_id: int | None = None
    name: str = Field(min_length=1, max_length=128)
    description: str = ""
    active: bool = True


class CategoryOut(ORM):
    id: int
    parent_id: int | None
    name: str
    description: str | None
    position: int
    active: bool

    @field_validator("parent_id")
    @classmethod
    def root_is_none(cls, v: int | None) -> int | None:
        return v or None  # en la BD la raíz es id_parent = 0


class CategoryNode(CategoryOut):
    product_count: int = 0
    children: list["CategoryNode"] = []


# ---------- Fabricantes ----------
class ManufacturerIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    active: bool = True


class ManufacturerOut(ORM):
    id: int
    name: str
    active: bool


# ---------- Productos ----------
class ProductIn(BaseModel):
    category_id: int
    manufacturer_id: int
    type: Literal["G", "S"] = "G"
    tracking_type: Literal["NONE", "UNIT"] = "NONE"
    code: str = Field(min_length=1, max_length=32)
    ean13: str = Field("", max_length=13)
    upc: str = Field("", max_length=12)
    unspsc: str | None = Field(None, max_length=8)
    name: str = Field(min_length=1, max_length=128)
    name2: str = Field("", max_length=128)
    model: str = Field("", max_length=64)
    description: str = ""
    active: bool = True


class ProductOut(ORM):
    id: int
    category_id: int
    manufacturer_id: int
    category_name: str | None = None
    manufacturer_name: str | None = None
    type: str | None
    tracking_type: str
    code: str
    ean13: str
    upc: str
    unspsc: str | None
    name: str
    name2: str
    model: str | None
    description: str
    unit_tracking_template_id: int | None
    active: bool
    add_time: datetime
    upd_time: datetime
    stock: int | None = None  # solo con ?in_stock_at=


# ---------- Consultas (ubicaciones, monedas, ubigeo, plantillas) ----------
class LocationOut(ORM):
    id: int
    code: str
    name: str
    type_code: str  # WAREHOUSE | STORE
    warehouse_id: int | None
    store_id: int | None


class CurrencyOut(ORM):
    id: int
    name: str
    iso_code: str
    sign: str


class UbigeoOut(ORM):
    id: int
    region: str
    province: str
    district: str
    label: str


class TemplateLineOut(ORM):
    id: int
    field_label: str
    is_required: bool


class TemplateOut(ORM):
    id: int
    code: str
    name: str
    lines: list[TemplateLineOut]


# ---------- Proveedores ----------
class SupplierIn(BaseModel):
    ubigeo_id: int
    name: str = Field(min_length=1, max_length=45)
    idn: str = Field(pattern=r"^\d{8}(\d{3})?$", description="RUC (11 dígitos) o DNI (8)")
    city: str = Field("", max_length=32)
    address: str | None = Field(None, max_length=256)
    phone: str | None = Field(None, max_length=16)
    phonemobile: str | None = Field(None, max_length=16)
    email: str | None = Field(None, max_length=128)
    web: str | None = Field(None, max_length=256)
    other: str | None = None
    active: bool = True


class SupplierOut(ORM):
    id: int
    ubigeo_id: int
    ubigeo: UbigeoOut | None = None
    name: str
    idn: str
    city: str
    address: str | None
    phone: str | None
    phonemobile: str | None
    email: str | None
    web: str | None
    other: str | None
    active: bool | None


# ---------- Compras ----------
class UnitIdentifierIn(BaseModel):
    template_line_id: int
    value: str = Field(min_length=1, max_length=255)


class UnitIn(BaseModel):
    identifiers: list[UnitIdentifierIn]


class BuyLineIn(BaseModel):
    product_id: int
    quantity: int = Field(gt=0)
    buyprice: Decimal = Field(ge=0, max_digits=9, decimal_places=2)
    description: str | None = None
    units: list[UnitIn] = []  # solo productos con control por unidad: una por cada cantidad


class BuyIn(BaseModel):
    location_id: int
    supplier_id: int
    currency_id: int = 1
    conversionrate: Decimal = Field(Decimal(1), gt=0, max_digits=4, decimal_places=2)
    voucher_type: Literal["I", "T"]  # I = factura, T = boleta
    voucher_series: int = Field(ge=0)
    voucher_num: int = Field(ge=0)
    date: date_
    remission_guides: str | None = Field(None, max_length=7)
    remission_guidec: str | None = Field(None, max_length=7)
    buypricetaxed: bool = False  # el precio ya incluye IGV
    tax_free: bool = False  # exonerado de IGV
    note: str | None = None
    lines: list[BuyLineIn] = Field(min_length=1)


class BuyReverseIn(BaseModel):
    reason: str = Field(min_length=3)


class UnitOut(BaseModel):
    id: int
    identifiers: dict[str, str]  # etiqueta -> valor
    location_id: int
    sold: bool
    deleted: bool


class BuyLineOut(BaseModel):
    id: int
    product_id: int
    product_code: str
    description: str | None
    quantity: int
    buyprice: Decimal | None
    amount: Decimal | None
    subtotal: Decimal | None
    tax: Decimal | None
    total: Decimal | None
    units: list[UnitOut] = []


class BuySummaryOut(BaseModel):
    id: int
    type: str
    status: str
    date: date_
    location_id: int
    location_name: str
    supplier_id: int
    supplier_name: str
    voucher_type: str
    voucher_series: int | None
    voucher_num: int | None
    currency_sign: str
    conversionrate: Decimal
    buypricetaxed: bool
    tax_free: bool
    amount: Decimal | None
    subtotal: Decimal | None
    tax: Decimal | None
    total: Decimal
    note: str | None
    reverses_id: int | None
    reversal_reason: str | None
    add_time: datetime
    add_by: str | None
    state: str = "POSTED"  # POSTED registrada, REVERSED anulada, REVERSAL compra de anulación
    supplier_idn: str | None = None
    number: str = ""
    currency_id: int | None = None
    tax_mode: str = "TAXED"  # TAXED incluye IGV, UNTAXED sin IGV, FREE exonerado


class BuyOut(BuySummaryOut):
    remission_guides: str | None
    remission_guidec: str | None
    lines: list[BuyLineOut]
    pending_deletion: "DeletionPendingOut | None" = None


# ---------- Movimientos de stock (transferencias) ----------
class TransferLineIn(BaseModel):
    product_id: int
    quantity: int = Field(gt=0)
    unit_ids: list[int] = []  # productos con control por unidad: qué equipos se mueven


class TransferIn(BaseModel):
    from_location_id: int
    to_location_id: int
    date: date_
    note: str | None = None
    lines: list[TransferLineIn] = Field(min_length=1)


class AvailableUnitOut(BaseModel):
    id: int
    product_id: int
    identifiers: dict[str, str]


class TransferLineOut(BaseModel):
    id: int
    product_id: int
    product_code: str
    product_name: str
    quantity: int
    units: list[dict[str, str]] = []


class TransferSummaryOut(BaseModel):
    id: int
    date: date_ | None
    from_location_id: int
    from_location_name: str
    to_location_id: int
    to_location_name: str
    note: str | None
    add_time: datetime
    add_by: str | None
    items: int = 0  # productos distintos
    units: int = 0  # unidades movidas
    products: list[str] = []  # «2 × LAPTOP», para la tabla


class TransferOut(TransferSummaryOut):
    lines: list[TransferLineOut]


# ---------- Créditos y ventas ----------
class NamedOut(BaseModel):
    id: int
    name: str
    shortname: str | None = None
    collection_format: str | None = None  # solo convenios: ME / PNP


class InstallmentOut(BaseModel):
    id: int
    num: int
    date: date_
    amount: Decimal
    additional: bool
    closed: bool
    paid_amount: Decimal
    discounted_amount: Decimal = Decimal("0")
    debt: Decimal
    overdue: bool


class PaymentOut(BaseModel):
    id: int
    date: date_
    amount: Decimal
    installment_num: int | None
    method: str | None
    note: str | None
    add_by: str | None


class CreditSummaryOut(BaseModel):
    id: int
    date: date_
    contract: str  # p. ej. "001-018444"
    voucherpack: str | None
    store_name: str
    customer_id: int
    cus_name: str
    cus_idn: str | None
    cus_codmod: str | None
    paymentmethod: str | None
    agreement: str | None
    amount: Decimal
    num_installments: int | None
    installment_amount: Decimal | None
    downpayment: Decimal = Decimal(0)
    paid_amount: Decimal
    discounted_amount: Decimal = Decimal(0)
    debt: Decimal
    overdue_count: int
    status: str  # PENDING | PAID | REFINANCED
    paid: bool = False  # marca «Pagado?» del sistema anterior
    salesman: str | None
    add_time: datetime | None = None
    add_by: str | None = None
    # préstamos personales vigentes del mismo socio (saldo y cuántos)
    ploan_count: int = 0
    ploan_debt: Decimal = Decimal(0)
    ploan_overdue: int = 0  # cuotas vencidas de esos préstamos
    emission: str | None = None  # comprobante electrónico: SIN_EMITIR | PARCIAL | POR_CONFIRMAR | EMITIDO; None = no se controla


class EmissionCount(BaseModel):
    state: str
    count: int
    missing: Decimal  # S/ que falta emitir


class EmissionSummary(BaseModel):
    since: date_ | None  # None = todos los contratos
    states: list[EmissionCount]  # vacío si la emisión electrónica todavía no está instalada


class CustomerLoanBrief(BaseModel):
    id: int
    code: str | None
    status: str | None
    debt: Decimal
    overdue: int
    next_due: date_ | None


class CreditLineOut(BaseModel):
    product_code: str
    description: str | None
    quantity: int | None
    price: Decimal | None
    total: Decimal | None
    refinanced_credit_id: int | None
    units: list[dict[str, str]] = []
    emission: str | None = None  # como en CreditSummaryOut, de este producto
    edocs: list[str] = []  # comprobantes que lo llevan


class CreditNoteIn(BaseModel):
    note: str = Field("", max_length=5000)


class PaymentOptionsIn(BaseModel):
    paymentmethod_id: int
    agreement_id: int
    as_date: date_ | None = None  # fecha de inicio alternativa; None = la del contrato


class CreditOut(CreditSummaryOut):
    paymentmethod_id: int
    agreement_id: int | None
    as_date: date_ | None  # fecha de inicio alternativa
    pending_deletion: "DeletionPendingOut | None" = None
    payment_frequency: str | None
    cus_address: str | None
    cus_phone: str | None
    cus_cellphone: str | None = None
    cus_email: str | None = None
    cus_condition: str | None = None
    cus_appointment_code: str | None = None
    workcenter: str | None
    note: str | None
    add_time: datetime
    add_by: str | None
    refinanced_into: int | None
    refinances: list[int]
    sale_id: int | None
    lines: list[CreditLineOut]
    installments: list[InstallmentOut]
    payments: list[PaymentOut]
    ploans: list[CustomerLoanBrief] = []


class SaleSummaryOut(BaseModel):
    id: int
    date: date_
    voucher_type: str
    voucher: str
    store_name: str
    cus_name: str
    cus_idn: str | None
    paymentmethod: str | None
    total: Decimal
    credit_id: int | None
    add_by: str | None
    number: str = ""
    subtotal: Decimal = Decimal(0)
    charge: Decimal = Decimal(0)
    discount: Decimal = Decimal(0)
    paid_amount: Decimal = Decimal(0)
    salesman: str | None = None
    add_time: datetime | None = None
    edoc_id: int | None = None  # comprobante electrónico de la venta
    edoc_status: str | None = None
    edoc_voided: bool = False  # anulado con nota de crédito o dado de baja
    due_amount: Decimal = Decimal(0)  # factura al crédito: lo que falta cobrar
    due_date: date_ | None = None  # y cuándo vence la cuota más antigua sin cobrar


class SaleInstallmentOut(BaseModel):
    id: int
    num: int
    date: date_
    amount: Decimal
    paid_date: date_ | None
    paid_by: str | None
    paid_method: str | None


class SaleOut(SaleSummaryOut):
    store_id: int
    cus_address: str | None
    note: str | None
    lines: list[CreditLineOut]
    installments: list[SaleInstallmentOut] = []


# ---------- Registro de contrato ----------
class CustomerOut(BaseModel):
    id: int
    name: str  # NOMBRES APELLIDOS
    dni: str | None
    codmod: str | None
    condition: str | None
    agreement_id: int | None
    agreement: str | None
    workcenter: str | None
    address: str | None
    phone: str | None


class RefinanceableOut(BaseModel):
    """Crédito del socio que se puede refinanciar (tiene saldo y no fue refinanciado)."""

    id: int
    contract: str
    agreement: str | None
    date: date_
    amount: Decimal
    debt: Decimal
    description: str  # texto de la línea: "CONTRATO N°001-016870 - CP"
    installment_amount: Decimal | None = None  # su cuota mensual pactada (para «usar la cuota vigente»)
    # Próxima cuota pendiente (la más antigua con saldo): la que suele estar en proceso de descuento
    # y se puede restar del monto a refinanciar.
    next_installment_date: date_ | None = None
    next_installment_debt: Decimal | None = None


class ContractLineIn(BaseModel):
    product_id: int
    quantity: int = Field(gt=0)
    price: Decimal = Field(gt=0, max_digits=9, decimal_places=2)
    description: str | None = Field(None, max_length=128)
    unit_ids: list[int] = []


class RefinanceIn(BaseModel):
    credit_id: int
    amount: Decimal = Field(gt=0, max_digits=9, decimal_places=2)


class InstallmentIn(BaseModel):
    date: date_
    amount: Decimal = Field(gt=0, max_digits=9, decimal_places=2)


class ContractIn(BaseModel):
    store_id: int
    voucherpack_id: int | None = None  # sin elegir: el talonario de contratos vigente
    voucher_series: int = Field(gt=0, lt=1000)
    voucher_num: int = Field(gt=0, lt=1_000_000)
    date: date_
    customer_id: int
    agreement_id: int
    paymentmethod_id: int
    salesman_id: int | None = None
    downpayment: Decimal = Field(Decimal(0), ge=0, max_digits=9, decimal_places=2)
    note: str | None = None
    lines: list[ContractLineIn] = []
    refinance: list[RefinanceIn] = []
    installments: list[InstallmentIn] = Field(min_length=1, max_length=120)


# ---------- Registro de venta con boleta / factura ----------
class SaleLineIn(ContractLineIn):
    issuer_id: int | None = None  # empresa que lo emite, solo si salió de almacenes de varias


class SalePayIn(BaseModel):
    """Cobro de una cuota de una factura al crédito."""

    date: date_
    paymentmethod_id: int


class SaleIn(BaseModel):
    voucher_type: Literal["T", "I"]  # T = boleta, I = factura
    store_id: int
    # Con comprobante electrónico el número lo pone el sistema (uno por cada empresa); si no, va el del talonario
    electronic: bool = False
    voucher_series: int | None = Field(None, gt=0, lt=1000)
    voucher_num: int | None = Field(None, gt=0, lt=10_000_000)
    date: date_
    customer_id: int | None = None
    cus_name: str = Field(min_length=1, max_length=128)
    cus_idn: str = Field("", max_length=11)  # DNI (boleta) o RUC (factura)
    cus_address: str | None = Field(None, max_length=128)
    paymentmethod_id: int = 2  # OFICINA: las ventas al contado se cobran en caja
    salesman_id: int | None = None
    note: str | None = None
    lines: list[SaleLineIn] = Field(min_length=1)
    installments: list[InstallmentIn] = Field([], max_length=60)  # factura al crédito: lo que queda por cobrar; vacío, al contado


class CurrentPacksOut(BaseModel):
    contract: int | None
    ticket: int | None
    invoice: int | None


# ---------- cobranzas ----------
class PendingInstallmentOut(BaseModel):
    id: int  # cuota de crédito; las de préstamo personal van en negativo (-id de ploan_installment)
    kind: str = "credit"  # credit | loan
    credit_id: int
    num: int
    num_installments: int
    additional: bool
    date: date_
    year: int
    month: int
    contract: str
    customer_id: int
    customer: str
    dni: str | None
    codmod: str | None
    store_name: str
    agreement: str | None
    paymentmethod: str | None
    amount: Decimal
    paid_amount: Decimal
    discounted_amount: Decimal
    pending: Decimal
    previous_debt: Decimal  # saldo vencido del mismo crédito en meses anteriores


class PendingSummary(BaseModel):
    count: int
    customers: int
    amount: Decimal
    pending: Decimal


class PendingList(BaseModel):
    data: list[PendingInstallmentOut]
    summary: PendingSummary
    truncated: bool = False


class ProcessItemIn(BaseModel):
    installment_id: int
    payment: Decimal = Field(Decimal("0"), ge=0, max_digits=9, decimal_places=2)
    discount: Decimal = Field(Decimal("0"), ge=0, max_digits=9, decimal_places=2)
    date: date_
    note: str | None = Field(None, max_length=500)
    close: bool = True


class ProcessIn(BaseModel):
    items: list[ProcessItemIn] = Field(min_length=1, max_length=3000)


class ProcessResultOut(BaseModel):
    processed: int
    payments: int
    payment_amount: Decimal
    discount_amount: Decimal
    closed: int
    carried_over: int  # cuotas adicionales creadas con el saldo
    carried_amount: Decimal
    credits_paid: int  # créditos que quedaron cancelados
    loans_paid: int = 0  # préstamos personales que quedaron cancelados
    lines: list["ProcessLineOut"] = []


class ProcessLineOut(BaseModel):
    """Qué pasó con cada cuota procesada (para el reporte final)."""
    installment_id: int
    kind: str = "credit"  # credit | loan (credit_id es entonces el id del préstamo)
    credit_id: int
    contract: str
    customer_id: int
    customer: str
    codmod: str | None
    dni: str | None
    agreement: str | None
    num: int
    additional: bool
    due: date_
    amount: Decimal  # monto de la cuota
    pending_before: Decimal  # lo que faltaba antes de procesar
    payment: Decimal
    discount: Decimal
    shortfall: Decimal  # lo que quedó sin cubrir
    outcome: str  # paid (cerrada sin saldo) | carried (saldo a cuota adicional) | open (queda abierta con saldo)
    carried_to: list["CarriedOut"] = []  # a qué cuotas pasó el faltante (completar la última adicional y/o una nueva)
    credit_paid: bool = False  # el crédito quedó cancelado
    date: date_
    note: str | None


class CarriedOut(BaseModel):
    num: int
    date: date_
    amount: Decimal  # lo que se sumó a esa cuota
    new: bool  # cuota adicional nueva (False: se completó la última adicional)
    total: Decimal  # monto de esa cuota después del arrastre


class ReportSectionIn(BaseModel):
    title: str = Field(max_length=120)
    columns: list[str] = Field(max_length=30)
    money_columns: list[int] = []  # índices de columnas con montos
    rows: list[list[str | float | int | None]] = Field(max_length=20000)
    total_row: list[str | float | int | None] | None = None


class ReportSummaryItemIn(BaseModel):
    label: str = Field(max_length=120)
    value: str | float | int
    money: bool = False


class ProcessReportIn(BaseModel):
    """Reporte final de Procesar pagos, armado por la pantalla; el servidor solo lo pasa a Excel."""
    title: str = Field(max_length=200)
    subtitle: str | None = Field(None, max_length=300)
    summary: list[ReportSummaryItemIn] = Field(max_length=60)
    sections: list[ReportSectionIn] = Field(max_length=20)


# ---------- periodos de pago (planilla de descuento) ----------
class DeductionBatchIn(BaseModel):
    year: int = Field(ge=2017, le=2100)
    month: int = Field(ge=1, le=12)
    agreement_id: int
    paymentmethod_id: int
    include_loans: bool = True  # sumar las cuotas de préstamos personales del mes (como Gnsis 2)


class DeductionBatchOut(BaseModel):
    id: int
    year: int
    month: int
    agreement_id: int
    agreement: str
    agreement_name: str
    paymentmethod_id: int
    paymentmethod: str
    credit_customer_count: int
    credit_amount: Decimal
    loan_customer_count: int
    loan_amount: Decimal
    total_customer_count: int
    total_amount: Decimal
    includes_loan_deductions: bool
    closed: bool
    version: int
    created_at: datetime | None
    updated_at: datetime | None


class DeductionLineOut(BaseModel):
    customer_id: int
    codmod: str | None
    dni: str | None
    customer: str
    credits: list[str]  # contratos con cuota en el mes
    installments: int
    amount: Decimal  # total a descontar (créditos + préstamos)
    loans: list[str] = []  # préstamos personales con cuota en el mes
    credit_amount: Decimal = Decimal("0.00")
    loan_amount: Decimal = Decimal("0.00")


# ---------- importación del reporte de descuentos de la UGEL (REM009) ----------
class UgelImportIn(BaseModel):
    filename: str = Field(max_length=200)
    content: str = Field(max_length=5_000_000)
    paymentmethod_id: int = 1


class UgelLineOut(BaseModel):
    codmod: str
    name: str  # como viene en el archivo (recortado a 31 caracteres)
    amount: Decimal
    customer_id: int | None = None
    customer: str | None = None
    allocated: Decimal = Decimal("0")
    excess: Decimal = Decimal("0")
    status: str  # ok | partial_debt (descontaron menos que lo del mes) | excess | not_found | no_debt


class UgelMissingOut(BaseModel):
    customer_id: int
    customer: str
    codmod: str | None
    agreement: str | None
    pending: Decimal


class UgelImportOut(BaseModel):
    year: int
    month: int
    report_date: date_ | None
    entity: str | None
    discountcode: str | None
    agreements: list[str]
    file_count: int
    file_total: Decimal
    declared_count: int | None
    allocated_total: Decimal
    excess_total: Decimal
    lines: list[UgelLineOut]
    missing: list[UgelMissingOut]  # socios de esos convenios con cuotas del mes que no figuran en el archivo
    rows: list[PendingInstallmentOut]
    suggested: dict[int, Decimal]  # id de cuota -> monto a cobrar


from app.services.deletions import DeletionPendingOut  # noqa: E402

BuyOut.model_rebuild()
CreditOut.model_rebuild()

ProcessResultOut.model_rebuild()
