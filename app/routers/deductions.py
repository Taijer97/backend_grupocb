"""Periodos de pago (planilla de descuento): lo que se pide descontar por planilla a cada convenio en un mes.

Reglas deducidas de los 1 074 periodos guardados en ``pfin_deduction_batch`` (coinciden al céntimo, p. ej.
el n.º 1108: 509 cuotas por S/ 257 196.73):

- Un periodo = convenio + forma de pago + año + mes; no puede repetirse (salvo eliminado).
- Entran **todas las cuotas del mes** (abiertas o cerradas, incluidas las adicionales) de los créditos cuyo
  convenio y forma de pago son los del periodo, sin créditos eliminados ni refinanciados.
- ``credit_customer_count`` = número de cuotas (una por crédito), ``credit_amount`` = suma de sus montos.
- Préstamos personales (``loan_*``, si el periodo los incluye, como hace «Generar Planillas» de Gnsis 2): cuotas
  del mes de los préstamos aprobados con ese convenio y forma de pago, sin préstamos eliminados ni rechazados
  ni cuotas aplazadas (pasaron a otro mes). Igual que en créditos, se cuenta una cuota por préstamo.
- «Actualizar» recalcula un periodo abierto (versión + 1). «Cerrar» lo bloquea: ya no se puede actualizar ni
  eliminar. Eliminar es lógico (``deleted_at``).
- Archivos: Excel con resumen por socio y detalle por crédito. El TXT para la entidad usa un formato
  **provisional** (no se pudo obtener un archivo del sistema anterior): ver ``_txt``.
"""

import io
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.excel import plain
from app.listing import Listing, Number, Sort, Table
from app.models import (Agreement, Credit, CreditUnion, Customer, DeductionBatch, Employee, Installment, PaymentMethod,
                        PLoan, PLoanInstallment)
from app.routers.credits import voucher
from app.schemas import ApiList, ApiResponse, DeductionBatchIn, DeductionBatchOut, DeductionLineOut
from app.security import get_current_user

router = APIRouter(prefix="/deduction-batches", tags=["periodos de pago"])

MONTHS = ["", "ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO", "JULIO", "AGOSTO", "SETIEMBRE", "OCTUBRE",
          "NOVIEMBRE", "DICIEMBRE"]
ZERO = Decimal("0.00")


def _out(b: DeductionBatch) -> DeductionBatchOut:
    return DeductionBatchOut(
        id=b.id, year=b.year, month=b.month, agreement_id=b.agreement_id, agreement=b.agreement.shortname,
        agreement_name=b.agreement.name, paymentmethod_id=b.paymentmethod_id, paymentmethod=b.paymentmethod.name,
        credit_customer_count=b.credit_customer_count, credit_amount=b.credit_amount,
        loan_customer_count=b.loan_customer_count, loan_amount=b.loan_amount,
        total_customer_count=b.total_customer_count, total_amount=b.total_amount,
        includes_loan_deductions=bool(b.includes_loan_deductions), closed=bool(b.closed), version=b.version,
        created_at=b.created_at, updated_at=b.updated_at,
    )


def _installments(db: Session, agreement_id: int, paymentmethod_id: int, year: int, month: int):
    """Cuotas del mes que entran en la planilla, con los datos del socio."""
    return db.execute(
        select(Installment.amount, Credit.voucher_series, Credit.voucher_num, Customer.id, Customer.ca_modularcode,
               Customer.dni, Credit.cus_idn, Credit.cus_name)
        .join(Credit, Credit.id == Installment.credit_id)
        .join(Customer, Customer.id == Credit.customer_id)
        .where(Installment.year == year, Installment.month == month, Credit.agreement_id == agreement_id,
               Credit.paymentmethod_id == paymentmethod_id, Credit.deleted.is_not(True),
               ~exists().where(CreditUnion.origin_id == Credit.id))
        .order_by(Credit.cus_name, Credit.voucher_series, Credit.voucher_num)
    ).all()


def _month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1))


