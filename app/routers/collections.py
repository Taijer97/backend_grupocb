"""Cobranzas: procesar los pagos de cuotas (descuento por planilla u oficina) y reporte de créditos por cobrar.

Reglas del sistema anterior (pantalla «Planilla de descuento», deducidas de su código y de la BD):

- Se trabaja con las cuotas **abiertas** de un mes (año/mes de la cuota), filtradas por convenio y forma de pago.
- Por cada cuota se registra lo cobrado (``payment`` ligado a la cuota, con la forma de pago y convenio de la
  cuota) y, si corresponde, un descuento / condonación (``discount``). La fecha por defecto es la de la cuota.
- Si con eso la cuota queda cubierta, se cierra.
- Si no queda cubierta y se marca «Cerrar», el faltante se arrastra al final del cronograma (``installmentcomp``):
  primero se **suma a la última cuota adicional** (abierta) hasta completar la cuota normal del crédito, y lo que
  sobra va a una **cuota adicional nueva** (número siguiente, un mes después de la última, forma de pago y convenio
  del crédito). Así lo hacía el sistema anterior (p. ej. una fila de installmentcomp de 238.60 a la adicional que
  llega a 480.60 y otra de 3.20 a la nueva). Si no se marca, la cuota queda abierta con pago parcial.
- Cuando el crédito ya no tiene saldo, ``credit.paid`` = 1.
- Diferencia con el sistema anterior: aquí todas las cuotas elegidas se procesan en una sola transacción
  (o todas o ninguna), en lugar de una petición por cuota.
- No se listan créditos refinanciados (su saldo ya pasó al crédito nuevo) ni eliminados.
"""

import calendar
import io
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from app.services.ploan_collect import pending_loan_rows, process_loan_items
from app.database import get_db, parallel
from app.excel import plain
from app.models import (
    Agreement, Credit, CreditUnion, Customer, Discount, Employee, Installment, InstallmentComp, Payment, PaymentMethod,
    Store,
)
from app.routers.credits import voucher
from app.schemas import (
    CarriedOut, PendingInstallmentOut, PendingList, PendingSummary, ProcessIn, ProcessLineOut, ProcessReportIn, ProcessResultOut,
    UgelImportIn, UgelImportOut,
    UgelLineOut, UgelMissingOut,
)
from app.permissions import UI
from app.realtime import realtime
from app.security import get_current_user
from app.services import ugel

router = APIRouter(prefix="/collections", tags=["cobranzas"])

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
MAX_ROWS = 3000
MONTHS = ["", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto", "Setiembre", "Octubre",
          "Noviembre", "Diciembre"]


def add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _paid_col():
    return (select(func.coalesce(func.sum(Payment.amount), 0))
            .where(Payment.installment_id == Installment.id, Payment.deleted.is_not(True))
            .scalar_subquery())


def _disc_col():
    return (select(func.coalesce(func.sum(Discount.amount), 0))
            .where(Discount.installment_id == Installment.id, Discount.deleted.is_not(True))
            .scalar_subquery())


def _not_refinanced():
    return ~exists().where(CreditUnion.origin_id == Credit.id)


