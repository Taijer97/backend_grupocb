"""Cuotas de préstamos personales dentro de «Procesar pagos».

En la lista y en el proceso van junto a las cuotas de créditos con el id en negativo (-id de ploan_installment),
así no chocan con los id de cuotas de créditos (siempre positivos).

Reglas (como el sistema de préstamos):
- En cada cuota ``amount_to_pay`` es el SALDO que falta y ``paid_amount`` lo pagado: total = saldo + pagado
  (así están las 10 mil cuotas copiadas; p. ej. 234 = 23 por pagar + 211 pagado).
- Cuota abierta = activa, en estado Pendiente / Vencida / Pagada parcialmente y con saldo.
- Cada cobro es un ``ploan_payment`` (estado «Pago total» o «Pago parcial»): suma a lo pagado y resta del saldo.
- Si queda cubierta: «Pagada» (o «Pagada con retraso» si se cobró después del vencimiento).
- Si no queda cubierta y se marca «Cerrar»: el faltante pasa a una cuota nueva un mes después de la última
  (monto adicional) y la cuota queda «Aplazada» con su saldo, como al aplazar en el sistema de préstamos (las
  cuotas aplazadas no cuentan como deuda: su saldo vive en la cuota nueva).
  Sin «Cerrar», queda «Pagada parcialmente» y sigue abierta.
- Sin descuentos/condonaciones (el sistema de préstamos no los tenía).
- Si ya no queda saldo en el préstamo: registro «Pagado» y préstamo «Finalizado».
"""

import calendar
from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.models import Agreement, Customer, Employee, PaymentMethod, PLoan, PLoanInstallment, PLoanPayment
from app.schemas import CarriedOut, PendingInstallmentOut, ProcessItemIn, ProcessLineOut
from app.services.ploan_calc import add_months

OPEN = ("Pendiente", "Vencida", "Pagada parcialmente")
ACTIVE_LOANS = ("En curso", "Aplazado")
CENT = Decimal("0.01")
ZERO = Decimal(0)
LOCAL_PAYMENT_ID, LOCAL_INSTALLMENT_ID = 100_000_000, 100_000_000


def _left():
    return PLoanInstallment.amount_to_pay  # saldo que falta pagar


def pending_loan_rows(db: Session, year: int, month: int, agreement_id: int | None, paymentmethod_id: int | None,
                      q: str | None, include_overdue: bool, customer_ids: list[int] | None = None,
                      agreement_ids: list[int] | None = None, next_only: bool = False) -> list[PendingInstallmentOut]:
    """Cuotas abiertas del mes (o hasta el mes). Con ``next_only``: la próxima cuota abierta de cada préstamo vigente,
    sea del mes que sea (atrasada o futura), para ver todos los préstamos en curso."""
    start = date(year, month, 1)
    end = date(year, month, calendar.monthrange(year, month)[1])
    name = func.coalesce(Customer.fullname1, PLoan.doc_number)
    stmt = (select(PLoanInstallment, PLoan, name, Customer.dni, Customer.ca_modularcode, Agreement.shortname, PaymentMethod.name)
            .join(PLoan, PLoan.id == PLoanInstallment.loan_id)
            .outerjoin(Customer, Customer.id == PLoan.customer_id)
            .outerjoin(Agreement, Agreement.id == PLoan.agreement_id)
            .outerjoin(PaymentMethod, PaymentMethod.id == PLoan.paymentmethod_id)
            .where(PLoanInstallment.active.is_(True), PLoanInstallment.status.in_(OPEN), _left() > 0,
                   PLoan.deleted.is_(False), PLoan.record_status.in_(ACTIVE_LOANS), PLoan.customer_id.is_not(None)))
    if next_only:
        pass
    elif include_overdue:
        stmt = stmt.where(PLoanInstallment.due_date <= end)
    else:
        stmt = stmt.where(PLoanInstallment.due_date >= start, PLoanInstallment.due_date <= end)
    if agreement_id:
        stmt = stmt.where(PLoan.agreement_id == agreement_id)
    if paymentmethod_id:
        stmt = stmt.where(PLoan.paymentmethod_id == paymentmethod_id)
    if agreement_ids is not None:
        stmt = stmt.where(PLoan.agreement_id.in_(agreement_ids or [-1]))
    if customer_ids is not None:
        stmt = stmt.where(PLoan.customer_id.in_(customer_ids or [-1]))
    if q and q.strip():
        term = q.strip()
        stmt = stmt.where(or_(Customer.dni.startswith(term), Customer.ca_modularcode.startswith(term), PLoan.code == term)
                          if term.isdigit() else Customer.fullname1.ilike(f"%{term}%"))
    rows = db.execute(stmt).all()
    if next_only:
        first: dict[int, tuple] = {}
        for row in rows:
            cur = first.get(row[1].id)
            if cur is None or (row[0].due_date, row[0].num) < (cur[0].due_date, cur[0].num):
                first[row[1].id] = row
        rows, include_overdue = list(first.values()), True  # la próxima es la más antigua: no hay deuda anterior

    previous: dict[int, Decimal] = {}
    if not include_overdue and rows:
        ids = list({r[1].id for r in rows})
        for lid, total in db.execute(select(PLoanInstallment.loan_id, func.sum(_left()))
                                     .where(PLoanInstallment.loan_id.in_(ids), PLoanInstallment.active.is_(True),
                                            PLoanInstallment.status.in_(OPEN), PLoanInstallment.due_date < start, _left() > 0)
                                     .group_by(PLoanInstallment.loan_id)):
            previous[lid] = Decimal(total).quantize(CENT)
    out = []
    for i, loan, cus, dni, codmod, agr, pm in rows:
        out.append(PendingInstallmentOut(
            id=-i.id, kind="loan", credit_id=loan.id, num=i.num, num_installments=loan.installment_count or 0,
            additional=bool(i.additional_amount and not i.capital_amount), date=i.due_date, year=i.due_date.year,
            month=i.due_date.month, contract=f"PP {loan.code or loan.id}", customer_id=loan.customer_id, customer=cus or "",
            dni=dni or loan.doc_number, codmod=codmod, store_name="Préstamo personal", agreement=agr, paymentmethod=pm,
            amount=i.total_amount, paid_amount=i.paid_amount, discounted_amount=ZERO,
            pending=i.amount_to_pay.quantize(CENT), previous_debt=ZERO if include_overdue else previous.get(loan.id, ZERO)))
    return out


