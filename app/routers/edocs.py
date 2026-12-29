"""Emisión electrónica: configuración, emisión de boletas y facturas, envío a SUNAT y consulta de comprobantes.

- Cada empresa emite solo lo que salió de sus almacenes (services/origin.py): una venta con productos de dos empresas da dos
  comprobantes, cada uno con su serie.
- Con las empresas en PRODUCCIÓN, la venta se registra con ``electronic`` y los comprobantes salen en la misma operación: la serie
  y el número los pone el sistema (la venta queda sin número de talonario). El envío va después de guardar: si SUNAT no
  responde, la venta queda registrada y el comprobante se reintenta solo cada 10 minutos.
- En BETA no cambia el registro de ventas; desde el detalle de una venta se emiten comprobantes de prueba.
- De un contrato se emite una boleta por sus productos; la deuda refinanciada no entra (ya tuvo su comprobante).
- Una nota de crédito o débito modifica una boleta o factura que SUNAT ya aceptó (services/edoc_notes.py), o una importada de Unify; no cambia la venta.
- Uno emitido por error se da de baja dentro de los 7 días (services/edoc_voids.py).
"""

import asyncio
import json
import logging
import time as clock
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Annotated, Literal

import segno
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, delete, func, inspect, literal, or_, select, union_all, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app import audit
from app.database import SessionLocal, engine, get_db
from app.models import EDoc, EDocExternal, EDocExternalLine, EDocInstallment, EDocIssuer, EDocNote, EDocPoint, EDocVoid, EDocWarehouse, Employee, InvUnit, InvUnitIdentifier, OrgLocation, Product, Sale, SaleDetail, Store, StoreEstablishmentLink, UnitTrackingTemplateLine
from app.permissions import UI, user_perms
from app.realtime import realtime
from app.routers import edocs_external
from app.schemas import ApiList, ApiResponse, InstallmentIn
from app.security import get_current_user
from app.services import edocs as svc
from app.services import edoc_notes, edoc_voids, emission, origin, sale_terms, unify_match
from app.services.edocs import BETA, BOLETA, ERROR, FACTURA, KIND_LABEL, OFF, PENDING, PROD, REJECTED, SENDING
from app.store_scope import check_store, store_scope

log = logging.getLogger("gnsis.edocs")
router = APIRouter(prefix="/edocs", tags=["emisión electrónica"], dependencies=[Depends(get_current_user)])
STUCK = timedelta(minutes=3)  # un envío que quedó «ENVIANDO» (se reinició el servidor) se puede volver a tomar
RETRY_SECONDS = 600
VOID_WAIT, VOID_TRIES = 3, 6  # al pedir una baja se consulta su ticket unas cuantas veces; después sigue el reintento

_ready = False


def tables_ready() -> bool:
    """En MySQL las tablas las crea una persona: mientras no existan, el resto del sistema funciona igual."""
    global _ready
    if not _ready:
        _ready = missing_sql() is None
    return _ready


def missing_sql() -> str | None:
    """El archivo que falta ejecutar en MySQL, si falta alguno."""
    tables = inspect(engine)
    for table, name in (("edoc", "2026-12-28_emision_electronica.sql"), ("edoc_warehouse", "2026-12-28_empresa_por_almacen.sql")):
        if not tables.has_table(table):
            return name
    return None


def _need_tables() -> None:
    if not tables_ready():
        raise HTTPException(status.HTTP_409_CONFLICT, f"Falta ejecutar sql/{missing_sql()} en la base de datos.")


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
    logo: str | None  # data:image/png;base64,…


class EstablishmentOut(BaseModel):
    ruc: str
    code: str
    name: str
    address: str


class WarehouseOut(BaseModel):
    location_id: int
    name: str
    issuer_id: int | None


class ConfigOut(BaseModel):
    ready: bool
    missing: str | None = None  # archivo SQL por ejecutar
    warehouses: list[WarehouseOut] = []
    issuers: list[IssuerOut] = []
    points: list[PointOut] = []
    establishments: list[EstablishmentOut] = []


class EDocRow(BaseModel):
    source: Literal["SISTEMA", "UNIFY"] = "SISTEMA"  # UNIFY: importado, solo de consulta
    id: int
    kind: str
    label: str
    environment: str
    issued_at: datetime
    issuer_name: str
    issuer_ruc: str
    store_name: str
    sale_id: int | None
    client_doc: str
    client_name: str
    total: Decimal
    status: str | None  # Unify no lo informa
    sunat_code: str | None
    sunat_message: str | None
    attempts: int
    add_by: str | None
    voided_by: str | None = None  # nota de crédito que lo anuló
    void_status: str | None = None  # el estado de su baja ante SUNAT, si se pidió


class NoteOf(BaseModel):
    """De una nota: qué modifica y por qué."""

    ref_id: int
    ref_external: bool
    ref_kind: str
    ref_label: str
    ref_date: datetime
    code: str
    code_label: str
    reason: str


class VoidOut(BaseModel):
    """La baja de un comprobante."""

    label: str
    name: str
    reason: str
    status: str
    sunat_code: str | None
    sunat_message: str | None
    has_cdr: bool
    add_by: str | None
    add_time: datetime


class ItemOut(BaseModel):
    code: str
    description: str
    quantity: int
    price: Decimal
    total: Decimal
    left: int = 0  # cantidad que todavía se puede acreditar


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
    logo: str | None
    has_cdr: bool
    note: NoteOf | None = None
    notes: list[edoc_notes.NoteRow] = []
    reasons: list[edoc_notes.ReasonOut] = []  # motivos de las notas que se pueden emitir ahora; vacío si no se puede
    credit_left: Decimal = Decimal(0)
    installments: list[sale_terms.TermOut] = []  # factura al crédito: sus cuotas; vacío, al contado
    void: VoidOut | None = None
    void_until: date | None = None  # hasta cuándo se puede dar de baja
    void_block: str | None = None  # por qué no se puede; None si se puede


class PartOut(BaseModel):
    """Una cantidad de una línea y la empresa que la emite."""

    line: int  # al registrar, la posición de la línea; en una venta ya guardada, su id
    description: str
    quantity: int
    price: Decimal | None = None
    issuer_id: int | None
    state: str  # OK | ELEGIR (salió de almacenes de varias empresas) | SIN_EMPRESA (falta asignar el almacén)
    options: list[int]
    warehouses: list[str]
    issued: str | None = None  # comprobante válido que ya la incluye


class CompanyOut(BaseModel):
    id: int
    name: str
    environment: str
    point: PointOut | None  # con qué emite en esa tienda


