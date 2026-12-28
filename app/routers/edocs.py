"""Emisión electrónica: configuración, emisión de boletas y facturas, envío a SUNAT y consulta de comprobantes.

- Con la empresa en PRODUCCIÓN, la venta se registra con ``point_id`` y el comprobante sale en la misma operación: la serie
  y el número los pone el sistema (la venta queda sin número de talonario). El envío va después de guardar: si SUNAT no
  responde, la venta queda registrada y el comprobante se reintenta solo cada 10 minutos.
- En BETA no cambia el registro de ventas; desde el detalle de una venta se emiten comprobantes de prueba.
- De un contrato se emite una boleta por sus productos; la deuda refinanciada no entra (ya tuvo su comprobante).
- Falta: notas de crédito y débito, y comunicación de baja.
"""

import asyncio
import json
import logging
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Literal

import segno
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, inspect, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import SessionLocal, engine, get_db
from app.models import EDoc, EDocIssuer, EDocPoint, Employee, Sale, SaleDetail, Store, StoreEstablishmentLink
from app.permissions import UI, user_perms
from app.realtime import realtime
from app.schemas import ApiList, ApiResponse
from app.security import get_current_user
from app.services import edocs as svc
from app.services.edocs import BETA, BOLETA, ERROR, FACTURA, KIND_LABEL, OFF, PENDING, PROD, REJECTED, SENDING
from app.store_scope import check_store, store_scope

log = logging.getLogger("gnsis.edocs")
router = APIRouter(prefix="/edocs", tags=["emisión electrónica"], dependencies=[Depends(get_current_user)])
STUCK = timedelta(minutes=3)  # un envío que quedó «ENVIANDO» (se reinició el servidor) se puede volver a tomar
RETRY_SECONDS = 600

_ready = False


def tables_ready() -> bool:
    """En MySQL las tablas las crea una persona: mientras no existan, el resto del sistema funciona igual."""
    global _ready
    if not _ready:
        _ready = inspect(engine).has_table("edoc")
    return _ready


def _need_tables() -> None:
    if not tables_ready():
        raise HTTPException(status.HTTP_409_CONFLICT, "Falta ejecutar sql/2026-12-28_emision_electronica.sql en la base de datos.")


def bad(m: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)


# ---------------------------------------------------------------- Datos de salida
class PointOut(BaseModel):
    id: int
    issuer_id: int
    issuer_name: str
    environment: str
    store_id: int
    store_name: str
    establishment_code: str
    address: str
    ubigeo: str | None
    igv_mode: str
    ticket_series: str
    ticket_start: int
    invoice_series: str
    invoice_start: int
    active: bool


class IssuerOut(BaseModel):
    id: int
    ruc: str
    name: str
    trade_name: str | None
    address: str | None
    environment: str
    certificate_ready: bool
    certificate_message: str
    certificate_expires: date | None
    accepted: int  # comprobantes válidos en producción


class EstablishmentOut(BaseModel):
    ruc: str
    code: str
    name: str
    address: str


class ConfigOut(BaseModel):
    ready: bool
    issuers: list[IssuerOut] = []
    points: list[PointOut] = []
    establishments: list[EstablishmentOut] = []


class EDocRow(BaseModel):
    id: int
    kind: str
    label: str
    environment: str
    issued_at: datetime
    issuer_name: str
    issuer_ruc: str
    store_name: str
    sale_id: int
    client_doc: str
    client_name: str
    total: Decimal
    status: str
    sunat_code: str | None
    sunat_message: str | None
    attempts: int
    add_by: str | None


class ItemOut(BaseModel):
    code: str
    description: str
    quantity: int
    price: Decimal
    total: Decimal


class EDocOut(EDocRow):
    trade_name: str | None
    fiscal_address: str | None
    address: str
    client_doc_type: str
    client_address: str | None
    igv_mode: str
    taxable: Decimal
    exempt: Decimal
    igv: Decimal
    items: list[ItemOut]
    in_words: str
    digest: str
    qr_svg: str
    has_cdr: bool


def _point_out(p: EDocPoint, store: str) -> PointOut:
    return PointOut(issuer_name=p.issuer.name, environment=p.issuer.environment, store_name=store,
                    **{k: getattr(p, k) for k in ("id", "issuer_id", "store_id", "establishment_code", "address", "ubigeo", "igv_mode",
                                                  "ticket_series", "ticket_start", "invoice_series", "invoice_start", "active")})