def _loan_filter(agreement_id: int, paymentmethod_id: int, year: int, month: int):
    first, nxt = _month_range(year, month)
    return (PLoanInstallment.due_date >= first, PLoanInstallment.due_date < nxt, PLoan.agreement_id == agreement_id,
            PLoan.paymentmethod_id == paymentmethod_id, PLoan.deleted.is_not(True), PLoan.code.is_not(None),
            func.coalesce(PLoan.record_status, "") != "Rechazado", PLoanInstallment.active.is_not(False),
            func.coalesce(PLoanInstallment.status, "") != "Aplazada")


def _loan_installments(db: Session, agreement_id: int, paymentmethod_id: int, year: int, month: int):
    """Cuotas de préstamos personales del mes que entran en la planilla, con los datos del socio."""
    return db.execute(
        select(PLoanInstallment.total_amount, PLoan.code, Customer.id, Customer.ca_modularcode, Customer.dni,
               PLoan.doc_number, func.coalesce(Customer.fullname1, Customer.lastpatname + " " + Customer.lastmatname + " " + Customer.firstname))
        .join(PLoan, PLoan.id == PLoanInstallment.loan_id)
        .join(Customer, Customer.id == PLoan.customer_id)
        .where(*_loan_filter(agreement_id, paymentmethod_id, year, month))
        .order_by(PLoan.code, PLoanInstallment.num)
    ).all()


def _lines(db: Session, b: DeductionBatch) -> tuple[list[DeductionLineOut], list, list]:
    rows = _installments(db, b.agreement_id, b.paymentmethod_id, b.year, b.month)
    loans = _loan_installments(db, b.agreement_id, b.paymentmethod_id, b.year, b.month) if b.includes_loan_deductions else []
    by_customer: dict[int, DeductionLineOut] = {}

    def line(cid, codmod, dni, name):
        if cid not in by_customer:
            by_customer[cid] = DeductionLineOut(customer_id=cid, codmod=codmod, dni=dni, customer=name or "",
                                                credits=[], installments=0, amount=ZERO)
        return by_customer[cid]

    for amount, series, num, cid, codmod, dni, idn, name in rows:
        l = line(cid, codmod, dni or idn, name)
        l.credits.append(voucher(series, num))
        l.installments += 1
        l.credit_amount += amount
        l.amount += amount
    for amount, code, cid, codmod, dni, doc, name in loans:
        l = line(cid, codmod, dni or doc, (name or "").strip())
        l.loans.append(code)
        l.installments += 1
        l.loan_amount += amount
        l.amount += amount
    out = sorted(by_customer.values(), key=lambda l: l.customer)
    return out, rows, loans


def _recalc(db: Session, b: DeductionBatch) -> None:
    count, total = db.execute(
        select(func.count(), func.coalesce(func.sum(Installment.amount), 0))
        .join(Credit, Credit.id == Installment.credit_id)
        .where(Installment.year == b.year, Installment.month == b.month, Credit.agreement_id == b.agreement_id,
               Credit.paymentmethod_id == b.paymentmethod_id, Credit.deleted.is_not(True),
               ~exists().where(CreditUnion.origin_id == Credit.id))
    ).one()
    b.credit_customer_count = count
    b.credit_amount = Decimal(total).quantize(Decimal("0.01"))
    if b.includes_loan_deductions:
        lcount, ltotal = db.execute(
            select(func.count(), func.coalesce(func.sum(PLoanInstallment.total_amount), 0))
            .join(PLoan, PLoan.id == PLoanInstallment.loan_id)
            .where(*_loan_filter(b.agreement_id, b.paymentmethod_id, b.year, b.month))
        ).one()
        b.loan_customer_count = lcount
        b.loan_amount = Decimal(ltotal).quantize(Decimal("0.01"))
    else:
        b.loan_customer_count = 0
        b.loan_amount = ZERO
    b.total_customer_count = b.credit_customer_count + b.loan_customer_count
    b.total_amount = b.credit_amount + b.loan_amount