class SplitOut(BaseModel):
    parts: list[PartOut]
    companies: list[CompanyOut]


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
    rows = json.loads(d.items_json)
    extra: dict = {}
    qty_left = [0] * len(rows)
    if d.kind in (BOLETA, FACTURA):
        ref = edoc_notes.own_ref(db, d)
        qty_left = edoc_notes.left(ref)[1]
        extra = dict(edoc_notes.summary(ref, d.status in edoc_notes.VALID))
    elif edoc_notes.ready() and (n := db.get(EDocNote, d.id)):
        ref = _note_source(db, n)
        extra["note"] = NoteOf(ref_id=ref.id, ref_external=ref.external, ref_kind=ref.kind, ref_label=ref.label, ref_date=ref.issued, code=n.code,
                               code_label=edoc_notes.REASONS[d.kind][n.code].label, reason=n.reason)
    if d.status in edoc_notes.VALID and edoc_voids.ready():
        v = edoc_voids.of_docs(db, [d.id]).get(d.id)
        extra |= {"void_until": edoc_voids.deadline(d), "void_block": _void_block(db, d, v)}
        if v:
            extra |= {"void_status": v.status, "void": VoidOut(name=edoc_voids.NAMES[v.kind], has_cdr=bool(v.cdr), **{k: getattr(v, k) for k in (
                "label", "reason", "status", "sunat_code", "sunat_message", "add_by", "add_time")})}
            if v.status not in edoc_voids.FAILED:
                extra["reasons"] = []
    return EDocOut(**_row(d, _store_name(db, d.store_id)), **extra, trade_name=d.issuer.trade_name, fiscal_address=d.issuer.address, address=d.point.address,
                   client_doc_type=d.client_doc_type, client_address=d.client_address, igv_mode=d.igv_mode, taxable=d.taxable, exempt=d.exempt,
                   igv=d.igv, installments=[sale_terms.TermOut(num=t.num, date=t.date, amount=t.amount) for t in (sale_terms.of_doc(db, d.id) if d.kind == FACTURA else [])],
                   items=[ItemOut(left=left, **{k: i[k] for k in ItemOut.model_fields if k != "left"}) for i, left in zip(rows, qty_left)],
                   in_words=svc.in_words(d.total), digest=d.digest, qr_svg=svg, logo=svc.logo(d.issuer.ruc), has_cdr=bool(d.cdr))


# ---------------------------------------------------------------- Emisión
def _terms(rows: list[InstallmentIn], total: Decimal, day: date) -> None:
    try:
        sale_terms.check(rows, total, day)
    except sale_terms.TermsError as e:
        raise bad(str(e)) from None


def _sign(d: EDoc, note: SimpleNamespace | None = None, terms=()) -> None:
    """``note``: solo en las notas; qué comprobante modifican y por qué. ``terms``: las cuotas de una factura al crédito."""
    items = [svc.Item(code=i["code"], description=i["description"], quantity=i["quantity"],
                      **{k: Decimal(i[k]) for k in ("price", "total", "base", "igv")}) for i in json.loads(d.items_json)]
    view = SimpleNamespace(**{k: getattr(d, k) for k in ("issuer", "point", "kind", "series", "number", "issued_at", "client_doc_type", "client_doc",
                                                         "client_name", "client_address", "igv_mode", "taxable", "exempt", "igv", "total")}, items=items, note=note, terms=terms)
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


def get_point(db: Session, issuer_id: int, store_id: int) -> EDocPoint:
    """Con qué punto emite esa empresa en esa tienda."""
    i = db.get(EDocIssuer, issuer_id)
    if i is None:
        raise bad("Empresa no válida")
    if i.environment == OFF:
        raise bad(f"{i.name} no tiene activada la emisión electrónica")
    p = db.scalar(select(EDocPoint).where(EDocPoint.issuer_id == issuer_id, EDocPoint.store_id == store_id, EDocPoint.active.is_(True))
                  .options(joinedload(EDocPoint.issuer)).order_by(EDocPoint.id).limit(1))
    if p is None:
        raise bad(f"{i.name} no tiene punto de emisión en {_store_name(db, store_id)}")
    return p


def store_location(db: Session, store_id: int) -> int:
    return db.scalar(select(OrgLocation.id).where(OrgLocation.store_id == store_id, OrgLocation.deleted_at.is_(None))
                     .order_by(OrgLocation.is_active.desc(), OrgLocation.id).limit(1)) or 0


def by_issuer(parts: list[origin.Part], names: dict[int, str]) -> dict[int, list[origin.Part]]:
    """Las partes de cada empresa. Si a alguna le falta la empresa, no se emite nada."""
    out: dict[int, list[origin.Part]] = {}
    for p in parts:
        if p.state == origin.UNASSIGNED:
            raise bad(f"«{names[p.key]}» salió de {' y '.join(p.warehouses)}, que no tiene empresa asignada. Asígnala en Configuración de emisión.")
        if p.issuer_id is None:
            raise bad(f"«{names[p.key]}»: elige qué empresa lo emite")
        out.setdefault(p.issuer_id, []).append(p)
    return out


def describe(db: Session, lines: list[tuple[SaleDetail, list[int]]]) -> list[str]:
    """Descripción de cada línea con la serie, IMEI o VIN de sus equipos: es lo que sale en el comprobante."""
    ids = [u for _, units in lines for u in units]
    found: dict[int, list[str]] = {}
    if ids:
        I, T = InvUnitIdentifier, UnitTrackingTemplateLine
        for u, label, value in db.execute(select(I.unit_id, T.field_label, I.value).join(T, T.id == I.template_line_id).where(I.unit_id.in_(ids)).order_by(I.id)):
            if (value or "").strip():
                found.setdefault(u, []).append(f"{label}: {value.strip()}")
    return [" - ".join(filter(None, [ln.description or ln.product.name, "; ".join(" / ".join(found[u]) for u in units if u in found)])) for ln, units in lines]


def _next_number(db: Session, point: EDocPoint, env: str, kind: str, series: str, start: int = 1) -> int:
    """El punto queda bloqueado hasta el commit: dos ventas a la vez no toman el mismo número."""
    db.execute(select(EDocPoint.id).where(EDocPoint.id == point.id).with_for_update())
    last = db.scalar(select(func.max(EDoc.number)).where(EDoc.issuer_id == point.issuer_id, EDoc.environment == env, EDoc.kind == kind,
                                                        EDoc.series == series)) or 0
    number = max(last + 1, start if env == PROD else 1)
    if number > 99_999_999:
        raise bad(f"La serie {series} ya no tiene números disponibles")
    return number


