"""Créditos › Evaluación crediticia: busca al socio por DNI, lee su boleta MINEDU por el QR y calcula su liquidez.

La boleta se lee con la API read-boletas en su modo manual: el usuario escribe el captcha del MINEDU.
Las reglas de liquidez están en app/services/boleta.py. Cada evaluación guardada queda en credit_evaluation.
"""

import json
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session, defer, selectinload

from app import audit
from app.database import get_db
from app.models import Credit, CreditEvaluation, Customer, Employee, Workcenter
from app.permissions import UI, user_perms
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.services import boleta as B, member_profile
from app.store_scope import can_see_all

router = APIRouter(tags=["evaluación crediticia"])


def _dni(v: str) -> str:
    v = re.sub(r"\D", "", v or "")
    if len(v) != 8:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El DNI tiene 8 dígitos.")
    return v


# ---------------------------------------------------------------- socio y créditos vigentes


class OpenCredit(BaseModel):
    id: int
    contract: str
    agreement: str | None
    date: date
    amount: Decimal
    debt: Decimal
    installment_amount: Decimal | None
    next_installment_date: date | None
    progress: member_profile.CreditProgress | None = None  # solo en la ficha del socio


class EvalRow(BaseModel):
    id: int
    period: str
    status: str
    capacity: Decimal
    cb_discount: Decimal
    available: Decimal
    system_quota: Decimal
    note: str | None
    add_by: str | None
    add_time: datetime


class EvalListRow(EvalRow):
    dni: str
    customer_name: str
    can_delete: bool = False


class CustomerEval(BaseModel):
    dni: str
    customer: dict | None  # datos del socio / padrón docente
    credits: list[OpenCredit]
    system_quota: Decimal  # suma de cuotas mensuales de sus créditos con saldo
    total_debt: Decimal
    history: list[EvalRow]
    record: member_profile.CreditRecord | None = None
    loans: list[member_profile.LoanBrief] = []  # préstamos personales con saldo: no entran en system_quota


def _open_credits(db: Session, customer_id: int) -> list[OpenCredit]:
    from app.routers.contracts import refinanceable

    return [OpenCredit(id=r.id, contract=r.contract, agreement=r.agreement, date=r.date, amount=r.amount, debt=r.debt,
                       installment_amount=r.installment_amount, next_installment_date=r.next_installment_date)
            for r in refinanceable(customer_id, db, None).data]


def _history(db: Session, dni: str) -> list[EvalRow]:
    rows = db.scalars(select(CreditEvaluation).where(CreditEvaluation.dni == dni)
                      .order_by(CreditEvaluation.id.desc()).limit(20)).all()
    return [EvalRow.model_validate(r, from_attributes=True) for r in rows]


@router.get("/credit-eval/customer", response_model=ApiResponse[CustomerEval])
def customer(dni: str, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    dni = _dni(dni)
    c = db.scalars(select(Customer).where(Customer.dni == dni)
                   .options(selectinload(Customer.agreement), selectinload(Customer.ubigeo),
                            selectinload(Customer.workcenter).selectinload(Workcenter.ubigeo))
                   .order_by(Customer.is_customer.desc(), Customer.id.desc()).limit(1)).first()
    credits = _open_credits(db, c.id) if c else []
    info, record, loans = None, None, []
    if c:
        today = date.today()
        info = member_profile.person(c, today)
        record, progress = member_profile.record_and_progress(db, c.id, [x.id for x in credits], today)
        loans = member_profile.loans(db, c.id, today)
        for x in credits:
            x.progress = progress.get(x.id)
    return ApiResponse(data=CustomerEval(
        dni=dni, customer=info, credits=credits,
        system_quota=sum((x.installment_amount or Decimal(0) for x in credits), Decimal("0.00")),
        total_debt=sum((x.debt for x in credits), Decimal("0.00")), history=_history(db, dni),
        record=record, loans=loans))


# ---------------------------------------------------------------- lectura de la boleta por QR


class StartIn(BaseModel):
    url: str = Field(min_length=10, max_length=2000)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^https?://", v, re.I):
            raise ValueError("El QR de la boleta debe ser un enlace (https://…)")
        return v


class SessionIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)


class CaptchaIn(SessionIn):
    captcha: str = Field(min_length=1, max_length=16)


def _api(fn, *a):
    try:
        return fn(*a)
    except B.BoletaApiError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from None


@router.post("/credit-eval/boleta/start")
def boleta_start(body: StartIn, _: Employee = Depends(get_current_user)):
    return {"success": True, "data": _api(B.start, body.url)}


@router.post("/credit-eval/boleta/captcha")
def boleta_captcha(body: SessionIn, _: Employee = Depends(get_current_user)):
    return {"success": True, "data": {"captcha": _api(B.captcha, body.session_id)}}


