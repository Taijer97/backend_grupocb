"""Desarrollador: estado de los apartados (en funcionamiento / en desarrollo / oculto) y auditoría."""

import json
from datetime import date, datetime, timedelta
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, defer

from app import audit
from app.database import get_db, parallel
from app.excel import plain
from app.models import AuditLog
from app.routers.menu_config import MenuConfig, load_dev, save_dev, save_menu
from app.routers.menu_config import _load as load_menu
from app.security import get_current_user

router = APIRouter(prefix="/dev", tags=["desarrollador"], dependencies=[Depends(get_current_user)])
LOCKED = ("/desarrollador", "/admin/menu")  # siempre a la vista: desde aquí se deshacen los cambios
MAX_EXPORT = 20_000


class ModulesConfig(BaseModel):
    dev: dict[str, str] = Field(default_factory=dict, max_length=200)  # ruta en desarrollo → aviso para los usuarios
    hidden: list[str] = Field(default_factory=list, max_length=200)  # los mismos ocultos de «Menú de inicio»

    @field_validator("dev")
    @classmethod
    def _dev(cls, v: dict[str, str]) -> dict[str, str]:
        return {p: " ".join((note or "").split())[:200] for p, note in sorted(v.items())
                if p.startswith("/") and p != "/" and len(p) <= 120 and not p.startswith(LOCKED)}

    @field_validator("hidden")
    @classmethod
    def _hidden(cls, v: list[str]) -> list[str]:
        return [p for p in v if not p.startswith(LOCKED)]


@router.get("/modules", response_model=ModulesConfig)
def get_modules(db: Session = Depends(get_db)):
    return ModulesConfig(dev=load_dev(db), hidden=load_menu(db).hidden)


@router.put("/modules", response_model=ModulesConfig)
def put_modules(body: ModulesConfig, db: Session = Depends(get_db)):
    menu = load_menu(db)
    save_menu(db, MenuConfig(hidden=body.hidden, labels=menu.labels, order=menu.order))
    save_dev(db, body.dev)
    db.commit()
    return ModulesConfig(dev=load_dev(db), hidden=load_menu(db).hidden)


# ---------------------------------------------------------------- Auditoría
class AuditRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    at: datetime
    employee_id: int | None
    user_name: str | None
    kind: str
    module: str
    title: str
    status: int
    entity_id: int | None
    ip: str | None
    device: str | None


class AuditDetail(AuditRow):
    method: str
    path: str
    rows: list[dict] = []
    more: dict[str, int] = {}


class AuditList(BaseModel):
    success: bool = True
    data: list[AuditRow]
    total: int
    ready: bool = True  # False: falta crear la tabla
    since: datetime | None = None  # primer registro guardado
    counts: dict[str, int] = {}  # por tipo, con los demás filtros


class Filters:
    def __init__(self, date_from: date | None = None, date_to: date | None = None, employee_id: int | None = None,
                 module: str | None = Query(None, max_length=48), kind: str | None = Query(None, max_length=16),
                 q: str | None = Query(None, max_length=80)):
        self.where = []
        if date_from:
            self.where.append(AuditLog.at >= date_from)
        if date_to:
            self.where.append(AuditLog.at < date_to + timedelta(days=1))
        if employee_id:
            self.where.append(AuditLog.employee_id == employee_id)
        if module:
            self.where.append(AuditLog.module == module)
        if q and (text := q.strip()):
            like = "%" + text.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
            cond = [c.like(like, escape="\\") for c in (AuditLog.title, AuditLog.user_name, AuditLog.changes, AuditLog.ip)]
            if text.isdigit() and len(text) < 10:
                cond.append(AuditLog.entity_id == int(text))
            self.where.append(or_(*cond))
        self.kind = [AuditLog.kind == kind] if kind else []


@router.get("/audit", response_model=AuditList)
def list_audit(f: Filters = Depends(), skip: int = Query(0, ge=0), take: int = Query(50, ge=1, le=250), db: Session = Depends(get_db)):
    if not audit.ready():
        return AuditList(data=[], total=0, ready=False)
    rows, counts, since = parallel(
        db,
        lambda s: [AuditRow.model_validate(r) for r in s.scalars(
            select(AuditLog).options(defer(AuditLog.changes)).where(*f.where, *f.kind).order_by(AuditLog.id.desc()).offset(skip).limit(take))],
        lambda s: {k: n for k, n in s.execute(select(AuditLog.kind, func.count()).where(*f.where).group_by(AuditLog.kind))},
        lambda s: s.scalar(select(func.min(AuditLog.at))),
    )
    kind = f.kind[0].right.value if f.kind else None
    return AuditList(data=rows, total=counts.get(kind, 0) if kind else sum(counts.values()), counts=counts, since=since)


@router.get("/audit/options")
def audit_options(db: Session = Depends(get_db)):
    """Usuarios que tienen registros, apartados y tipos, para los filtros."""
    users = []
    if audit.ready():
        users = [{"id": i, "name": n or f"Usuario {i}"} for i, n in db.execute(
            select(AuditLog.employee_id, func.max(AuditLog.user_name)).where(AuditLog.employee_id.is_not(None))
            .group_by(AuditLog.employee_id).order_by(func.max(AuditLog.user_name)))]
    return {"success": True, "data": {"users": users, "modules": sorted({n for _, n in audit.MODULES}), "kinds": audit.KINDS}}


@router.get("/audit/export.xlsx")
def export_audit(f: Filters = Depends(), db: Session = Depends(get_db)):
    from openpyxl import Workbook

    if not audit.ready():
        raise HTTPException(status.HTTP_409_CONFLICT, "Todavía no se creó la tabla de auditoría.")
    rows = db.scalars(select(AuditLog).options(defer(AuditLog.changes)).where(*f.where, *f.kind).order_by(AuditLog.id.desc()).limit(MAX_EXPORT))
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("Auditoría")
    for col, width in zip("ABCDEFGHI", (19, 34, 18, 24, 46, 11, 16, 22, 11)):
        ws.column_dimensions[col].width = width
    ws.append(["Fecha y hora", "Usuario", "Tipo", "Apartado", "Qué hizo", "N.º registro", "Conexión (IP)", "Equipo", "Resultado"])
    for r in rows:
        ws.append(plain(ws, [r.at, r.user_name, audit.KINDS.get(r.kind, r.kind), r.module, r.title, r.entity_id, r.ip, r.device, r.status]))
    out = BytesIO()
    wb.save(out)
    return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="auditoria-{date.today():%Y-%m-%d}.xlsx"'})


@router.get("/audit/{audit_id}", response_model=AuditDetail)
def audit_detail(audit_id: int, db: Session = Depends(get_db)):
    r = db.get(AuditLog, audit_id) if audit.ready() else None
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Registro no encontrado")
    packed = json.loads(r.changes) if r.changes else {}
    return AuditDetail(**AuditRow.model_validate(r).model_dump(), method=r.method, path=r.path, rows=packed.get("rows", []), more=packed.get("more", {}))
