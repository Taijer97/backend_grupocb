"""Reestructuración de préstamos personales: aplazar, reprogramar y refinanciar.

Reglas (las del sistema anterior, vistas en sus préstamos):
- La cuota que se mueve conserva su saldo y queda «Aplazada», «Reprogramada» o «Refinanciada»: deja de contar como
  deuda, porque ese saldo vive ahora en cuotas nuevas numeradas a continuación.
- Aplazar: una cuota nueva por el mismo saldo, en un mes posterior. Sin interés nuevo. El préstamo queda «Aplazado».
- Reprogramar: todo el saldo se reparte en otro número de cuotas. Sin interés nuevo.
- Refinanciar: solo al capital que falta se le aplica la tasa elegida (no hay interés sobre interés).
- Deshacer: solo la última operación del préstamo y mientras nadie haya tocado sus cuotas nuevas. No se borran filas:
  las cuotas nuevas quedan inactivas y las anteriores recuperan su estado.
"""

import json
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, undefer

from app.models import DeletionRequest, Employee, PLoan, PLoanInstallment, PLoanRestructuring
from app.services.ploan_calc import Row, add_months, r2, schedule, split
from app.services.ploan_collect import ACTIVE_LOANS, LOCAL_INSTALLMENT_ID, OPEN

LOCAL_RESTRUCTURING_ID = 100_000_000
ZERO = Decimal(0)
DEFER, REPROGRAM, REFINANCE = "Aplazamiento", "Reprogramación", "Refinanciamiento"
MOVED_AS = {DEFER: "Aplazada", REPROGRAM: "Reprogramada", REFINANCE: "Refinanciada"}
LOAN_FIELDS = ("installment_count", "monthly_installment", "total_amount", "is_refinanced", "record_status")


def bad(m: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)


def conflict(m: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, m)


def capital_of(i: PLoanInstallment, loan: PLoan) -> Decimal:
    """Parte del saldo de la cuota que es capital (el resto es interés), en la proporción de la propia cuota."""
    base = i.capital_amount + i.interest_amount
    if base > 0:
        return r2(i.amount_to_pay * i.capital_amount / base)
    return r2(i.amount_to_pay / (1 + loan.interest_rate / 100))  # cuota adicional: no trae el desglose


def open_filter():
    return (PLoanInstallment.active.is_(True), PLoanInstallment.status.in_(OPEN), PLoanInstallment.amount_to_pay > 0)


def _locked(db: Session, stmt):
    return stmt.with_for_update() if db.get_bind().dialect.name != "sqlite" else stmt


def _check_loans(db: Session, loans: list[PLoan]) -> None:
    for loan in loans:
        if loan.deleted or loan.record_status not in ACTIVE_LOANS:
            raise conflict(f"El préstamo {loan.code or loan.id} no está vigente ({loan.record_status})")
    code = {x.id: x.code or x.id for x in loans}
    asked = db.scalar(select(DeletionRequest.entity_id).where(
        DeletionRequest.entity_type == "ploan", DeletionRequest.status == "PENDING", DeletionRequest.entity_id.in_(code)))
    if asked:
        raise conflict(f"Hay una solicitud para eliminar el préstamo {code[asked]}: espera la decisión del administrador")


def _next(db: Session, col, floor: int) -> int:
    return max(db.scalar(select(func.max(col))) or 0, floor) + 1


def _last_num(db: Session, loan_ids: list[int]) -> dict[int, int]:
    return dict(db.execute(select(PLoanInstallment.loan_id, func.max(PLoanInstallment.num))
                           .where(PLoanInstallment.loan_id.in_(loan_ids)).group_by(PLoanInstallment.loan_id)).all())


def _new_installment(iid: int, loan: PLoan, num: int, due: date, capital: Decimal, interest: Decimal) -> PLoanInstallment:
    total = capital + interest
    return PLoanInstallment(id=iid, loan_id=loan.id, num=num, due_date=due, capital_amount=capital, interest_amount=interest,
                            additional_amount=ZERO, total_amount=total, amount_to_pay=total, paid_amount=ZERO,
                            status="Pendiente", restructured=True, active=True)