def _row(d: EDoc, store: str | None) -> dict:
    return {"label": d.label, "issuer_name": d.issuer.name, "issuer_ruc": d.issuer.ruc, "store_name": store or "—",
            **{k: getattr(d, k) for k in ("id", "kind", "environment", "issued_at", "sale_id", "client_doc", "client_name", "total", "status",
                                          "sunat_code", "sunat_message", "attempts", "add_by")}}


def _store_name(db: Session, store_id: int) -> str | None:
    return db.scalar(select(Store.name).where(Store.id == store_id))


def _full(db: Session, d: EDoc) -> EDocOut:
    svg = segno.make(svc.qr_text(d), error="m", micro=False).svg_inline(scale=1, border=2, omitsize=True)
    return EDocOut(**_row(d, _store_name(db, d.store_id)), trade_name=d.issuer.trade_name, fiscal_address=d.issuer.address, address=d.point.address,
                   client_doc_type=d.client_doc_type, client_address=d.client_address, igv_mode=d.igv_mode, taxable=d.taxable, exempt=d.exempt,
                   igv=d.igv, items=[ItemOut(**{k: i[k] for k in ItemOut.model_fields}) for i in json.loads(d.items_json)],
                   in_words=svc.in_words(d.total), digest=d.digest, qr_svg=svg, has_cdr=bool(d.cdr))


# ---------------------------------------------------------------- Emisión
def _sign(d: EDoc) -> None:
    items = [svc.Item(**{**i, **{k: Decimal(i[k]) for k in ("price", "total", "base", "igv")}}) for i in json.loads(d.items_json)]
    view = SimpleNamespace(**{k: getattr(d, k) for k in ("issuer", "point", "kind", "series", "number", "issued_at", "client_doc_type", "client_doc",
                                                         "client_name", "client_address", "igv_mode", "taxable", "exempt", "igv", "total")}, items=items)
    try:
        xml, d.digest = svc.sign(svc.build_xml(view), svc.credentials(d.issuer.ruc, d.environment))
    except svc.EDocError as e:
        raise bad(str(e)) from None
    d.xml = xml.decode("utf-8")


def _client(kind: str, doc: str, name: str, address: str | None, total: Decimal) -> tuple[str, str]:
    """(tipo, número) del documento del cliente, validado como lo pide SUNAT."""
    doc = doc.strip()
    if not name.strip():
        raise bad("Falta el nombre del cliente")
    if kind == FACTURA:
        if not svc.valid_ruc(doc):
            raise bad("El RUC del cliente no es válido: revisa los 11 dígitos")
        if not (address or "").strip():
            raise bad("La factura necesita la dirección del cliente")
        return "6", doc
    if doc:
        if not (doc.isdigit() and len(doc) == 8):
            raise bad("El DNI debe tener 8 dígitos")
        return "1", doc
    if total > svc.BOLETA_ID_FROM:
        raise bad("Una boleta de más de S/ 700 necesita el DNI y el nombre del cliente")
    return "0", "-"


def get_point(db: Session, point_id: int, store_id: int) -> EDocPoint:
    p = db.scalar(select(EDocPoint).where(EDocPoint.id == point_id).options(joinedload(EDocPoint.issuer)))
    if p is None or not p.active or p.store_id != store_id:
        raise bad("El punto de emisión no corresponde a esa tienda")
    if p.issuer.environment == OFF:
        raise bad(f"{p.issuer.name} no tiene activada la emisión electrónica")
    return p


