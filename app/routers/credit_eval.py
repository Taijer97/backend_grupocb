"""Créditos › Evaluación crediticia: busca al socio por DNI, lee su boleta MINEDU por el QR y calcula su liquidez.

La boleta se lee con la API read-boletas en su modo manual: el usuario escribe el captcha del MINEDU.
Las reglas de liquidez están en app/services/boleta.py. Cada evaluación guardada queda en credit_evaluation.
"""

import json
import re
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import Credit, CreditEvaluation, Customer, Employee
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.services import boleta as B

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


class CustomerEval(BaseModel):
    dni: str
    customer: dict | None  # datos del socio / padrón docente
    credits: list[OpenCredit]
    system_quota: Decimal  # suma de cuotas mensuales de sus créditos con saldo
    total_debt: Decimal
    history: list[EvalRow]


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
                   .options(selectinload(Customer.agreement), selectinload(Customer.workcenter))
                   .order_by(Customer.is_customer.desc(), Customer.id.desc()).limit(1)).first()
    credits = _open_credits(db, c.id) if c else []
    info = None
    if c:
        info = dict(id=c.id, name=c.fullname1 or f"{c.lastpatname} {c.lastmatname} {c.firstname}".strip(),
                    agreement=c.agreement.shortname if c.agreement else None,
                    workcenter=c.workcenter.name if c.workcenter else None, appointment=c.cw_appointment,
                    income=c.ca_income, net_income=c.ca_netincome, credit_limit=c.ca_creditlimit,
                    phone=c.phonemobile or c.phone)
    return ApiResponse(data=CustomerEval(
        dni=dni, customer=info, credits=credits,
        system_quota=sum((x.installment_amount or Decimal(0) for x in credits), Decimal("0.00")),
        total_debt=sum((x.debt for x in credits), Decimal("0.00")), history=_history(db, dni)))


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
    subtract_ignored: bool = False


class SaveIn(EvalIn):
    note: str | None = Field(default=None, max_length=500)


def _lines(ls: list[B.Line]) -> list[dict]:
    return [{"concepto": x.concepto, "monto": x.monto, "motivo": x.motivo} for x in ls]


def _result(db: Session, body: EvalIn) -> tuple[dict, dict, B.Evaluation, Decimal, dict | None]:
    dni = _dni(body.dni)
    datos = B.clean_boleta(body.boleta)
    if not datos["ingresos"] and Decimal(datos["total_ingresos"]) <= 0:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La boleta no trae ingresos.")
    ev = B.evaluate(datos, body.priority_mode, body.subtract_ignored)
    cust = customer(dni, db, None).data
    age = B.period_age_months(datos["periodo"], date.today())
    checks = {
        "dni_match": datos["dni"] == dni,
        "boleta_dni": datos["dni"],
        "age_months": age,
        "old": age is not None and age >= 2,
        "situacion": datos.get("situacion") or None,
        "quota_diff": ev.cb_discount - cust.system_quota,
    }
    # Lo ya comprometido con la cooperativa: el descuento CB de la boleta o, si es mayor, la cuota registrada aquí
    # (un contrato nuevo todavía no figura en la boleta del mes anterior).
    committed = max(ev.cb_discount, cust.system_quota)
    ev.available = ev.capacity - committed
    out = {
        "status": B.status_of(ev), "checks": checks, "system_quota": cust.system_quota, "committed": committed,
        "committed_source": "sistema" if cust.system_quota > ev.cb_discount else "boleta",
        **{k: getattr(ev, k) for k in ("priority_mode", "subtract_ignored", "total_income", "excluded_income", "valid_income",
                                        "legal_discounts", "net_after_legal", "base_capacity", "prior_discounts",
                                        "ignored_discounts", "total_discounts", "cb_discount", "capacity", "available")},
        "lines": {"excluded": _lines(ev.excluded_lines), "legal": _lines(ev.legal_lines), "prior": _lines(ev.prior_lines),
                  "ignored": _lines(ev.ignored_lines), "cb": _lines(ev.cb_lines)},
    }
    return out, datos, ev, cust.system_quota, cust.customer


@router.post("/credit-eval/preview")
def preview(body: EvalIn, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    return {"success": True, "data": _result(db, body)[0]}


@router.post("/credit-evaluations", status_code=201)
def save(body: SaveIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    out, datos, ev, quota, cust = _result(db, body)
    name = (cust or {}).get("name") or f"{datos['apellidos']} {datos['nombres']}".strip()
    row = CreditEvaluation(
        dni=_dni(body.dni), customer_id=(cust or {}).get("id"), customer_name=name[:128], period=datos["periodo"][:32],
        ugel=datos["ugel"][:128], boleta_json=json.dumps(datos, ensure_ascii=False), priority_mode=body.priority_mode,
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
    return {"success": True, "data": {**EvalRow.model_validate(r, from_attributes=True).model_dump(),
                                      "dni": r.dni, "customer_name": r.customer_name, "ugel": r.ugel,
                                      "priority_mode": r.priority_mode, "subtract_ignored": r.subtract_ignored,
                                      "boleta": json.loads(r.boleta_json)}}


@router.get("/credit-evaluations", response_model=ApiList[EvalRow])
def list_all(dni: str | None = None, db: Session = Depends(get_db), _: Employee = Depends(get_current_user)):
    q = select(CreditEvaluation).order_by(CreditEvaluation.id.desc()).limit(100)
    if dni:
        q = q.where(CreditEvaluation.dni == _dni(dni))
    rows = [EvalRow.model_validate(r, from_attributes=True) for r in db.scalars(q).all()]
    return ApiList(data=rows, total=len(rows))
