import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import String, func, literal, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import get_settings
from app.database import get_db
from app.excel import plain
from app.models import (
    Buy, BuyDetail, Currency, Employee, InvUnit, InvUnitHistory, InvUnitIdentifier, OrgLocation, Product, Stock, Supplier,
    UnitTrackingTemplateLine,
)
from app.schemas import (
    ApiList, ApiResponse, BuyIn, BuyLineOut, BuyOut, BuyReverseIn, BuySummaryOut, UnitOut,
)
from app.security import get_current_user
from app.permissions import UI
from app.realtime import realtime
from app.services.deletions import DeletionRequestOut, create_request, pending_out, to_out as deletion_out
from app.services.inventory import line_amounts, money, stock_in, stock_out_for_reversal

router = APIRouter(prefix="/buys", tags=["compras"])
settings = get_settings()
IGV = Decimal(str(settings.tax_igv))


# ---------------------------------------------------------------------------
# Lectura
# ---------------------------------------------------------------------------
VOUCHER_TYPES = {"I": "Factura", "T": "Boleta"}
STATE_LABELS = {"POSTED": "Registrada", "REVERSED": "Anulada", "REVERSAL": "Anulación"}


def _state(b: Buy) -> str:
    return "REVERSAL" if b.type == "REVERSAL" else b.status


def _tax_mode(b: Buy) -> str:
    return "FREE" if b.tax_free else "TAXED" if b.buypricetaxed else "UNTAXED"


def _summary(b: Buy) -> dict:
    return {
        "id": b.id, "type": b.type, "status": b.status, "state": _state(b), "date": b.date,
        "location_id": b.location_id, "location_name": b.location.name,
        "supplier_id": b.supplier_id, "supplier_name": b.supplier.name, "supplier_idn": b.supplier.idn,
        "voucher_type": b.voucher_type, "voucher_series": b.voucher_series, "voucher_num": b.voucher_num,
        "number": f"{b.voucher_series or 0:03d}-{b.voucher_num or 0:06d}",
        "currency_id": b.currency_id, "currency_sign": b.currency.sign, "conversionrate": b.conversionrate,
        "buypricetaxed": b.buypricetaxed, "tax_free": b.tax_free, "tax_mode": _tax_mode(b),
        "amount": b.amount, "subtotal": b.subtotal, "tax": b.tax, "total": b.total, "note": b.note,
        "reverses_id": b.reverses_id, "reversal_reason": b.reversal_reason,
        "add_time": b.add_time, "add_by": b.add_by,
    }


_SORT_COLS = {
    "id": Buy.id, "date": Buy.date, "voucher_type": Buy.voucher_type, "number": Buy.voucher_num,
    "conversionrate": Buy.conversionrate, "subtotal": Buy.subtotal, "tax": Buy.tax, "total": Buy.total,
    "add_time": Buy.add_time, "add_by": Buy.add_by, "note": Buy.note,
}
SORT_PATTERN = "^-?(" + "|".join([*_SORT_COLS, "supplier_name", "supplier_idn", "location_name", "currency", "state", "tax_mode"]) + ")$"


@dataclass
class BuyColumnFilters:
    """Filtros de cada columna de la tabla de compras (texto: «contiene»; números y fechas: rango)."""
    id: int | None = Query(None, description="ID exacto")
    voucher_type: str | None = Query(None, pattern="^(I|T)$")
    number: str | None = Query(None, description="Nº de comprobante (contiene)")
    supplier_idn: str | None = Query(None, description="RUC del proveedor (contiene)")
    supplier_name: str | None = Query(None, description="Proveedor (contiene)")
    currency_id: int | None = None
    tax_mode: str | None = Query(None, pattern="^(TAXED|UNTAXED|FREE)$", description="IGV: incluido, sin IGV o exonerado")
    state: str | None = Query(None, pattern="^(POSTED|REVERSED|REVERSAL)$", description="Registrada, anulada o anulación")
    note: str | None = Query(None, description="Nota (contiene)")
    add_by: str | None = Query(None, description="Registrado por (contiene)")
    conversionrate_min: Decimal | None = None
    conversionrate_max: Decimal | None = None
    subtotal_min: Decimal | None = None
    subtotal_max: Decimal | None = None
    tax_min: Decimal | None = None
    tax_max: Decimal | None = None
    total_min: Decimal | None = None
    total_max: Decimal | None = None
    add_from: date | None = Query(None, description="Registrado desde")
    add_to: date | None = Query(None, description="Registrado hasta")