def issue(db: Session, sale: Sale, lines: list[tuple[SaleDetail, int, list[int]]], point: EDocPoint, kind: str, user: Employee,
          client: tuple[str, str, str] | None = None, texts: dict[int, str] | None = None,
          prices: dict[int, Decimal] | None = None, terms: list[InstallmentIn] = ()) -> EDoc:
    """Crea y firma el comprobante dentro de la transacción de quien llama (que hace el commit). ``lines``: (línea, cantidad, equipos).
    Correcciones solo para el comprobante: ``client`` (documento, nombre, dirección) ``texts`` (línea → descripción) y ``prices`` (línea → precio).
    ``terms``: las cuotas, si es una factura al crédito."""
    env = point.issuer.environment
    names = describe(db, [(ln, units) for ln, _, units in lines])
    items, totals = svc.compute([(ln.product.code or "", (texts or {}).get(ln.id) or name, qty, (prices or {}).get(ln.id, Decimal(ln.price or 0))) for (ln, qty, _), name in zip(lines, names)],
                                point.igv_mode)
    rows = [{**asdict(i), "line_id": ln.id} for i, (ln, _, _u) in zip(items, lines)]
    if prices:  # para el control de emisión: cuánto de la venta cubre, aunque el comprobante diga otro monto
        rows[0]["covers"] = float(sum(Decimal(ln.price or 0) * qty for ln, qty, _ in lines))
    doc, name, address = client or (sale.cus_idn or "", (sale.cus_name or "").strip(), (sale.cus_address or "").strip())
    doc_type, doc = _client(kind, doc, name, address, totals.total)
    series, start = ((point.ticket_series, point.ticket_start) if kind == BOLETA else (point.invoice_series, point.invoice_start))
    number = _next_number(db, point, env, kind, series, start)
    now = svc.now_pe()
    _terms(terms, totals.total, now.date())
    d = EDoc(issuer=point.issuer, point=point, store_id=sale.store_id, sale_id=sale.id, environment=env, kind=kind, series=series, number=number,
             issued_at=now, client_doc_type=doc_type, client_doc=doc, client_name=name,
             client_address=address or None, igv_mode=point.igv_mode, taxable=totals.taxable, exempt=totals.exempt,
             igv=totals.igv, total=totals.total, items_json=json.dumps(rows, default=str, ensure_ascii=False),
             status=PENDING, attempts=0, add_by=user.fullname, add_time=now, digest="", xml="")
    _sign(d, terms=terms)
    db.add(d)
    db.flush()
    db.add_all(EDocInstallment(edoc_id=d.id, num=n, date=r.date, amount=r.amount) for n, r in enumerate(terms, 1))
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
    realtime.invalidate(["edocs", "sale", "sales", "credits", "credit"])
    if prod and r.status in (REJECTED, ERROR):
        realtime.notify("SUNAT no aceptó un comprobante", f"{label}: {r.message[:160]}", screens=[UI["comprobantes"]],
                        link=f"/emision/comprobantes{f'?venta={sale_id}' if sale_id else ''}", tone="warn")


def process_void(void_id: int, tries: int = 1) -> None:
    """Envía una baja a SUNAT o, si ya hay ticket, pregunta cómo terminó. Se puede llamar desde varios procesos."""
    V, now = EDocVoid, svc.now_pe()
    with SessionLocal() as db:
        db.execute(update(V).where(V.id == void_id, V.status == SENDING, V.sent_at < now - STUCK).values(status=PENDING))
        taken = db.execute(update(V).where(V.id == void_id, V.status == PENDING).values(status=SENDING, sent_at=now).execution_options(synchronize_session=False)).rowcount
        db.commit()
        v = db.scalar(select(V).where(V.id == void_id).options(joinedload(V.issuer)))
        if v is None or not taken and v.status != edoc_voids.WAITING:
            return
        ruc, env, label, ticket, xml, edoc_id = v.issuer.ruc, v.environment, v.label, v.ticket, v.xml.encode("utf-8"), v.edoc_id
        db.commit()  # suelta la conexión mientras SUNAT responde

        def save(**values) -> None:
            db.execute(update(V).where(V.id == void_id, V.status == (SENDING if taken else edoc_voids.WAITING)).values(**values).execution_options(synchronize_session=False))
            db.commit()
            realtime.invalidate(["edocs", "sale", "sales", "credits", "credit"])
        r = None
        try:
            cred = svc.credentials(ruc, env)
            if taken:
                ticket, r = svc.send_summary(name=f"{ruc}-{label}", environment=env, xml=xml, cred=cred)
                if r is None:
                    save(status=edoc_voids.WAITING, ticket=ticket, sunat_code=None, sunat_message="Lo recibió y lo está procesando.")
                    taken = 0
            if r is None:
                for n in range(tries):
                    clock.sleep(VOID_WAIT if tries > 1 else 0)  # SUNAT suele tardar unos segundos
                    r = svc.ticket_status(ticket=ticket, environment=env, cred=cred)
                    if r.status != PENDING:
                        break
        except svc.EDocError as e:
            r = svc.Result(PENDING, None, str(e))
        except Exception:  # noqa: BLE001 — que nunca quede a medias
            log.exception("Error al enviar la baja %s", void_id)
            r = svc.Result(PENDING, None, "Error interno al enviarla. Se vuelve a intentar.")
        state = {svc.OBSERVED: svc.ACCEPTED, PENDING: PENDING if taken else edoc_voids.WAITING}.get(r.status, r.status)
        save(status=state, sunat_code=r.code, sunat_message=r.message[:4000], **({"cdr": r.cdr.decode("utf-8", "replace")} if r.cdr else {}))
        if env == PROD and state in edoc_voids.FAILED:
            d = db.get(EDoc, edoc_id)
            realtime.notify("SUNAT no aceptó una baja", f"{KIND_LABEL[d.kind]} {d.label}: {r.message[:160]}", screens=[UI["comprobantes"]], link="/emision/comprobantes", tone="warn")


def pending_voids() -> list[int]:
    if not edoc_voids.ready():
        return []
    with SessionLocal() as db:
        return list(db.scalars(select(EDocVoid.id).where(EDocVoid.environment == PROD, EDocVoid.status.in_([PENDING, SENDING, edoc_voids.WAITING]),
                                                         EDocVoid.add_time < svc.now_pe() - STUCK).order_by(EDocVoid.id).limit(50)))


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
            for i in await asyncio.to_thread(pending_voids):
                await asyncio.to_thread(process_void, i)
        except Exception:  # noqa: BLE001
            log.exception("No se pudieron reintentar los comprobantes pendientes")


def sale_split(db: Session, sale: Sale, chosen: dict[int, int] | None = None) -> tuple[list[origin.Part], dict[int, SaleDetail]]:
    """Las líneas con comprobante de una venta guardada, repartidas por empresa. La deuda refinanciada no entra."""
    lines = {ln.id: ln for ln in sale.lines if ln.credit_id is None and Decimal(ln.price or 0) > 0 and (ln.quantity or 0) > 0}
    units: dict[int, list[int]] = {}
    if lines:
        for u, line in db.execute(select(InvUnit.id, InvUnit.sales_order_line_id).where(InvUnit.sales_order_line_id.in_(lines))):
            units.setdefault(line, []).append(u)
    parts = origin.split(db, store_location(db, sale.store_id),
                         [origin.Line(i, ln.product_id, ln.quantity, units.get(i, [])[:ln.quantity]) for i, ln in lines.items()], chosen, until=sale.date)
    return parts, lines


def _issued(db: Session, sale_id: int) -> list[tuple[EDoc, dict[int, int]]]:
    """Boletas y facturas reales de la venta, ni rechazadas ni anuladas, con la cantidad que lleva cada línea."""
    out = []
    for d in db.scalars(select(EDoc).where(EDoc.sale_id == sale_id, *emission.real()).order_by(EDoc.id)):
        qty: dict[int, int] = {}
        for i in json.loads(d.items_json):
            qty[i["line_id"]] = qty.get(i["line_id"], 0) + i["quantity"]
        out.append((d, qty))
    for x, qty in unify_match.of_sale(db, sale_id):  # ya salieron en Unify: no se emiten otra vez, sea cual sea la empresa
        out.append((SimpleNamespace(label=x.label, status="emitido en Unify", issuer_id=x.issuer_id, external=True), qty))
    return out


def _companies(db: Session, store_id: int) -> list[CompanyOut]:
    store = _store_name(db, store_id) or ""
    points: dict[int, EDocPoint] = {}
    for p in db.scalars(select(EDocPoint).where(EDocPoint.store_id == store_id, EDocPoint.active.is_(True)).options(joinedload(EDocPoint.issuer))
                        .order_by(EDocPoint.id)):
        points.setdefault(p.issuer_id, p)
    return [CompanyOut(id=i.id, name=i.name, environment=i.environment, point=_point_out(points[i.id], store) if i.id in points else None)
            for i in db.scalars(select(EDocIssuer).order_by(EDocIssuer.id))]