def _get(db: Session, batch_id: int) -> DeductionBatch:
    b = db.scalar(select(DeductionBatch).options(joinedload(DeductionBatch.agreement), joinedload(DeductionBatch.paymentmethod))
                  .where(DeductionBatch.id == batch_id, DeductionBatch.deleted_at.is_(None)))
    if b is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Periodo no encontrado")
    return b


def _open(b: DeductionBatch) -> None:
    if b.closed:
        raise HTTPException(status.HTTP_409_CONFLICT, "El periodo está cerrado: ya no se puede modificar")


_B = DeductionBatch
BATCHES = Table([_B.year.desc(), _B.month.desc(), _B.id.desc()], _B.id, period=Sort(_B.year * 100 + _B.month),
                agreement=Sort(select(Agreement.shortname).where(Agreement.id == _B.agreement_id).correlate(_B).scalar_subquery()),
                paymentmethod=Sort(select(PaymentMethod.name).where(PaymentMethod.id == _B.paymentmethod_id).correlate(_B).scalar_subquery()),
                credit_amount=Number(_B.credit_amount), loan_amount=Number(_B.loan_amount), total_amount=Number(_B.total_amount), state=Sort(_B.closed))


@router.get("", response_model=ApiList[DeductionBatchOut])
def list_batches(
    t: Listing = Depends(BATCHES),
    year: int | None = None,
    month: int | None = Query(None, ge=1, le=12),
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    closed: bool | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(25, ge=1, le=250),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    stmt = select(DeductionBatch).where(DeductionBatch.deleted_at.is_(None))
    if year:
        stmt = stmt.where(DeductionBatch.year == year)
    if month:
        stmt = stmt.where(DeductionBatch.month == month)
    if agreement_id:
        stmt = stmt.where(DeductionBatch.agreement_id == agreement_id)
    if paymentmethod_id:
        stmt = stmt.where(DeductionBatch.paymentmethod_id == paymentmethod_id)
    if closed is not None:
        stmt = stmt.where(DeductionBatch.closed.is_(closed))
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.subquery()))
    rows = db.scalars(t.order(stmt.options(joinedload(DeductionBatch.agreement), joinedload(DeductionBatch.paymentmethod)))
                      .offset((page - 1) * take).limit(take)).all()
    return ApiList(data=[_out(b) for b in rows], total=total)