def _record(rid: int, loan: PLoan, kind: str, old: list[PLoanInstallment], new: list[PLoanInstallment], user: Employee,
            note: str | None, batch: str | None, extra: dict | None = None) -> PLoanRestructuring:
    """Anota la operación y marca las cuotas movidas. Se llama antes de cambiar el préstamo: guarda cómo estaba."""
    detail = {"note": (note or "").strip() or None, "old": [[i.id, i.status] for i in old], "new": [i.id for i in new],
              "loan": {f: str(v) if isinstance(v := getattr(loan, f), Decimal) else v for f in LOAN_FIELDS}, **(extra or {})}
    nums = lambda xs: ", ".join(str(i.num) for i in xs)  # noqa: E731
    for i in old:
        i.status = MOVED_AS[kind]
    return PLoanRestructuring(
        id=rid, loan_id=loan.id, loan_code=loan.code, type=kind, correlative=batch or f"{rid - LOCAL_RESTRUCTURING_ID:06d}",
        restructured_amount=sum((i.amount_to_pay for i in old), ZERO), new_amount=sum((i.total_amount for i in new), ZERO),
        installments=f"{nums(old)} → {nums(new)}"[:255], active=True, record_date=datetime.now(), recorder_id=user.id,
        responsible_name=user.fullname[:128], detail=json.dumps(detail, ensure_ascii=False))


def defer(db: Session, installment_ids: list[int], new_due: Callable[[PLoanInstallment, PLoan], date], user: Employee,
          note: str | None = None, batch: str | None = None, loan_id: int | None = None) -> list[PLoanRestructuring]:
    """Aplaza cuotas de uno o varios préstamos: todo o nada. No hace commit."""
    ids = set(installment_ids)
    insts = db.scalars(_locked(db, select(PLoanInstallment).where(PLoanInstallment.id.in_(ids)))).all()
    if len(insts) != len(ids) or (loan_id is not None and any(i.loan_id != loan_id for i in insts)):
        raise bad("Alguna cuota no existe o no es de este préstamo")
    loans = {x.id: x for x in db.scalars(select(PLoan).where(PLoan.id.in_({i.loan_id for i in insts})))}
    _check_loans(db, list(loans.values()))
    by_loan: dict[int, list[PLoanInstallment]] = defaultdict(list)
    for i in sorted(insts, key=lambda i: (i.loan_id, i.due_date, i.num)):
        if not i.active or i.status not in OPEN or i.amount_to_pay <= 0:
            raise conflict(f"Préstamo {loans[i.loan_id].code or i.loan_id}, cuota {i.num}: ya está {i.status or 'cerrada'}. "
                           "Vuelve a cargar la lista")
        by_loan[i.loan_id].append(i)
    num = _last_num(db, list(loans))
    iid = _next(db, PLoanInstallment.id, LOCAL_INSTALLMENT_ID)
    rid = _next(db, PLoanRestructuring.id, LOCAL_RESTRUCTURING_ID)
    out = []
    for lid, old in by_loan.items():
        loan, new = loans[lid], []
        for i in old:
            due = new_due(i, loan)
            if (due.year, due.month) <= (i.due_date.year, i.due_date.month):
                raise bad(f"Préstamo {loan.code or lid}, cuota {i.num}: vence el {i.due_date:%d/%m/%Y}; elige un mes posterior")
            num[lid] += 1
            cap = capital_of(i, loan)
            new.append(_new_installment(iid, loan, num[lid], due, cap, i.amount_to_pay - cap))
            iid += 1
        out.append(_record(rid, loan, DEFER, old, new, user, note, batch))
        rid += 1
        db.add_all(new)
        loan.record_status = "Aplazado"
    db.add_all(out)
    db.flush()
    return out


def plan(db: Session, loan: PLoan, kind: str, count: int, payment_day: int, first: date, rate: Decimal | None,
         lock: bool = False) -> tuple[list[PLoanInstallment], Decimal, list[Row]]:
    """Cuotas que se reemplazan, capital que falta y cronograma nuevo. ``first``: mes de la primera cuota."""
    stmt = select(PLoanInstallment).where(PLoanInstallment.loan_id == loan.id, *open_filter()).order_by(
        PLoanInstallment.due_date, PLoanInstallment.num)
    old = list(db.scalars(_locked(db, stmt) if lock else stmt))
    if not old:
        raise conflict("El préstamo no tiene cuotas por cobrar")
    balance = sum((i.amount_to_pay for i in old), ZERO)
    capital = sum((capital_of(i, loan) for i in old), ZERO)
    start = add_months(first.replace(day=1), -1, 1)
    if kind == REFINANCE:
        rows = schedule(capital, loan.interest_rate if rate is None else rate, count, payment_day, start)
    else:
        rows = split(capital, balance - capital, count, payment_day, start)
    if min(r.total for r in rows) < 1:
        raise bad("Son demasiadas cuotas para ese saldo: cada una debe ser de S/ 1.00 o más")
    return old, capital, rows