def _get_sale(db: Session, sale_id: int, scope: int | None, lock: bool = False) -> Sale:
    stmt = select(Sale).where(Sale.id == sale_id, Sale.deleted.is_(False)).options(selectinload(Sale.lines).selectinload(SaleDetail.product))
    sale = db.scalar(stmt.with_for_update(of=Sale) if lock else stmt)
    if sale is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Venta no encontrada")
    check_store(sale.store_id, scope, "venta")
    return sale


@router.get("/split", response_model=ApiResponse[SplitOut])
def split_draft(store_id: int, line: list[str] = Query([], max_length=200, description="producto:cantidad:equipo.equipo"),
                db: Session = Depends(get_db)):
    """Al registrar una venta: qué empresa emite cada producto elegido."""
    if not tables_ready():
        return ApiResponse(data=SplitOut(parts=[], companies=[]))
    lines = []
    for n, text in enumerate(line):
        try:
            p, qty, units = text.split(":")
            lines.append(origin.Line(n, int(p), int(qty), [int(u) for u in units.split(".") if u][:int(qty)]))
        except ValueError:
            raise bad("Línea no válida") from None
    names = dict(db.execute(select(Product.id, Product.name).where(Product.id.in_({ln.product_id for ln in lines}))).all()) if lines else {}
    parts = origin.split(db, store_location(db, store_id), [ln for ln in lines if ln.quantity > 0]) if lines else []
    return ApiResponse(data=SplitOut(companies=_companies(db, store_id), parts=[
        PartOut(line=p.key, description=names.get(lines[p.key].product_id, ""), **{k: getattr(p, k) for k in ("quantity", "issuer_id", "state", "options", "warehouses")})
        for p in parts]))