def _next(db: Session, col, floor: int) -> int:
    return max(db.scalar(select(func.max(col))) or 0, floor) + 1


def process_loan_items(db: Session, items: list[ProcessItemIn], user: Employee, result: dict, lines: list[ProcessLineOut]) -> None:
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    if not items:
        return
    lock = db.get_bind().dialect.name != "sqlite"
    stmt = select(PLoanInstallment).where(PLoanInstallment.id.in_([-it.installment_id for it in items]))
    insts = {i.id: i for i in db.scalars(stmt.with_for_update() if lock else stmt)}
    agreements = dict(db.execute(select(Agreement.id, Agreement.shortname)).all())
    next_pay = _next(db, PLoanPayment.id, LOCAL_PAYMENT_ID)
    next_inst = _next(db, PLoanInstallment.id, LOCAL_INSTALLMENT_ID)
    touched: set[int] = set()
    for it in items:
        inst = insts.get(-it.installment_id)
        if inst is None:
            raise bad(f"La cuota de préstamo {-it.installment_id} no existe")
        loan = db.get(PLoan, inst.loan_id)
        cus = db.get(Customer, loan.customer_id) if loan.customer_id else None
        label = f"Préstamo {loan.code or loan.id} cuota {inst.num} ({cus.fullname1 if cus else loan.doc_number})"
        if loan.deleted or loan.record_status not in ACTIVE_LOANS:
            raise bad(f"{label}: el préstamo no está vigente ({loan.record_status})")
        if not inst.active or inst.status not in OPEN:
            raise bad(f"{label}: la cuota ya está {inst.status or 'cerrada'} (¿la procesó otra persona?)")
        pend = inst.amount_to_pay.quantize(CENT)
        payment = it.payment.quantize(CENT)
        if it.discount > 0:
            raise bad(f"{label}: los préstamos personales no tienen descuento/condonación")
        if payment > pend:
            raise bad(f"{label}: lo cobrado ({payment}) supera lo pendiente ({pend})")
        if payment == 0 and not it.close:
            raise bad(f"{label}: no hay nada que registrar (monto 0 y sin cerrar)")
        note = (it.note or "").strip()
        left = pend - payment
        if payment > 0:
            db.add(PLoanPayment(id=next_pay, loan_id=loan.id, loan_code=loan.code, amount=payment,
                                paymentmethod_id=loan.paymentmethod_id, installments=str(inst.num),
                                status="Pago total" if left <= 0 else "Pago parcial", note=note or None,
                                record_date=datetime.combine(it.date, datetime.now().time()), recorder_id=user.id,
                                responsible_name=user.fullname))
            next_pay += 1
            inst.paid_amount += payment
            inst.amount_to_pay -= payment
            inst.paid_date = it.date
            result["payments"] += 1
            result["payment_amount"] += payment
        line = ProcessLineOut(
            installment_id=-inst.id, kind="loan", credit_id=loan.id, contract=f"PP {loan.code or loan.id}",
            customer_id=loan.customer_id, customer=(cus.fullname1 if cus else None) or loan.doc_number or "",
            codmod=cus.ca_modularcode if cus else None, dni=cus.dni if cus else loan.doc_number,
            agreement=agreements.get(loan.agreement_id), num=inst.num, additional=False, due=inst.due_date,
            amount=inst.total_amount, pending_before=pend, payment=payment, discount=ZERO, shortfall=max(left, ZERO),
            outcome="paid" if left <= 0 else "carried" if it.close else "open", date=it.date, note=note or None)
        lines.append(line)
        if left <= 0:
            inst.status = "Pagada con retraso" if it.date > inst.due_date else "Pagada"
            result["closed"] += 1
        elif it.close:
            last_num, last_due = db.execute(select(func.max(PLoanInstallment.num), func.max(PLoanInstallment.due_date))
                                            .where(PLoanInstallment.loan_id == loan.id)).one()
            due = add_months(last_due, 1, loan.payment_day or last_due.day)
            db.add(PLoanInstallment(id=next_inst, loan_id=loan.id, num=last_num + 1, due_date=due, capital_amount=ZERO,
                                    interest_amount=ZERO, additional_amount=left, total_amount=left, amount_to_pay=left,
                                    paid_amount=ZERO, status="Pendiente"))
            next_inst += 1
            line.carried_to.append(CarriedOut(num=last_num + 1, date=due, amount=left, new=True, total=left))
            inst.status = "Aplazada"
            loan.installment_count = (loan.installment_count or 0) + 1
            result["closed"] += 1
            result["carried_over"] += 1
            result["carried_amount"] += left
        else:
            inst.status = "Pagada parcialmente"
        result["processed"] += 1
        db.flush()
        touched.add(loan.id)

    for lid in touched:
        debt = db.scalar(select(func.coalesce(func.sum(_left()), 0)).where(
            PLoanInstallment.loan_id == lid, PLoanInstallment.active.is_(True), PLoanInstallment.status.in_(OPEN)))
        if Decimal(debt) <= 0:
            loan = db.get(PLoan, lid)
            loan.record_status, loan.loan_status = "Pagado", "Finalizado"
            result["loans_paid"] = result.get("loans_paid", 0) + 1
            for ln in lines:
                if ln.kind == "loan" and ln.credit_id == lid:
                    ln.credit_paid = True