def _contains(col, value: str, upper: bool = False):
    v = value.strip()
    return col.ilike(f"%{v.upper() if upper else v}%")


def _buy_filters(q, location_id, supplier_id, status_, date_from, date_to, f: BuyColumnFilters):
    stmt = select(Buy).join(Buy.supplier)
    if q:
        conds = [Supplier.name.ilike(f"%{q}%"), Supplier.idn.ilike(f"%{q}%")]
        digits = q.strip().split("-")[-1]
        if digits.isdigit():
            conds.append(Buy.voucher_num == int(digits))
            conds.append(Buy.id == int(digits))
        stmt = stmt.where(or_(*conds))
    for col, val in ((Buy.location_id, location_id), (Buy.supplier_id, supplier_id), (Buy.status, status_),
                     (Buy.id, f.id), (Buy.voucher_type, f.voucher_type), (Buy.currency_id, f.currency_id)):
        if val:
            stmt = stmt.where(col == val)
    if date_from:
        stmt = stmt.where(Buy.date >= date_from)
    if date_to:
        stmt = stmt.where(Buy.date <= date_to)
    if f.number and f.number.strip():
        # «001-000120», «120» o «000120»: se compara con el número (y la serie si viene)
        series, _, num = f.number.strip().rpartition("-")
        if num.isdigit():
            stmt = stmt.where(func.cast(Buy.voucher_num, String).like(f"%{int(num)}%"))
            if series.isdigit():
                stmt = stmt.where(Buy.voucher_series == int(series))
        else:
            stmt = stmt.where(literal(False))
    if f.supplier_idn and f.supplier_idn.strip():
        stmt = stmt.where(_contains(Supplier.idn, f.supplier_idn))
    if f.supplier_name and f.supplier_name.strip():
        for word in f.supplier_name.split():  # cada palabra, en cualquier orden
            stmt = stmt.where(_contains(Supplier.name, word))
    if f.note and f.note.strip():
        stmt = stmt.where(_contains(Buy.note, f.note))
    if f.add_by and f.add_by.strip():
        stmt = stmt.where(_contains(Buy.add_by, f.add_by))
    if f.tax_mode == "FREE":
        stmt = stmt.where(Buy.tax_free.is_(True))
    elif f.tax_mode == "TAXED":
        stmt = stmt.where(Buy.tax_free.is_not(True), Buy.buypricetaxed.is_(True))
    elif f.tax_mode == "UNTAXED":
        stmt = stmt.where(Buy.tax_free.is_not(True), Buy.buypricetaxed.is_not(True))
    if f.state == "REVERSAL":
        stmt = stmt.where(Buy.type == "REVERSAL")
    elif f.state:
        stmt = stmt.where(Buy.type != "REVERSAL", Buy.status == f.state)
    for col, lo, hi in ((Buy.conversionrate, f.conversionrate_min, f.conversionrate_max),
                        (func.coalesce(Buy.subtotal, 0), f.subtotal_min, f.subtotal_max),
                        (func.coalesce(Buy.tax, 0), f.tax_min, f.tax_max),
                        (Buy.total, f.total_min, f.total_max)):
        if lo is not None:
            stmt = stmt.where(col >= lo)
        if hi is not None:
            stmt = stmt.where(col <= hi)
    if f.add_from:
        stmt = stmt.where(Buy.add_time >= datetime.combine(f.add_from, time.min))
    if f.add_to:
        stmt = stmt.where(Buy.add_time < datetime.combine(f.add_to + timedelta(days=1), time.min))
    return stmt


