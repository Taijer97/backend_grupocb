"""Comisiones e Incentivos (ICM): reporte de ventas y comisiones por vendedor, como GNSIS NEXT.

Por cada crédito del vendedor en el periodo: Monto, Refinanciado (deuda de créditos anteriores que trae; no
comisiona), Comisionable = Monto − Refinanciado, % según la regla vigente (del convenio o la general) y Comisión.
"""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.excel import plain
from app.models import Agreement, CommissionRule, Credit, Employee, Sale, SaleDetail
from app.routers.credits import voucher
from app.security import get_current_user

router = APIRouter(prefix="/icm", tags=["comisiones"], dependencies=[Depends(get_current_user)])
CENT = Decimal("0.01")


class WorkerOut(BaseModel):
    id: int
    name: str
    active: bool
    credits: int
    document: str | None = None  # DNI, solo en el estado de cuenta (para la constancia)


class StatementItem(BaseModel):
    no: int
    transaction_date: date
    credit_id: int
    contract: str
    customer_document: str | None
    customer_name: str
    agreement: str | None
    transaction_amount: Decimal
    non_commissionable: Decimal
    commissionable: Decimal
    rate: Decimal
    commission: Decimal


class StatementOut(BaseModel):
    worker: WorkerOut
    start: date
    end: date
    items: list[StatementItem]
    total_amount: Decimal
    total_non_commissionable: Decimal
    total_commissionable: Decimal
    total_commission: Decimal


class SummaryRow(BaseModel):
    worker_id: int
    name: str
    credits: int
    amount: Decimal
    commissionable: Decimal
    commission: Decimal


class RuleIO(BaseModel):
    id: int | None = None
    agreement_id: int | None = None
    agreement: str | None = None
    rate_percent: Decimal = Field(ge=0, le=100)
    valid_from: date
    note: str | None = Field(None, max_length=128)


class RulesIn(BaseModel):
    rules: list[RuleIO] = Field(max_length=200)


def _period(start: date, end: date) -> None:
    if end < start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "«Hasta» debe ser posterior a «Desde»")
    if (end - start).days > 400:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El periodo no puede pasar de 13 meses")


class _Rates:
    def __init__(self, db: Session):
        self.rules = sorted(db.scalars(select(CommissionRule)), key=lambda r: r.valid_from, reverse=True)

    def rate(self, agreement_id: int | None, on: date) -> Decimal:
        for r in self.rules:  # primero la del convenio, luego la general; la más reciente vigente
            if r.agreement_id == agreement_id and agreement_id is not None and r.valid_from <= on:
                return r.rate
        for r in self.rules:
            if r.agreement_id is None and r.valid_from <= on:
                return r.rate
        return Decimal(0)


def _items(db: Session, worker_ids: list[int] | None, start: date, end: date) -> list[tuple[Credit, Decimal, str | None]]:
    stmt = (select(Credit, Agreement.shortname).outerjoin(Agreement, Agreement.id == Credit.agreement_id)
            .where(Credit.date >= start, Credit.date <= end, Credit.deleted.is_not(True))
            .order_by(Credit.date, Credit.id))
    if worker_ids is not None:
        stmt = stmt.where(Credit.salesman_id.in_(worker_ids))
    rows = db.execute(stmt).all()
    ids = [c.id for c, _ in rows]
    refin: dict[int, Decimal] = {}
    for i in range(0, len(ids), 1000):
        chunk = ids[i:i + 1000]
        for cid, total in db.execute(
            select(Sale.credit_id, func.sum(SaleDetail.total)).join(SaleDetail, SaleDetail.sale_id == Sale.id)
            .where(Sale.credit_id.in_(chunk), Sale.deleted.is_(False), SaleDetail.credit_id.is_not(None))
            .group_by(Sale.credit_id)
        ):
            refin[cid] = Decimal(total or 0)
    return [(c, refin.get(c.id, Decimal(0)), ag) for c, ag in rows]


def _calc(c: Credit, refinanced: Decimal, rates: _Rates) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    amount = Decimal(c.amount or 0)
    non = min(refinanced, amount)
    commissionable = amount - non
    rate = rates.rate(c.agreement_id, c.date)
    return amount, non, commissionable, (commissionable * rate).quantize(CENT, ROUND_HALF_UP)


@router.get("/workers", response_model=list[WorkerOut])
def workers(db: Session = Depends(get_db)):
    """Vendedores: empleados con créditos registrados como vendedor."""
    counts = dict(db.execute(select(Credit.salesman_id, func.count()).where(Credit.salesman_id.is_not(None),
                                                                              Credit.deleted.is_not(True))
                             .group_by(Credit.salesman_id)).all())
    emps = db.scalars(select(Employee).where(Employee.id.in_(list(counts)))).all() if counts else []
    out = [WorkerOut(id=e.id, name=e.fullname, active=bool(e.active), credits=int(counts.get(e.id, 0))) for e in emps]
    return sorted(out, key=lambda w: (not w.active, w.name))


def _statement(db: Session, worker_id: int, start: date, end: date) -> StatementOut:
    _period(start, end)
    e = db.get(Employee, worker_id)
    if e is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Vendedor no encontrado")
    rates = _Rates(db)
    items: list[StatementItem] = []
    for n, (c, refin, ag) in enumerate(_items(db, [worker_id], start, end), start=1):
        amount, non, com, commission = _calc(c, refin, rates)
        items.append(StatementItem(no=n, transaction_date=c.date, credit_id=c.id, contract=voucher(c.voucher_series, c.voucher_num),
                                   customer_document=c.cus_idn, customer_name=c.cus_name, agreement=ag,
                                   transaction_amount=amount, non_commissionable=non, commissionable=com,
                                   rate=rates.rate(c.agreement_id, c.date), commission=commission))
    s = lambda f: sum((getattr(i, f) for i in items), Decimal(0))  # noqa: E731
    return StatementOut(worker=WorkerOut(id=e.id, name=e.fullname, active=bool(e.active), credits=len(items), document=e.idn),
                        start=start, end=end, items=items, total_amount=s("transaction_amount"),
                        total_non_commissionable=s("non_commissionable"), total_commissionable=s("commissionable"),
                        total_commission=s("commission"))