@router.post("", response_model=ApiResponse[DeductionBatchOut], status_code=201)
def create_batch(body: DeductionBatchIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    agreement = db.get(Agreement, body.agreement_id)
    if agreement is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Convenio no encontrado")
    if db.get(PaymentMethod, body.paymentmethod_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Forma de pago no encontrada")
    dup = db.scalar(select(DeductionBatch.id).where(
        DeductionBatch.agreement_id == body.agreement_id, DeductionBatch.paymentmethod_id == body.paymentmethod_id,
        DeductionBatch.year == body.year, DeductionBatch.month == body.month, DeductionBatch.deleted_at.is_(None)))
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"Ya existe el periodo {MONTHS[body.month].title()} {body.year} de {agreement.shortname} (n.º {dup})")
    b = DeductionBatch(agreement_id=body.agreement_id, paymentmethod_id=body.paymentmethod_id, year=body.year,
                       month=body.month, includes_loan_deductions=body.include_loans, closed=False, created_by=user.id,
                       updated_by=user.id, version=1, loan_customer_count=0, loan_amount=ZERO)
    _recalc(db, b)
    db.add(b)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya existe ese periodo") from None
    return ApiResponse(data=_out(_get(db, b.id)))


@router.get("/{batch_id}", response_model=ApiResponse[DeductionBatchOut])
def get_batch(batch_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return ApiResponse(data=_out(_get(db, batch_id)))


@router.post("/{batch_id}/refresh", response_model=ApiResponse[DeductionBatchOut])
def refresh_batch(batch_id: int, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    b = _get(db, batch_id)
    _open(b)
    _recalc(db, b)
    b.version += 1
    b.updated_by = user.id
    b.updated_at = datetime.now()
    db.commit()
    return ApiResponse(data=_out(_get(db, batch_id)))


@router.post("/{batch_id}/close", response_model=ApiResponse[DeductionBatchOut])
def close_batch(batch_id: int, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    b = _get(db, batch_id)
    _open(b)
    b.closed = True
    b.version += 1
    b.updated_by = user.id
    b.updated_at = datetime.now()
    db.commit()
    return ApiResponse(data=_out(_get(db, batch_id)))


@router.delete("/{batch_id}", status_code=204)
def delete_batch(batch_id: int, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    b = _get(db, batch_id)
    _open(b)
    b.deleted_at = datetime.now()
    b.deleted_by = user.id
    db.commit()
    return Response(status_code=204)


@router.get("/{batch_id}/lines", response_model=ApiList[DeductionLineOut])
def batch_lines(batch_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    """Detalle por socio (calculado con los datos actuales)."""
    lines, _rows, _loans = _lines(db, _get(db, batch_id))
    return ApiList(data=lines, total=len(lines))


def _filename(b: DeductionBatch, ext: str) -> str:
    return f"planilla-{b.agreement.shortname.replace(' ', '_')}-{b.year}-{b.month:02d}.{ext}"


def _txt(b: DeductionBatch, lines: list[DeductionLineOut]) -> str:
    """Formato PROVISIONAL, una línea por socio separada por «|»:
    código de entidad | código de descuento | código modular | DNI | apellidos y nombres | monto (2 decimales).
    Reemplazar por el formato exacto de la entidad cuando se tenga un archivo del sistema anterior."""
    a = b.agreement
    out = [f"{a.companycode}|{a.discountcode}|{l.codmod or ''}|{l.dni or ''}|{l.customer}|{l.amount:.2f}" for l in lines]
    return "\r\n".join(out) + ("\r\n" if out else "")


@router.get("/{batch_id}/file.txt")
def batch_txt(batch_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    b = _get(db, batch_id)
    lines, _rows, _loans = _lines(db, b)
    return Response(_txt(b, lines).encode("utf-8"), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{_filename(b, "txt")}"'})


def _ugel_rows(db: Session, b: DeductionBatch, lines: list[DeductionLineOut]) -> list[list]:
    """Filas del Excel de la planilla, en el formato que se entrega a la entidad (una por socio):
    N° | CodMod | Pad_Apepat | Pad_Apemat | Pad_Nombre | Finicre | TotalCre | Cuotas | Montodesc.

    Reglas (comprobadas con la planilla de UGELAT de diciembre 2026 de Gnsis 2):
    - Montodesc: lo que se descuenta al socio en el mes (créditos + préstamos personales).
    - Finicre (AAAAMMDD) y Cuotas: fecha y n.º de cuotas pactadas del crédito vigente más reciente del socio
      con cuota en el mes; si solo tiene préstamos, los del préstamo más reciente.
    - TotalCre = Montodesc × Cuotas.
    """
    ids = [l.customer_id for l in lines]
    if not ids:
        return []
    names = {cid: (pat, mat, first) for cid, pat, mat, first in db.execute(
        select(Customer.id, Customer.lastpatname, Customer.lastmatname, Customer.firstname).where(Customer.id.in_(ids)))}
    main: dict[int, tuple] = {}
    credits = db.execute(
        select(Credit.customer_id, Credit.date, Credit.num_installments)
        .join(Installment, Installment.credit_id == Credit.id)
        .where(Installment.year == b.year, Installment.month == b.month, Credit.agreement_id == b.agreement_id,
               Credit.paymentmethod_id == b.paymentmethod_id, Credit.deleted.is_not(True),
               ~exists().where(CreditUnion.origin_id == Credit.id))
        .order_by(Credit.date, Credit.id)
    ).all()
    for cid, day_, n in credits:
        main[cid] = (day_, n)  # queda el más reciente
    if b.includes_loan_deductions:
        loans = db.execute(
            select(PLoan.customer_id, PLoan.approval_date, PLoan.installment_count)
            .join(PLoanInstallment, PLoanInstallment.loan_id == PLoan.id)
            .where(*_loan_filter(b.agreement_id, b.paymentmethod_id, b.year, b.month))
            .order_by(PLoan.approval_date)
        ).all()
        for cid, when_, n in loans:
            if cid not in main or main[cid][0] is None:
                main.setdefault(cid, (when_.date() if when_ else None, n))
    out = []
    def name_of(l):
        pat, mat, first = names.get(l.customer_id, ("", "", l.customer))
        return (pat or "").strip().upper(), (mat or "").strip().upper(), (first or "").strip().upper()

    for n, l in enumerate(sorted(lines, key=name_of), 1):
        pat, mat, first = name_of(l)
        day_, cuotas = main.get(l.customer_id, (None, None))
        cuotas = cuotas or 1
        monto = float(l.amount)
        out.append([n, l.codmod or "", pat or "", mat or "", first or "",
                    int(day_.strftime("%Y%m%d")) if day_ else None, round(monto * cuotas, 2), cuotas, monto])
    return out


@router.get("/{batch_id}/file.xlsx")
def batch_xlsx(batch_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    b = _get(db, batch_id)
    lines, rows, loans = _lines(db, b)
    money = "#,##0.00"
    head_fill = PatternFill("solid", fgColor="0B8A4C")
    top = Border(top=Side(style="thin"))

    def sheet(ws, title, headers, data, money_cols, widths):
        ws.append([title])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append([f"Convenio: {b.agreement.shortname} — {b.agreement.name}   ·   Forma de pago: {b.paymentmethod.name}   ·   "
                   f"Código entidad {b.agreement.companycode}, descuento {b.agreement.discountcode}"])
        ws.append([])
        ws.append(headers)
        h = ws.max_row
        for c in ws[h]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = head_fill
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in data:
            ws.append(plain(ws, row))
            for col in money_cols:
                ws.cell(ws.max_row, col).number_format = money
        if data:
            first, last = h + 1, ws.max_row
            total_row = ["", "", "", f"TOTAL ({len(data)})"] + [""] * (len(headers) - 4)
            for col in money_cols:
                total_row[col - 1] = f"=SUM({get_column_letter(col)}{first}:{get_column_letter(col)}{last})"
            ws.append(total_row)
            for c in ws[ws.max_row]:
                c.font = Font(bold=True)
                c.border = top
                if c.column in money_cols:
                    c.number_format = money
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = ws.cell(h + 1, 1)

    wb = Workbook()
    period = f"{MONTHS[b.month]} {b.year}"
    ws = wb.active
    ws.title = "Planilla"
    ws.append(["N°", "CodMod", "Pad_Apepat", "Pad_Apemat", "Pad_Nombre", "Finicre", "TotalCre", "Cuotas", "Montodesc"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in _ugel_rows(db, b, lines):
        ws.append(plain(ws, row))
        ws.cell(ws.max_row, 2).number_format = "@"  # el código modular conserva sus ceros
        for col in (7, 9):
            ws.cell(ws.max_row, col).number_format = "0.00"
    for i, w in enumerate([6, 13, 16, 16, 24, 11, 12, 8, 12], 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    # Detalle para revisión interna (hojas adicionales)
    sheet(wb.create_sheet("Por crédito"), f"DETALLE POR CRÉDITO — {period}", ["N°", "Cód. modular", "DNI", "Apellidos y nombres", "Contrato", "Cuota"],
          [[n, codmod or "", dni or idn or "", name, voucher(s, v), float(amount)]
           for n, (amount, s, v, _cid, codmod, dni, idn, name) in enumerate(rows, 1)],
          [6], [6, 14, 11, 42, 13, 13])
    if b.includes_loan_deductions:
        sheet(wb.create_sheet("Por préstamo"), f"DETALLE POR PRÉSTAMO — {period}", ["N°", "Cód. modular", "DNI", "Apellidos y nombres", "Préstamo", "Cuota"],
              [[n, codmod or "", dni or doc or "", (name or "").strip(), code, float(amount)]
               for n, (amount, code, _cid, codmod, dni, doc, name) in enumerate(loans, 1)],
              [6], [6, 14, 11, 42, 13, 13])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{_filename(b, "xlsx")}"'})