def _ordered(stmt, sort: str | None):
    """Orden de la tabla. Sin ``sort``: las más recientes primero."""
    desc = bool(sort and sort.startswith("-"))
    key = (sort or "").lstrip("-")
    if key in _SORT_COLS:
        cols = [_SORT_COLS[key]]
    elif key == "supplier_name":
        cols = [Supplier.name]
    elif key == "supplier_idn":
        cols = [Supplier.idn]
    elif key == "location_name":
        stmt = stmt.join(OrgLocation, OrgLocation.id == Buy.location_id); cols = [OrgLocation.name]
    elif key == "currency":
        stmt = stmt.join(Currency, Currency.id == Buy.currency_id); cols = [Currency.sign]
    elif key == "state":
        cols = [Buy.type, Buy.status]
    elif key == "tax_mode":
        cols = [Buy.tax_free, Buy.buypricetaxed]
    else:
        return stmt.order_by(Buy.date.desc(), Buy.id.desc())
    order = [c.desc() if desc else c.asc() for c in cols]
    return stmt.order_by(*order, Buy.id.desc() if desc else Buy.id.asc())


_opts = (joinedload(Buy.location), joinedload(Buy.supplier), joinedload(Buy.currency))


@router.get("", response_model=ApiList[BuySummaryOut])
def list_buys(
    q: str | None = Query(None, description="Proveedor, RUC, número de comprobante o ID"),
    location_id: int | None = None,
    supplier_id: int | None = None,
    status_: str | None = Query(None, alias="status"),
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str | None = Query(None, pattern=SORT_PATTERN, description="Columna; con «-» delante, descendente"),
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=250),
    cols: BuyColumnFilters = Depends(),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    stmt = _buy_filters(q, location_id, supplier_id, status_, date_from, date_to, cols)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(Buy.id).subquery())) or 0
    rows = db.scalars(_ordered(stmt, sort).options(*_opts).offset((page - 1) * take).limit(take)).unique().all()
    return ApiList(data=[BuySummaryOut(**_summary(b)) for b in rows], total=total)


_EXPORT_COLS = [
    ("ID", "id", 8), ("Fecha", "date", 11), ("Tipo", "voucher_type", 10), ("Comprobante", "number", 12),
    ("RUC", "supplier_idn", 13), ("Proveedor", "supplier_name", 36), ("Ubicación", "location_name", 24),
    ("Moneda", "currency_sign", 8), ("T. cambio", "conversionrate", 9), ("IGV", "tax_mode", 16),
    ("Subtotal", "subtotal", 12), ("Impuesto", "tax", 11), ("Total", "total", 12), ("Estado", "state", 12),
    ("Nota", "note", 30), ("Registro", "add_time", 17), ("Registrado por", "add_by", 24),
]
_TAX_LABELS = {"TAXED": "Incluye IGV", "UNTAXED": "Sin IGV", "FREE": "Exonerado"}