@router.get("/workers/{worker_id}/statement", response_model=StatementOut)
def statement(worker_id: int, start: date = Query(..., alias="startDate"), end: date = Query(..., alias="endDate"),
              db: Session = Depends(get_db)):
    return _statement(db, worker_id, start, end)


@router.get("/workers/{worker_id}/statement.xlsx")
def statement_xlsx(worker_id: int, start: date = Query(..., alias="startDate"), end: date = Query(..., alias="endDate"),
                   db: Session = Depends(get_db)):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    st = _statement(db, worker_id, start, end)
    wb = Workbook()
    ws = wb.active
    ws.title = "Comisiones"
    ws.append(["Reporte de ventas y comisiones"])
    ws.append([f"Vendedor: {st.worker.name}", "", "", f"Del {start:%d/%m/%Y} al {end:%d/%m/%Y}"])
    ws.append([])
    heads = ["Nº", "Fecha", "Crédito", "Contrato", "DNI", "Cliente", "Convenio", "Monto", "Refinanciado", "Comisionable", "%", "Comisión"]
    ws.append(heads)
    for c in ws[4]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1A56C4")
        c.alignment = Alignment(horizontal="center")
    for i in st.items:
        ws.append(plain(ws, [i.no, i.transaction_date, i.credit_id, i.contract, i.customer_document, i.customer_name, i.agreement,
                   float(i.transaction_amount), float(i.non_commissionable), float(i.commissionable), float(i.rate),
                   float(i.commission)]))
    ws.append(["", "", "", "", "", "TOTALES", "", float(st.total_amount), float(st.total_non_commissionable),
               float(st.total_commissionable), "", float(st.total_commission)])
    ws[ws.max_row][5].font = Font(bold=True)
    ws["A1"].font = Font(bold=True, size=14)
    for row in ws.iter_rows(min_row=5):
        row[1].number_format = "DD/MM/YYYY"
        for k in (7, 8, 9, 11):
            row[k].number_format = "#,##0.00"
        row[10].number_format = "0.00%"
    for col, w in zip("ABCDEFGHIJKL", (5, 11, 9, 12, 11, 38, 12, 12, 13, 13, 7, 12)):
        ws.column_dimensions[col].width = w
    buf = BytesIO()
    wb.save(buf)
    safe = "".join(ch for ch in st.worker.name if ch.isalnum() or ch == " ").strip().replace(" ", "-")[:40]
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="comisiones-{safe}-{start:%Y%m%d}-{end:%Y%m%d}.xlsx"'})


@router.get("/summary", response_model=list[SummaryRow])
def summary(start: date = Query(..., alias="startDate"), end: date = Query(..., alias="endDate"), db: Session = Depends(get_db)):
    """Todos los vendedores del periodo con sus totales."""
    _period(start, end)
    rates = _Rates(db)
    acc: dict[int, list] = {}
    for c, refin, _ in _items(db, None, start, end):
        if not c.salesman_id:
            continue
        amount, _non, com, commission = _calc(c, refin, rates)
        a = acc.setdefault(c.salesman_id, [0, Decimal(0), Decimal(0), Decimal(0)])
        a[0] += 1
        a[1] += amount
        a[2] += com
        a[3] += commission
    names = {e.id: e.fullname for e in db.scalars(select(Employee).where(Employee.id.in_(list(acc))))} if acc else {}
    rows = [SummaryRow(worker_id=k, name=names.get(k, f"#{k}"), credits=v[0], amount=v[1], commissionable=v[2], commission=v[3])
            for k, v in acc.items()]
    return sorted(rows, key=lambda r: r.amount, reverse=True)


@router.get("/rules", response_model=list[RuleIO])
def get_rules(db: Session = Depends(get_db)):
    names = dict(db.execute(select(Agreement.id, Agreement.shortname)).all())
    rules = db.scalars(select(CommissionRule).order_by(CommissionRule.agreement_id.is_not(None), CommissionRule.agreement_id,
                                                       CommissionRule.valid_from.desc())).all()
    return [RuleIO(id=r.id, agreement_id=r.agreement_id, agreement=names.get(r.agreement_id) if r.agreement_id else None,
                   rate_percent=(r.rate * 100).quantize(CENT), valid_from=r.valid_from, note=r.note) for r in rules]


@router.put("/rules", response_model=list[RuleIO])
def put_rules(body: RulesIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Reemplaza todas las reglas (la pantalla envía la lista completa)."""
    agreements = set(db.scalars(select(Agreement.id)))
    seen = set()
    for r in body.rules:
        if r.agreement_id is not None and r.agreement_id not in agreements:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"El convenio {r.agreement_id} no existe")
        k = (r.agreement_id, r.valid_from)
        if k in seen:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Hay dos reglas del mismo convenio con la misma fecha")
        seen.add(k)
    db.query(CommissionRule).delete()
    now = datetime.now()
    for r in body.rules:
        db.add(CommissionRule(agreement_id=r.agreement_id, rate=(r.rate_percent / 100).quantize(Decimal("0.0001")),
                              valid_from=r.valid_from, note=(r.note or "").strip() or None, upd_by=user.fullname, upd_time=now))
    db.commit()
    return get_rules(db)
