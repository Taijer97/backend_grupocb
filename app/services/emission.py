"""Control de emisión: qué contratos y qué productos ya tienen su comprobante electrónico.

- Cuentan los comprobantes reales (PRODUCCION) que SUNAT no rechazó, y los importados de Unify cruzados con sus productos
  (services/unify_match.py); los de prueba no.
- Se controlan todos los contratos o, si se define ``EDOC_CONTROL_FROM``, desde esa fecha; de uno anterior se muestra su estado
  solo si tiene comprobante.
- Una boleta o factura anulada con una nota de crédito que SUNAT aceptó (anulación o error en el RUC), o dada de baja, deja de contar: sus productos
  se pueden emitir otra vez. Las devoluciones y descuentos no la quitan: la venta sí tuvo su comprobante.
- La deuda refinanciada no lleva comprobante: un contrato que solo tiene eso queda sin estado.
"""

import json
from decimal import Decimal

from sqlalchemy import Numeric, Select, case, cast, func, literal, or_, select, true, union_all
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Credit, EDoc, EDocExternalLine, Sale, SaleDetail
from app.services import edoc_notes, unify_match

NONE, PARTIAL, WAITING, DONE = "SIN_EMITIR", "PARCIAL", "POR_CONFIRMAR", "EMITIDO"
STATES = (NONE, PARTIAL, WAITING, DONE)
LABELS = {NONE: "Sin emitir", PARTIAL: "Parcial", WAITING: "Por confirmar", DONE: "Emitido"}
_VALID = ("ACEPTADO", "OBSERVADO")
# Lo que cubre de la venta: su total, salvo que se haya emitido con otro precio (ver routers/edocs.issue)
_COVERS = func.coalesce(cast(func.json_extract(EDoc.items_json, "$[0].covers"), Numeric(12, 2)), EDoc.total)


def real() -> tuple:
    """Condiciones: boletas y facturas reales que siguen en pie."""
    return EDoc.environment == "PRODUCCION", EDoc.status != "RECHAZADO", EDoc.kind.in_(("01", "03")), edoc_notes.not_voided()


def _ready() -> bool:
    from app.routers.edocs import tables_ready  # se importa aquí para no cargar ese módulo antes de tiempo
    return tables_ready()


def controlled():
    """Condición: el contrato entra en el control por su fecha."""
    since = get_settings().edoc_control_from
    return Credit.date >= since if since else true()


def join_state(stmt: Select, credit_ids: list[int] | None = None):
    """Une a una consulta de créditos lo que debe emitirse y lo emitido. Devuelve (consulta, estado, por emitir, emitido);
    los tres últimos son None si todavía no existen las tablas de emisión."""
    if not _ready():
        return stmt, None, None, None
    only = [Sale.credit_id.in_(credit_ids)] if credit_ids is not None else []
    found = [select(Sale.credit_id.label("cid"), _COVERS.label("covered"), case((EDoc.status.in_(_VALID), 0), else_=1).label("waiting"))
             .join(EDoc, EDoc.sale_id == Sale.id).where(Sale.deleted.is_(False), Sale.credit_id.is_not(None), *real(), *only)]
    if unify_match.ready():
        found.append(select(Sale.credit_id.label("cid"), (SaleDetail.price * SaleDetail.quantity).label("covered"), literal(0).label("waiting"))
                     .join(SaleDetail, SaleDetail.sale_id == Sale.id).join(EDocExternalLine, EDocExternalLine.saledetail_id == SaleDetail.id)
                     .where(EDocExternalLine.excluded.is_(False), edoc_notes.not_voided_external(EDocExternalLine.external_id), Sale.deleted.is_(False), Sale.credit_id.is_not(None), *only))
    one = union_all(*found).subquery()
    docs = select(one.c.cid, func.sum(one.c.covered).label("covered"), func.sum(one.c.waiting).label("waiting")).group_by(one.c.cid).subquery()
    due = (select(Sale.credit_id.label("cid"), func.sum(SaleDetail.price * SaleDetail.quantity).label("due"))
           .join(SaleDetail, SaleDetail.sale_id == Sale.id).join(Credit, Credit.id == Sale.credit_id).outerjoin(docs, docs.c.cid == Sale.credit_id)
           .where(Sale.deleted.is_(False), SaleDetail.credit_id.is_(None), SaleDetail.price > 0, SaleDetail.quantity > 0,
                  or_(controlled(), docs.c.cid.is_not(None)), *only)
           .group_by(Sale.credit_id).subquery())
    covered = func.coalesce(docs.c.covered, 0)
    state = case((due.c.due.is_(None), None), (covered <= 0, NONE), (covered < due.c.due - 0.005, PARTIAL), (docs.c.waiting > 0, WAITING), else_=DONE)
    return stmt.outerjoin(due, due.c.cid == Credit.id).outerjoin(docs, docs.c.cid == Credit.id), state, due.c.due, covered


def summary(db: Session) -> list[dict]:
    """Cuántos contratos hay en cada estado y cuánto falta emitir, de los que se controlan."""
    stmt, state, due, covered = join_state(select(Credit.id).where(Credit.deleted.is_not(True), controlled()))
    if state is None:
        return []
    t = stmt.with_only_columns(state.label("state"), (due - covered).label("missing")).where(due.is_not(None)).subquery()
    rows = {s: (n, m) for s, n, m in db.execute(select(t.c.state, func.count(), func.sum(t.c.missing)).group_by(t.c.state))}
    return [{"state": s, "count": rows.get(s, (0, 0))[0],
             "missing": Decimal(rows[s][1]).quantize(Decimal("0.01")) if s in rows and s in (NONE, PARTIAL) else Decimal(0)} for s in STATES]


def by_line(db: Session, sale: Sale) -> dict[int, dict]:
    """De cada producto de un contrato: su estado y los comprobantes que lo llevan."""
    if not _ready():
        return {}
    qty: dict[int, int] = {}
    docs: dict[int, list[EDoc]] = {}
    for d in db.scalars(select(EDoc).where(EDoc.sale_id == sale.id, *real()).order_by(EDoc.id)):
        for i in json.loads(d.items_json):
            qty[i["line_id"]] = qty.get(i["line_id"], 0) + i["quantity"]
            own = docs.setdefault(i["line_id"], [])
            if d not in own:
                own.append(d)
    for x, lines in unify_match.of_sale(db, sale.id):
        for line_id, n in lines.items():
            qty[line_id] = qty.get(line_id, 0) + n
            docs.setdefault(line_id, []).append(x)
    out = {}
    for ln in sale.lines:
        if ln.credit_id is not None or not (ln.price or 0) > 0 or not (ln.quantity or 0) > 0:
            continue
        own = docs.get(ln.id, [])
        state = (NONE if not own else PARTIAL if qty[ln.id] < ln.quantity
                 else DONE if all(getattr(d, "status", _VALID[0]) in _VALID for d in own) else WAITING)
        out[ln.id] = {"state": state, "docs": [d.label for d in own]}
    return out
