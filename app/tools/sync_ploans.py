"""Copia los préstamos personales (exportados de GNSIS NEXT) a las tablas ploan_* de MySQL.

    uv run python -m app.tools.sync_ploans <archivo.json[.gz]> [--apply]

Sin ``--apply`` solo simula (cuenta y valida, sin escribir). Se puede repetir: usa los mismos id del sistema
de préstamos e inserta o actualiza (ON DUPLICATE KEY UPDATE). El archivo trae:
``loans`` (detalle de cada préstamo con sus cuotas), ``loanList``, ``payments`` y ``restructurings``.
"""

from __future__ import annotations

import gzip
import json
import re
import sys
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert

from app.database import SessionLocal, engine
from app.models import (Customer, Employee, PaymentMethod, PLoan, PLoanCustomerInfo, PLoanInstallment, PLoanPayment,
                        PLoanRestructuring)


def money(v) -> Decimal:
    if v is None or v == "":
        return Decimal(0)
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v)).quantize(Decimal("0.01"))
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(v))  # «S/. 1,234.50» → 1234.50
    try:
        return Decimal(m.group().replace(",", "") if m else "0").quantize(Decimal("0.01"))
    except InvalidOperation:
        return Decimal(0)


def when(v) -> datetime | None:
    if not v:
        return None
    s = str(v).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M:%S",
                "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:26].rstrip("Z"), fmt)
        except ValueError:
            continue
    return None


def day(v) -> date | None:
    d = when(v)
    return d.date() if d else None


def desc(v) -> str | None:
    if isinstance(v, dict):
        return v.get("description") or v.get("name")
    return v or None


def load(path: str) -> dict:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def upsert(db, model, rows: list[dict], chunk: int = 500) -> None:
    if not rows:
        return
    table = model.__table__
    colname = {a.key: a.columns[0].name for a in model.__mapper__.column_attrs}  # atributo → columna
    rows = [{colname[k]: v for k, v in r.items()} for r in rows]
    for i in range(0, len(rows), chunk):
        part = rows[i:i + chunk]
        stmt = mysql_insert(table).values(part)
        cols = [c for c in part[0] if not table.c[c].primary_key]
        db.execute(stmt.on_duplicate_key_update({c: stmt.inserted[c] for c in cols}))