@router.post("/credit-eval/boleta/validate")
def boleta_validate(body: CaptchaIn, _: Employee = Depends(get_current_user)):
    return {"success": True, "data": _api(B.validate, body.session_id, body.captcha)}


# ---------------------------------------------------------------- evaluación


class EvalIn(BaseModel):
    dni: str
    boleta: dict
    priority_mode: bool = True
    subtract_ignored: bool = True  # por defecto también se restan los descuentos posteriores al de la cooperativa


class PlanIn(BaseModel):
    """Crédito nuevo que se le propone al socio (simulador)."""

    amount: Decimal = Field(default=Decimal(0), ge=0, le=1_000_000, decimal_places=2)  # productos, a precio normal
    months: int = Field(ge=1, le=120)
    refinance: bool = False


class SaveIn(EvalIn):
    note: str | None = Field(default=None, max_length=500)
    plan: PlanIn | None = None


# Plazo corto: hasta 6 cuotas los productos cuestan 25% menos; el saldo refinanciado no se rebaja.
# Es la misma regla del simulador (frontend/src/pages/CreditEvaluation.tsx).
SHORT_TERM = 6
SHORT_TERM_OFF = Decimal("0.25")
CENT = Decimal("0.01")
PLAN_KEY = "_plan"  # se guarda junto a la boleta, para no necesitar una columna nueva


def _plan(p: PlanIn | None, credits: list[OpenCredit], out: dict) -> dict | None:
    """El crédito propuesto con sus montos de hoy, listo para guardar (montos como texto)."""
    if p is None:
        return None
    old = [c for c in credits if c.debt > 0] if p.refinance else []
    carried = sum((c.debt for c in old), Decimal("0.00"))
    net = (p.amount * (1 - SHORT_TERM_OFF if p.months <= SHORT_TERM else 1)).quantize(CENT, ROUND_HALF_UP)
    total = net + carried
    if total <= 0:
        return None
    quota = (total / p.months).quantize(CENT, ROUND_UP)
    # Al refinanciar, la cuota nueva reemplaza a las actuales: el límite es la cuota máxima; si no, lo disponible
    limit = max(out["capacity"] if carried > 0 else out["available"], Decimal("0.00"))
    return {
        "amount": str(p.amount.quantize(CENT)), "discount": str(p.amount.quantize(CENT) - net), "net": str(net), "months": p.months,
        "refinance": carried > 0, "carried": str(carried), "total": str(total), "quota": str(quota), "limit": str(limit),
        "fits": quota <= limit,
        "credits": [{"contract": c.contract, "debt": str(c.debt), "installment_amount": str(c.installment_amount or 0)} for c in old],
    }


def _lines(ls: list[B.Line]) -> list[dict]:
    return [{"concepto": x.concepto, "monto": x.monto, "motivo": x.motivo} for x in ls]


def _build(dni: str, datos: dict, ev: B.Evaluation, quota: Decimal, on: date) -> dict:
    """Resultado de la evaluación con la cuota registrada aquí y la fecha dadas (hoy, o las del día en que se guardó)."""
    age = B.period_age_months(datos["periodo"], on)
    checks = {
        "dni_match": datos["dni"] == dni,
        "boleta_dni": datos["dni"],
        "age_months": age,
        "old": age is not None and age >= 2,
        "situacion": datos.get("situacion") or None,
        "quota_diff": ev.cb_discount - quota,
    }
    # Lo ya comprometido con la cooperativa: el descuento CB de la boleta o, si es mayor, la cuota registrada aquí
    # (un contrato nuevo todavía no figura en la boleta del mes anterior).
    committed = max(ev.cb_discount, quota)
    ev.available = ev.capacity - committed
    return {
        "status": B.status_of(ev), "checks": checks, "system_quota": quota, "committed": committed,
        "committed_source": "sistema" if quota > ev.cb_discount else "boleta",
        **{k: getattr(ev, k) for k in ("priority_mode", "subtract_ignored", "total_income", "excluded_income", "valid_income",
                                        "legal_discounts", "net_after_legal", "base_capacity", "prior_discounts",
                                        "ignored_discounts", "total_discounts", "cb_discount", "capacity", "available")},
        "lines": {"excluded": _lines(ev.excluded_lines), "legal": _lines(ev.legal_lines), "prior": _lines(ev.prior_lines),
                  "ignored": _lines(ev.ignored_lines), "cb": _lines(ev.cb_lines)},
    }


def _result(db: Session, body: EvalIn) -> tuple[dict, dict, B.Evaluation, Decimal, CustomerEval]:
    dni = _dni(body.dni)
    datos = B.clean_boleta(body.boleta)
    if not datos["ingresos"] and Decimal(datos["total_ingresos"]) <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La boleta no trae ingresos.")
    ev = B.evaluate(datos, body.priority_mode, body.subtract_ignored)
    cust = customer(dni, db, None).data
    out = _build(dni, datos, ev, cust.system_quota, date.today())
    return out, datos, ev, cust.system_quota, cust


