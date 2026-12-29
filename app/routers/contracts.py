"""Registro de contratos de crédito, con las reglas del sistema anterior (deducidas de la BD):

- El número de contrato es el del talonario físico: lo escribe el usuario (talonario + serie + número),
  único en contract, credit y sale.
- Un contrato crea: contract (copia de los datos del socio), credit (1:1), sale tipo C con sus
  saledetail, las cuotas (installment) y una fila en credit_audit.
- Refinanciar = una línea con el producto O-001 «DEUDA» por el saldo del crédito anterior,
  con saledetail.id_credit = crédito anterior y una fila creditunion (origen → nuevo).
  El crédito anterior no se modifica.
- Cada línea saca stock de la ubicación de la tienda (stockmvt O ligado a la línea). Los conceptos de
  la categoría «OTROS CONCEPTOS» (DEUDA, OTROS) también, y su stock queda en negativo.
- Equipos con serie: inv_unit.sales_order_line_id = línea de venta, versión + 1 e historial UNIT_SOLD.
- Cronograma mensual libre (el usuario ajusta montos y fechas); la suma = monto − cuota inicial.

Eliminar un contrato es en dos pasos: se pide (queda pendiente) y un administrador lo aprueba o rechaza en
Registros eliminados. Al aprobarse (sin pagos ni descuentos de cuotas) se deshace sin borrar filas: crédito, contrato y venta
quedan con deleted = 1 y el número del talonario liberado (queda en la nota); el stock vuelve con un stockmvt I
por cada salida, los equipos se liberan (UNIT_REMOVED_FROM_SALES_ORDER_LINE), la cuota inicial se anula y
los créditos que refinanciaba vuelven a quedar abiertos (se quita su fila creditunion).
"""

import json
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.store_scope import store_scope
from app.database import get_db
from app.models import (
    Agreement, Category, Configuration, Contract, Credit, CreditAudit, CreditUnion, Customer, Discount, Employee, Installment,
    InvUnit, InvUnitHistory, OrgLocation, Payment, PaymentMethod, Product, Sale, SaleDetail, SaleInstallment, Stock, StockMvt, Store, Ubigeo,
    VoucherPack, Workcenter,
)
from app.routers import edocs
from app.routers.credits import get_credit, get_sale, voucher
from app.schemas import (
    ApiList, ApiResponse, ContractIn, CreditNoteIn, CreditOut, CurrentPacksOut, CustomerOut, NamedOut, PaymentOptionsIn, RefinanceableOut, SaleIn, SaleOut, SalePayIn,
)
from app.security import get_current_user
from app.services.credits import credit_aggregates, debt_expr, installment_rows
from app.permissions import UI, user_perms
from app.realtime import realtime
from app.services.deletions import DeletionRequestOut, ReasonIn, create_request, to_out as deletion_out
from app.services import sale_terms
from app.services.inventory import _audit, stock_out_sale

router = APIRouter(tags=["registro de contratos"])

DEBT_PRODUCT_CODE = "O-001"  # «DEUDA»: línea que trae el saldo de un crédito refinanciado
CONCEPTS_CATEGORY = "OTROS CONCEPTOS"  # productos sin existencias físicas (stock puede quedar negativo)
CENT = Decimal("0.01")


def _num(d: Decimal) -> int | float:
    """Número para los JSON de copia, como los guardaba el sistema anterior (3200, 5445.17)."""
    return int(d) if d == d.to_integral_value() else float(d)