def _pending_rows(db: Session, year: int, month: int, agreement_id: int | None, paymentmethod_id: int | None,
                  store_id: int | None, q: str | None, include_overdue: bool, limit: int | None,
                  customer_ids: list[int] | None = None, agreement_ids: list[int] | None = None):
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    paid, disc = _paid_col().label("paid"), _disc_col().label("disc")
    stmt = (
        # Solo las columnas que se usan: con miles de filas, traer los objetos completos (notas…) tarda más que la consulta
        select(Installment.id, Installment.num, Installment.additional, Installment.date, Installment.year, Installment.month,
               Installment.amount, Credit.id.label("credit_id"), Credit.num_installments, Credit.voucher_series,
               Credit.voucher_num, Credit.customer_id, Credit.cus_name, Credit.cus_idn, Customer.dni,
               Customer.ca_modularcode, Store.name.label("store"), Agreement.shortname.label("agreement"),
               PaymentMethod.name.label("method"), paid, disc)
        .select_from(Installment)
        .join(Credit, Credit.id == Installment.credit_id)
        .join(Customer, Customer.id == Credit.customer_id)
        .join(Store, Store.id == Credit.store_id)
        .outerjoin(Agreement, Agreement.id == Installment.agreement_id)
        .outerjoin(PaymentMethod, PaymentMethod.id == Installment.paymentmethod_id)
        .where(Installment.closed.is_(False), Credit.deleted.is_not(True), _not_refinanced(),
               Installment.amount - _paid_col() - _disc_col() > 0)
    )
    if include_overdue:
        stmt = stmt.where(Installment.date <= end)
    else:
        stmt = stmt.where(Installment.year == year, Installment.month == month)
    if agreement_id:
        stmt = stmt.where(Installment.agreement_id == agreement_id)
    if paymentmethod_id:
        # «+ 0» evita el índice por forma de pago: casi todas las cuotas son de planilla y usarlo duplica el tiempo
        stmt = stmt.where(Installment.paymentmethod_id + 0 == paymentmethod_id)
    if store_id:
        stmt = stmt.where(Credit.store_id == store_id)
    if agreement_ids is not None:
        stmt = stmt.where(Installment.agreement_id.in_(agreement_ids or [-1]))
    if customer_ids is not None:
        stmt = stmt.where(Credit.customer_id.in_(customer_ids or [-1]))
    if q and q.strip():
        term = q.strip()
        if term.isdigit():
            stmt = stmt.where(or_(Customer.dni.startswith(term), Customer.ca_modularcode.startswith(term),
                                  Credit.voucher_num == int(term)))
        else:
            like = f"%{term}%"
            stmt = stmt.where(or_(Credit.cus_name.ilike(like), Customer.fullname1.ilike(like)))
    stmt = stmt.order_by(Credit.cus_name, Installment.date, Installment.num, Installment.id)
    if limit:
        stmt = stmt.limit(limit + 1)
    rows = db.execute(stmt).all()

    # Deuda vencida de meses anteriores, por crédito
    credit_ids = [] if include_overdue else list({r.credit_id for r in rows})  # con atrasadas ya están en la lista
    previous: dict[int, Decimal] = {}
    rem = Installment.amount - _paid_col() - _disc_col()

    def debts(chunk: list[int]):
        return lambda s: s.execute(
            select(Installment.credit_id, func.sum(rem))
            .where(Installment.credit_id.in_(chunk), Installment.closed.is_(False), Installment.date < start, rem > 0)
            .group_by(Installment.credit_id)).all()

    chunks = [credit_ids[i:i + 1000] for i in range(0, len(credit_ids), 1000)]
    for part in parallel(db, *(debts(c) for c in chunks)):
        previous.update((cid, Decimal(total).quantize(CENT)) for cid, total in part)

    out = []
    for r in rows:
        p, d = Decimal(r.paid).quantize(CENT), Decimal(r.disc).quantize(CENT)
        prev = ZERO if include_overdue else previous.get(r.credit_id, ZERO)
        out.append(PendingInstallmentOut(
            id=r.id, credit_id=r.credit_id, num=r.num, num_installments=r.num_installments or 0, additional=bool(r.additional),
            date=r.date, year=r.year, month=r.month, contract=voucher(r.voucher_series, r.voucher_num),
            customer_id=r.customer_id, customer=r.cus_name, dni=r.dni or r.cus_idn, codmod=r.ca_modularcode,
            store_name=r.store, agreement=r.agreement, paymentmethod=r.method, amount=r.amount, paid_amount=p,
            discounted_amount=d, pending=(r.amount - p - d).quantize(CENT), previous_debt=prev,
        ))
    return out


def _normal_amount(db: Session, credit_id: int) -> Decimal:
    """Cuota normal del crédito: el monto más repetido entre sus cuotas del cronograma (no adicionales)."""
    row = db.execute(select(Installment.amount, func.count()).where(Installment.credit_id == credit_id,
                                                                     Installment.additional.is_not(True))
                     .group_by(Installment.amount).order_by(func.count().desc(), Installment.amount.desc()).limit(1)).first()
    return Decimal(row[0]) if row else ZERO


def _summary(rows: list[PendingInstallmentOut]) -> PendingSummary:
    return PendingSummary(count=len(rows), customers=len({r.customer_id for r in rows}),
                          amount=sum((r.amount for r in rows), ZERO), pending=sum((r.pending for r in rows), ZERO))


