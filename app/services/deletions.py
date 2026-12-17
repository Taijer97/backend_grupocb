"""Solicitudes de eliminación con aprobación (contratos, préstamos personales y anulación de compras)."""

from datetime import date, datetime
from decimal import Decimal

from fastapi import HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import DeletionRequest, Employee

KIND_LABEL = {"credit": "contrato", "buy": "compra", "ploan": "préstamo"}


class ReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class DeletionPendingOut(BaseModel):
    id: int
    reason: str
    requested_by_name: str | None
    requested_at: datetime


class DeletionRequestOut(BaseModel):
    id: int
    entity_type: str
    entity_id: int
    document: str
    party: str | None
    amount: Decimal
    entity_date: date | None
    reason: str
    status: str
    requested_by_name: str | None
    requested_at: datetime
    decided_by_name: str | None
    decided_at: datetime | None
    decision_note: str | None


def pending_for(db: Session, entity_type: str, entity_id: int) -> DeletionRequest | None:
    return db.scalar(select(DeletionRequest).where(DeletionRequest.entity_type == entity_type,
                                                   DeletionRequest.entity_id == entity_id,
                                                   DeletionRequest.status == "PENDING"))


def pending_out(db: Session, entity_type: str, entity_id: int) -> DeletionPendingOut | None:
    r = pending_for(db, entity_type, entity_id)
    return DeletionPendingOut(id=r.id, reason=r.reason, requested_by_name=r.requested_by_name,
                              requested_at=r.requested_at) if r else None


def create_request(db: Session, *, entity_type: str, entity_id: int, document: str, party: str | None,
                   amount: Decimal, entity_date: date | None, reason: str, user: Employee) -> DeletionRequest:
    if (r := pending_for(db, entity_type, entity_id)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"Ya hay una solicitud pendiente para este {KIND_LABEL[entity_type]}, hecha por {r.requested_by_name}")
    req = DeletionRequest(entity_type=entity_type, entity_id=entity_id, document=document[:64], party=(party or "")[:128] or None,
                          amount=amount, entity_date=entity_date, reason=reason.strip(), status="PENDING",
                          requested_by=user.id, requested_by_name=user.fullname[:128], requested_at=datetime.now())
    db.add(req)
    db.flush()
    return req


def to_out(r: DeletionRequest) -> DeletionRequestOut:
    return DeletionRequestOut(
        id=r.id, entity_type=r.entity_type, entity_id=r.entity_id, document=r.document, party=r.party, amount=r.amount,
        entity_date=r.entity_date, reason=r.reason, status=r.status, requested_by_name=r.requested_by_name,
        requested_at=r.requested_at, decided_by_name=r.decided_by_name, decided_at=r.decided_at, decision_note=r.decision_note)