@router.get("/sale/{sale_id}/split", response_model=ApiResponse[SplitOut])
def split_sale(sale_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """En el detalle de una venta o contrato: qué empresa emite cada producto y cuáles ya tienen comprobante."""
    if not tables_ready():
        return ApiResponse(data=SplitOut(parts=[], companies=[]))
    sale = _get_sale(db, sale_id, scope)
    parts, lines = sale_split(db, sale)
    done = _issued(db, sale_id)
    out = []
    for p, name in zip(parts, describe(db, [(lines[p.key], p.units) for p in parts])):
        ln = lines[p.key]
        # Una línea sin origen seguro ya emitida: la empresa es la de su comprobante
        docs = [d for d, qty in done if p.key in qty and (d.issuer_id == p.issuer_id or p.issuer_id is None or getattr(d, "external", False))]
        out.append(PartOut(line=p.key, description=name, price=ln.price, quantity=p.quantity, state=p.state, options=p.options,
                           warehouses=p.warehouses, issuer_id=docs[-1].issuer_id if docs else p.issuer_id, issued=docs[-1].label if docs else None))
    return ApiResponse(data=SplitOut(parts=out, companies=_companies(db, sale.store_id)))


def _one_line(s: str) -> str:
    return "".join(c for c in " ".join(s.split()) if c.isprintable())


class EmitIn(BaseModel):
    sale_id: int
    issuer_id: int
    chosen: dict[int, int] = {}  # línea → empresa, para las que salieron de almacenes de varias
    # Correcciones que van solo al comprobante; la venta no cambia
    client_doc: str | None = Field(None, max_length=11)
    client_name: str | None = Field(None, min_length=1, max_length=255)
    client_address: str | None = Field(None, max_length=255)
    descriptions: dict[int, Annotated[str, Field(min_length=1, max_length=500)]] = {}
    prices: dict[int, Annotated[Decimal, Field(gt=0, le=999_999, decimal_places=2)]] = {}
    price_reason: str = Field("", max_length=200)  # obligatorio si algún precio cambia
    installments: list[InstallmentIn] = Field([], max_length=60)  # factura al crédito; vacío, al contado

    @field_validator("client_doc", "client_name", "client_address", mode="before")
    @classmethod
    def _tidy(cls, v):
        return _one_line(v).upper() if isinstance(v, str) else v

    @field_validator("descriptions", mode="before")
    @classmethod
    def _tidy_all(cls, v):
        return {k: _one_line(x) if isinstance(x, str) else x for k, x in v.items()} if isinstance(v, dict) else v


@router.post("/emit", response_model=ApiResponse[EDocOut], status_code=201)
def emit(body: EmitIn, tasks: BackgroundTasks, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
         scope: int | None = Depends(store_scope)):
    """Desde el detalle de una venta o contrato, el comprobante de una empresa por sus productos: de prueba (BETA), la boleta de un
    contrato, o uno nuevo si el anterior fue rechazado."""
    _need_tables()
    # La venta queda bloqueada hasta el commit: dos clics (o dos personas) no emiten dos comprobantes
    sale = _get_sale(db, body.sale_id, scope, lock=True)
    kind = FACTURA if sale.voucher_type == "I" else BOLETA
    if not user_perms(db, user.id).allows((UI["factura" if kind == FACTURA else "boleta"],), "add"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Tu rol no tiene permiso para emitir {'facturas' if kind == FACTURA else 'boletas'}.")
    point = get_point(db, body.issuer_id, sale.store_id)
    parts, by_id = sale_split(db, sale, body.chosen)
    if not by_id:
        raise bad("No hay productos para el comprobante: solo tiene deuda refinanciada")
    mine = [p for p in parts if p.issuer_id == body.issuer_id]
    if not mine:
        raise bad(f"Esta venta no tiene productos de {point.issuer.name}")
    if point.issuer.environment == PROD:
        done = _issued(db, sale.id)
        for p in mine:
            before = sum(qty.get(p.key, 0) for d, qty in done)
            same = [d for d, qty in done if p.key in qty and d.issuer_id == body.issuer_id]
            if same or before + p.quantity > by_id[p.key].quantity:
                d = same[0] if same else next(d for d, qty in done if p.key in qty)
                raise HTTPException(status.HTTP_409_CONFLICT, f"Esos productos ya tienen el comprobante {d.label} ({d.status.lower()})")
        if sale.voucher_type != "C" and sale.voucher_num is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Esta venta ya tiene un comprobante físico; no se emite otro por la misma venta")
    before = {"client_doc": (sale.cus_idn or "").strip(), "client_name": (sale.cus_name or "").strip(), "client_address": (sale.cus_address or "").strip()}
    client = {k: v if (v := getattr(body, k)) is not None else old for k, old in before.items()}
    prices = {k: v for k, v in body.prices.items() if k in {p.key for p in mine} and v != by_id[k].price}
    reason = _one_line(body.price_reason)
    if prices and len(reason) < 3:
        raise bad("Escribe el motivo del cambio de precio")
    if body.installments and kind != FACTURA:
        raise bad("Solo las facturas informan cuotas a SUNAT")
    if kind == FACTURA and point.issuer.environment == PROD:  # la factura real dice lo mismo que la venta
        owed, asked = (sum((r.amount for r in rows), Decimal(0)) for rows in (sale_terms.unpaid(db, sale.id, lock=True), body.installments))
        if owed != asked:
            raise bad(f"En la venta faltan cobrar S/ {owed:.2f}: las cuotas de la factura deben sumar ese monto" if owed
                      else "La venta está registrada como pagada: la factura sale al contado")
    d = issue(db, sale, [(by_id[p.key], p.quantity, p.units) for p in mine], point, kind, user, tuple(client.values()), body.descriptions, prices, body.installments)
    if body.installments and d.environment == PROD:
        sale_terms.save(db, sale.id, body.installments)  # si cambiaron las fechas, se cobra con las de la factura
    changed = {k: [before[k], v] for k, v in client.items() if v != before[k]}
    for p, old in zip(mine, describe(db, [(by_id[p.key], p.units) for p in mine])):
        new = body.descriptions.get(p.key)
        if new and new != old:
            changed[f"descripción ({by_id[p.key].product.code or p.key})"] = [old, new]
    for k, v in prices.items():
        changed[f"precio ({by_id[k].product.code or k})"] = [str(by_id[k].price), str(v)]
    if body.installments:
        changed["forma de pago"] = [None, f"Al crédito, {len(body.installments)} cuota(s) por S/ {sum(i.amount for i in body.installments):.2f}"]
    if prices:
        changed["motivo del precio"] = [None, reason]
    audit.note("edoc", d.id, changed)  # quién corrigió qué, frente a lo que dice la venta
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
def list_edocs(q: str | None = None, state: str | None = Query(None, max_length=16), kind: Literal["01", "03", "07", "08"] | None = None,
               source: Literal["SISTEMA", "UNIFY"] | None = None, environment: Literal["BETA", "PRODUCCION"] | None = None, issuer_id: int | None = None, sale_id: int | None = None,
               notable: bool = Query(False, description="solo boletas y facturas a las que se les puede emitir una nota"),
               date_from: date | None = None, date_to: date | None = None, client: str | None = Query(None, description="nombre o documento del cliente (contiene)"),
               total_min: Decimal | None = None, total_max: Decimal | None = None,
               sort: str | None = Query(None, pattern="^-?(date|label|client|total)$", description="Columna; con «-» delante, descendente"),
               page: int = Query(1, ge=1), take: int = Query(25, ge=1, le=250), db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    if not tables_ready():
        return ApiList(data=[], total=0)
    X = EDocExternal
    # Lo de Unify no tiene estado del sistema: no entra cuando se filtra por eso
    external = (source != "SISTEMA" and state is None and environment != "BETA" and edocs_external.table_ready() and (sale_id is None or unify_match.ready()))
    conds, xconds = [], []
    if q and q.strip():
        term = q.strip()
        series, _, num = term.upper().rpartition("-")
        opts = [EDoc.client_name.ilike(f"%{term}%"), EDoc.client_doc.like(f"%{term}%")]
        if num.isdigit() and len(num) < 9:
            opts.append(and_(EDoc.number == int(num), EDoc.series == series) if series else EDoc.number == int(num))
        conds.append(or_(*opts))
        xopts = [X.client_name.ilike(f"%{term}%"), X.client_doc.like(f"%{term}%"), X.description.ilike(f"%{term}%")]
        if num.isdigit() and len(num) < 9:
            xopts.append(and_(X.number == int(num), X.series == series) if series else X.number == int(num))
        xconds.append(or_(*xopts))
    for col, val in ((EDoc.status, state), (EDoc.kind, kind), (EDoc.environment, environment), (EDoc.issuer_id, issuer_id),
                     (EDoc.sale_id, sale_id), (EDoc.store_id, scope)):
        if val is not None:
            conds.append(col == val)
    if date_from:
        conds.append(EDoc.issued_at >= datetime.combine(date_from, time.min))
    if date_to:
        conds.append(EDoc.issued_at < datetime.combine(date_to + timedelta(days=1), time.min))
    for col, val in ((X.kind, kind), (X.issuer_id, issuer_id)):
        if val is not None:
            xconds.append(col == val)
    if date_from:
        xconds.append(X.issue_date >= date_from)
    if date_to:
        xconds.append(X.issue_date <= date_to)
    if scope is not None and sale_id is None and external:
        xconds.append(edocs_external.of_store(db, scope))
    if sale_id is not None and external:
        xconds.append(X.id.in_(select(EDocExternalLine.external_id).join(SaleDetail, SaleDetail.id == EDocExternalLine.saledetail_id)
                               .where(SaleDetail.sale_id == sale_id, EDocExternalLine.excluded.is_(False))))
    for M, where in ((EDoc, conds), (X, xconds)):
        where += [or_(M.client_name.ilike(f"%{w}%"), M.client_doc.like(f"%{w}%")) for w in (client or "").split()]
        where += ([M.total >= total_min] if total_min is not None else []) + ([M.total <= total_max] if total_max is not None else [])
    if notable:
        conds += [EDoc.kind.in_((BOLETA, FACTURA)), EDoc.status.in_(edoc_notes.VALID), edoc_notes.not_voided()]
        xconds += [X.kind.in_((BOLETA, FACTURA)), edoc_notes.not_voided_external(X.id)]
    by = (sort or "").lstrip("-")
    keyed = lambda M: {"label": [M.series.label("key")], "client": [M.client_name.label("key")], "total": [M.total.label("key")]}.get(by, [])  # noqa: E731
    parts, total = [], 0
    if source != "UNIFY":
        total += db.scalar(select(func.count()).select_from(EDoc).where(*conds)) or 0
        parts.append(select(literal(1).label("own"), EDoc.id.label("id"), func.date(EDoc.issued_at).label("day"), EDoc.number.label("number"), *keyed(EDoc)).where(*conds))
    if external:
        total += db.scalar(select(func.count()).select_from(X).where(*xconds)) or 0
        parts.append(select(literal(0).label("own"), X.id.label("id"), func.date(X.issue_date).label("day"), X.number.label("number"), *keyed(X)).where(*xconds))
    if not parts:
        return ApiList(data=[], total=0)
    u = union_all(*parts).subquery()
    order = [u.c.day, u.c.own, u.c.number, u.c.id]
    if by == "label":
        order = [u.c.key, u.c.number, *order]
    elif by in ("client", "total"):
        order = [u.c.key, *order]
    order = [c.asc() for c in order] if sort and not sort.startswith("-") else [c.desc() for c in order]
    page_ids = db.execute(select(u.c.own, u.c.id).order_by(*order)
                          .offset((page - 1) * take).limit(take)).all()
    out: dict[tuple[int, int], EDocRow] = {}
    if ids := [i for own, i in page_ids if own]:
        notes, voids = edoc_notes.of_docs(db, ids), edoc_voids.of_docs(db, ids)
        for d, s in db.execute(select(EDoc, Store.name).outerjoin(Store, Store.id == EDoc.store_id).where(EDoc.id.in_(ids)).options(joinedload(EDoc.issuer))):
            out[1, d.id] = EDocRow(**_row(d, s), voided_by=edoc_notes.voided_by(notes.get(d.id, [])), void_status=voids[d.id].status if d.id in voids else None)
    if ids := [i for own, i in page_ids if not own]:
        notes = edoc_notes.of_docs(db, ids, external=True)
        for x in db.scalars(select(X).where(X.id.in_(ids)).options(joinedload(X.issuer))):
            out[0, x.id] = EDocRow(source="UNIFY", id=x.id, kind=x.kind, label=x.label, environment=PROD, issued_at=datetime.combine(x.issue_date, time.min),
                                   issuer_name=x.issuer.name, issuer_ruc=x.issuer.ruc, store_name=x.point or "—", sale_id=None, client_doc=x.client_doc,
                                   client_name=x.client_name, total=x.total, status=None, sunat_code=None, sunat_message=None, attempts=0, add_by=x.add_by, voided_by=edoc_notes.voided_by(notes.get(x.id, []), external=True))
    return ApiList(data=[out[own, i] for own, i in page_ids if (own, i) in out], total=total)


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
        return ApiResponse(data=ConfigOut(ready=False, missing=missing_sql()))
    done = dict(db.execute(select(EDoc.issuer_id, func.count()).where(EDoc.environment == PROD, EDoc.status.in_([svc.ACCEPTED, svc.OBSERVED]))
                           .group_by(EDoc.issuer_id)).all())
    issuers = []
    for i in db.scalars(select(EDocIssuer).order_by(EDocIssuer.id)):
        c = svc.certificate_status(i.ruc)
        issuers.append(IssuerOut(id=i.id, ruc=i.ruc, name=i.name, trade_name=i.trade_name, address=i.address, environment=i.environment,
                                 certificate_ready=c["ready"], certificate_message=c["message"], certificate_expires=c["expires"], accepted=done.get(i.id, 0), logo=svc.logo(i.ruc)))
    points = db.execute(select(EDocPoint, Store.name).outerjoin(Store, Store.id == EDocPoint.store_id).options(joinedload(EDocPoint.issuer))
                        .order_by(EDocPoint.issuer_id, EDocPoint.ticket_series)).all()
    L = StoreEstablishmentLink
    est = db.execute(select(L.registration_number, L.establishment_number, L.establishment_name, L.establishment_address)
                     .where(L.terminated_at.is_(None)).distinct().order_by(L.registration_number, L.establishment_number)).all()
    warehouses = db.execute(select(OrgLocation.id, OrgLocation.name, EDocWarehouse.issuer_id).outerjoin(EDocWarehouse, EDocWarehouse.location_id == OrgLocation.id)
                            .where(OrgLocation.warehouse_id.is_not(None), OrgLocation.deleted_at.is_(None)).order_by(OrgLocation.id)).all()
    return ApiResponse(data=ConfigOut(ready=True, issuers=issuers, warehouses=[WarehouseOut(location_id=x, name=n, issuer_id=i) for x, n, i in warehouses], points=[_point_out(p, s or "—") for p, s in points],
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


class LogoIn(BaseModel):
    image: str | None = Field(max_length=svc.LOGO_BYTES * 4 // 3 + 100)  # PNG en data URL; None quita el logo


@router.put("/issuers/{issuer_id}/logo", response_model=ApiResponse[ConfigOut])
def set_logo(issuer_id: int, body: LogoIn, db: Session = Depends(get_db)):
    """El logo que sale en las boletas y facturas impresas de una empresa. No forma parte de lo que se envía a SUNAT."""
    _need_tables()
    i = db.get(EDocIssuer, issuer_id)
    if i is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Empresa no encontrada")
    try:
        svc.save_logo(i.ruc, body.image)
    except svc.EDocError as e:
        raise bad(str(e)) from None
    except OSError:
        log.exception("No se pudo guardar el logo")
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "No se pudo guardar el logo en la carpeta del servidor.") from None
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
    if body.active and db.scalar(select(EDocPoint.id).where(EDocPoint.issuer_id == body.issuer_id, EDocPoint.store_id == body.store_id,
                                                            EDocPoint.active.is_(True), EDocPoint.id != (p.id or 0)).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Esa empresa ya tiene un punto de emisión activo en esa tienda")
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


class WarehouseIn(BaseModel):
    issuer_id: int | None


@router.put("/warehouses/{location_id}", response_model=ApiResponse[ConfigOut])
def set_warehouse(location_id: int, body: WarehouseIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Empresa dueña de un almacén. No cambia los comprobantes ya emitidos."""
    _need_tables()
    loc = db.get(OrgLocation, location_id)
    if loc is None or loc.warehouse_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Almacén no encontrado")
    if body.issuer_id is not None and db.get(EDocIssuer, body.issuer_id) is None:
        raise bad("Empresa no válida")
    row = db.get(EDocWarehouse, location_id)
    if body.issuer_id is None:
        if row:
            db.delete(row)
    else:
        if row is None:
            row = EDocWarehouse(location_id=location_id)
            db.add(row)
        row.issuer_id, row.upd_by, row.upd_time = body.issuer_id, user.fullname, svc.now_pe()
    db.commit()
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
    reason: str | None = Field(None, min_length=3, max_length=250)  # de una nota, su sustento
    dates: list[date] | None = Field(None, max_length=60)  # de una factura al crédito, los nuevos vencimientos de sus cuotas

    @field_validator("reason", mode="before")
    @classmethod
    def _tidy(cls, v):
        return _one_line(v) if isinstance(v, str) else v


class NoteIn(BaseModel):
    kind: Literal["07", "08"]
    code: str = Field(pattern=r"^\d{2}$")
    reason: str = Field(min_length=3, max_length=250)
    items: dict[int, Annotated[int, Field(ge=0, le=1_000_000)]] = {}  # posición del producto → cantidad que se devuelve
    amount: Decimal | None = Field(None, gt=0, le=999_999, decimal_places=2)

    @field_validator("reason", mode="before")
    @classmethod
    def _tidy(cls, v):
        return _one_line(v) if isinstance(v, str) else v


def _need_notes() -> None:
    if not edoc_notes.ready():
        raise HTTPException(status.HTTP_409_CONFLICT, f"Falta ejecutar sql/{edoc_notes.missing_sql()} en la base de datos.")


@router.post("/{doc_id}/notes", response_model=ApiResponse[EDocOut], status_code=201)
def add_note(doc_id: int, body: NoteIn, tasks: BackgroundTasks, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
             scope: int | None = Depends(store_scope)):
    """Nota de crédito o débito sobre una boleta o factura que SUNAT ya aceptó, en su mismo ambiente. La venta no cambia."""
    d = _get(db, doc_id, scope)
    _need_notes()
    if d.kind not in (BOLETA, FACTURA):
        raise bad("Una nota solo modifica boletas y facturas")
    # Bloqueado hasta el commit: dos notas a la vez no acreditan lo mismo dos veces
    db.execute(select(EDoc.id).where(EDoc.id == d.id).with_for_update())
    db.refresh(d)
    if (v := edoc_voids.of_docs(db, [d.id]).get(d.id)) and v.status not in edoc_voids.FAILED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{d.label} está dado de baja o en proceso de baja: no se le puede emitir una nota")
    if d.status not in edoc_notes.VALID:
        raise HTTPException(status.HTTP_409_CONFLICT, f"SUNAT todavía no aceptó {d.label}: no se le puede emitir una nota")
    if d.environment == PROD and d.issuer.environment != PROD:
        raise bad(f"{d.issuer.name} no tiene activada la emisión en producción")
    client = {k: getattr(d, k) for k in ("client_doc_type", "client_doc", "client_name", "client_address")}
    return _issue_note(db, tasks, user, edoc_notes.own_ref(db, d), body, d.point, d.environment, d.series, d.store_id, d.sale_id, client)


@router.post("/external/{external_id}/notes", response_model=ApiResponse[EDocOut], status_code=201)
def add_external_note(external_id: int, body: NoteIn, tasks: BackgroundTasks, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
                      scope: int | None = Depends(store_scope)):
    """Nota sobre una boleta o factura importada de Unify. Sale con el ambiente actual de la empresa: en pruebas, no afecta a la real."""
    _need_tables()
    seen = edocs_external._get(db, external_id, scope)  # comprueba que exista y que esta persona lo pueda ver
    _need_notes()
    if seen.kind not in (BOLETA, FACTURA):
        raise bad("Una nota solo modifica boletas y facturas")
    x = db.scalar(select(EDocExternal).where(EDocExternal.id == external_id).options(joinedload(EDocExternal.issuer)).with_for_update(of=EDocExternal))
    if x.issuer.environment == OFF:
        raise bad(f"{x.issuer.name} no tiene activada la emisión electrónica")
    sale = db.get(Sale, seen.sales[0].sale_id) if seen.sales else None
    points = db.execute(select(EDocPoint, Store.name).outerjoin(Store, Store.id == EDocPoint.store_id).where(EDocPoint.issuer_id == x.issuer_id, EDocPoint.active.is_(True))
                        .options(joinedload(EDocPoint.issuer)).order_by(EDocPoint.id)).all()
    if not points:
        raise bad(f"{x.issuer.name} no tiene punto de emisión: agrégalo en Configuración de emisión")
    place = (x.point or "").strip().upper()
    # El de la tienda de la venta; si no, el de la sede donde se emitió; si no, el primero de la empresa
    point = next((p for p, _ in points if sale and p.store_id == sale.store_id), None) or next((p for p, n in points if place and place in (n or "").upper()), points[0][0])
    client = {"client_doc_type": x.client_doc_type, "client_doc": x.client_doc, "client_name": x.client_name, "client_address": None}
    series = point.ticket_series if x.kind == BOLETA else point.invoice_series
    return _issue_note(db, tasks, user, edoc_notes.external_ref(db, x), body, point, edoc_notes.external_env(x), series, point.store_id, sale.id if sale else None, client)


def _issue_note(db: Session, tasks: BackgroundTasks, user: Employee, ref: edoc_notes.Ref, body: NoteIn, point: EDocPoint, env: str, series: str,
                store_id: int, sale_id: int | None, client: dict) -> ApiResponse[EDocOut]:
    if label := edoc_notes.voided_by(ref.notes, ref.external):
        raise HTTPException(status.HTTP_409_CONFLICT, f"{ref.label} ya está anulada con la nota de crédito {label}")
    try:
        rows, totals = edoc_notes.build(ref, body.kind, body.code, body.reason, body.items, body.amount)
    except edoc_notes.NoteError as e:
        raise bad(str(e)) from None
    now = svc.now_pe()
    start = 1
    if edocs_external.table_ready():  # si Unify usó esa misma serie para notas, se sigue después
        X = EDocExternal
        start += db.scalar(select(func.max(X.number)).where(X.issuer_id == point.issuer_id, X.kind == body.kind, X.series == series)) or 0
    d = EDoc(issuer=point.issuer, point=point, store_id=store_id, sale_id=sale_id, environment=env, kind=body.kind, series=series,
             number=_next_number(db, point, env, body.kind, series, start), issued_at=now, igv_mode=ref.igv_mode, taxable=totals.taxable, exempt=totals.exempt,
             igv=totals.igv, total=totals.total, items_json=json.dumps(rows, default=str, ensure_ascii=False), status=PENDING, attempts=0,
             add_by=user.fullname, add_time=now, digest="", xml="", **client)
    _sign(d, _note_ref(ref, body.code, body.reason))
    db.add(d)
    try:
        db.flush()
        db.add(EDocNote(edoc_id=d.id, code=body.code, reason=body.reason, **({"external_id": ref.id} if ref.external else {"ref_id": ref.id})))
        audit.note("edoc", d.id, {"nota": [None, f"{KIND_LABEL[d.kind]} {d.label} sobre {ref.label} · S/ {d.total}"],
                                  "motivo": [None, f"{edoc_notes.REASONS[body.kind][body.code].label}: {body.reason}"]})
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Otra persona emitió un comprobante al mismo tiempo. Vuelve a intentarlo.") from None
    tasks.add_task(deliver, d.id)
    return ApiResponse(data=_full(db, d))


def _void_block(db: Session, d: EDoc, last: EDocVoid | None) -> str | None:
    """Por qué no se puede dar de baja un comprobante aceptado; None si se puede."""
    if last and last.status == svc.ACCEPTED:
        return "Ya está dado de baja."
    if last and last.status not in edoc_voids.FAILED:
        return "Ya se pidió su baja: falta la respuesta de SUNAT."
    if svc.now_pe().date() > edoc_voids.deadline(d):
        return f"Pasaron los {edoc_voids.DAYS} días para darlo de baja." + (" Para anularlo, emite una nota de crédito." if d.kind in (BOLETA, FACTURA) else "")
    if d.kind in (BOLETA, FACTURA):
        if n := next((n for n, _ in edoc_notes.of_docs(db, [d.id]).get(d.id, []) if n.status != REJECTED and n.void_status != svc.ACCEPTED), None):
            return f"Tiene la {KIND_LABEL[n.kind].lower()} {n.label}: solo se puede dar de baja si antes se da de baja la nota."
    elif edoc_notes.ready() and (n := db.get(EDocNote, d.id)) and n.code in edoc_notes.VOIDS and d.sale_id is not None:
        # La nota había liberado los productos: si ya se emitieron otra vez, quedarían con dos comprobantes
        if again := db.scalar(select(EDoc).where(EDoc.sale_id == d.sale_id, EDoc.environment == d.environment, EDoc.kind.in_((BOLETA, FACTURA)), EDoc.id > d.id,
                                                 EDoc.issuer_id == d.issuer_id, EDoc.status != REJECTED, edoc_notes.not_voided()).limit(1)):
            return f"Después de esta nota se emitió {again.label} por la misma venta: ya no se puede dar de baja."
    return None


class VoidIn(BaseModel):
    reason: str = Field(min_length=3, max_length=100)

    @field_validator("reason", mode="before")
    @classmethod
    def _tidy(cls, v):
        return _one_line(v) if isinstance(v, str) else v


@router.post("/{doc_id}/void", response_model=ApiResponse[EDocOut], status_code=201)
def void_doc(doc_id: int, body: VoidIn, tasks: BackgroundTasks, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
             scope: int | None = Depends(store_scope)):
    """Pide a SUNAT la baja de un comprobante aceptado que no se entregó al cliente. La venta no cambia."""
    d = _get(db, doc_id, scope)
    if not edoc_voids.ready():
        raise HTTPException(status.HTTP_409_CONFLICT, f"Falta ejecutar sql/{edoc_voids.SQL} en la base de datos.")
    note = db.get(EDocNote, d.id) if d.kind not in (BOLETA, FACTURA) else None
    source = _note_source(db, note) if note else None
    # Bloqueados hasta el commit: dos personas no piden la misma baja ni, a la vez, una nota; y la numeración del día no se repite
    db.execute(select(EDoc.id).where(EDoc.id.in_([d.id, *([source.id] if source and not source.external else [])])).with_for_update())
    db.execute(select(EDocIssuer.id).where(EDocIssuer.id == d.issuer_id).with_for_update())
    db.refresh(d)
    if d.status not in edoc_notes.VALID:
        raise HTTPException(status.HTTP_409_CONFLICT, f"SUNAT no aceptó {d.label}: no hace falta darlo de baja")
    if d.environment == PROD and d.issuer.environment != PROD:
        raise bad(f"{d.issuer.name} no tiene activada la emisión en producción")
    if block := _void_block(db, d, edoc_voids.of_docs(db, [d.id]).get(d.id)):
        raise HTTPException(status.HTTP_409_CONFLICT, block)
    now, kind = svc.now_pe(), edoc_voids.SUMMARY if BOLETA in (d.kind, source.kind if source else None) else edoc_voids.NOTICE
    V = EDocVoid
    last = db.scalar(select(func.max(V.number)).where(V.issuer_id == d.issuer_id, V.environment == d.environment, V.kind == kind, V.day == now.date())) or 0
    v = V(edoc_id=d.id, issuer=d.issuer, environment=d.environment, kind=kind, day=now.date(), number=last + 1, reason=body.reason, status=PENDING,
          xml="", add_by=user.fullname, add_time=now)
    try:
        xml, _ = svc.sign(edoc_voids.build_xml(v, d, (source.kind, f"{source.series}-{source.number}") if source else None), svc.credentials(d.issuer.ruc, d.environment))
    except svc.EDocError as e:
        raise bad(str(e)) from None
    v.xml = xml.decode("utf-8")
    db.add(v)
    audit.note("edoc", d.id, {"baja": [None, f"{KIND_LABEL[d.kind]} {d.label} · S/ {d.total} · {v.label}"], "motivo": [None, body.reason]})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Otra persona pidió una baja al mismo tiempo. Vuelve a intentarlo.") from None
    tasks.add_task(process_void, v.id, VOID_TRIES)
    return ApiResponse(data=_full(db, d))


@router.post("/{doc_id}/void/check", response_model=ApiResponse[EDocOut])
def check_void(doc_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """Pregunta a SUNAT cómo va la baja, o la vuelve a enviar si no llegó."""
    d = _get(db, doc_id, scope)
    v = edoc_voids.of_docs(db, [doc_id]).get(doc_id)
    if v is None or v.status == svc.ACCEPTED or v.status in edoc_voids.FAILED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{d.label} no tiene una baja en proceso")
    process_void(v.id)
    db.expire_all()
    return ApiResponse(data=_full(db, _get(db, doc_id, scope)))


@router.get("/{doc_id}/void.xml")
def download_void(doc_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """La constancia de SUNAT de la baja."""
    d = _get(db, doc_id, scope)
    v = edoc_voids.of_docs(db, [doc_id]).get(doc_id)
    if v is None or not v.cdr:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SUNAT todavía no devolvió la constancia de la baja")
    return Response(v.cdr.encode("utf-8"), media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="R-{d.issuer.ruc}-{v.label}.xml"'})


def _note_source(db: Session, n: EDocNote) -> edoc_notes.Ref:
    if n.external_id is not None:
        return edoc_notes.external_ref(db, db.get(EDocExternal, n.external_id))
    return edoc_notes.own_ref(db, db.get(EDoc, n.ref_id))


def _note_ref(ref: edoc_notes.Ref, code: str, reason: str) -> SimpleNamespace:
    return SimpleNamespace(ref=f"{ref.series}-{ref.number}", ref_kind=ref.kind, code=code, reason=reason)


@router.delete("/{doc_id}", response_model=ApiResponse[None])
def delete_test(doc_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """Elimina un comprobante de prueba. Uno real no se borra nunca, ni siquiera rechazado: su número ya se usó."""
    d = _get(db, doc_id, scope)
    if d.environment != BETA:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{d.label} es un comprobante real: no se puede eliminar")
    if notes := edoc_notes.of_docs(db, [doc_id]).get(doc_id):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Elimina primero su {KIND_LABEL[notes[-1][0].kind].lower()} {notes[-1][0].label}")
    if edoc_notes.ready():
        db.execute(delete(EDocNote).where(EDocNote.edoc_id == doc_id))  # si es una nota; se deshace si el borrado de abajo no procede
    if edoc_voids.ready():
        db.execute(delete(EDocVoid).where(EDocVoid.edoc_id == doc_id))
    if sale_terms.ready():
        db.execute(delete(EDocInstallment).where(EDocInstallment.edoc_id == doc_id))
    # Con las condiciones en el propio borrado: si en este instante se empieza a enviar, no se borra
    gone = db.execute(delete(EDoc).where(EDoc.id == doc_id, EDoc.environment == BETA, EDoc.status != SENDING)
                      .execution_options(synchronize_session=False)).rowcount
    if not gone:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Se está enviando a SUNAT: espera unos segundos y vuelve a intentarlo")
    audit.note("edoc", doc_id, {"comprobante de prueba": [f"{KIND_LABEL[d.kind]} {d.label} · {d.client_name} · S/ {d.total}", None]})
    db.commit()
    return ApiResponse(data=None)


@router.post("/{doc_id}/send", response_model=ApiResponse[EDocOut])
def send(doc_id: int, body: SendIn, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    d = _get(db, doc_id, scope)
    if d.status == ERROR:  # no llegó a registrarse en SUNAT: se rehace con los datos y el certificado actuales
        note = None
        if d.kind not in (BOLETA, FACTURA):  # el cliente es el del comprobante que modifica: solo se corrige el sustento
            n = db.get(EDocNote, d.id)
            n.reason = body.reason or n.reason
            note = _note_ref(_note_source(db, n), n.code, n.reason)
        elif body.client_name is not None:
            d.client_doc_type, d.client_doc = _client(d.kind, body.client_doc or "", body.client_name, body.client_address, d.total)
            d.client_name, d.client_address = body.client_name.strip().upper(), (body.client_address or "").strip().upper() or None
        d.issued_at = svc.now_pe()
        terms = sale_terms.of_doc(db, d.id) if d.kind == FACTURA else []
        if terms:
            if body.dates and len(body.dates) == len(terms):
                owed = sale_terms.unpaid(db, d.sale_id, lock=True) if d.environment == PROD else []
                if [(r.date, r.amount) for r in owed] == [(t.date, t.amount) for t in terms]:  # y las mismas cuotas por cobrar de la venta
                    for r, day in zip(owed, body.dates):
                        r.date = day
                for t, day in zip(terms, body.dates):
                    t.date = day
            _terms(terms, d.total, d.issued_at.date())
        _sign(d, note, terms)
        d.status = PENDING
        db.commit()
    elif d.status not in (PENDING, SENDING):
        raise HTTPException(status.HTTP_409_CONFLICT, f"El comprobante {d.label} ya tiene respuesta de SUNAT")
    deliver(doc_id)
    db.expire_all()
    return ApiResponse(data=_full(db, _get(db, doc_id, scope)))