@router.get("/pending", response_model=PendingList)
def pending(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    store_id: int | None = None,
    q: str | None = None,
    include_overdue: bool = Query(False, description="Incluir cuotas abiertas de meses anteriores"),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Cuotas abiertas con saldo del mes (o hasta el mes, con atrasadas)."""
    rows = _pending_rows(db, year, month, agreement_id, paymentmethod_id, store_id, q, include_overdue, MAX_ROWS)
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    return PendingList(data=rows, summary=_summary(rows), truncated=truncated)


@router.post("/process", response_model=ProcessResultOut)
def process(body: ProcessIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    if any(it.installment_id < 0 for it in body.items):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "Las cuotas de préstamos personales se procesan en Préstamos personales › Procesar pagos")
    return _run(body, db, user, UI["procesar_pagos"], "/cobranzas/procesar-pagos")


def _run(body: ProcessIn, db: Session, user: Employee, screen: int, link: str) -> ProcessResultOut:
    # Dos personas procesando las mismas cuotas a la vez: la segunda recibe el aviso al instante
    with realtime.lock([f"installment:{it.installment_id}" if it.installment_id > 0 else f"ploan-inst:{-it.installment_id}"
                        for it in body.items],
                       "Otra persona está procesando ahora algunas de estas cuotas. Espera a que termine y vuelve a cargar la lista."):
        out = _process(body, db, user)
    realtime.notify("Pagos procesados", f"{user.fullname} procesó {out.processed} cuota{'' if out.processed == 1 else 's'} · "
                    f"cobrado S/ {out.payment_amount:,.2f}" + (f" · {out.carried_over} con faltante" if out.carried_over else ""),
                    screens=[screen], exclude=[user.id], link=link, tone="ok")
    return out


def _process(body: ProcessIn, db: Session, user: Employee) -> ProcessResultOut:
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    ids = [it.installment_id for it in body.items]
    if len(set(ids)) != len(ids):
        raise bad("Hay cuotas repetidas en la lista")
    loan_items = [it for it in body.items if it.installment_id < 0]  # cuotas de préstamos personales (id negativo)
    credit_items = [it for it in body.items if it.installment_id > 0]
    ids = [it.installment_id for it in credit_items]

    lock = db.get_bind().dialect.name != "sqlite"
    stmt = select(Installment).where(Installment.id.in_(ids))
    installments = {i.id: i for i in db.scalars(stmt.with_for_update() if lock else stmt)}
    by = user.fullname
    result = dict(processed=0, payments=0, payment_amount=ZERO, discount_amount=ZERO, closed=0, carried_over=0,
                  carried_amount=ZERO, credits_paid=0, loans_paid=0)
    touched: set[int] = set()
    lines: list[ProcessLineOut] = []
    agreements = dict(db.execute(select(Agreement.id, Agreement.shortname)).all())

    for it in credit_items:
        inst = installments.get(it.installment_id)
        if inst is None:
            raise bad(f"La cuota {it.installment_id} no existe")
        credit = db.get(Credit, inst.credit_id)
        label = f"Contrato {voucher(credit.voucher_series, credit.voucher_num)} cuota {inst.num} ({credit.cus_name})"
        if credit.deleted:
            raise bad(f"{label}: el crédito está eliminado")
        if inst.closed:
            raise bad(f"{label}: la cuota ya está cerrada (¿la procesó otra persona?)")
        if db.scalar(select(exists().where(CreditUnion.origin_id == credit.id))):
            raise bad(f"{label}: el crédito fue refinanciado")
        paid = db.scalar(select(func.coalesce(func.sum(Payment.amount), 0))
                         .where(Payment.installment_id == inst.id, Payment.deleted.is_not(True)))
        disc = db.scalar(select(func.coalesce(func.sum(Discount.amount), 0))
                         .where(Discount.installment_id == inst.id, Discount.deleted.is_not(True)))
        pend = (inst.amount - Decimal(paid) - Decimal(disc)).quantize(CENT)
        payment, discount = it.payment.quantize(CENT), it.discount.quantize(CENT)
        if payment + discount > pend:
            raise bad(f"{label}: lo cobrado más el descuento ({payment + discount}) supera lo pendiente ({pend})")
        if payment == 0 and discount == 0 and not it.close:
            raise bad(f"{label}: no hay nada que registrar (monto 0 y sin cerrar)")
        # Una refinanciación «con cuota en proceso» trae una cuota con fecha anterior al contrato nuevo
        # (p. ej. contrato del 16/12 con cuota del 06/12): su pago puede llevar la fecha de esa cuota.
        if it.date < min(credit.date, inst.date):
            raise bad(f"{label}: la fecha de pago es anterior al crédito y a la cuota")

        note = (it.note or "").strip()
        if payment > 0:
            db.add(Payment(recorder_id=user.id, paymentmethod_id=inst.paymentmethod_id, agreement_id=inst.agreement_id,
                           customer_id=credit.customer_id, credit_id=credit.id, installment_id=inst.id, date=it.date,
                           amount=payment, note=note, add_by=by, upd_by=by, deleted=False))
            result["payments"] += 1
            result["payment_amount"] += payment
        if discount > 0:
            db.add(Discount(recorder_id=user.id, customer_id=credit.customer_id, credit_id=credit.id,
                            installment_id=inst.id, date=it.date, amount=discount, note=note, add_by=by, upd_by=by,
                            deleted=False))
            result["discount_amount"] += discount

        left = pend - payment - discount
        customer = db.get(Customer, credit.customer_id)
        line = ProcessLineOut(
            installment_id=inst.id, credit_id=credit.id, contract=voucher(credit.voucher_series, credit.voucher_num),
            customer_id=credit.customer_id, customer=credit.cus_name or "", codmod=customer.ca_modularcode if customer else None,
            dni=customer.dni if customer else None, agreement=agreements.get(inst.agreement_id), num=inst.num,
            additional=bool(inst.additional), due=inst.date, amount=inst.amount, pending_before=pend, payment=payment,
            discount=discount, shortfall=max(left, ZERO), outcome="paid" if left <= 0 else "carried" if it.close else "open",
            date=it.date, note=note or None)
        lines.append(line)
        if left <= 0:
            inst.closed = True
            result["closed"] += 1
        elif it.close:
            db.flush()
            rest = left
            last = db.scalar(select(Installment).where(Installment.credit_id == credit.id)
                             .order_by(Installment.num.desc(), Installment.id.desc()).limit(1))
            normal = _normal_amount(db, credit.id)
            # 1) Completar la última cuota adicional abierta hasta la cuota normal
            if last is not None and last.id != inst.id and last.additional and not last.closed and last.amount < normal:
                add = min(normal - last.amount, rest)
                last.amount += add
                last.upd_by = by
                db.add(InstallmentComp(origin_id=inst.id, target_id=last.id, amount=add))
                line.carried_to.append(CarriedOut(num=last.num, date=last.date, amount=add, new=False, total=last.amount))
                rest -= add
            # 2) Lo que sobra, a una cuota adicional nueva
            if rest > 0:
                last_num, last_date = db.execute(
                    select(func.max(Installment.num), func.max(Installment.date)).where(Installment.credit_id == credit.id)
                ).one()
                new_date = add_months(last_date, 1)
                target = Installment(credit_id=credit.id, paymentmethod_id=credit.paymentmethod_id,
                                     agreement_id=credit.agreement_id, num=last_num + 1, date=new_date, year=new_date.year,
                                     month=new_date.month, day=new_date.day, amount=rest, additional=True, closed=False,
                                     add_by=by, upd_by=by)
                db.add(target)
                db.flush()
                db.add(InstallmentComp(origin_id=inst.id, target_id=target.id, amount=rest))
                line.carried_to.append(CarriedOut(num=target.num, date=target.date, amount=rest, new=True, total=rest))
            inst.closed = True
            result["closed"] += 1
            result["carried_over"] += 1
            result["carried_amount"] += left
        inst.upd_by = by
        result["processed"] += 1
        touched.add(credit.id)

    db.flush()
    for cid in touched:
        rem = Installment.amount - _paid_col() - _disc_col()
        debt = db.scalar(select(func.coalesce(func.sum(rem), 0))
                         .where(Installment.credit_id == cid, Installment.closed.is_(False)))
        if Decimal(debt) <= 0:
            credit = db.get(Credit, cid)
            if not credit.paid:
                credit.paid = True
                credit.upd_by = by
                result["credits_paid"] += 1
                for ln in lines:
                    if ln.credit_id == cid:
                        ln.credit_paid = True
    process_loan_items(db, loan_items, user, result, lines)  # misma transacción: o todo o nada
    db.commit()
    return ProcessResultOut(**result, lines=lines)


@router.post("/process-report.xlsx")
def process_report(body: ProcessReportIn, _: Employee = Depends(get_current_user)):
    """Pasa a Excel el reporte final de un proceso de pagos: una hoja de resumen y una por sección."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Resumen"
    ws.append(plain(ws, [body.title]))
    ws["A1"].font = Font(bold=True, size=14)
    if body.subtitle:
        ws.append(plain(ws, [body.subtitle]))
    ws.append([])
    for item in body.summary:
        ws.append(plain(ws, [item.label, item.value]))
        if item.money:
            ws.cell(ws.max_row, 2).number_format = "#,##0.00"
    ws.column_dimensions["A"].width = 48
    ws.column_dimensions["B"].width = 18

    fill = PatternFill("solid", fgColor="0B8A4C")
    used: set[str] = {"Resumen"}
    for sec in body.sections:
        name = "".join(ch for ch in sec.title if ch not in '[]:*?/\\')[:31] or "Hoja"
        base, n = name, 2
        while name in used:
            name = f"{base[:28]} {n}"
            n += 1
        used.add(name)
        sh = wb.create_sheet(name)
        sh.append(plain(sh, [sec.title]))
        sh["A1"].font = Font(bold=True, size=12)
        sh.append(plain(sh, sec.columns))
        for cell in sh[2]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in sec.rows:
            sh.append(plain(sh, row))
        if sec.total_row:
            sh.append(plain(sh, sec.total_row))
            for cell in sh[sh.max_row]:
                cell.font = Font(bold=True)
                cell.border = Border(top=Side(style="thin"))
        for c in sec.money_columns:
            for r in range(3, sh.max_row + 1):
                sh.cell(r, c + 1).number_format = "#,##0.00"
        for i, col in enumerate(sec.columns, 1):
            longest = max([len(str(col))] + [len(str(r[i - 1])) for r in sec.rows[:500] if i - 1 < len(r) and r[i - 1] is not None])
            sh.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 8), 45)
        sh.freeze_panes = "A3"
        if sec.rows:
            sh.auto_filter.ref = f"A2:{get_column_letter(len(sec.columns))}{2 + len(sec.rows)}"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="reporte-proceso-pagos-{date.today():%Y%m%d}.xlsx"'})