# ---------- catálogos del formulario ----------
@router.get("/voucherpacks", response_model=ApiList[NamedOut])
def voucherpacks(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    rows = db.scalars(select(VoucherPack).where(VoucherPack.active.is_(True)).order_by(VoucherPack.id)).all()
    return ApiList(data=[NamedOut(id=v.id, name=v.name or "", shortname=v.shortname) for v in rows], total=len(rows))


@router.get("/employees", response_model=ApiList[NamedOut])
def employees(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    rows = db.scalars(select(Employee).where(Employee.active.is_(True))).all()
    data = sorted((NamedOut(id=e.id, name=e.fullname) for e in rows), key=lambda n: n.name)
    return ApiList(data=data, total=len(data))


def _customer_out(c: Customer) -> CustomerOut:
    return CustomerOut(
        id=c.id, name=c.fullname2 or f"{c.firstname} {c.lastpatname} {c.lastmatname}".strip(), dni=c.dni,
        codmod=c.ca_modularcode, condition=c.ca_conditioncode, agreement_id=c.agreement_id,
        agreement=c.agreement.shortname if c.agreement else None,
        workcenter=c.workcenter.name if c.workcenter else None, address=c.address, phone=c.phonemobile or c.phone,
    )


@router.get("/customers", response_model=ApiList[CustomerOut])
def search_customers(
    q: str = Query(..., min_length=2, description="Nombre, DNI o código modular"),
    take: int = Query(15, ge=1, le=50),
    db: Session = Depends(get_db),
    _: Employee = Depends(get_current_user),
):
    text = q.strip()
    if text.isdigit():
        cond = or_(Customer.dni.startswith(text), Customer.ca_modularcode.startswith(text))
    else:
        cond = Customer.fullname2.ilike(f"%{text}%") | Customer.fullname1.ilike(f"%{text}%")
    rows = db.scalars(select(Customer).where(cond).options(selectinload(Customer.agreement), selectinload(Customer.workcenter))
                      .order_by(Customer.fullname1).limit(take)).all()
    return ApiList(data=[_customer_out(c) for c in rows], total=len(rows))


def _debts(db: Session, credit_ids: list[int]) -> dict[int, Decimal]:
    """Saldo de varios créditos (monto − inicial − pagado − descontado), en una sola consulta."""
    if not credit_ids:
        return {}
    inst, paid, _refin = credit_aggregates(date.today(), credit_ids)
    rows = db.execute(select(Credit.id, debt_expr(inst, paid)).outerjoin(inst, inst.c.cid == Credit.id)
                      .outerjoin(paid, paid.c.cid == Credit.id).where(Credit.id.in_(credit_ids))).all()
    return {cid: Decimal(debt or 0).quantize(CENT) for cid, debt in rows}


def _refinance_label(c: Credit) -> str:
    return f"CONTRATO N°{voucher(c.voucher_series, c.voucher_num)} - {c.agreement.shortname if c.agreement else ''}".strip(" -")


@router.get("/customers/{customer_id}/refinanceable", response_model=ApiList[RefinanceableOut])
def refinanceable(customer_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    """Créditos del socio con saldo que todavía no fueron refinanciados."""
    already = exists().where(CreditUnion.origin_id == Credit.id)
    rows = db.scalars(select(Credit).where(Credit.customer_id == customer_id, Credit.deleted.is_not(True),
                                           Credit.paid.is_not(True), ~already)
                      .options(selectinload(Credit.agreement)).order_by(Credit.date)).all()
    debts = _debts(db, [c.id for c in rows])
    data = []
    for c in rows:
        debt = debts.get(c.id, Decimal("0.00"))
        if debt > 0:
            insts = installment_rows(db, c.id, date.today())
            nxt = next((i for i in insts if i["debt"] > 0), None)
            each = c.installment_amount or (insts[0]["amount"] if insts else None)  # cuota pactada; si falta, la 1.ª
            data.append(RefinanceableOut(id=c.id, contract=voucher(c.voucher_series, c.voucher_num),
                                         agreement=c.agreement.shortname if c.agreement else None, date=c.date,
                                         amount=c.amount, debt=debt, description=_refinance_label(c), installment_amount=each,
                                         next_installment_date=nxt["date"] if nxt else None,
                                         next_installment_debt=nxt["debt"] if nxt else None))
    return ApiList(data=data, total=len(data))


# ---------- registro ----------
@router.post("/contracts", response_model=ApiResponse[CreditOut], status_code=201)
def create_contract(body: ContractIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
                    scope: int | None = Depends(store_scope)):
    _own_store(body.store_id, scope)
    # Dos personas registrando el mismo número a la vez: la segunda recibe el aviso al instante
    with realtime.lock([f"contract:{body.voucherpack_id or 'vigente'}:{body.voucher_series}:{body.voucher_num}"],
                       f"Otra persona está registrando ahora el contrato {voucher(body.voucher_series, body.voucher_num)}"):
        return _create_contract(body, db, user)


def _create_contract(body: ContractIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    conflict = lambda m: HTTPException(status.HTTP_409_CONFLICT, m)  # noqa: E731

    # --- catálogos ---
    store, location = _store_location(db, body.store_id)
    pack_id = body.voucherpack_id or _current_pack(db, "CURRENT_CONTRACT_VOUCHERPACK_ID", "UGELPANO")
    pack = db.get(VoucherPack, pack_id) if pack_id else None
    if pack is None or not pack.active:
        raise bad("No hay un talonario de contratos vigente" if body.voucherpack_id is None else "Talonario no válido")
    agreement = db.get(Agreement, body.agreement_id)
    if agreement is None or not agreement.active:
        raise bad("Convenio no válido")
    method = db.get(PaymentMethod, body.paymentmethod_id)
    if method is None:
        raise bad("Forma de pago no válida")
    salesman = db.get(Employee, body.salesman_id) if body.salesman_id else None
    if body.salesman_id and (salesman is None or not salesman.active):
        raise bad("Vendedor no válido")
    customer = db.get(Customer, body.customer_id)
    if customer is None:
        raise bad("Socio no encontrado")
    customer.is_customer = True  # como el sistema anterior: es «cliente» desde su primer crédito

    number = voucher(body.voucher_series, body.voucher_num)
    if _voucher_taken(db, pack.id, body.voucher_series, body.voucher_num):
        raise conflict(f"El contrato {number} del talonario {pack.shortname} ya está registrado")

    if not body.lines and not body.refinance:
        raise bad("Agrega al menos un producto o un crédito a refinanciar")

    # --- refinanciaciones ---
    debt_product = db.scalar(select(Product).where(Product.code == DEBT_PRODUCT_CODE))
    if body.refinance and debt_product is None:
        raise bad(f"Falta el producto {DEBT_PRODUCT_CODE} (DEUDA) para registrar refinanciaciones")
    refin: list[tuple[Credit, Decimal]] = []
    seen: set[int] = set()
    for r in body.refinance:
        if r.credit_id in seen:
            raise bad(f"El crédito #{r.credit_id} está repetido")
        seen.add(r.credit_id)
        old = db.scalar(select(Credit).where(Credit.id == r.credit_id).with_for_update())
        if old is None or old.deleted or old.customer_id != customer.id:
            raise bad(f"El crédito #{r.credit_id} no es de este socio")
        if old.paid or db.scalar(select(CreditUnion.id).where(CreditUnion.origin_id == old.id)):
            raise conflict(f"El crédito {voucher(old.voucher_series, old.voucher_num)} ya está cancelado o refinanciado")
        debt = _debts(db, [old.id]).get(old.id, Decimal("0.00"))
        if r.amount > debt:
            raise bad(f"El crédito {voucher(old.voucher_series, old.voucher_num)} tiene saldo {debt}; no se puede refinanciar {r.amount}")
        refin.append((old, r.amount))

    # --- productos y equipos ---
    prods = _check_lines(db, body.lines, location)

    # --- importes y cronograma ---
    totals = [(line.price * line.quantity).quantize(CENT) for line in body.lines]
    amount = sum(totals, Decimal("0.00")) + sum((a for _, a in refin), Decimal("0.00"))
    if body.downpayment >= amount:
        raise bad("La cuota inicial debe ser menor que el monto del contrato")
    remaining = amount - body.downpayment
    sched = body.installments
    if sum((i.amount for i in sched), Decimal("0.00")) != remaining:
        raise bad(f"Las cuotas suman {sum(i.amount for i in sched)} y deben sumar {remaining} (monto − cuota inicial)")
    if sched[0].date < body.date or any(b.date <= a.date for a, b in zip(sched, sched[1:])):
        raise bad("Las fechas de las cuotas deben ir en orden y no ser anteriores al contrato")
    n = len(sched)
    uniform = len({i.amount for i in sched}) == 1

    # --- copias del socio ---
    lastname = f"{customer.lastpatname} {customer.lastmatname}".strip()
    wc = db.get(Workcenter, customer.workcenter_id) if customer.workcenter_id else None
    ub = db.get(Ubigeo, wc.ubigeo_id) if wc and wc.ubigeo_id else None
    codmod = customer.ca_modularcode or ""
    by = user.fullname

    detail_rows = []
    for old, a in refin:
        detail_rows.append({"product": debt_product, "credit_id": old.id, "units": [], "quantity": 1,
                            "description": _refinance_label(old), "price": a, "total": a})
    for (p, units), line, total in zip(prods, body.lines, totals):
        detail_rows.append({"product": p, "credit_id": None, "units": units, "quantity": line.quantity,
                            "description": (line.description or p.name2 or p.name).strip()[:128],
                            "price": line.price, "total": total})
    detail_json = _detail_json(detail_rows)
    inst_json = json.dumps([
        {"id_installment": 0, "id_credit": 0, "id_paymentmethod": method.id, "id_agreement": agreement.id, "num": k,
         "date": f"{i.date.isoformat()}T00:00:00-05:00", "year": 0, "month": 0, "day": 0, "amount": _num(i.amount)}
        for k, i in enumerate(sched, 1)
    ])

    contract = Contract(
        recorder_id=user.id, voucherpack_id=pack.id, voucher_series=body.voucher_series, voucher_num=body.voucher_num,
        customer_id=customer.id, paymentmethod_id=method.id, agreement_id=agreement.id,
        salesman_id=salesman.id if salesman else None, date=body.date,
        cus_firstname=customer.firstname, cus_lastname=lastname, cus_address=customer.address, cus_idn=customer.dni,
        cus_phone=customer.phone, cus_phonemobile=customer.phonemobile, cus_email=customer.email or "",
        cus_employeecode=codmod, cus_employeesubcode=codmod[:8], cus_conditioncode=customer.ca_conditioncode or "",
        cus_workcenter=wc.name if wc else None, cus_workcenter_address=(wc.address if wc else None) or "",
        cus_workcenter_location=f"{ub.region} - {ub.province} - {ub.district}" if ub else "",
        amount=amount, downpayment=body.downpayment, remaining_amount=remaining, payment_freq="M",
        num_installments=n, ins_amount=(remaining / n).quantize(CENT), fixedinstallments=uniform,
        paymentmethod="", agreement="", salesman="", note=body.note, status="",
        detail_json=detail_json, installments_json=inst_json, add_by=by, upd_by=by, deleted=False,
    )
    db.add(contract)
    db.flush()

    credit = Credit(
        store_id=store.id, recorder_id=user.id, salesman_id=contract.salesman_id, contract_id=contract.id,
        paymentmethod_id=method.id, agreement_id=agreement.id, customer_id=customer.id, voucherpack_id=pack.id,
        voucher_series=body.voucher_series, voucher_num=body.voucher_num,
        cus_name=f"{customer.firstname} {lastname}".strip(), cus_idn=customer.dni, cus_address=customer.address,
        date=body.date, as_date=body.date, amount=amount, downpayment=body.downpayment,
        remaining_amount=Decimal("0.00"),  # el sistema anterior siempre lo deja en 0 en credit
        payment_frequency="M", num_installments=n, installment_amount=contract.ins_amount, uniforminstallments=uniform,
        salesman=salesman.fullname if salesman else None, note=body.note, paid=False,
        add_by=by, upd_by=by, deleted=False,
    )
    db.add(credit)
    db.flush()

    sale = Sale(
        store_id=store.id, recorder_id=user.id, salesman_id=credit.salesman_id, paymentmethod_id=method.id,
        credit_id=credit.id, customer_id=customer.id, voucherpack_id=pack.id, voucher_type="C",
        voucher_series=body.voucher_series, voucher_num=body.voucher_num, date=body.date,
        cus_name=credit.cus_name, cus_idn=customer.dni, cus_address=customer.address,
        subtotal=Decimal("0.00"), total=amount, note=body.note, detail_json=detail_json,
        add_by=by, upd_by=by, deleted=False,
    )
    db.add(sale)
    db.flush()

    concepts_cat = db.scalar(select(Category.id).where(Category.name == CONCEPTS_CATEGORY))
    for d in detail_rows:
        _write_line(db, sale, d, location, concepts_cat, user)

    for k, i in enumerate(sched, 1):
        db.add(Installment(credit_id=credit.id, paymentmethod_id=method.id, agreement_id=agreement.id, num=k,
                           date=i.date, year=i.date.year, month=i.date.month, day=i.date.day, amount=i.amount,
                           additional=False, closed=False, add_by=by, upd_by=by))
    for old, _a in refin:
        db.add(CreditUnion(origin_id=old.id, target_id=credit.id))
    if body.downpayment > 0:
        db.add(Payment(recorder_id=user.id, paymentmethod_id=method.id, agreement_id=agreement.id,
                       customer_id=customer.id, sale_id=sale.id, credit_id=credit.id, installment_id=None,
                       date=body.date, amount=body.downpayment, note="DOWNPAYMENT", add_by=by, upd_by=by,
                       deleted=False))
    db.add(CreditAudit(credit_id=credit.id, agreement_id=agreement.id, paymentmethod_id=method.id,
                       customer_id=customer.id, note=body.note, upd_by=by))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise conflict(f"El contrato {number} del talonario {pack.shortname} ya está registrado") from None
    realtime.notify("Contrato registrado",
                    f"{user.fullname} registró el contrato {voucher(body.voucher_series, body.voucher_num)} de {credit.cus_name} "
                    f"por S/ {amount:,.2f} en {n} cuota{'' if n == 1 else 's'} · {store.name}",
                    screens=[UI["creditos"]], exclude=[user.id], link=f"/creditos?ver={credit.id}", tone="ok")
    return get_credit(credit.id, db, user)


# ---------- eliminar contrato (con aprobación) ----------
def contract_blockers(db: Session, credit: Credit) -> None:
    """Lo que impide eliminar un contrato (se revisa al pedirlo y otra vez al aprobarlo)."""
    conflict = lambda m: HTTPException(status.HTTP_409_CONFLICT, m)  # noqa: E731
    number = voucher(credit.voucher_series, credit.voucher_num)
    if successor := db.scalar(select(CreditUnion.target_id).where(CreditUnion.origin_id == credit.id)):
        nxt = db.get(Credit, successor)
        raise conflict(f"Este crédito fue refinanciado en el contrato {voucher(nxt.voucher_series, nxt.voucher_num) if nxt else successor}: "
                       "elimina primero ese contrato")
    paid = db.scalar(select(func.count(Payment.id)).where(Payment.credit_id == credit.id, Payment.deleted.is_not(True),
                                                          Payment.installment_id.is_not(None)))
    if paid:
        raise conflict(f"El contrato {number} tiene {paid} pago(s) de cuotas registrados: no se puede eliminar")
    disc = db.scalar(select(func.count(Discount.id)).where(Discount.credit_id == credit.id, Discount.deleted.is_not(True)))
    if disc:
        raise conflict(f"El contrato {number} tiene {disc} descuento(s) en sus cuotas: no se puede eliminar")
    if db.scalar(select(func.count(Installment.id)).where(Installment.credit_id == credit.id, Installment.closed.is_(True))):
        raise conflict(f"El contrato {number} tiene cuotas cerradas: no se puede eliminar")


def _active_credit(db: Session, credit_id: int) -> Credit:
    credit = db.scalar(select(Credit).where(Credit.id == credit_id).with_for_update())
    if credit is None or credit.deleted:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Crédito no encontrado")
    return credit


# ---------- cambios en un crédito registrado ----------
def _track(db: Session, credit: Credit, user: Employee) -> None:
    """Deja en credit_audit cómo quedó el crédito, igual que el sistema anterior."""
    credit.upd_by = user.fullname
    db.add(CreditAudit(credit_id=credit.id, agreement_id=credit.agreement_id, paymentmethod_id=credit.paymentmethod_id,
                       customer_id=credit.customer_id, note=credit.note, upd_by=user.fullname))
    db.commit()


@router.put("/credits/{credit_id}/note", response_model=ApiResponse[CreditOut])
def edit_note(credit_id: int, body: CreditNoteIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Cambia la nota del crédito. La venta y el contrato conservan la que tenían al firmarse."""
    credit = _active_credit(db, credit_id)
    note = body.note.replace("\r\n", "\n").strip() or None
    if note != credit.note:
        credit.note = note
        if credit.agreement_id:
            _track(db, credit, user)
        else:  # crédito antiguo sin convenio: el historial lo exige, así que solo queda en Auditoría
            credit.upd_by = user.fullname
            db.commit()
    return get_credit(credit_id, db, user)


@router.put("/credits/{credit_id}/payment-options", response_model=ApiResponse[CreditOut])
def change_payment_options(credit_id: int, body: PaymentOptionsIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Medio de pago, convenio y fecha de inicio alternativa. Como en el sistema anterior: las cuotas abiertas pasan al
    nuevo medio y convenio, y las cerradas, los pagos, la venta y el contrato conservan los suyos. La fecha alternativa
    no mueve el cronograma."""
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    credit = _active_credit(db, credit_id)
    if credit.paid or db.scalar(select(CreditUnion.id).where(CreditUnion.origin_id == credit.id).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Este crédito ya está cancelado o refinanciado: no tiene cuotas por cobrar")
    if db.get(PaymentMethod, body.paymentmethod_id) is None:
        raise bad("Medio de pago no válido")
    agreement = db.get(Agreement, body.agreement_id)
    if agreement is None or (not agreement.active and agreement.id != credit.agreement_id):
        raise bad("Convenio no válido")
    if body.as_date and body.as_date < credit.date:
        raise bad("La fecha de inicio alternativa no puede ser anterior a la del contrato")
    new = (body.paymentmethod_id, body.agreement_id, body.as_date or credit.date)
    if new != (credit.paymentmethod_id, credit.agreement_id, credit.as_date or credit.date):
        credit.paymentmethod_id, credit.agreement_id, credit.as_date = new
        for i in db.scalars(select(Installment).where(Installment.credit_id == credit.id, Installment.closed.is_(False)).with_for_update()):
            if (i.paymentmethod_id, i.agreement_id) != new[:2]:
                i.paymentmethod_id, i.agreement_id, i.upd_by = new[0], new[1], user.fullname
        _track(db, credit, user)
    return get_credit(credit_id, db, user)


@router.post("/credits/{credit_id}/delete", response_model=ApiResponse[DeletionRequestOut], status_code=201)
def request_contract_deletion(credit_id: int, body: ReasonIn, db: Session = Depends(get_db),
                              user: Employee = Depends(get_current_user)):
    """Pide eliminar el contrato. Queda pendiente hasta que un administrador lo apruebe en Registros eliminados."""
    credit = _active_credit(db, credit_id)
    contract_blockers(db, credit)
    req = create_request(db, entity_type="credit", entity_id=credit.id,
                         document=f"Contrato {voucher(credit.voucher_series, credit.voucher_num)}", party=credit.cus_name,
                         amount=credit.amount, entity_date=credit.date, reason=body.reason, user=user)
    db.add(CreditAudit(credit_id=credit.id, agreement_id=credit.agreement_id, paymentmethod_id=credit.paymentmethod_id,
                       customer_id=credit.customer_id, upd_by=user.fullname,
                       note=f"ELIMINACIÓN SOLICITADA {date.today():%d/%m/%Y} por {user.fullname}: {req.reason}"))
    db.commit()
    realtime.notify("Solicitud de eliminación por aprobar", f"{user.fullname} pide eliminar el {req.document.lower()} "
                    f"({req.party or '—'}): «{req.reason}»", screens=[UI["registros_eliminados"]], action="delete",
                    exclude=[user.id], link="/admin/eliminados", tone="warn")
    return ApiResponse(data=deletion_out(req))


def execute_contract_deletion(db: Session, credit_id: int, reason: str, requested_by: str, user: Employee) -> None:
    """Elimina el contrato (lo llama la aprobación; no hace commit). Lo deshace sin borrar filas."""
    credit = _active_credit(db, credit_id)
    contract_blockers(db, credit)
    number = voucher(credit.voucher_series, credit.voucher_num)
    by = user.fullname
    stamp = (f"ELIMINADO {date.today():%d/%m/%Y} (contrato N° {number}); solicitado por {requested_by}, "
             f"aprobado por {by}: {reason}")
    sales = db.scalars(select(Sale).where(Sale.credit_id == credit.id, Sale.deleted.is_(False)).with_for_update()).all()
    sale_ids = [x.id for x in sales]
    line_ids = db.scalars(select(SaleDetail.id).where(SaleDetail.sale_id.in_(sale_ids))).all() if sale_ids else []

    # --- stock: cada salida vuelve a su misma ubicación ---
    if line_ids:
        outs = db.scalars(select(StockMvt).where(StockMvt.saledetail_id.in_(line_ids), StockMvt.type == "O")).all()
        for mvt in outs:
            stock = db.scalar(select(Stock).where(Stock.id == mvt.stock_id).with_for_update())
            stock.quantity += -mvt.quantity
            db.add(StockMvt(stock_id=stock.id, type="I", saledetail_id=mvt.saledetail_id, quantity=-mvt.quantity))
            db.flush()
            _audit(db, stock)
        # --- equipos con serie: vuelven a estar disponibles en la tienda ---
        for u in db.scalars(select(InvUnit).where(InvUnit.sales_order_line_id.in_(line_ids)).with_for_update()):
            u.sales_order_line_id = None
            u.updated_by = user.id
            u.version += 1
            db.add(InvUnitHistory(unit_id=u.id, action_type="UNIT_REMOVED_FROM_SALES_ORDER_LINE", changed_by=user.id,
                                  changes=json.dumps({"salesOrderLineId": None, "version": u.version})))

    # --- créditos refinanciados por este contrato: vuelven a quedar abiertos ---
    reopened = []
    for cu in db.scalars(select(CreditUnion).where(CreditUnion.target_id == credit.id)):
        old = db.get(Credit, cu.origin_id)
        reopened.append(voucher(old.voucher_series, old.voucher_num) if old else str(cu.origin_id))
        db.delete(cu)
    if reopened:
        stamp += f" · Vuelven a quedar abiertos: {', '.join(reopened)}"

    # --- cuota inicial y registros: marcados como eliminados, número del talonario liberado ---
    for pay in db.scalars(select(Payment).where(Payment.credit_id == credit.id, Payment.deleted.is_not(True))):
        pay.deleted = True
        pay.upd_by = by
    for x in sales:
        x.deleted = True
        x.voucher_num = None
        x.upd_by = by
        x.note = _append(x.note, stamp)
    if credit.contract_id and (contract := db.get(Contract, credit.contract_id)):
        contract.deleted = True
        contract.voucher_num = None
        contract.upd_by = by
        contract.note = _append(contract.note, stamp)
    credit.deleted = True
    credit.voucher_num = None
    credit.upd_by = by
    credit.note = _append(credit.note, stamp)
    db.add(CreditAudit(credit_id=credit.id, agreement_id=credit.agreement_id, paymentmethod_id=credit.paymentmethod_id,
                       customer_id=credit.customer_id, note=stamp, upd_by=by))
    db.flush()


def _append(note: str | None, text: str) -> str:
    return f"{note}\n{text}" if note else text


# ---------- líneas de venta (contratos, boletas y facturas) ----------
def _check_lines(db: Session, lines: list, location: OrgLocation) -> list[tuple[Product, list[InvUnit]]]:
    """Valida productos y equipos con serie (que estén en la tienda y sin vender). Bloquea los equipos."""
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    out: list[tuple[Product, list[InvUnit]]] = []
    used: set[int] = set()
    for line in lines:
        p = db.get(Product, line.product_id)
        if p is None or p.deleted:
            raise bad(f"El producto {line.product_id} no existe")
        units: list[InvUnit] = []
        if p.tracking_type == "UNIT":
            if len(line.unit_ids) != line.quantity or len(set(line.unit_ids)) != line.quantity:
                raise bad(f"«{p.name}»: elige exactamente {line.quantity} equipo(s) distintos")
            if used & set(line.unit_ids):
                raise bad(f"«{p.name}»: un equipo está repetido")
            used |= set(line.unit_ids)
            units = list(db.scalars(select(InvUnit).where(InvUnit.id.in_(line.unit_ids)).with_for_update()))
            units = [u for u in units if u.product_id == p.id and u.location_id == location.id
                     and u.deleted_at is None and u.sales_order_line_id is None]
            if len(units) != line.quantity:
                raise HTTPException(status.HTTP_409_CONFLICT, f"«{p.name}»: algún equipo elegido ya no está disponible en {location.name}")
        elif line.unit_ids:
            raise bad(f"«{p.name}» no lleva control por unidad")
        out.append((p, units))
    return out


def _write_line(db: Session, sale: Sale, d: dict, location: OrgLocation, concepts_cat: int | None, user: Employee) -> None:
    """Graba la línea, saca el stock de la tienda y marca los equipos como vendidos (UNIT_SOLD)."""
    p: Product = d["product"]
    sd = SaleDetail(sale_id=sale.id, product_id=p.id, credit_id=d["credit_id"], quantity=d["quantity"],
                    description=d["description"], price=d["price"], total=d["total"])
    db.add(sd)
    db.flush()
    stock_out_sale(db, location, p.id, d["quantity"], sd.id, p.name,
                   allow_negative=concepts_cat is not None and p.category_id == concepts_cat)
    for u in d["units"]:
        u.sales_order_line_id = sd.id
        u.updated_by = user.id
        u.version += 1
        db.add(InvUnitHistory(unit_id=u.id, action_type="UNIT_SOLD", changed_by=user.id,
                              changes=json.dumps({"salesOrderLineId": sd.id, "version": u.version})))


def _detail_json(rows: list[dict]) -> str:
    """Copia del detalle en el formato del sistema anterior (versión de los equipos antes de vender)."""
    return json.dumps([
        {"id_saledetail": 0, "id_sale": 0, "id_product": d["product"].id, "id_credit": d["credit_id"],
         "units": [{"id": u.id, "version": u.version} for u in d["units"]], "quantity": d["quantity"],
         "description": d["description"], "price": _num(d["price"]), "total": _num(d["total"])}
        for d in rows
    ], ensure_ascii=False)


def _own_store(store_id: int, scope: int | None) -> None:
    """Solo se registra en la tienda designada del usuario (salvo quien ve todas)."""
    if scope is not None and store_id != scope:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo puedes registrar en tu tienda designada.")


def _store_location(db: Session, store_id: int) -> tuple[Store, OrgLocation]:
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    store = db.get(Store, store_id)
    if store is None or not store.active:
        raise bad("Tienda no válida")
    location = db.scalar(select(OrgLocation).where(OrgLocation.store_id == store.id, OrgLocation.is_active.is_(True),
                                                   OrgLocation.deleted_at.is_(None)))
    if location is None:
        raise bad(f"La tienda {store.name} no tiene una ubicación de inventario activa")
    return store, location


def _voucher_taken(db: Session, pack_id: int, series: int, num: int) -> bool:
    for model in (Contract, Credit, Sale):
        if db.scalar(select(model.id).where(model.voucherpack_id == pack_id, model.voucher_series == series,
                                            model.voucher_num == num)):
            return True
    return False


def _config(db: Session, name: str) -> str | None:
    return db.scalar(select(Configuration.value).where(Configuration.name == name))


def _current_pack(db: Session, config_name: str, shortname: str) -> int | None:
    """Talonario vigente según la configuración del sistema; si falta, el de ese nombre."""
    value = _config(db, config_name)
    if value and value.isdigit() and db.get(VoucherPack, int(value)):
        return int(value)
    return db.scalar(select(VoucherPack.id).where(VoucherPack.shortname == shortname).limit(1))


_PACK_KINDS = {"contract": ("CURRENT_CONTRACT_VOUCHERPACK_ID", "UGELPANO"),
               "ticket": ("CURRENT_TICKET_VOUCHERPACK_ID", "BOLETA"),
               "invoice": ("CURRENT_INVOICE_VOUCHERPACK_ID", "FACTURA")}


@router.get("/voucherpacks/current", response_model=ApiResponse[CurrentPacksOut])
def current_packs(db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    """Los tres talonarios vigentes con 2 consultas (antes 6): la configuración y los talonarios, de una vez.
    Misma regla que _current_pack: el configurado si existe; si no, el primero con ese nombre corto."""
    config = dict(db.execute(select(Configuration.name, Configuration.value)
                             .where(Configuration.name.in_([c for c, _ in _PACK_KINDS.values()]))).all())
    packs = db.execute(select(VoucherPack.id, VoucherPack.shortname).order_by(VoucherPack.id)).all()
    ids = {i for i, _ in packs}
    first_by_name: dict[str, int] = {}
    for i, short in packs:
        first_by_name.setdefault(short, i)

    def pick(conf: str, short: str) -> int | None:
        v = config.get(conf)
        return int(v) if v and v.isdigit() and int(v) in ids else first_by_name.get(short)

    return ApiResponse(data=CurrentPacksOut(**{k: pick(c, s) for k, (c, s) in _PACK_KINDS.items()}))


# ---------- registro de venta con boleta / factura ----------
@router.post("/sales", response_model=ApiResponse[SaleOut], status_code=201)
def create_sale(body: SaleIn, tasks: BackgroundTasks, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
                scope: int | None = Depends(store_scope)):
    """Venta al contado, como el sistema anterior: sale tipo T (boleta) o I (factura) con subtotal 0 y
    total = suma de líneas, salida de stock por línea, equipos vendidos y un pago «SALE» por el total.
    Una factura puede ser al crédito (``installments``): solo se registra como pagada la inicial y el resto queda por cobrar.
    Con ``electronic`` además emite los comprobantes electrónicos, uno por empresa (ver routers/edocs.py)."""
    bad = lambda m: HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)  # noqa: E731
    _own_store(body.store_id, scope)
    kind = "boleta" if body.voucher_type == "T" else "factura"
    # la regla general acepta cualquiera de las dos pantallas: aquí se exige la del comprobante que se registra
    if not user_perms(db, user.id).allows((UI["venta_boleta" if body.voucher_type == "T" else "venta_factura"],), "add"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Tu rol no tiene permiso para registrar ventas con {kind}.")
    store, location = _store_location(db, body.store_id)
    pack_id = (_current_pack(db, "CURRENT_TICKET_VOUCHERPACK_ID", "BOLETA") if body.voucher_type == "T"
               else _current_pack(db, "CURRENT_INVOICE_VOUCHERPACK_ID", "FACTURA"))
    if pack_id is None:
        raise bad(f"No hay talonario de {kind} configurado")
    method = db.get(PaymentMethod, body.paymentmethod_id)
    if method is None:
        raise bad("Forma de pago no válida")
    salesman = db.get(Employee, body.salesman_id) if body.salesman_id else None
    if body.salesman_id and (salesman is None or not salesman.active):
        raise bad("Vendedor no válido")
    customer = db.get(Customer, body.customer_id) if body.customer_id else None
    if body.customer_id and customer is None:
        raise bad("Socio no encontrado")

    idn = body.cus_idn.strip()
    if body.voucher_type == "I":
        if not (idn.isdigit() and len(idn) == 11):
            raise bad("La factura necesita el RUC del cliente (11 dígitos)")
        if not (body.cus_address or "").strip():
            raise bad("La factura necesita la dirección del cliente")
    elif idn and not (idn.isdigit() and len(idn) == 8):
        raise bad("El DNI debe tener 8 dígitos")

    if body.electronic:
        edocs._need_tables()
        if body.date != edocs.svc.now_pe().date():
            raise bad("El comprobante electrónico se emite con la fecha de hoy")
        number = ""
    elif body.voucher_series is None or body.voucher_num is None:
        raise bad(f"Escribe la serie y el número de la {kind}")
    else:
        number = voucher(body.voucher_series, body.voucher_num)
    if not body.electronic and _voucher_taken(db, pack_id, body.voucher_series, body.voucher_num):
        raise HTTPException(status.HTTP_409_CONFLICT, f"La {kind} {number} ya está registrada")

    prods = _check_lines(db, body.lines, location)
    rows = []
    for (p, units), line in zip(prods, body.lines):
        rows.append({"product": p, "credit_id": None, "units": units, "quantity": line.quantity,
                     "description": (line.description or p.name2 or p.name).strip()[:128],
                     "price": line.price, "total": (line.price * line.quantity).quantize(CENT)})
    total = sum((r["total"] for r in rows), Decimal("0.00"))
    if body.installments and body.voucher_type != "I":
        raise bad("Solo las facturas se registran al crédito")
    try:
        sale_terms.check(body.installments, total, body.date)
    except sale_terms.TermsError as e:
        raise bad(str(e)) from None
    initial = total - sum((i.amount for i in body.installments), Decimal("0.00"))
    emit: list[tuple] = []  # (punto, partes) de cada empresa
    if body.electronic:
        parts = edocs.origin.split(db, location.id, [edocs.origin.Line(n, r["product"].id, r["quantity"], [u.id for u in r["units"]]) for n, r in enumerate(rows)],
                                   {n: ln.issuer_id for n, ln in enumerate(body.lines) if ln.issuer_id})
        groups = edocs.by_issuer(parts, {n: r["description"] for n, r in enumerate(rows)})
        emit = sorted(((edocs.get_point(db, i, store.id), ps) for i, ps in groups.items()), key=lambda x: x[0].id)
        if body.installments and len(emit) > 1:
            raise bad("Al crédito, los productos deben ser de una sola empresa: registra una venta por cada una")
        for point, _ps in emit:
            if point.issuer.environment != edocs.PROD:
                raise bad(f"{point.issuer.name} está en ambiente de pruebas: registra la venta con el número del talonario")
    by = user.fullname
    sale = Sale(
        store_id=store.id, recorder_id=user.id, salesman_id=salesman.id if salesman else None,
        paymentmethod_id=method.id, credit_id=None, customer_id=customer.id if customer else None,
        voucherpack_id=pack_id, voucher_type=body.voucher_type,
        voucher_series=None if emit else body.voucher_series, voucher_num=None if emit else body.voucher_num,
        date=body.date, cus_name=body.cus_name.strip().upper(), cus_idn=idn,
        cus_address=(body.cus_address or "").strip().upper() or None,
        subtotal=Decimal("0.00"), total=total, note=body.note, detail_json=_detail_json(rows),
        add_by=by, upd_by=by, deleted=False,
    )
    db.add(sale)
    db.flush()
    concepts_cat = db.scalar(select(Category.id).where(Category.name == CONCEPTS_CATEGORY))
    for r in rows:
        _write_line(db, sale, r, location, concepts_cat, user)
    if initial > 0:
        db.add(Payment(recorder_id=user.id, paymentmethod_id=method.id, customer_id=sale.customer_id, sale_id=sale.id,
                       date=body.date, amount=initial, note="SALE", add_by=by, upd_by=by, deleted=False))
    if body.installments:
        sale_terms.save(db, sale.id, body.installments)
    docs = []
    if emit:
        db.flush()
        lines = db.scalars(select(SaleDetail).where(SaleDetail.sale_id == sale.id).order_by(SaleDetail.id)).all()
        docs = [edocs.issue(db, sale, [(lines[p.key], p.quantity, p.units) for p in ps], point, edocs.BOLETA if body.voucher_type == "T" else edocs.FACTURA, user,
                            terms=body.installments)
                for point, ps in emit]
        number = " y ".join(d.label for d in docs)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if docs:
            raise HTTPException(status.HTTP_409_CONFLICT, "Otra persona tomó ese número al mismo tiempo. Vuelve a registrar.") from None
        raise HTTPException(status.HTTP_409_CONFLICT, f"La {kind} {number} ya está registrada") from None
    realtime.notify(f"Venta con {kind} registrada",
                    f"{user.fullname} registró la {kind} {number} de {sale.cus_name or 'CLIENTES VARIOS'} "
                    f"por S/ {total:,.2f} · {store.name}",
                    screens=[UI["ventas"]], exclude=[user.id], link=f"/creditos/ventas?ver={sale.id}", tone="ok")
    for doc in docs:
        tasks.add_task(edocs.deliver, doc.id)  # después de responder: la venta no espera a SUNAT
    return get_sale(sale.id, None, db, user)


def _sale_quota(db: Session, sale_id: int, quota_id: int, scope: int | None) -> tuple[Sale, SaleInstallment]:
    sale = db.scalar(select(Sale).where(Sale.id == sale_id, Sale.deleted.is_(False)))
    if sale is None or not sale_terms.ready():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Venta no encontrada")
    _own_store(sale.store_id, scope)
    # Bloqueada hasta el commit: dos personas no cobran la misma cuota
    q = db.scalar(select(SaleInstallment).where(SaleInstallment.id == quota_id, SaleInstallment.sale_id == sale_id).with_for_update())
    if q is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cuota no encontrada: vuelve a abrir la venta")
    return sale, q


@router.post("/sales/{sale_id}/installments/{quota_id}/pay", response_model=ApiResponse[SaleOut], status_code=201)
def pay_sale_quota(sale_id: int, quota_id: int, body: SalePayIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
                   scope: int | None = Depends(store_scope)):
    """Registra el cobro de una cuota completa de una factura al crédito."""
    sale, q = _sale_quota(db, sale_id, quota_id, scope)
    if q.payment_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"La cuota {q.num} ya está cobrada")
    if not sale.date <= body.date <= date.today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "La fecha del cobro debe estar entre la fecha de la venta y hoy")
    if db.get(PaymentMethod, body.paymentmethod_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Forma de pago no válida")
    p = Payment(recorder_id=user.id, paymentmethod_id=body.paymentmethod_id, customer_id=sale.customer_id, sale_id=sale.id,
                date=body.date, amount=q.amount, note="SALE", add_by=user.fullname, upd_by=user.fullname, deleted=False)
    db.add(p)
    db.flush()
    q.payment_id = p.id
    db.commit()
    return get_sale(sale.id, None, db, user)


@router.delete("/sales/{sale_id}/installments/{quota_id}/pay", response_model=ApiResponse[SaleOut])
def undo_sale_quota(sale_id: int, quota_id: int, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
                    scope: int | None = Depends(store_scope)):
    """Deshace un cobro registrado por error: el pago queda anulado y la cuota vuelve a estar por cobrar."""
    sale, q = _sale_quota(db, sale_id, quota_id, scope)
    if q.payment_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"La cuota {q.num} no está cobrada")
    p = db.get(Payment, q.payment_id)
    p.deleted, p.upd_by, q.payment_id = True, user.fullname, None
    db.commit()
    return get_sale(sale.id, None, db, user)