def issue(db: Session, sale: Sale, lines: list[SaleDetail], point: EDocPoint, kind: str, user: Employee) -> EDoc:
    """Crea y firma el comprobante dentro de la transacción de quien llama (que hace el commit)."""
    env = point.issuer.environment
    items, totals = svc.compute([(ln.product.code or "", ln.description or ln.product.name, ln.quantity or 1, Decimal(ln.price or 0)) for ln in lines],
                                point.igv_mode)
    doc_type, doc = _client(kind, sale.cus_idn or "", sale.cus_name or "", sale.cus_address, totals.total)
    # El punto queda bloqueado hasta el commit: dos ventas a la vez no toman el mismo número
    db.execute(select(EDocPoint.id).where(EDocPoint.id == point.id).with_for_update())
    series, start = ((point.ticket_series, point.ticket_start) if kind == BOLETA else (point.invoice_series, point.invoice_start))
    last = db.scalar(select(func.max(EDoc.number)).where(EDoc.issuer_id == point.issuer_id, EDoc.environment == env, EDoc.kind == kind,
                                                        EDoc.series == series)) or 0
    number = max(last + 1, start if env == PROD else 1)
    if number > 99_999_999:
        raise bad(f"La serie {series} ya no tiene números disponibles")
    now = svc.now_pe()
    d = EDoc(issuer=point.issuer, point=point, store_id=sale.store_id, sale_id=sale.id, environment=env, kind=kind, series=series, number=number,
             issued_at=now, client_doc_type=doc_type, client_doc=doc, client_name=sale.cus_name.strip(),
             client_address=(sale.cus_address or "").strip() or None, igv_mode=point.igv_mode, taxable=totals.taxable, exempt=totals.exempt,
             igv=totals.igv, total=totals.total, items_json=json.dumps([asdict(i) for i in items], default=str, ensure_ascii=False),
             status=PENDING, attempts=0, add_by=user.fullname, add_time=now, digest="", xml="")
    _sign(d)
    db.add(d)
    db.flush()
    return d