def restructure(db: Session, loan: PLoan, kind: str, count: int, payment_day: int, first: date, rate: Decimal | None,
                expected: Decimal, user: Employee, note: str | None = None) -> PLoanRestructuring:
    """Reemplaza todas las cuotas por cobrar por un cronograma nuevo. No hace commit."""
    _check_loans(db, [loan])
    old, capital, rows = plan(db, loan, kind, count, payment_day, first, rate, lock=True)
    balance = sum((i.amount_to_pay for i in old), ZERO)
    if balance != expected:
        raise conflict(f"El saldo cambió mientras lo revisabas (ahora es S/ {balance:,.2f}). Vuelve a calcular")
    num = _last_num(db, [loan.id])[loan.id]
    iid = _next(db, PLoanInstallment.id, LOCAL_INSTALLMENT_ID)
    new = [_new_installment(iid + k, loan, num + r.num, r.due_date, r.capital, r.interest) for k, r in enumerate(rows)]
    extra = {"capital": str(capital), "rate": str(loan.interest_rate if rate is None else rate)} if kind == REFINANCE else None
    rec = _record(_next(db, PLoanRestructuring.id, LOCAL_RESTRUCTURING_ID), loan, kind, old, new, user, note, None, extra)
    loan.installment_count, loan.monthly_installment = count, rows[0].total
    if kind == REFINANCE:
        loan.is_refinanced = True
        loan.total_amount += rec.new_amount - rec.restructured_amount
    db.add_all([*new, rec])
    db.flush()
    return rec


def undo(db: Session, recs: list[PLoanRestructuring], user: Employee, reason: str) -> list[tuple[PLoanRestructuring, str]]:
    """Deshace las operaciones que se pueda y devuelve las que no, con el motivo. No hace commit."""
    loan_ids = {r.loan_id for r in recs}
    loans = {x.id: x for x in db.scalars(select(PLoan).where(PLoan.id.in_(loan_ids)))}
    latest = dict(db.execute(select(PLoanRestructuring.loan_id, func.max(PLoanRestructuring.id)).where(
        PLoanRestructuring.loan_id.in_(loan_ids), PLoanRestructuring.active.is_(True)).group_by(PLoanRestructuring.loan_id)).all())
    info = {r.id: json.loads(r.detail) if r.detail else None for r in recs}
    ids = {i for d in info.values() if d for i in [*d["new"], *(o[0] for o in d["old"])]}
    insts = {i.id: i for i in db.scalars(_locked(db, select(PLoanInstallment).where(PLoanInstallment.id.in_(ids))))}
    failed = []
    for r in recs:
        loan, d = loans.get(r.loan_id), info[r.id]
        if not r.active:
            why = "ya fue deshecha"
        elif d is None:
            why = "viene del sistema anterior"
        elif loan is None or loan.deleted or loan.record_status not in ACTIVE_LOANS:
            why = "el préstamo ya no está vigente"
        elif latest.get(r.loan_id) != r.id:
            why = "el préstamo tiene otra reestructuración posterior: deshaz primero esa"
        elif any((i := insts.get(n)) is None or not i.active or i.status != "Pendiente" or i.paid_amount > 0 for n in d["new"]):
            why = "sus cuotas nuevas ya tienen cobros o cambios"
        elif any(o[0] not in insts or insts[o[0]].status != MOVED_AS[r.type] for o in d["old"]):
            why = "las cuotas anteriores cambiaron"
        else:
            for n in d["new"]:
                insts[n].active = False
            for iid, st in d["old"]:
                insts[iid].status = st
            for f, v in d["loan"].items():
                setattr(loan, f, Decimal(v) if f in ("monthly_installment", "total_amount") else v)
            r.active = False
            r.detail = json.dumps({**d, "undone": {"by": user.fullname, "at": datetime.now().isoformat(timespec="seconds"),
                                                   "reason": reason}}, ensure_ascii=False)
            continue
        failed.append((r, why))
    db.flush()
    return failed


def load(db: Session, *where) -> list[PLoanRestructuring]:
    return list(db.scalars(_locked(db, select(PLoanRestructuring).options(undefer(PLoanRestructuring.detail)).where(*where))))