def customer_loans(db: Session, customer_ids: list[int], today: date | None = None) -> dict[int, list[dict]]:
    """Préstamos personales vigentes con saldo de cada socio: código, saldo, cuotas vencidas y próxima cuota.
    Para avisar en Créditos que el socio también debe un préstamo."""
    today = today or date.today()
    out: dict[int, list[dict]] = {}
    ids = list({c for c in customer_ids if c})
    for chunk in (ids[i:i + 1000] for i in range(0, len(ids), 1000)):
        rows = db.execute(
            select(PLoan.customer_id, PLoan.id, PLoan.code, PLoan.record_status, func.sum(_left()),
                   func.sum(case((PLoanInstallment.due_date < today, 1), else_=0)), func.min(PLoanInstallment.due_date))
            .join(PLoanInstallment, PLoanInstallment.loan_id == PLoan.id)
            .where(PLoan.customer_id.in_(chunk), PLoan.deleted.is_(False), PLoan.record_status.in_(ACTIVE_LOANS),
                   PLoanInstallment.active.is_(True), PLoanInstallment.status.in_(OPEN), _left() > 0)
            .group_by(PLoan.customer_id, PLoan.id, PLoan.code, PLoan.record_status)
            .order_by(PLoan.id)).all()
        for cid, lid, code, st, debt, overdue, nxt in rows:
            out.setdefault(cid, []).append({"id": lid, "code": code, "status": st, "debt": Decimal(debt).quantize(CENT),
                                            "overdue": int(overdue or 0), "next_due": nxt})
    return out