def deliver(doc_id: int) -> None:
    """Envía un comprobante a SUNAT y guarda la respuesta. Se puede llamar desde varios procesos: solo uno lo toma."""
    with SessionLocal() as db:
        now = svc.now_pe()
        free = or_(EDoc.status == PENDING, and_(EDoc.status == SENDING, EDoc.sent_at < now - STUCK))
        taken = db.execute(update(EDoc).where(EDoc.id == doc_id, free).values(status=SENDING, sent_at=now, attempts=EDoc.attempts + 1)
                           .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if not taken:
            return
        d = db.scalar(select(EDoc).where(EDoc.id == doc_id).options(joinedload(EDoc.issuer)))
        args = dict(ruc=d.issuer.ruc, kind=d.kind, series=d.series, number=d.number, environment=d.environment,
                    xml=d.xml.encode("utf-8"), digest=d.digest)
        sale_id, label, prod = d.sale_id, f"{KIND_LABEL[d.kind]} {d.label}", d.environment == PROD
        db.commit()  # suelta la conexión mientras SUNAT responde
        try:
            r = svc.send_bill(**args, cred=svc.credentials(args["ruc"], args["environment"]))
        except svc.EDocError as e:
            r = svc.Result(PENDING, None, str(e))
        except Exception:  # noqa: BLE001 — que nunca quede a medias
            log.exception("Error al enviar el comprobante %s", doc_id)
            r = svc.Result(PENDING, None, "Error interno al enviarlo. Se vuelve a intentar.")
        db.execute(update(EDoc).where(EDoc.id == doc_id).values(
            status=r.status, sunat_code=r.code, sunat_message=r.message[:4000], **({"cdr": r.cdr.decode("utf-8", "replace")} if r.cdr else {})))
        db.commit()
    realtime.invalidate(["edocs", "sale", "sales"])
    if prod and r.status in (REJECTED, ERROR):
        realtime.notify("SUNAT no aceptó un comprobante", f"{label}: {r.message[:160]}", screens=[UI["comprobantes"]],
                        link=f"/emision/comprobantes?venta={sale_id}", tone="warn")


async def retry_loop() -> None:
    """Reintenta los comprobantes de producción que SUNAT todavía no respondió."""
    def pending() -> list[int]:
        if not tables_ready():
            return []
        with SessionLocal() as db:
            old = svc.now_pe() - STUCK
            return list(db.scalars(select(EDoc.id).where(EDoc.environment == PROD, EDoc.status.in_([PENDING, SENDING]),
                                                         or_(EDoc.sent_at.is_(None), EDoc.sent_at < old), EDoc.add_time < old)
                                   .order_by(EDoc.id).limit(50)))
    while True:
        await asyncio.sleep(RETRY_SECONDS)
        try:
            for i in await asyncio.to_thread(pending):
                await asyncio.to_thread(deliver, i)
        except Exception:  # noqa: BLE001
            log.exception("No se pudieron reintentar los comprobantes pendientes")


class EmitIn(BaseModel):
    sale_id: int
    point_id: int


@router.post("/emit", response_model=ApiResponse[EDocOut], status_code=201)
def emit(body: EmitIn, tasks: BackgroundTasks, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
         scope: int | None = Depends(store_scope)):
    """Desde el detalle de una venta o contrato: comprobante de prueba (BETA), boleta de un contrato, o uno nuevo si el anterior fue rechazado."""
    _need_tables()
    # La venta queda bloqueada hasta el commit: dos clics (o dos personas) no emiten dos comprobantes
    sale = db.scalar(select(Sale).where(Sale.id == body.sale_id, Sale.deleted.is_(False)).with_for_update(of=Sale)
                     .options(selectinload(Sale.lines).selectinload(SaleDetail.product)))
    if sale is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Venta no encontrada")
    check_store(sale.store_id, scope, "venta")
    kind = FACTURA if sale.voucher_type == "I" else BOLETA
    if not user_perms(db, user.id).allows((UI["factura" if kind == FACTURA else "boleta"],), "add"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Tu rol no tiene permiso para emitir {'facturas' if kind == FACTURA else 'boletas'}.")
    point = get_point(db, body.point_id, sale.store_id)
    if point.issuer.environment == PROD:
        done = db.scalar(select(EDoc).where(EDoc.sale_id == sale.id, EDoc.environment == PROD, EDoc.status != REJECTED).limit(1))
        if done:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Esta venta ya tiene el comprobante {done.label} ({done.status.lower()})")
        if sale.voucher_type != "C" and sale.voucher_num is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Esta venta ya tiene un comprobante físico; no se emite otro por la misma venta")
    lines = [ln for ln in sale.lines if ln.credit_id is None and Decimal(ln.price or 0) > 0 and (ln.quantity or 0) > 0]
    if not lines:
        raise bad("No hay productos para el comprobante: solo tiene deuda refinanciada")
    d = issue(db, sale, lines, point, kind, user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Otra persona emitió un comprobante al mismo tiempo. Vuelve a intentarlo.") from None
    tasks.add_task(deliver, d.id)
    return ApiResponse(data=_full(db, d))


# ---------------------------------------------------------------- Consulta
def _get(db: Session, doc_id: int, scope: int | None) -> EDoc:
    _need_tables()
    d = db.scalar(select(EDoc).where(EDoc.id == doc_id).options(joinedload(EDoc.issuer), joinedload(EDoc.point)))
    if d is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comprobante no encontrado")
    check_store(d.store_id, scope, "comprobante")
    return d


@router.get("", response_model=ApiList[EDocRow])
def list_edocs(q: str | None = None, state: str | None = Query(None, max_length=16), kind: Literal["01", "03"] | None = None,
               environment: Literal["BETA", "PRODUCCION"] | None = None, issuer_id: int | None = None, sale_id: int | None = None,
               date_from: date | None = None, date_to: date | None = None, page: int = Query(1, ge=1), take: int = Query(25, ge=1, le=250),
               db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    if not tables_ready():
        return ApiList(data=[], total=0)
    conds = []
    if q and q.strip():
        term = q.strip()
        series, _, num = term.upper().rpartition("-")
        opts = [EDoc.client_name.ilike(f"%{term}%"), EDoc.client_doc.like(f"%{term}%")]
        if num.isdigit() and len(num) < 9:
            opts.append(and_(EDoc.number == int(num), EDoc.series == series) if series else EDoc.number == int(num))
        conds.append(or_(*opts))
    for col, val in ((EDoc.status, state), (EDoc.kind, kind), (EDoc.environment, environment), (EDoc.issuer_id, issuer_id),
                     (EDoc.sale_id, sale_id), (EDoc.store_id, scope)):
        if val is not None:
            conds.append(col == val)
    if date_from:
        conds.append(EDoc.issued_at >= datetime.combine(date_from, time.min))
    if date_to:
        conds.append(EDoc.issued_at < datetime.combine(date_to + timedelta(days=1), time.min))
    total = db.scalar(select(func.count()).select_from(EDoc).where(*conds)) or 0
    rows = db.execute(select(EDoc, Store.name).outerjoin(Store, Store.id == EDoc.store_id).where(*conds).options(joinedload(EDoc.issuer))
                      .order_by(EDoc.id.desc()).offset((page - 1) * take).limit(take)).all()
    return ApiList(data=[EDocRow(**_row(d, s)) for d, s in rows], total=total)


@router.get("/points", response_model=ApiList[PointOut])
def usable_points(store_id: int, db: Session = Depends(get_db)):
    """Con qué puede emitir una tienda (para los formularios de venta)."""
    if not tables_ready():
        return ApiList(data=[], total=0)
    name = _store_name(db, store_id) or ""
    rows = db.scalars(select(EDocPoint).join(EDocPoint.issuer).where(EDocPoint.store_id == store_id, EDocPoint.active.is_(True), EDocIssuer.environment != OFF)
                      .options(joinedload(EDocPoint.issuer)).order_by(EDocPoint.id)).all()
    return ApiList(data=[_point_out(p, name) for p in rows], total=len(rows))


# ---------------------------------------------------------------- Configuración
@router.get("/config", response_model=ApiResponse[ConfigOut])
def config(db: Session = Depends(get_db)):
    if not tables_ready():
        return ApiResponse(data=ConfigOut(ready=False))
    done = dict(db.execute(select(EDoc.issuer_id, func.count()).where(EDoc.environment == PROD, EDoc.status.in_([svc.ACCEPTED, svc.OBSERVED]))
                           .group_by(EDoc.issuer_id)).all())
    issuers = []
    for i in db.scalars(select(EDocIssuer).order_by(EDocIssuer.id)):
        c = svc.certificate_status(i.ruc)
        issuers.append(IssuerOut(id=i.id, ruc=i.ruc, name=i.name, trade_name=i.trade_name, address=i.address, environment=i.environment,
                                 certificate_ready=c["ready"], certificate_message=c["message"], certificate_expires=c["expires"], accepted=done.get(i.id, 0)))
    points = db.execute(select(EDocPoint, Store.name).outerjoin(Store, Store.id == EDocPoint.store_id).options(joinedload(EDocPoint.issuer))
                        .order_by(EDocPoint.issuer_id, EDocPoint.ticket_series)).all()
    L = StoreEstablishmentLink
    est = db.execute(select(L.registration_number, L.establishment_number, L.establishment_name, L.establishment_address)
                     .where(L.terminated_at.is_(None)).distinct().order_by(L.registration_number, L.establishment_number)).all()
    return ApiResponse(data=ConfigOut(ready=True, issuers=issuers, points=[_point_out(p, s or "—") for p, s in points],
                                      establishments=[EstablishmentOut(ruc=r or "", code=c or "", name=n or "", address=a or "") for r, c, n, a in est]))


class IssuerIn(BaseModel):
    ruc: str | None = None  # solo al crear
    name: str = Field(min_length=1, max_length=255)
    trade_name: str | None = Field(None, max_length=255)
    address: str | None = Field(None, max_length=255)
    environment: Literal["OFF", "BETA", "PRODUCCION"] = OFF


def _save_issuer(db: Session, i: EDocIssuer, body: IssuerIn, user: Employee) -> None:
    if body.environment == PROD:
        if not (body.address or "").strip():
            raise bad("Falta el domicilio fiscal de la empresa")
        c = svc.certificate_status(i.ruc)
        if not c["ready"]:
            raise bad(f"Todavía no se puede emitir en producción. {c['message']}")
    i.name, i.trade_name, i.address = body.name.strip().upper(), (body.trade_name or "").strip() or None, (body.address or "").strip() or None
    i.environment, i.upd_by, i.upd_time = body.environment, user.fullname, svc.now_pe()


@router.post("/issuers", response_model=ApiResponse[ConfigOut], status_code=201)
def add_issuer(body: IssuerIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    _need_tables()
    ruc = (body.ruc or "").strip()
    if not svc.valid_ruc(ruc):
        raise bad("El RUC no es válido: revisa los 11 dígitos")
    if db.scalar(select(EDocIssuer.id).where(EDocIssuer.ruc == ruc)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Esa empresa ya está registrada")
    i = EDocIssuer(ruc=ruc)
    _save_issuer(db, i, body, user)
    db.add(i)
    db.commit()
    return config(db)


@router.put("/issuers/{issuer_id}", response_model=ApiResponse[ConfigOut])
def edit_issuer(issuer_id: int, body: IssuerIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    _need_tables()
    i = db.get(EDocIssuer, issuer_id)
    if i is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Empresa no encontrada")
    _save_issuer(db, i, body, user)
    db.commit()
    return config(db)


class PointIn(BaseModel):
    issuer_id: int
    store_id: int
    establishment_code: str = Field("0000", pattern=r"^\d{4}$")
    address: str = Field(min_length=3, max_length=255)
    ubigeo: str | None = Field(None, pattern=r"^\d{6}$")
    igv_mode: Literal["GRAVADO", "EXONERADO"]
    ticket_series: str = Field(pattern=r"^B[A-Z0-9]{3}$")
    ticket_start: int = Field(1, ge=1, le=99_999_999)
    invoice_series: str = Field(pattern=r"^F[A-Z0-9]{3}$")
    invoice_start: int = Field(1, ge=1, le=99_999_999)
    active: bool = True

    @field_validator("ticket_series", "invoice_series", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v


def _save_point(db: Session, p: EDocPoint, body: PointIn, user: Employee) -> None:
    if db.get(EDocIssuer, body.issuer_id) is None or db.get(Store, body.store_id) is None:
        raise bad("Elige la empresa y la tienda")
    if p.id and p.issuer_id != body.issuer_id and db.scalar(select(EDoc.id).where(EDoc.point_id == p.id).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Este punto ya emitió comprobantes: crea otro para la otra empresa")
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    p.address = body.address.strip()
    p.upd_by, p.upd_time = user.fullname, svc.now_pe()
    db.add(p)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Esa empresa ya usa una de esas series en otro punto de emisión") from None


@router.post("/points", response_model=ApiResponse[ConfigOut], status_code=201)
def add_point(body: PointIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    _need_tables()
    _save_point(db, EDocPoint(), body, user)
    return config(db)


@router.put("/points/{point_id}", response_model=ApiResponse[ConfigOut])
def edit_point(point_id: int, body: PointIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    _need_tables()
    p = db.get(EDocPoint, point_id)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Punto de emisión no encontrado")
    _save_point(db, p, body, user)
    return config(db)


# ---------------------------------------------------------------- Un comprobante (después de las rutas fijas)
@router.get("/{doc_id}", response_model=ApiResponse[EDocOut])
def get_edoc(doc_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    return ApiResponse(data=_full(db, _get(db, doc_id, scope)))


@router.get("/{doc_id}/file.xml")
def download_xml(doc_id: int, cdr: bool = False, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """El XML firmado o, con ``cdr``, la constancia de SUNAT."""
    d = _get(db, doc_id, scope)
    text = d.cdr if cdr else d.xml
    if not text:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SUNAT todavía no devolvió la constancia")
    name = f"{'R-' if cdr else ''}{d.issuer.ruc}-{d.kind}-{d.series}-{d.number}.xml"
    return Response(text.encode("utf-8"), media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="{name}"'})


class SendIn(BaseModel):
    """Correcciones del cliente, solo si SUNAT devolvió un error."""

    client_doc: str | None = Field(None, max_length=11)
    client_name: str | None = Field(None, max_length=255)
    client_address: str | None = Field(None, max_length=255)


@router.post("/{doc_id}/send", response_model=ApiResponse[EDocOut])
def send(doc_id: int, body: SendIn, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    d = _get(db, doc_id, scope)
    if d.status == ERROR:  # no llegó a registrarse en SUNAT: se rehace con los datos y el certificado actuales
        if body.client_name is not None:
            d.client_doc_type, d.client_doc = _client(d.kind, body.client_doc or "", body.client_name, body.client_address, d.total)
            d.client_name, d.client_address = body.client_name.strip().upper(), (body.client_address or "").strip().upper() or None
        d.issued_at = svc.now_pe()
        _sign(d)
        d.status = PENDING
        db.commit()
    elif d.status not in (PENDING, SENDING):
        raise HTTPException(status.HTTP_409_CONFLICT, f"El comprobante {d.label} ya tiene respuesta de SUNAT")
    deliver(doc_id)
    db.expire_all()
    return ApiResponse(data=_full(db, _get(db, doc_id, scope)))