@router.post("/credit-eval/preview")
def preview(body: EvalIn, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return {"success": True, "data": _result(db, body)[0]}


@router.post("/credit-evaluations", status_code=201)
def save(body: SaveIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    out, datos, ev, quota, found = _result(db, body)
    cust = found.customer
    if datos["dni"] and not out["checks"]["dni_match"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"La boleta es del DNI {datos['dni']}, no del socio {_dni(body.dni)}: no se puede guardar.")
    name = (cust or {}).get("name") or f"{datos['apellidos']} {datos['nombres']}".strip()
    plan = _plan(body.plan, found.credits, out)
    row = CreditEvaluation(
        dni=_dni(body.dni), customer_id=(cust or {}).get("id"), customer_name=name[:128], period=datos["periodo"][:32],
        ugel=datos["ugel"][:128], boleta_json=json.dumps({**datos, PLAN_KEY: plan} if plan else datos, ensure_ascii=False), priority_mode=body.priority_mode,
        subtract_ignored=body.subtract_ignored, capacity=ev.capacity, cb_discount=ev.cb_discount, available=ev.available,
        system_quota=quota, status=out["status"], note=(body.note or "").strip() or None,
        add_by=user.fullname[:128], add_by_id=user.id, add_time=datetime.now().replace(microsecond=0))
    db.add(row)
    db.commit()
    return {"success": True, "data": {"id": row.id, **out}}


@router.get("/credit-evaluations/{evaluation_id}")
def get_one(evaluation_id: int, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    r = db.get(CreditEvaluation, evaluation_id)
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evaluación no encontrada")
    datos = json.loads(r.boleta_json)
    plan = datos.pop(PLAN_KEY, None)  # las evaluaciones antiguas no lo tienen
    # Con la cuota y la fecha del día en que se guardó: lo que se decidió entonces no cambia al reabrirla
    result = _build(r.dni, datos, B.evaluate(datos, r.priority_mode, r.subtract_ignored), r.system_quota, r.add_time.date())
    result |= {"status": r.status, "capacity": r.capacity, "available": r.available, "cb_discount": r.cb_discount}
    return {"success": True, "data": {**EvalRow.model_validate(r, from_attributes=True).model_dump(), "result": result,
                                      "dni": r.dni, "customer_name": r.customer_name, "ugel": r.ugel,
                                      "priority_mode": r.priority_mode, "subtract_ignored": r.subtract_ignored,
                                      "boleta": datos, "plan": plan}}


@router.get("/credit-evaluations", response_model=ApiList[EvalListRow])
def list_all(q: str = Query("", max_length=60), limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db),
             user: Employee = Depends(get_current_user)):
    """Últimas evaluaciones. Quien no ve todas las tiendas, solo las que hizo."""
    stmt = select(CreditEvaluation).options(defer(CreditEvaluation.boleta_json)).order_by(CreditEvaluation.id.desc()).limit(limit)
    if not can_see_all(db, user):
        stmt = stmt.where(CreditEvaluation.add_by_id == user.id)
    for word in q.split():
        stmt = stmt.where(or_(CreditEvaluation.dni.startswith(word, autoescape=True),
                              CreditEvaluation.customer_name.icontains(word, autoescape=True)))
    any_ = _deletes_any(db, user)
    rows = [EvalListRow.model_validate(r, from_attributes=True).model_copy(update={"can_delete": any_ or r.add_by_id == user.id})
            for r in db.scalars(stmt).all()]
    return ApiList(data=rows, total=len(rows))


def _deletes_any(db: Session, user: Employee) -> bool:
    """Cada quien elimina las suyas. Las de otros: solo quien ve todas las tiendas y puede eliminar en Créditos."""
    p = user_perms(db, user.id)
    return p.is_admin or (can_see_all(db, user) and "delete" in p.screens.get(UI["creditos"], set()))


@router.delete("/credit-evaluations/{evaluation_id}", response_model=ApiResponse[None])
def delete_one(evaluation_id: int, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    r = db.scalar(select(CreditEvaluation).options(defer(CreditEvaluation.boleta_json)).where(CreditEvaluation.id == evaluation_id))
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "La evaluación ya no existe: quizá otra persona la eliminó")
    if r.add_by_id != user.id and not _deletes_any(db, user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo puedes eliminar las evaluaciones que hiciste tú")
    # En Auditoría queda de quién era y qué salió, sin la boleta
    audit.note("credit_evaluation", r.id, {"evaluación": [
        f"{r.customer_name or 'Sin nombre'} · DNI {r.dni} · {r.period} · {r.status} · la hizo {r.add_by} el {r.add_time:%d/%m/%Y %H:%M}", None]})
    db.execute(delete(CreditEvaluation).where(CreditEvaluation.id == r.id).execution_options(synchronize_session=False))
    db.commit()
    return ApiResponse(data=None)
