from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import String, and_, func, literal, or_, select
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from app.store_scope import check_store, scoped, store_scope
from app.database import get_db
from app.excel import plain
from app.models import (
    Agreement, Credit, CreditUnion, Customer, EDoc, Employee, InvUnit, InvUnitIdentifier, Installment, Payment, PaymentMethod, Sale, SaleDetail, SaleInstallment,
    Store, UnitTrackingTemplateLine,
)
from app.schemas import (
    ApiList, ApiResponse, CreditLineOut, CustomerLoanBrief, CreditOut, CreditSummaryOut, EmissionSummary, InstallmentOut, NamedOut, PaymentOut, SaleOut,
    SaleSummaryOut,
)
from app.security import get_current_user
from app.config import get_settings
from app.services import edoc_notes, emission, sale_terms
from app.services.deletions import pending_out
from app.services.credits import (
    credit_aggregates, debt_expr, installment_rows, overdue_exists, sort_aggregates, status_of, with_aggregates,
)

router = APIRouter(tags=["créditos y ventas"])

VOUCHER_TYPES = {"C": "Contrato", "T": "Boleta", "I": "Factura"}


def voucher(series: int | None, num: int | None) -> str:
    return f"{series or 0:03d}-{num or 0:06d}"


# ---------- catálogos ----------
@router.get("/agreements", response_model=ApiList[NamedOut])
def agreements(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    rows = db.scalars(select(Agreement).where(Agreement.active.is_(True)).order_by(Agreement.shortname)).all()
    return ApiList(data=[NamedOut(id=a.id, name=a.name, shortname=a.shortname, collection_format=a.collection_format) for a in rows], total=len(rows))


@router.get("/payment-methods", response_model=ApiList[NamedOut])
def payment_methods(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    rows = db.scalars(select(PaymentMethod).order_by(PaymentMethod.id)).all()
    return ApiList(data=[NamedOut(id=p.id, name=p.name or "", shortname=p.shortname) for p in rows], total=len(rows))


@router.get("/stores", response_model=ApiList[NamedOut])
def stores(all: bool = Query(False, description="Todas las sedes (filtro de Créditos), sin la tienda designada"),
           db: Session = Depends(get_db), _: Employee = Depends(get_current_user), scope: int | None = Depends(store_scope)):
    """Tiendas que puede elegir el usuario: todas, o solo su tienda designada."""
    stmt = select(Store).where(Store.active.is_(True)).order_by(Store.name)
    if scope is not None and not all:
        stmt = stmt.where(Store.id == scope)
    rows = db.scalars(stmt).all()
    return ApiList(data=[NamedOut(id=s.id, name=s.name) for s in rows], total=len(rows))


# ---------- créditos ----------
def _summary(c: Credit, paid, debt, overdue, refinanced_into, discounted=0, emitted=None) -> dict:
    debt = Decimal(debt).quantize(Decimal("0.01"))
    return {
        "id": c.id, "date": c.date, "contract": voucher(c.voucher_series, c.voucher_num),
        "voucherpack": c.voucherpack.shortname if c.voucherpack else None, "store_name": c.store.name,
        "customer_id": c.customer_id, "cus_name": c.cus_name, "cus_idn": c.cus_idn,
        "cus_codmod": c.customer.ca_modularcode if c.customer else None,
        "paymentmethod": c.paymentmethod.name if c.paymentmethod else None,
        "agreement": c.agreement.shortname if c.agreement else None,
        "amount": c.amount, "num_installments": c.num_installments, "installment_amount": c.installment_amount,
        "downpayment": c.downpayment or Decimal(0),
        "paid_amount": Decimal(paid).quantize(Decimal("0.01")),
        "discounted_amount": Decimal(discounted or 0).quantize(Decimal("0.01")), "debt": debt,
        # un crédito refinanciado no está atrasado: su saldo pasó al crédito nuevo
        "overdue_count": 0 if refinanced_into else int(overdue or 0),
        "status": status_of(c.paid, debt, refinanced_into), "paid": bool(c.paid), "salesman": c.salesman,
        "add_time": c.add_time, "add_by": c.add_by, "emission": emitted,
    }


# Listado: tienda, modalidad, convenio, talonario y socio vienen en la MISMA consulta (JOIN). Con selectinload eran
# 5 consultas más por página, y con la BD remota cada una cuesta ~200 ms.
_credit_opts = (
    joinedload(Credit.store), joinedload(Credit.paymentmethod), joinedload(Credit.agreement),
    joinedload(Credit.voucherpack), joinedload(Credit.customer),
)
# Detalle de un solo crédito: todo lo «de uno» viene en la misma consulta (JOIN), no en una consulta aparte cada cosa.
_credit_detail_opts = (
    joinedload(Credit.store), joinedload(Credit.paymentmethod), joinedload(Credit.agreement),
    joinedload(Credit.voucherpack), joinedload(Credit.customer).joinedload(Customer.workcenter),
)

# Columnas por las que se puede ordenar el listado (como las columnas del sistema anterior).
_SORT_COLS = {
    "id": Credit.id, "date": Credit.date, "cus_name": Credit.cus_name, "cus_idn": Credit.cus_idn,
    "contract": Credit.voucher_num, "amount": Credit.amount, "num_installments": Credit.num_installments,
    "installment_amount": Credit.installment_amount, "downpayment": Credit.downpayment, "salesman": Credit.salesman,
    "add_time": Credit.add_time, "add_by": Credit.add_by, "paid": Credit.paid,
}
_SORT_JOINED = {"agreement", "paymentmethod", "store_name", "cus_codmod"}
_SORT_AGG = {"paid_amount", "discounted_amount", "debt"}
SORT_PATTERN = "^-?(" + "|".join([*_SORT_COLS, *_SORT_JOINED, *_SORT_AGG]) + ")$"


@dataclass
class ColumnFilters:
    """Filtros de cada columna de la tabla de créditos (texto: «contiene»; números y fechas: rango)."""
    id: int | None = Query(None, description="ID exacto")
    contract: str | None = Query(None, description="Nº de contrato (contiene)")
    cus_idn: str | None = Query(None, description="DNI (contiene)")
    cus_codmod: str | None = Query(None, description="Código modular (contiene)")
    cus_name: str | None = Query(None, description="Cliente (contiene)")
    salesman: str | None = Query(None, description="Vendedor (contiene)")
    add_by: str | None = Query(None, description="Registrado por (contiene)")
    num_installments_min: int | None = None
    num_installments_max: int | None = None
    installment_amount_min: Decimal | None = None
    installment_amount_max: Decimal | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    downpayment_min: Decimal | None = None
    downpayment_max: Decimal | None = None
    paid_amount_min: Decimal | None = None
    paid_amount_max: Decimal | None = None
    discounted_amount_min: Decimal | None = None
    discounted_amount_max: Decimal | None = None
    debt_min: Decimal | None = None
    debt_max: Decimal | None = None
    add_from: date | None = Query(None, description="Registrado desde")
    add_to: date | None = Query(None, description="Registrado hasta")
    emission: str | None = Query(None, pattern=f"^({'|'.join(emission.STATES)})$", description="Estado del comprobante electrónico")


def _contains(col, value: str, upper: bool = False):
    v = value.strip()
    return col.ilike(f"%{v.upper() if upper else v}%")


def _apply_column_filters(base, f: ColumnFilters, today: date):
    if f.id:
        base = base.where(Credit.id == f.id)
    if f.contract and f.contract.strip():
        # «001-000120», «120» o «000120»: se compara con el número (y la serie si viene)
        txt = f.contract.strip()
        series, _, num = txt.rpartition("-")
        if num.isdigit():
            base = base.where(func.cast(Credit.voucher_num, String).like(f"%{int(num)}%"))
            if series.isdigit():
                base = base.where(Credit.voucher_series == int(series))
        else:
            base = base.where(literal(False))
    if f.cus_idn and f.cus_idn.strip():
        base = base.where(_contains(Credit.cus_idn, f.cus_idn))
    if f.cus_codmod and f.cus_codmod.strip():
        base = base.where(Credit.customer_id.in_(select(Customer.id).where(_contains(Customer.ca_modularcode, f.cus_codmod))))
    if f.cus_name and f.cus_name.strip():
        for word in f.cus_name.split():  # cada palabra, en cualquier orden
            base = base.where(_contains(Credit.cus_name, word, upper=True))
    if f.salesman and f.salesman.strip():
        base = base.where(_contains(Credit.salesman, f.salesman, upper=True))
    if f.add_by and f.add_by.strip():
        base = base.where(_contains(Credit.add_by, f.add_by))
    for col, lo, hi in ((Credit.num_installments, f.num_installments_min, f.num_installments_max),
                        (Credit.installment_amount, f.installment_amount_min, f.installment_amount_max),
                        (Credit.amount, f.amount_min, f.amount_max),
                        (func.coalesce(Credit.downpayment, 0), f.downpayment_min, f.downpayment_max)):
        if lo is not None:
            base = base.where(col >= lo)
        if hi is not None:
            base = base.where(col <= hi)
    if f.add_from:
        base = base.where(Credit.add_time >= datetime.combine(f.add_from, time.min))
    if f.add_to:
        base = base.where(Credit.add_time < datetime.combine(f.add_to + timedelta(days=1), time.min))
    if f.emission:
        base, state, _due, _covered = emission.join_state(base)
        # Los mismos contratos que cuentan los contadores
        base = base.where(state == f.emission, emission.controlled()) if state is not None else base.where(literal(False))
    agg = [(k, lo, hi) for k, lo, hi in (("paid", f.paid_amount_min, f.paid_amount_max),
                                         ("disc", f.discounted_amount_min, f.discounted_amount_max),
                                         ("debt", f.debt_min, f.debt_max)) if lo is not None or hi is not None]
    if agg:
        # Pagos, descuentos y deuda son totales: se filtran con las subconsultas de totales por crédito.
        inst, paid_q, _refin = credit_aggregates(today)
        base = base.outerjoin(inst, inst.c.cid == Credit.id).outerjoin(paid_q, paid_q.c.cid == Credit.id)
        exprs = {"paid": func.coalesce(paid_q.c.paid, 0), "disc": func.coalesce(inst.c.disc, 0), "debt": debt_expr(inst, paid_q)}
        for k, lo, hi in agg:
            if lo is not None:
                base = base.where(exprs[k] >= lo)
            if hi is not None:
                base = base.where(exprs[k] <= hi)
    return base


def _credit_filters(db: Session, today: date, q, store_id, agreement_id, paymentmethod_id, customer_id, state,
                    date_from, date_to, paid):
    base = select(Credit).where(Credit.deleted.is_not(True))
    if q:
        like = f"%{q.strip()}%"
        conds = [Credit.cus_name.ilike(like), Credit.cus_idn.ilike(like),
                 Credit.customer_id.in_(select(Customer.id).where(Customer.ca_modularcode.ilike(like)))]
        digits = q.strip().split("-")[-1]
        if digits.isdigit():
            conds.append(Credit.voucher_num == int(digits))
            conds.append(Credit.id == int(digits))
        base = base.where(or_(*conds))
    for col, val in ((Credit.store_id, store_id), (Credit.agreement_id, agreement_id),
                     (Credit.paymentmethod_id, paymentmethod_id), (Credit.customer_id, customer_id)):
        if val:
            base = base.where(col == val)
    if date_from:
        base = base.where(Credit.date >= date_from)
    if date_to:
        base = base.where(Credit.date <= date_to)
    if paid is not None:
        base = base.where(Credit.paid.is_(True) if paid else Credit.paid.is_not(True))

    refinanced = select(CreditUnion.id).where(CreditUnion.origin_id == Credit.id).exists()
    if state == "PAID":
        base = base.where(Credit.paid.is_(True))
    elif state == "PENDING":
        base = base.where(Credit.paid.is_not(True), ~refinanced)
    elif state == "OVERDUE":
        base = base.where(Credit.paid.is_not(True), ~refinanced, overdue_exists(Credit.id, today))
    return base


def _ordered_ids(db: Session, base, sort: str | None, today: date, offset: int | None = None, limit: int | None = None,
                 with_total: bool = False):
    """Ids del listado en el orden pedido. Sin ``sort``: los más recientes primero.
    with_total: devuelve (ids, total, socios) contando en la misma consulta (COUNT(*) OVER ()), sin otra ida a la BD;
    los socios de la página sirven para pedir sus préstamos en paralelo."""
    desc = bool(sort and sort.startswith("-"))
    key = (sort or "").lstrip("-")
    stmt = base.with_only_columns(Credit.id)
    if key in _SORT_COLS:
        col = _SORT_COLS[key]
    elif key == "agreement":
        stmt = stmt.outerjoin(Agreement, Agreement.id == Credit.agreement_id); col = Agreement.shortname
    elif key == "paymentmethod":
        stmt = stmt.join(PaymentMethod, PaymentMethod.id == Credit.paymentmethod_id); col = PaymentMethod.name
    elif key == "store_name":
        stmt = stmt.join(Store, Store.id == Credit.store_id); col = Store.name
    elif key == "cus_codmod":
        stmt = stmt.join(Customer, Customer.id == Credit.customer_id); col = Customer.ca_modularcode
    elif key in _SORT_AGG:
        # solo las sumas que hacen falta para este orden (ver sort_aggregates)
        paid_q, disc_q = sort_aggregates()
        paid = func.coalesce(paid_q.c.paid, 0)
        disc = func.coalesce(disc_q.c.disc, 0)
        if key in ("paid_amount", "debt"):
            stmt = stmt.outerjoin(paid_q, paid_q.c.cid == Credit.id)
        if key in ("discounted_amount", "debt"):
            stmt = stmt.outerjoin(disc_q, disc_q.c.cid == Credit.id)
        col = {"paid_amount": paid, "discounted_amount": disc,
               "debt": Credit.amount - func.coalesce(Credit.downpayment, 0) - paid - disc}[key]
    else:
        stmt = stmt.order_by(Credit.date.desc(), Credit.id.desc())
        col = None
    if col is not None:
        stmt = stmt.order_by(col.desc() if desc else col.asc(), Credit.id.desc() if desc else Credit.id.asc())
    if offset is not None:
        stmt = stmt.offset(offset).limit(limit)
    if not with_total:
        return list(db.scalars(stmt))
    rows = db.execute(stmt.add_columns(func.count().over().label("total"), Credit.customer_id)).all()
    if rows:
        return [r[0] for r in rows], rows[0][1], [r[2] for r in rows]
    # página vacía (p. ej. más allá del final): hace falta contar aparte
    total = db.scalar(select(func.count()).select_from(base.with_only_columns(Credit.id).subquery())) or 0
    return [], total, []


def _state_col(state):
    return (literal(None) if state is None else state).label("emission")


def _summaries(db: Session, ids: list[int], today: date, loans_for: list[int] | None = None) -> list[dict]:
    """loans_for: socios de la página, ya conocidos → sus préstamos se piden a la vez (otra conexión) que los créditos."""
    if not ids:
        return []
    pending = None
    if loans_for is not None and db.get_bind().dialect.name == "mysql":
        from concurrent.futures import ThreadPoolExecutor

        from app.database import SessionLocal
        from app.services.ploan_collect import customer_loans

        def fetch():
            with SessionLocal() as other:
                return customer_loans(other, loans_for, today)

        pool = ThreadPoolExecutor(max_workers=1)
        pending = pool.submit(fetch)
        pool.shutdown(wait=False)
    stmt, (inst, _p, _r) = with_aggregates(select(Credit).where(Credit.id.in_(ids)), Credit.id, today, ids)
    stmt, state, _due, _covered = emission.join_state(stmt, ids)
    stmt = stmt.add_columns(func.coalesce(inst.c.disc, 0).label("discounted"), _state_col(state))
    by_id = {r[0].id: _summary(*r) for r in db.execute(stmt.options(*_credit_opts)).unique().all()}
    _add_loans(db, list(by_id.values()), today, pending.result() if pending else None)
    return [by_id[i] for i in ids if i in by_id]


def _add_loans(db: Session, rows: list[dict], today: date, loans: dict[int, list[dict]] | None = None) -> dict[int, list[dict]]:
    """Suma a cada fila los préstamos personales con saldo del mismo socio (loans: ya pedidos aparte)."""
    from app.services.ploan_collect import customer_loans
    if loans is None:
        loans = customer_loans(db, [r["customer_id"] for r in rows], today)
    for r in rows:
        own = loans.get(r["customer_id"], [])
        r["ploan_count"], r["ploan_debt"] = len(own), sum((x["debt"] for x in own), Decimal(0))
        r["ploan_overdue"] = sum(x["overdue"] for x in own)
    return loans


@router.get("/credits", response_model=ApiList[CreditSummaryOut])
def list_credits(
    q: str | None = Query(None, description="Cliente, DNI, código modular, Nº de contrato o ID"),
    store_id: int | None = None,
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    customer_id: int | None = None,
    state: str | None = Query(None, pattern="^(PENDING|PAID|OVERDUE)$"),
    paid: bool | None = Query(None, description="Marca «Pagado?» del crédito"),
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str | None = Query(None, pattern=SORT_PATTERN, description="Columna; con «-» delante, descendente"),
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=250),
    cols: ColumnFilters = Depends(),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    # Créditos > Créditos muestra todas las sedes, aunque el usuario trabaje en una tienda
    today = date.today()
    base = _credit_filters(db, today, q, store_id, agreement_id, paymentmethod_id, customer_id, state, date_from, date_to, paid)
    base = _apply_column_filters(base, cols, today)
    ids, total, customers = _ordered_ids(db, base, sort, today, (page - 1) * take, take, with_total=True)
    return ApiList(data=[CreditSummaryOut(**r) for r in _summaries(db, ids, today, customers)], total=total)


_EXPORT_COLS = [
    ("ID", "id", 8), ("Tienda", "store_name", 22), ("Contrato", "contract", 12), ("DNI", "cus_idn", 11),
    ("CODMOD", "cus_codmod", 12), ("Cliente", "cus_name", 38), ("Mod. pago", "paymentmethod", 12),
    ("Convenio", "agreement", 12), ("Nº cuotas", "num_installments", 9), ("Cuota", "installment_amount", 11),
    ("Monto", "amount", 12), ("Pago inicial", "downpayment", 11), ("Pagos", "paid_amount", 12),
    ("Descuentos", "discounted_amount", 11), ("Deuda", "debt", 12), ("Préstamos", "ploan_debt", 12), ("Fecha", "date", 11), ("Pagado?", "paid", 9), ("Comprobante", "emission", 14),
    ("Vendedor", "salesman", 28), ("Registro", "add_time", 17), ("Registrado por", "add_by", 24),
]


@router.get("/credits/export.xlsx")
def export_credits(
    q: str | None = None,
    store_id: int | None = None,
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    state: str | None = Query(None, pattern="^(PENDING|PAID|OVERDUE)$"),
    paid: bool | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str | None = Query(None, pattern=SORT_PATTERN),
    cols: ColumnFilters = Depends(),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Exportar a Excel: todos los créditos que cumplen los filtros (de todas las sedes), en el orden de la tabla."""
    from io import BytesIO

    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    today = date.today()
    base = _credit_filters(db, today, q, store_id, agreement_id, paymentmethod_id, None, state, date_from, date_to, paid)
    base = _apply_column_filters(base, cols, today)
    ids = _ordered_ids(db, base, sort, today)
    # Libro en modo «solo escritura»: mucho más rápido con decenas de miles de filas.
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Créditos")
    money_cols = {"installment_amount", "amount", "downpayment", "paid_amount", "discounted_amount", "debt", "ploan_debt"}
    formats = ["#,##0.00" if k in money_cols else "dd/mm/yyyy" if k == "date" else "dd/mm/yyyy hh:mm" if k == "add_time" else None
               for _h, k, _w in _EXPORT_COLS]
    for idx, (_h, _k, width) in enumerate(_EXPORT_COLS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_EXPORT_COLS))}{len(ids) + 1}"
    head = []
    for h, _k, _w in _EXPORT_COLS:
        cell = WriteOnlyCell(ws, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="08703D")
        head.append(cell)
    ws.append(head)

    # Una sola consulta con los totales de todos los créditos filtrados (sin lista de ids: es más rápido así).
    agg_stmt, (inst, _p, _r) = with_aggregates(base, Credit.id, today)
    if cols.emission:  # el filtro ya deja un solo estado (y ya unió esas tablas)
        state = literal(cols.emission)
    else:
        agg_stmt, state, _due, _covered = emission.join_state(agg_stmt)
    agg_stmt = agg_stmt.add_columns(func.coalesce(inst.c.disc, 0).label("discounted"), _state_col(state))
    # joinedload: con miles de créditos, selectinload haría cientos de consultas IN (lento por la red).
    joined = (joinedload(Credit.store), joinedload(Credit.paymentmethod), joinedload(Credit.agreement),
              joinedload(Credit.voucherpack), joinedload(Credit.customer))
    by_id = {r[0].id: _summary(*r) for r in db.execute(agg_stmt.options(*joined)).unique().all()}
    _add_loans(db, list(by_id.values()), today)  # saldo de préstamos personales del socio
    for r in (by_id[i] for i in ids if i in by_id):
        row = []
        for (_h, key, _w), fmt in zip(_EXPORT_COLS, formats):
            v = r[key]
            if key == "paid":
                v = "SÍ" if v else "NO"
            elif key == "emission":
                v = emission.LABELS.get(v)
            elif key == "ploan_debt" and not r["ploan_count"]:
                v = None  # sin préstamo: celda vacía
            elif isinstance(v, Decimal):
                v = float(v)
            elif key == "add_time" and v is not None:
                v = v.replace(tzinfo=None)
            if fmt and v is not None:
                cell = WriteOnlyCell(ws, value=v)
                cell.number_format = fmt
                v = cell
            row.append(v)
        ws.append(plain(ws, row))
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    name = f"creditos-{today.isoformat()}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _unit_labels(db: Session, line_ids: list[int]) -> dict[int, list[dict[str, str]]]:
    if not line_ids:
        return {}
    # Una sola consulta: unidades vendidas con sus identificadores (IMEI, serie…) y el nombre de cada campo.
    rows = db.execute(
        select(InvUnit.id, InvUnit.sales_order_line_id, InvUnitIdentifier.template_line_id,
               UnitTrackingTemplateLine.field_label, InvUnitIdentifier.value)
        .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnit.id, isouter=True)
        .join(UnitTrackingTemplateLine, UnitTrackingTemplateLine.id == InvUnitIdentifier.template_line_id, isouter=True)
        .where(InvUnit.sales_order_line_id.in_(line_ids))
        .order_by(InvUnit.id, InvUnitIdentifier.id)
    ).all()
    by_unit: dict[int, tuple[int, dict[str, str]]] = {}
    for uid, line_id, tl_id, label, value in rows:
        fields = by_unit.setdefault(uid, (line_id, {}))[1]
        if tl_id is not None:
            fields[label or str(tl_id)] = value
    out: dict[int, list[dict[str, str]]] = {}
    for line_id, fields in by_unit.values():
        out.setdefault(line_id, []).append(fields)
    return out


def _lines(db: Session, sale: Sale | None, tags: dict[int, dict] | None = None) -> list[CreditLineOut]:
    if sale is None:
        return []
    units = _unit_labels(db, [l.id for l in sale.lines])
    return [CreditLineOut(product_code=l.product.code, description=l.description or l.product.name, quantity=l.quantity,
                          price=l.price, total=l.total, refinanced_credit_id=l.credit_id, units=units.get(l.id, []),
                          **({"emission": t["state"], "edocs": t["docs"]} if (t := (tags or {}).get(l.id)) else {}))
            for l in sale.lines]


@router.get("/credits/emission", response_model=ApiResponse[EmissionSummary])
def emission_summary(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    """Control de emisión: cuántos contratos tienen su comprobante y cuántos faltan, de todas las sedes."""
    return ApiResponse(data=EmissionSummary(since=get_settings().edoc_control_from, states=emission.summary(db)))


@router.get("/credits/{credit_id}", response_model=ApiResponse[CreditOut])
def get_credit(credit_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    today = date.today()
    stmt, (inst_agg, _p, _r) = with_aggregates(select(Credit).where(Credit.id == credit_id, Credit.deleted.is_not(True)), Credit.id, today, [credit_id])
    stmt, state, _due, _covered = emission.join_state(stmt, [credit_id])
    stmt = stmt.add_columns(func.coalesce(inst_agg.c.disc, 0).label("discounted"), _state_col(state))
    row = db.execute(stmt.options(*_credit_detail_opts)).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Crédito no encontrado")
    c = row[0]  # de cualquier sede: el listado de créditos las muestra todas
    summary = _summary(*row)
    loans = _add_loans(db, [summary], today).get(c.customer_id, [])
    sale = db.scalars(select(Sale).where(Sale.credit_id == c.id, Sale.deleted.is_(False))
                      .options(joinedload(Sale.lines).joinedload(SaleDetail.product)).order_by(Sale.id).limit(1)).unique().first()
    insts = installment_rows(db, c.id, today)
    inst_num = {i["id"]: i["num"] for i in insts}
    pays = db.scalars(select(Payment).where(Payment.credit_id == c.id, Payment.deleted.is_not(True))
                      .options(joinedload(Payment.paymentmethod)).order_by(Payment.date, Payment.id)).all()
    wc = c.customer.workcenter if c.customer else None
    return ApiResponse(data=CreditOut(
        **summary, paymentmethod_id=c.paymentmethod_id, agreement_id=c.agreement_id, as_date=c.as_date,
        payment_frequency=c.payment_frequency, cus_address=c.cus_address,
        cus_phone=(c.customer.phonemobile or c.customer.phone) if c.customer else None,
        cus_cellphone=c.customer.phonemobile if c.customer else None,
        cus_email=c.customer.email if c.customer else None,
        cus_condition=c.customer.ca_conditioncode if c.customer else None,
        cus_appointment_code=c.customer.ca_appointmentcode if c.customer else None,
        workcenter=wc.name if wc else None, note=c.note,
        refinanced_into=row.refinanced_into, pending_deletion=pending_out(db, "credit", c.id),
        refinances=list(db.scalars(select(CreditUnion.origin_id).where(CreditUnion.target_id == c.id))),
        sale_id=sale.id if sale else None, lines=_lines(db, sale, emission.by_line(db, sale) if sale and row.emission else None),
        installments=[InstallmentOut(**{**i, "overdue": i["overdue"] and not row.refinanced_into})
                      for i in insts],
        payments=[PaymentOut(id=p.id, date=p.date, amount=p.amount, installment_num=inst_num.get(p.installment_id),
                             method=p.paymentmethod.name if p.paymentmethod else None, note=p.note, add_by=p.add_by)
                  for p in pays],
        ploans=[CustomerLoanBrief(**x) for x in loans],
    ))


# ---------- ventas ----------
def _sale_summary(s: Sale, paid=None, salesman: str | None = None) -> dict:
    return {
        "id": s.id, "date": s.date, "voucher_type": s.voucher_type,
        "voucher": f"{VOUCHER_TYPES.get(s.voucher_type, s.voucher_type)} {voucher(s.voucher_series, s.voucher_num)}",
        "number": voucher(s.voucher_series, s.voucher_num),
        "store_name": s.store.name, "cus_name": s.cus_name, "cus_idn": s.cus_idn,
        "paymentmethod": s.paymentmethod.name if s.paymentmethod else None, "total": s.total,
        "subtotal": s.subtotal, "charge": s.charge or Decimal(0), "discount": s.discount or Decimal(0),
        "paid_amount": Decimal(paid or 0).quantize(Decimal("0.01")),
        "credit_id": s.credit_id, "salesman": salesman, "add_time": s.add_time, "add_by": s.add_by,
    }


def _sale_paid():
    """Total cobrado por venta (pagos no anulados)."""
    return (select(Payment.sale_id.label("sid"), func.sum(Payment.amount).label("paid"))
            .where(Payment.sale_id.is_not(None), Payment.deleted.is_not(True)).group_by(Payment.sale_id).subquery())


_Salesman = aliased(Employee)
_SALE_SORT_COLS = {
    "id": Sale.id, "date": Sale.date, "voucher_type": Sale.voucher_type, "number": Sale.voucher_num,
    "cus_idn": Sale.cus_idn, "cus_name": Sale.cus_name, "subtotal": Sale.subtotal, "charge": Sale.charge,
    "discount": Sale.discount, "total": Sale.total, "credit_id": Sale.credit_id, "add_time": Sale.add_time,
    "add_by": Sale.add_by,
}
SALE_SORT_PATTERN = "^-?(" + "|".join([*_SALE_SORT_COLS, "store_name", "paymentmethod", "salesman", "paid_amount"]) + ")$"


@dataclass
class SaleColumnFilters:
    """Filtros de cada columna de la tabla de ventas (texto: «contiene»; números y fechas: rango)."""
    id: int | None = Query(None, description="ID exacto")
    number: str | None = Query(None, description="Nº de comprobante (contiene)")
    cus_idn: str | None = Query(None, description="DNI/RUC (contiene)")
    cus_name: str | None = Query(None, description="Cliente (contiene)")
    paymentmethod_id: int | None = None
    salesman_id: int | None = None
    credit_id: int | None = Query(None, description="Crédito (ID exacto)")
    add_by: str | None = Query(None, description="Registrado por (contiene)")
    subtotal_min: Decimal | None = None
    subtotal_max: Decimal | None = None
    charge_min: Decimal | None = None
    charge_max: Decimal | None = None
    discount_min: Decimal | None = None
    discount_max: Decimal | None = None
    total_min: Decimal | None = None
    total_max: Decimal | None = None
    paid_amount_min: Decimal | None = None
    paid_amount_max: Decimal | None = None
    add_from: date | None = Query(None, description="Registrado desde")
    add_to: date | None = Query(None, description="Registrado hasta")
    due: str | None = Query(None, pattern="^(PENDIENTE|VENCIDA)$", description="Facturas al crédito por cobrar, o con una cuota vencida")


NO_NUMBER = voucher(None, None)


def tables_ready() -> bool:
    from app.routers.edocs import tables_ready as ready  # se importa aquí para no cargar ese módulo antes de tiempo
    return ready()


def _edoc_match(term: str):
    """Ventas cuyo comprobante electrónico es «B001-123», «123»…; None si no parece un número o no hay emisión."""
    series, _, num = term.strip().upper().rpartition("-")
    if not (num.isdigit() and len(num) < 9) or not tables_ready():
        return None
    cond = [EDoc.environment == "PRODUCCION", EDoc.kind.in_(("01", "03")), EDoc.number == int(num)] + ([EDoc.series == series] if series else [])
    return Sale.id.in_(select(EDoc.sale_id).where(*cond))


def _sale_filters(q, store_id, voucher_type, date_from, date_to, f: SaleColumnFilters):
    stmt = select(Sale).where(Sale.deleted.is_(False))
    if q:
        like = f"%{q.strip()}%"
        conds = [Sale.cus_name.ilike(like), Sale.cus_idn.ilike(like)]
        digits = q.strip().split("-")[-1]
        if digits.isdigit():
            conds.append(Sale.voucher_num == int(digits))
            conds.append(Sale.id == int(digits))
        if (match := _edoc_match(q)) is not None:
            conds.append(match)
        stmt = stmt.where(or_(*conds))
    for col, val in ((Sale.store_id, store_id), (Sale.id, f.id), (Sale.paymentmethod_id, f.paymentmethod_id),
                     (Sale.salesman_id, f.salesman_id), (Sale.credit_id, f.credit_id)):
        if val:
            stmt = stmt.where(col == val)
    if voucher_type:
        stmt = stmt.where(Sale.voucher_type.in_(list(voucher_type)))
    if date_from:
        stmt = stmt.where(Sale.date >= date_from)
    if date_to:
        stmt = stmt.where(Sale.date <= date_to)
    if f.number and f.number.strip():
        # «001-000120», «120» o «000120»: se compara con el número (y la serie si viene)
        series, _, num = f.number.strip().rpartition("-")
        if num.isdigit():
            paper = func.cast(Sale.voucher_num, String).like(f"%{int(num)}%")
            if series:
                paper = and_(paper, Sale.voucher_series == int(series)) if series.isdigit() else literal(False)
            match = _edoc_match(f.number)
            stmt = stmt.where(paper if match is None else or_(paper, match))
        else:
            stmt = stmt.where(literal(False))
    if f.cus_idn and f.cus_idn.strip():
        stmt = stmt.where(_contains(Sale.cus_idn, f.cus_idn))
    if f.cus_name and f.cus_name.strip():
        for word in f.cus_name.split():  # cada palabra, en cualquier orden
            stmt = stmt.where(_contains(Sale.cus_name, word, upper=True))
    if f.add_by and f.add_by.strip():
        stmt = stmt.where(_contains(Sale.add_by, f.add_by))
    for col, lo, hi in ((Sale.subtotal, f.subtotal_min, f.subtotal_max),
                        (func.coalesce(Sale.charge, 0), f.charge_min, f.charge_max),
                        (func.coalesce(Sale.discount, 0), f.discount_min, f.discount_max),
                        (Sale.total, f.total_min, f.total_max)):
        if lo is not None:
            stmt = stmt.where(col >= lo)
        if hi is not None:
            stmt = stmt.where(col <= hi)
    if f.add_from:
        stmt = stmt.where(Sale.add_time >= datetime.combine(f.add_from, time.min))
    if f.add_to:
        stmt = stmt.where(Sale.add_time < datetime.combine(f.add_to + timedelta(days=1), time.min))
    if f.due:
        if sale_terms.ready():
            S = SaleInstallment
            late = [S.date < date.today()] if f.due == "VENCIDA" else []
            stmt = stmt.where(Sale.id.in_(select(S.sale_id).where(S.payment_id.is_(None), *late)))
        else:
            stmt = stmt.where(literal(False))
    if f.paid_amount_min is not None or f.paid_amount_max is not None:
        paid = _sale_paid()
        stmt = stmt.outerjoin(paid, paid.c.sid == Sale.id)
        expr = func.coalesce(paid.c.paid, 0)
        if f.paid_amount_min is not None:
            stmt = stmt.where(expr >= f.paid_amount_min)
        if f.paid_amount_max is not None:
            stmt = stmt.where(expr <= f.paid_amount_max)
    return stmt


def _sale_ids(db: Session, base, sort: str | None, offset: int | None = None, limit: int | None = None,
              with_total: bool = False):
    """Ids del listado en el orden pedido. Sin ``sort``: las más recientes primero.
    with_total: devuelve (ids, total) contando en la misma consulta (COUNT(*) OVER ())."""
    desc = bool(sort and sort.startswith("-"))
    key = (sort or "").lstrip("-")
    stmt = base.with_only_columns(Sale.id)
    col = None
    if key in _SALE_SORT_COLS:
        col = _SALE_SORT_COLS[key]
    elif key == "store_name":
        stmt = stmt.join(Store, Store.id == Sale.store_id); col = Store.name
    elif key == "paymentmethod":
        stmt = stmt.outerjoin(PaymentMethod, PaymentMethod.id == Sale.paymentmethod_id); col = PaymentMethod.name
    elif key == "salesman":
        stmt = stmt.outerjoin(_Salesman, _Salesman.id == Sale.salesman_id); col = _Salesman.fullname_db
    elif key == "paid_amount":
        paid = _sale_paid()
        stmt = stmt.outerjoin(paid, paid.c.sid == Sale.id); col = func.coalesce(paid.c.paid, 0)
    if col is None:
        stmt = stmt.order_by(Sale.date.desc(), Sale.id.desc())
    else:
        stmt = stmt.order_by(col.desc() if desc else col.asc(), Sale.id.desc() if desc else Sale.id.asc())
    if offset is not None:
        stmt = stmt.offset(offset).limit(limit)
    if not with_total:
        return list(db.scalars(stmt))
    rows = db.execute(stmt.add_columns(func.count().over())).all()
    if rows:
        return [r[0] for r in rows], rows[0][1]
    return [], db.scalar(select(func.count()).select_from(base.with_only_columns(Sale.id).subquery())) or 0


EDOC_ATTENTION = ["ERROR", "RECHAZADO", "PENDIENTE", "ENVIANDO", "OBSERVADO", "ACEPTADO"]


def _sale_rows(db: Session, stmt, joined: bool = False) -> dict[int, dict]:
    """Resumen de las ventas de ``stmt`` con lo cobrado y el vendedor, por id."""
    paid = _sale_paid()
    stmt = (stmt.outerjoin(paid, paid.c.sid == Sale.id).outerjoin(_Salesman, _Salesman.id == Sale.salesman_id)
            .add_columns(paid.c.paid, _Salesman))
    load = joinedload if joined else selectinload
    rows = db.execute(stmt.options(load(Sale.store), load(Sale.paymentmethod)))
    if joined:
        rows = rows.unique()
    out = {s.id: _sale_summary(s, p, e.fullname if e else None) for s, p, e in rows.all()}
    # Sin número de talonario = venta con comprobante electrónico: se muestra el de cada empresa (el último, si uno fue rechazado)
    electronic = [i for i, r in out.items() if r["number"] == NO_NUMBER and r["voucher_type"] != "C"]
    if electronic and tables_ready():
        docs: dict[int, dict] = {}
        for d in db.execute(select(EDoc.id, EDoc.sale_id, EDoc.issuer_id, EDoc.series, EDoc.number, EDoc.status, edoc_notes.not_voided().label("standing"))
                            .where(EDoc.sale_id.in_(electronic), EDoc.environment == "PRODUCCION", EDoc.kind.in_(("01", "03"))).order_by(EDoc.id)):
            docs.setdefault(d.sale_id, {})[d.issuer_id] = d
        for sale_id, by_issuer in docs.items():
            r, own = out[sale_id], sorted(by_issuer.values(), key=lambda d: d.id)
            label = " y ".join(f"{d.series}-{d.number:06d}" for d in own)
            worst = min(own, key=lambda d: EDOC_ATTENTION.index(d.status))  # el que necesita atención, si hay alguno
            r.update(number=label, voucher=f"{VOUCHER_TYPES[r['voucher_type']]} {label}", edoc_id=worst.id, edoc_status=worst.status, edoc_voided=not all(d.standing for d in own))
    for sale_id, (left, day) in sale_terms.due(db, [i for i, r in out.items() if r["voucher_type"] == "I"]).items():
        out[sale_id].update(due_amount=left, due_date=day)
    return out


@router.get("/sales", response_model=ApiList[SaleSummaryOut])
def list_sales(
    q: str | None = Query(None, description="Cliente, DNI/RUC, Nº de comprobante o ID"),
    store_id: int | None = None,
    voucher_type: str | None = Query(None, pattern="^(C|T|I|TI)$",
                                     description="C contrato, T boleta, I factura, TI boletas y facturas (como «Ventas» del sistema anterior)"),
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str | None = Query(None, pattern=SALE_SORT_PATTERN, description="Columna; con «-» delante, descendente"),
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=250),
    cols: SaleColumnFilters = Depends(),
    scope: int | None = Depends(store_scope),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    store_id = scoped(store_id, scope)  # tienda designada del usuario
    base = _sale_filters(q, store_id, voucher_type, date_from, date_to, cols)
    ids, total = _sale_ids(db, base, sort, (page - 1) * take, take, with_total=True)  # 2 consultas en total (eran 5)
    by_id = _sale_rows(db, select(Sale).where(Sale.id.in_(ids)), joined=True) if ids else {}
    return ApiList(data=[SaleSummaryOut(**by_id[i]) for i in ids if i in by_id], total=total)


_SALE_EXPORT_COLS = [
    ("ID", "id", 8), ("Fecha", "date", 11), ("Tipo", "voucher_type", 10), ("Comprobante", "number", 12),
    ("DNI/RUC", "cus_idn", 12), ("Cliente", "cus_name", 38), ("Tienda", "store_name", 22),
    ("Forma de pago", "paymentmethod", 14), ("Subtotal", "subtotal", 11), ("Recargo", "charge", 10),
    ("Descuento", "discount", 10), ("Total", "total", 12), ("Cobrado", "paid_amount", 12), ("Por cobrar", "due_amount", 12), ("Crédito", "credit_id", 9),
    ("Vendedor", "salesman", 28), ("Registro", "add_time", 17), ("Registrado por", "add_by", 24),
]


@router.get("/sales/export.xlsx")
def export_sales(
    q: str | None = None,
    store_id: int | None = None,
    voucher_type: str | None = Query(None, pattern="^(C|T|I|TI)$"),
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str | None = Query(None, pattern=SALE_SORT_PATTERN),
    cols: SaleColumnFilters = Depends(),
    scope: int | None = Depends(store_scope),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Exportar a Excel: todas las ventas que cumplen los filtros, en el orden de la tabla."""
    store_id = scoped(store_id, scope)  # tienda designada del usuario
    from io import BytesIO

    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    base = _sale_filters(q, store_id, voucher_type, date_from, date_to, cols)
    ids = _sale_ids(db, base, sort)
    by_id = _sale_rows(db, base, joined=True)
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Ventas")
    money_cols = {"subtotal", "charge", "discount", "total", "paid_amount", "due_amount"}
    formats = ["#,##0.00" if k in money_cols else "dd/mm/yyyy" if k == "date" else "dd/mm/yyyy hh:mm" if k == "add_time" else None
               for _h, k, _w in _SALE_EXPORT_COLS]
    for idx, (_h, _k, width) in enumerate(_SALE_EXPORT_COLS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_SALE_EXPORT_COLS))}{len(ids) + 1}"
    head = []
    for h, _k, _w in _SALE_EXPORT_COLS:
        cell = WriteOnlyCell(ws, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="08703D")
        head.append(cell)
    ws.append(head)
    for r in (by_id[i] for i in ids if i in by_id):
        row = []
        for (_h, key, _w), fmt in zip(_SALE_EXPORT_COLS, formats):
            v = r.get(key)
            if key == "voucher_type":
                v = VOUCHER_TYPES.get(v, v)
            elif isinstance(v, Decimal):
                v = float(v)
            elif key == "add_time" and v is not None:
                v = v.replace(tzinfo=None)
            if fmt and v is not None:
                cell = WriteOnlyCell(ws, value=v)
                cell.number_format = fmt
                v = cell
            row.append(v)
        ws.append(plain(ws, row))
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    name = f"ventas-{date.today().isoformat()}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/sales/{sale_id}", response_model=ApiResponse[SaleOut])
def get_sale(sale_id: int, scope: int | None = Depends(store_scope),
    db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    s = db.scalar(select(Sale).where(Sale.id == sale_id, Sale.deleted.is_(False))
                  .options(selectinload(Sale.lines).selectinload(SaleDetail.product)))
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Venta no encontrada")
    check_store(s.store_id, scope, "venta")
    summary = _sale_rows(db, select(Sale).where(Sale.id == sale_id))[sale_id]
    return ApiResponse(data=SaleOut(**summary, store_id=s.store_id, cus_address=s.cus_address, note=s.note, lines=_lines(db, s), installments=sale_terms.detail(db, s.id)))