@router.get("/export.xlsx")
def export_buys(
    q: str | None = None,
    location_id: int | None = None,
    supplier_id: int | None = None,
    status_: str | None = Query(None, alias="status"),
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str | None = Query(None, pattern=SORT_PATTERN),
    cols: BuyColumnFilters = Depends(),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Exportar a Excel: todas las compras que cumplen los filtros, en el orden de la tabla."""
    from io import BytesIO

    from fastapi.responses import StreamingResponse
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    stmt = _buy_filters(q, location_id, supplier_id, status_, date_from, date_to, cols)
    rows = db.scalars(_ordered(stmt, sort).options(*_opts)).unique().all()
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Compras")
    money_cols = {"subtotal", "tax", "total", "conversionrate"}
    formats = ["#,##0.00" if k in money_cols else "dd/mm/yyyy" if k == "date" else "dd/mm/yyyy hh:mm" if k == "add_time" else None
               for _h, k, _w in _EXPORT_COLS]
    for idx, (_h, _k, width) in enumerate(_EXPORT_COLS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(_EXPORT_COLS))}{len(rows) + 1}"
    head = []
    for h, _k, _w in _EXPORT_COLS:
        cell = WriteOnlyCell(ws, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="08703D")
        head.append(cell)
    ws.append(head)
    labels = {"voucher_type": VOUCHER_TYPES, "tax_mode": _TAX_LABELS, "state": STATE_LABELS}
    for b in rows:
        r = _summary(b)
        out = []
        for (_h, key, _w), fmt in zip(_EXPORT_COLS, formats):
            v = r[key]
            if key in labels:
                v = labels[key].get(v, v)
            elif isinstance(v, Decimal):
                v = float(v)
            elif key == "add_time" and v is not None:
                v = v.replace(tzinfo=None)
            if fmt and v is not None:
                cell = WriteOnlyCell(ws, value=v)
                cell.number_format = fmt
                v = cell
            out.append(v)
        ws.append(plain(ws, out))
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    name = f"compras-{date.today().isoformat()}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _load(db: Session, buy_id: int) -> Buy:
    b = db.scalar(
        select(Buy)
        .where(Buy.id == buy_id)
        .options(
            joinedload(Buy.location), joinedload(Buy.supplier), joinedload(Buy.currency),
            selectinload(Buy.lines).joinedload(BuyDetail.product),
        )
    )
    if b is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Compra no encontrada")
    return b


def _to_out(db: Session, b: Buy) -> BuyOut:
    line_ids = [l.id for l in b.lines]
    units = db.scalars(
        select(InvUnit).where(InvUnit.purchase_order_line_id.in_(line_ids)).options(selectinload(InvUnit.identifiers))
    ).all() if line_ids else []
    labels = dict(db.execute(select(UnitTrackingTemplateLine.id, UnitTrackingTemplateLine.field_label)).all())
    by_line: dict[int, list[UnitOut]] = {}
    for u in units:
        by_line.setdefault(u.purchase_order_line_id, []).append(
            UnitOut(
                id=u.id,
                identifiers={labels.get(i.template_line_id, str(i.template_line_id)): i.value for i in u.identifiers},
                location_id=u.location_id,
                sold=u.sales_order_line_id is not None,
                deleted=u.deleted_at is not None,
            )
        )
    lines = [
        BuyLineOut(
            id=l.id, product_id=l.product_id, product_code=l.product.code, description=l.description,
            quantity=l.quantity, buyprice=l.buyprice, amount=l.amount, subtotal=l.subtotal, tax=l.tax, total=l.total,
            units=by_line.get(l.id, []),
        )
        for l in b.lines
    ]
    return BuyOut(**_summary(b), remission_guides=b.remission_guides, remission_guidec=b.remission_guidec, lines=lines,
                  pending_deletion=pending_out(db, "buy", b.id))


@router.get("/{buy_id}", response_model=ApiResponse[BuyOut])
def get_buy(buy_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return ApiResponse(data=_to_out(db, _load(db, buy_id)))


# ---------------------------------------------------------------------------
# Registro de compra
# ---------------------------------------------------------------------------
def _bad(msg: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, msg)


def _validate_units(db: Session, product: Product, line, seen: set[tuple[int, str]]) -> None:
    if product.tracking_type != "UNIT":
        if line.units:
            raise _bad(f"«{product.name}» no lleva control por unidad; no envíes series")
        return
    if len(line.units) != line.quantity:
        raise _bad(f"«{product.name}» lleva control por unidad: registra {line.quantity} serie(s), llegaron {len(line.units)}")
    tpl_lines = db.scalars(
        select(UnitTrackingTemplateLine).where(
            UnitTrackingTemplateLine.template_id == product.unit_tracking_template_id,
            UnitTrackingTemplateLine.is_active.is_(True),
            UnitTrackingTemplateLine.deleted_at.is_(None),
        )
    ).all()
    if not tpl_lines:
        raise _bad(f"«{product.name}» tiene control por unidad pero no tiene plantilla de identificadores")
    allowed = {t.id: t for t in tpl_lines}
    for unit in line.units:
        got = {i.template_line_id: i.value.strip() for i in unit.identifiers}
        if set(got) - set(allowed):
            raise _bad(f"«{product.name}»: identificador no válido para su plantilla")
        for t in tpl_lines:
            if t.is_required and not got.get(t.id):
                raise _bad(f"«{product.name}»: falta «{t.field_label}» en una unidad")
        for tl_id, value in got.items():
            key = (tl_id, value.upper())
            if key in seen:
                raise _bad(f"«{allowed[tl_id].field_label}» {value} está repetido en la compra")
            seen.add(key)
            exists = db.scalar(
                select(InvUnitIdentifier.id)
                .join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id)
                .where(
                    InvUnitIdentifier.template_line_id == tl_id,
                    InvUnitIdentifier.value == value,
                    InvUnit.deleted_at.is_(None),
                )
                .limit(1)
            )
            if exists:
                raise HTTPException(status.HTTP_409_CONFLICT, f"«{allowed[tl_id].field_label}» {value} ya está registrado en otra unidad")


@router.post("", response_model=ApiResponse[BuyOut], status_code=201)
def create_buy(body: BuyIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    location = db.get(OrgLocation, body.location_id)
    if location is None or not location.is_active:
        raise _bad("La ubicación no existe o está inactiva")
    if db.get(Supplier, body.supplier_id) is None:
        raise _bad("El proveedor no existe")
    currency = db.get(Currency, body.currency_id)
    if currency is None:
        raise _bad("La moneda no existe")
    rate = body.conversionrate if currency.iso_code != "PEN" else Decimal("1.00")

    dup = db.scalar(
        select(Buy.id).where(
            Buy.type == "STANDARD", Buy.supplier_id == body.supplier_id, Buy.voucher_type == body.voucher_type,
            Buy.voucher_series == body.voucher_series, Buy.voucher_num == body.voucher_num,
        ).limit(1)
    )
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Ese comprobante del proveedor ya está registrado (compra #{dup})")

    products: dict[int, Product] = {}
    seen: set[tuple[int, str]] = set()
    for line in body.lines:
        p = products.get(line.product_id) or db.get(Product, line.product_id)
        if p is None or p.deleted:
            raise _bad(f"El producto {line.product_id} no existe")
        if p.type == "S":
            raise _bad(f"«{p.name}» es un servicio; no se compra a stock")
        products[p.id] = p
        _validate_units(db, p, line, seen)

    totals = {k: Decimal("0.00") for k in ("amount", "subtotal", "tax", "total")}
    computed = []
    for line in body.lines:
        a = line_amounts(line.buyprice, line.quantity, body.buypricetaxed, body.tax_free, IGV)
        for k in totals:
            totals[k] += a[k]
        computed.append(a)

    buy = Buy(
        location_id=location.id, recorder_id=user.id, supplier_id=body.supplier_id, currency_id=currency.id,
        type="STANDARD", conversionrate=rate, voucher_type=body.voucher_type,
        voucher_series=body.voucher_series, voucher_num=body.voucher_num, date=body.date,
        remission_guides=body.remission_guides or "", remission_guidec=body.remission_guidec or "",
        buypricetaxed=body.buypricetaxed, tax_free=body.tax_free, note=body.note,
        status="POSTED", version=0, add_by=user.fullname, upd_by=user.fullname, detail_json="[]", **totals,
    )
    db.add(buy)
    db.flush()

    snapshot = []
    for line, a in zip(body.lines, computed):
        p = products[line.product_id]
        description = line.description or p.name2 or p.name
        det = BuyDetail(
            buy_id=buy.id, product_id=p.id, quantity=line.quantity, description=description, buyprice=line.buyprice,
            buypricetaxed=body.buypricetaxed, tax_free=body.tax_free, **a,
        )
        db.add(det)
        db.flush()
        unit_cost = money(a["total"] / line.quantity * rate)
        stock_in(db, location, p.id, line.quantity, unit_cost, det.id)

        units_json = []
        for unit in line.units:
            u = InvUnit(product_id=p.id, location_id=location.id, purchase_order_line_id=det.id,
                        created_by=user.id, updated_by=user.id, version=1)
            db.add(u)
            db.flush()
            for ident in unit.identifiers:
                db.add(InvUnitIdentifier(unit_id=u.id, product_id=p.id, template_line_id=ident.template_line_id,
                                         value=ident.value.strip(), created_by=user.id, updated_by=user.id))
            db.add(InvUnitHistory(unit_id=u.id, action_type="UNIT_CREATED", changed_by=user.id, changes=json.dumps(
                {"productId": p.id, "locationId": location.id, "purchaseOrderLineId": det.id, "createdBy": user.id})))
            units_json.append({"identifiers": [{"unitTrackingTemplateLineId": i.template_line_id, "value": i.value.strip()}
                                               for i in unit.identifiers], "productId": p.id, "locationId": location.id})
        snapshot.append({
            "id_buydetail": det.id, "id_buy": buy.id, "id_product": p.id, "description": description, "units": units_json,
            "quantity": line.quantity, "buyprice": float(line.buyprice), "buypricetaxed": body.buypricetaxed,
            "tax_free": body.tax_free, **{k: float(v) for k, v in a.items()},
        })

    buy.detail_json = json.dumps(snapshot, ensure_ascii=False)
    db.commit()
    return ApiResponse(data=_to_out(db, _load(db, buy.id)))


# ---------------------------------------------------------------------------
# Anulación (reversión) — igual que el sistema anterior
# ---------------------------------------------------------------------------
def _reversal_check(db: Session, buy_id: int) -> tuple[Buy, list[InvUnit]]:
    """Comprueba que la compra se pueda anular (al pedirlo y otra vez al aprobarlo)."""
    orig = db.scalar(select(Buy).where(Buy.id == buy_id).with_for_update())
    if orig is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Compra no encontrada")
    if orig.type != "STANDARD" or orig.status != "POSTED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Solo se pueden anular compras registradas que no estén ya anuladas")
    orig = _load(db, buy_id)
    # Las unidades con serie deben seguir en la ubicación de la compra y sin vender.
    line_ids = [l.id for l in orig.lines]
    units = db.scalars(select(InvUnit).where(InvUnit.purchase_order_line_id.in_(line_ids), InvUnit.deleted_at.is_(None))).all()
    for u in units:
        if u.sales_order_line_id is not None or u.location_id != orig.location_id:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                "Hay unidades de esta compra que ya se vendieron o se movieron a otra ubicación")
    # Debe quedar el stock de cada producto en la ubicación (lo vuelve a comprobar la salida al aprobarse).
    need: dict[int, tuple[int, str]] = {}
    for l in orig.lines:
        q, _ = need.get(l.product_id, (0, ""))
        need[l.product_id] = (q + l.quantity, l.description or l.product.name)
    for pid, (q, label) in need.items():
        have = db.scalar(select(Stock.quantity).where(Stock.location_id == orig.location_id, Stock.product_id == pid)) or 0
        if have < q:
            raise HTTPException(status.HTTP_409_CONFLICT,
                                f"No hay stock suficiente para anular «{label}»: disponible {have}, se necesitan {q}")
    return orig, list(units)


@router.post("/{buy_id}/reverse", response_model=ApiResponse[DeletionRequestOut], status_code=201)
def request_buy_reversal(buy_id: int, body: BuyReverseIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Pide anular la compra. Queda pendiente hasta que un administrador la apruebe en Registros eliminados."""
    orig, _units = _reversal_check(db, buy_id)
    label = {"I": "Factura", "T": "Boleta"}.get(orig.voucher_type, "Compra")
    req = create_request(db, entity_type="buy", entity_id=orig.id,
                         document=f"{label} {orig.voucher_series or 0:03d}-{orig.voucher_num or 0:06d}",
                         party=orig.supplier.name if orig.supplier else None, amount=orig.total, entity_date=orig.date,
                         reason=body.reason, user=user)
    orig.reversal_requested_at, orig.reversal_requested_by = req.requested_at, user.id
    db.commit()
    realtime.notify("Anulación de compra por aprobar", f"{user.fullname} pide anular la compra {req.document} "
                    f"({req.party or '—'}): «{req.reason}»", screens=[UI["registros_eliminados"]], action="delete",
                    exclude=[user.id], link="/admin/eliminados", tone="warn")
    return ApiResponse(data=deletion_out(req))


def execute_buy_reversal(db: Session, buy_id: int, reason: str, requested_by: int, requested_at: datetime, user: Employee) -> Buy:
    """Anula la compra (lo llama la aprobación; no hace commit). Igual que el sistema anterior."""
    orig, units = _reversal_check(db, buy_id)


    now = datetime.now()
    rev = Buy(
        location_id=orig.location_id, recorder_id=user.id, supplier_id=orig.supplier_id, currency_id=orig.currency_id,
        type="REVERSAL", conversionrate=orig.conversionrate, voucher_type=orig.voucher_type,
        voucher_series=orig.voucher_series, voucher_num=orig.voucher_num, date=orig.date,
        remission_guides=orig.remission_guides, remission_guidec=orig.remission_guidec,
        buypricetaxed=orig.buypricetaxed, tax_free=orig.tax_free, note=orig.note, reverses_id=orig.id,
        reversal_requested_at=requested_at, reversal_requested_by=requested_by, reversal_reason=reason,
        amount=-(orig.amount or 0), subtotal=-(orig.subtotal or 0), tax=-(orig.tax or 0), total=-orig.total,
        status="POSTED", version=0, add_by=user.fullname, upd_by=user.fullname, detail_json="[]",
    )
    db.add(rev)
    db.flush()

    snapshot = []
    for l in orig.lines:
        det = BuyDetail(
            buy_id=rev.id, product_id=l.product_id, quantity=-l.quantity, description=l.description, buyprice=l.buyprice,
            buypricetaxed=l.buypricetaxed, tax_free=l.tax_free, amount=-(l.amount or 0), subtotal=-(l.subtotal or 0),
            tax=-(l.tax or 0), total=-(l.total or 0),
        )
        db.add(det)
        db.flush()
        stock_out_for_reversal(db, orig.location, l.product_id, l.quantity, det.id, l.description or l.product.name)
        snapshot.append({"id_buydetail": det.id, "id_buy": rev.id, "id_product": l.product_id, "quantity": -l.quantity,
                         "buyprice": float(l.buyprice or 0), "total": float(-(l.total or 0))})
    rev.detail_json = json.dumps(snapshot, ensure_ascii=False)

    for u in units:
        u.deleted_at, u.deleted_by, u.updated_by = now, user.id, user.id
        u.version += 1
        db.add(InvUnitHistory(unit_id=u.id, action_type="UNIT_SOFT_DELETED", changed_by=user.id,
                              changes=json.dumps({"reason": "BUY_REVERSAL", "buyId": orig.id, "reversalBuyId": rev.id})))

    orig.status = "REVERSED"
    orig.reversal_requested_at, orig.reversal_requested_by = requested_at, requested_by
    orig.reversed_at, orig.reversed_by = now, user.id
    orig.reversal_reason = reason
    orig.version += 1
    orig.upd_by = user.fullname
    db.flush()
    return rev