@router.get("/report.xlsx")
def report(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    store_id: int | None = None,
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Reporte de créditos por cobrar del mes en Excel: una fila por cuota, con la deuda vencida anterior."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    rows = _pending_rows(db, year, month, agreement_id, paymentmethod_id, store_id, None, False, None)
    agreement = db.get(Agreement, agreement_id) if agreement_id else None
    method = db.get(PaymentMethod, paymentmethod_id) if paymentmethod_id else None
    store = db.get(Store, store_id) if store_id else None

    wb = Workbook()
    ws = wb.active
    ws.title = f"{MONTHS[month][:3]} {year}"
    bold = Font(bold=True)
    ws.append([f"CRÉDITOS POR COBRAR — {MONTHS[month].upper()} {year}"])
    ws["A1"].font = Font(bold=True, size=14)
    ws.append([f"Convenio: {agreement.shortname if agreement else 'Todos'}   ·   "
               f"Forma de pago: {method.name if method else 'Todas'}   ·   Tienda: {store.name if store else 'Todas'}"])
    ws.append([])
    headers = ["N°", "Cód. modular", "DNI", "Socio", "Convenio", "Contrato", "Cuota", "Vence", "Monto cuota",
               "Pagado", "Descontado", "Por cobrar", "Deuda vencida anterior", "Total a cobrar"]
    ws.append(headers)
    head_row = ws.max_row
    fill = PatternFill("solid", fgColor="0B8A4C")
    for cell in ws[head_row]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    money = '#,##0.00'
    for n, r in enumerate(rows, 1):
        ws.append(plain(ws, [n, r.codmod or "", r.dni or "", r.customer, r.agreement or "", r.contract,
                   f"{r.num}{'A' if r.additional else ''}/{r.num_installments}" if r.num_installments else str(r.num),
                   r.date, float(r.amount), float(r.paid_amount), float(r.discounted_amount), float(r.pending),
                   float(r.previous_debt), float(r.pending + r.previous_debt)]))
        ws.cell(ws.max_row, 8).number_format = "DD/MM/YYYY"
        for col in range(9, 15):
            ws.cell(ws.max_row, col).number_format = money
    if rows:
        first, last = head_row + 1, ws.max_row
        ws.append(["", "", "", f"TOTAL ({len({r.customer_id for r in rows})} socios, {len(rows)} cuotas)"] + [""] * 4
                  + [f"=SUM({get_column_letter(c)}{first}:{get_column_letter(c)}{last})" for c in range(9, 15)])
        top = Border(top=Side(style="thin"))
        for cell in ws[ws.max_row]:
            cell.font = bold
            cell.border = top
            if cell.column >= 9:
                cell.number_format = money
    widths = [6, 13, 11, 38, 16, 13, 8, 11, 12, 11, 11, 12, 14, 13]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(head_row + 1, 1)
    ws.auto_filter.ref = f"A{head_row}:{get_column_letter(len(headers))}{max(ws.max_row - (1 if rows else 0), head_row)}"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    name = f"creditos-por-cobrar-{year}-{month:02d}{'-' + agreement.shortname.replace(' ', '_') if agreement else ''}.xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/import-ugel", response_model=UgelImportOut)