def main(path: str, apply: bool) -> None:
    assert engine.dialect.name == "mysql", "Solo para MySQL"
    data = load(path)
    db = SessionLocal()
    customers = set(db.scalars(select(Customer.id)))
    by_dni = {dni: cid for cid, dni in db.execute(select(Customer.id, Customer.dni)) if dni}
    employees = set(db.scalars(select(Employee.id)))
    methods = {name.upper(): mid for mid, name in db.execute(select(PaymentMethod.id, PaymentMethod.name))}
    now = datetime.now()
    stats = Counter()

    def emp(v):
        return v if v in employees else None

    loans, installments, infos = [], [], {}
    code_to_id = {}
    for d in data["loans"]:
        c = d.get("customer") or {}
        p = c.get("person") or {}
        dni = p.get("documentNumber")
        cid = c.get("legacyCustomerId")
        if cid not in customers:
            cid = by_dni.get(dni)
            stats["cliente por DNI" if cid else "cliente no encontrado"] += 1
        agr = (d.get("agreement") or {}).get("legacyAgreementId")
        pm = (d.get("paymentMethod") or {}).get("paymentMethodLgcyId")
        loans.append(dict(
            id=d["personalLoanId"], code=d.get("loanCode") or None, customer_id=cid, doc_number=dni,
            agreement_id=agr, paymentmethod_id=pm, currency=(d.get("currency") or {}).get("isoCode") or "PEN",
            requested_amount=money(d.get("requestedAmount")), granted_amount=money(d.get("grantedAmount")),
            interest_rate=Decimal(str(d.get("interestRate") or 0)), interest_type=desc(d.get("interestRateType")),
            installment_count=d.get("installmentCount") or 0, monthly_installment=money(d.get("monthlyInstallment")),
            total_amount=money(d.get("totalPaymentAmount")),
            tcea=Decimal(str(d["annualTotalEffectiveCost"])) if d.get("annualTotalEffectiveCost") is not None else None,
            grace_period=d.get("gracePeriod") or 0, payment_day=d.get("paymentDay"),
            deposit_bank=desc(d.get("depositDestinationBank")), deposit_account=d.get("depositDestinationNumber") or None,
            observation=(d.get("observation") or None) and d["observation"][:1000],
            record_status=desc(d.get("loanStatus1")), loan_status=desc(d.get("loanStatus2")),
            is_refinanced=bool(d.get("isRefinanced")), restructuring_capital=money(d.get("debtRestructuringCapitalAmount")),
            restructuring_total=money(d.get("debtRestructuringTotalAmount")), record_date=when(d.get("recordDate")),
            approval_date=when(d.get("approvalDate")), recorder_id=emp(d.get("userLegacyId")),
            approver_id=emp(d.get("approvalUserLegacyId")), responsible_name=d.get("responsible"),
            approver_name=d.get("approver"), deleted=False, synced_at=now))
        if d.get("loanCode"):
            code_to_id[d["loanCode"]] = d["personalLoanId"]
        for i in d.get("installments") or []:
            installments.append(dict(
                id=i["installmentId"], loan_id=d["personalLoanId"], num=i.get("installmentNumber") or 0,
                due_date=day(i.get("dueDate")), capital_amount=money(i.get("capitalAmount")),
                interest_amount=money(i.get("interestAmount")), additional_amount=money(i.get("additionalAmount")),
                total_amount=money(i.get("totalAmount")), amount_to_pay=money(i.get("amountToPay")),
                paid_amount=money(i.get("paidAmount")), paid_date=day(i.get("paidDate")),
                status=desc(i.get("installmentStatusValue")) or i.get("installmentStatus"),
                restructured=bool(i.get("restructured")), active=(i.get("recordStatus", 1) == 1)))
        info = c.get("additionalInfo") or {}
        if cid and info:
            infos[cid] = dict(customer_id=cid, income=money(info.get("income")), net_income=money(info.get("netIncome")),
                              credit_limit=money(info.get("creditLimit")), condition_code=info.get("conditionCode"),
                              is_client=bool(info.get("isClient")), updated_at=now)

    # Préstamos de la bandeja sin detalle (si alguno falló al descargar o no se pidió): solo la cabecera, sin cuotas.
    # Si el préstamo ya está en MySQL, solo se actualiza su estado: no se pisan con vacíos la tasa, el aprobador, etc.
    have = {x["id"] for x in loans}
    existing = set(db.scalars(select(PLoan.id)))
    status_only = []
    for r in data.get("loanList") or []:
        if r["personalLoanId"] in have:
            continue
        if r["personalLoanId"] in existing:
            stats["solo estado (ya existía)"] += 1
            status_only.append(dict(id=r["personalLoanId"], record_status=r.get("loanStatus1Desc"),
                                    loan_status=r.get("loanStatus2Desc"), is_refinanced=bool(r.get("isRefinanced")),
                                    synced_at=now))
            if r.get("loanCode"):
                code_to_id[r["loanCode"]] = r["personalLoanId"]
            continue
        stats["solo cabecera (sin detalle)"] += 1
        cid = by_dni.get(r.get("customerDocNumber"))
        loans.append(dict(
            id=r["personalLoanId"], code=r.get("loanCode") or None, customer_id=cid, doc_number=r.get("customerDocNumber"),
            agreement_id=r.get("agreementId"), paymentmethod_id=methods.get((r.get("paymentMethodName") or "").upper()),
            currency="PEN", requested_amount=money(r.get("grantedAmount")), granted_amount=money(r.get("grantedAmount")),
            interest_rate=Decimal(0), interest_type=None, installment_count=0,
            monthly_installment=money(r.get("monthlyInstallment")),
            total_amount=money(r.get("paidAmount")) + money(r.get("remainingBalance")), tcea=None, grace_period=0,
            payment_day=None, deposit_bank=None, deposit_account=None,
            observation=(r.get("observation") or None) and r["observation"][:1000], record_status=r.get("loanStatus1Desc"),
            loan_status=r.get("loanStatus2Desc"), is_refinanced=bool(r.get("isRefinanced")), restructuring_capital=None,
            restructuring_total=None, record_date=None, approval_date=when(r.get("approvalDate")), recorder_id=None,
            approver_id=None, responsible_name=r.get("responsible"), approver_name=r.get("approver"), deleted=False,
            synced_at=now))
        if r.get("loanCode"):
            code_to_id[r["loanCode"]] = r["personalLoanId"]

    payments = []
    for p in data.get("payments") or []:
        payments.append(dict(
            id=p["paymentId"], loan_id=code_to_id.get(p.get("loanCode")), loan_code=p.get("loanCode"),
            receipt_number=p.get("receiptNumber"), amount=money(p.get("paidAmount")),
            paymentmethod_id=methods.get((p.get("paymentMethodName") or "").upper()),
            installments=(p.get("installmentsNumber") or "")[:255] or None, status=p.get("paymentStatusDesc"),
            note=(p.get("note") or None) and p["note"][:1000], record_date=when(p.get("recordDate")),
            recorder_id=None, responsible_name=p.get("responsible"), deleted=False))
        if payments[-1]["loan_id"] is None:
            stats["pago sin préstamo"] += 1

    restr = []
    for r in data.get("restructurings") or []:
        inst = r.get("restructuredInstallments")
        if isinstance(inst, list):
            inst = ",".join(str(x.get("installmentNumber", x) if isinstance(x, dict) else x) for x in inst)
        restr.append(dict(
            id=r["restructuringId"], loan_id=code_to_id.get(r.get("loanCode")), loan_code=r.get("loanCode"),
            type=r.get("restructuringTypeDesc") or r.get("restructuringType"), correlative=str(r.get("correlative") or "") or None,
            restructured_amount=money(r.get("restructuringAmount")), new_amount=money(r.get("newAmount")),
            installments=(str(inst) if inst else None) and str(inst)[:255], active=bool(r.get("active", True)),
            record_date=when(r.get("recordDate")), recorder_id=emp(r.get("userLegacyId")),
            approver_id=emp(r.get("approvalUserLegacyId")), responsible_name=r.get("responsibleUserName")))

    bad_dates = sum(1 for i in installments if i["due_date"] is None)
    print(f"préstamos {len(loans)} · cuotas {len(installments)} (sin fecha: {bad_dates}) · pagos {len(payments)} · "
          f"reestructuraciones {len(restr)} · fichas de socio {len(infos)}")
    print("estados registro:", Counter(x["record_status"] for x in loans).most_common())
    print("estados préstamo:", Counter(x["loan_status"] for x in loans).most_common())
    print("avisos:", dict(stats))
    installments = [i for i in installments if i["due_date"] is not None]

    if not apply:
        print("SIMULACIÓN: no se escribió nada (usar --apply)")
        return
    for model, rows in ((PLoan, loans), (PLoanInstallment, installments), (PLoanPayment, payments),
                        (PLoanRestructuring, restr), (PLoanCustomerInfo, list(infos.values()))):
        upsert(db, model, rows)
        print(f"  {model.__tablename__}: {len(rows)}")
    if status_only:
        db.execute(update(PLoan), status_only)
        print(f"  ploan (solo estado): {len(status_only)}")
    # Préstamos con detalle: las cuotas que ya no vienen en su cronograma (reemplazadas) quedan inactivas
    detailed = {d["personalLoanId"] for d in data["loans"]}
    kept = {i["id"] for i in installments}
    stale = [iid for iid, lid in db.execute(select(PLoanInstallment.id, PLoanInstallment.loan_id)
                                            .where(PLoanInstallment.loan_id.in_(detailed))) if iid not in kept]
    if stale:
        db.execute(update(PLoanInstallment).where(PLoanInstallment.id.in_(stale)).values(active=False))
    print(f"  cuotas que ya no están en su cronograma (inactivas): {len(stale)}")
    db.commit()
    print("APLICADO")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    main(args[0], "--apply" in sys.argv)