def import_ugel(body: UgelImportIn, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return _import_ugel(body, db, loans=False)


def _import_ugel(body: UgelImportIn, db: Session, loans: bool) -> UgelImportOut:
    """Lee el reporte REM009 de la UGEL y propone cómo aplicar lo descontado. No guarda nada: la pantalla
    rellena «Procesar pagos» y el usuario confirma.

    Reparto por socio (buscado por código modular): sus cuotas abiertas con saldo de la forma de pago elegida
    (PLANILLA) con vencimiento hasta el mes del reporte, de la más antigua a la más nueva; lo que sobra se informa
    como exceso. También se listan las cuotas del mes de esos socios que quedan sin cubrir y los socios de los
    convenios de la entidad (mismo código de descuento) que tienen cuotas del mes pero no figuran en el archivo.
    """
    try:
        rep = ugel.parse(body.filename, body.content)
    except ugel.UgelFormatError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None

    # Convenios de la entidad: por nombre («UGEL - ATALAYA» → convenios «… ATALAYA»). El código de descuento del
    # archivo (1535) no sirve: es el de la cooperativa y lo comparten todos los convenios.
    agreements = []
    place = (rep.entity or "").split("-")[-1].strip()
    if place:
        agreements = db.execute(select(Agreement.id, Agreement.shortname)
                                .where(Agreement.name.ilike(f"%{place}"))).all()
    agreement_ids = [a.id for a in agreements]

    by_codmod: dict[str, Customer] = {}
    codmods = [l.codmod for l in rep.lines]
    for chunk in (codmods[i:i + 1000] for i in range(0, len(codmods), 1000)):
        for c in db.scalars(select(Customer).where(Customer.ca_modularcode.in_(chunk)).order_by(Customer.id)):
            by_codmod.setdefault(c.ca_modularcode, c)

    # Socios de la entidad con cuotas del mes que no están en el archivo
    missing_rows: list[PendingInstallmentOut] = []
    if agreement_ids:
        missing_rows = (pending_loan_rows(db, rep.year, rep.month, None, body.paymentmethod_id, None, False,
                                          agreement_ids=agreement_ids) if loans else
                        _pending_rows(db, rep.year, rep.month, None, body.paymentmethod_id, None, None, False, None,
                                      agreement_ids=agreement_ids))
    found_ids = {c.id for c in by_codmod.values()}
    missing_rows = [r for r in missing_rows if r.customer_id not in found_ids]

    # Créditos y préstamos personales se cobran en pantallas distintas: cada una cruza el archivo con sus cuotas
    rows = (pending_loan_rows(db, rep.year, rep.month, None, body.paymentmethod_id, None, True, customer_ids=list(found_ids))
            if loans else _pending_rows(db, rep.year, rep.month, None, body.paymentmethod_id, None, None, True, None,
                                        customer_ids=list(found_ids)))
    by_customer: dict[int, list[PendingInstallmentOut]] = {}
    for r in sorted(rows, key=lambda r: (r.date, r.credit_id, r.num)):
        by_customer.setdefault(r.customer_id, []).append(r)

    suggested: dict[int, Decimal] = {}
    lines: list[UgelLineOut] = []
    for l in sorted(rep.lines, key=lambda l: l.name):
        c = by_codmod.get(l.codmod)
        if c is None:
            lines.append(UgelLineOut(codmod=l.codmod, name=l.name, amount=l.amount, excess=l.amount, status="not_found"))
            continue
        left = l.amount
        own = by_customer.get(c.id, [])
        for r in own:
            if left <= 0:
                break
            take = min(left, r.pending)
            suggested[r.id] = take
            left -= take
        allocated = l.amount - left
        month_unpaid = any(r.year == rep.year and r.month == rep.month and suggested.get(r.id, ZERO) < r.pending for r in own)
        status_ = "no_debt" if not own else "excess" if left > 0 else "partial_debt" if month_unpaid else "ok"
        lines.append(UgelLineOut(codmod=l.codmod, name=l.name, amount=l.amount, customer_id=c.id,
                                 customer=(own[0].customer if own else c.fullname1) or l.name,
                                 allocated=allocated, excess=left, status=status_))

    # Filas a mostrar: las que reciben monto y las del mes (aunque no reciban), más las de socios faltantes
    shown = [r for r in rows if r.id in suggested or (r.year == rep.year and r.month == rep.month)]
    shown_ids = {r.id for r in shown}
    shown += [r for r in missing_rows if r.id not in shown_ids]
    shown.sort(key=lambda r: (r.customer, r.date, r.num))

    missing: dict[int, UgelMissingOut] = {}
    for r in missing_rows:
        m = missing.setdefault(r.customer_id, UgelMissingOut(customer_id=r.customer_id, customer=r.customer,
                                                             codmod=r.codmod, agreement=r.agreement, pending=ZERO))
        m.pending += r.pending

    return UgelImportOut(
        year=rep.year, month=rep.month, report_date=rep.report_date, entity=rep.entity, discountcode=rep.discountcode,
        agreements=[a.shortname for a in agreements], file_count=rep.record_count,
        file_total=sum((l.amount for l in rep.lines), ZERO), declared_count=rep.declared_count,
        allocated_total=sum((l.allocated for l in lines), ZERO), excess_total=sum((l.excess for l in lines), ZERO),
        lines=lines, missing=sorted(missing.values(), key=lambda m: m.customer), rows=shown, suggested=suggested,
    )


# ------------------------------------------------------------------ préstamos personales (pantalla propia)

loan_router = APIRouter(prefix="/ploans/collect", tags=["préstamos personales"])


@loan_router.get("/pending", response_model=PendingList)
def loan_pending(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    agreement_id: int | None = None,
    paymentmethod_id: int | None = None,
    q: str | None = None,
    include_overdue: bool = Query(False, description="Incluir cuotas abiertas de meses anteriores"),
    next_only: bool = Query(False, description="La próxima cuota de cada préstamo vigente, sin importar el mes"),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    """Cuotas de préstamos personales por cobrar del mes (id en negativo, como las procesa ``/process``)."""
    rows = pending_loan_rows(db, year, month, agreement_id, paymentmethod_id, q, include_overdue, next_only=next_only)
    rows.sort(key=lambda r: (r.customer, r.date, r.num))
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    return PendingList(data=rows, summary=_summary(rows), truncated=truncated)


@loan_router.post("/process", response_model=ProcessResultOut)
def loan_process(body: ProcessIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    if any(it.installment_id > 0 for it in body.items):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "Aquí solo se procesan cuotas de préstamos personales")
    return _run(body, db, user, UI["prestamos_cobro"], "/prestamos/procesar")


@loan_router.post("/import-ugel", response_model=UgelImportOut)
def loan_import_ugel(body: UgelImportIn, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return _import_ugel(body, db, loans=True)


@loan_router.post("/process-report.xlsx")
def loan_process_report(body: ProcessReportIn, user: Employee = Depends(get_current_user)):
    return process_report(body, user)
