"""Notas de crédito y débito electrónicas: motivos de SUNAT, qué queda por acreditar y qué comprobantes quedaron anulados.

También se puede modificar un comprobante importado de Unify: cuentan las notas que ya se le hicieron allá.
La nota es un comprobante más (models.EDoc, tipo 07 u 08) con la serie de la boleta o factura que modifica y numeración propia.
No cambia la venta, el contrato, las cuotas ni el stock: eso se registra aparte.
"""

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import exists, inspect, select, true
from sqlalchemy.orm import Session, aliased

from app.database import engine
from app.models import EDoc, EDocExternal, EDocNote
from app.services import edoc_voids
from app.services.edocs import ACCEPTED, BETA, BOLETA, CREDIT, DEBIT, EXONERADO, FACTURA, GRAVADO, OBSERVED, PROD, REJECTED, Item, Totals, compute

SQL, SQL_EXTERNAL = "2026-12-28_notas_electronicas.sql", "2026-12-28_notas_sobre_unify.sql"
VALID = (ACCEPTED, OBSERVED)
ALL, ITEMS, AMOUNT = "TODO", "PRODUCTOS", "MONTO"


@dataclass(frozen=True)
class Reason:
    label: str
    scope: str  # TODO: el comprobante entero; PRODUCTOS: cantidades elegidas; MONTO: un importe
    kinds: tuple[str, ...] = (BOLETA, FACTURA)


# Catálogos 09 y 10 de SUNAT, solo los motivos que aplican a este negocio
REASONS: dict[str, dict[str, Reason]] = {
    CREDIT: {
        "01": Reason("Anulación de la operación", ALL),
        "02": Reason("Anulación por error en el RUC", ALL, (FACTURA,)),
        "06": Reason("Devolución total", ALL),
        "07": Reason("Devolución por ítem", ITEMS),
        "04": Reason("Descuento global", AMOUNT, (FACTURA,)),
        "09": Reason("Disminución en el valor", AMOUNT),
    },
    DEBIT: {
        "01": Reason("Intereses por mora", AMOUNT),
        "02": Reason("Aumento en el valor", AMOUNT),
        "03": Reason("Penalidades u otros conceptos", AMOUNT),
    },
}
VOIDS = ("01", "02")  # anulan el comprobante: sus productos se pueden volver a emitir
_ready = False


class NoteError(Exception):
    """La nota no se puede emitir así; el mensaje es para el usuario."""


def missing_sql() -> str | None:
    tables = inspect(engine)
    if not tables.has_table("edoc_note"):
        return SQL
    return None if any(c["name"] == "id_external" for c in tables.get_columns("edoc_note")) else SQL_EXTERNAL


def ready() -> bool:
    global _ready
    if not _ready:
        _ready = missing_sql() is None
    return _ready


class NoteRow(BaseModel):
    """Una nota de una boleta o factura."""

    id: int
    source: str = "SISTEMA"  # o UNIFY
    kind: str
    label: str
    code_label: str | None
    total: Decimal
    status: str | None
    environment: str
    void_status: str | None = None  # el estado de su baja, si se pidió


class ReasonOut(BaseModel):
    kind: str
    code: str
    label: str
    scope: str  # TODO | PRODUCTOS | MONTO


class NotesOut(BaseModel):
    """De una boleta o factura: sus notas y qué se le puede emitir ahora."""

    voided_by: str | None = None
    notes: list[NoteRow] = []
    reasons: list[ReasonOut] = []  # vacío si no se le puede emitir ninguna
    credit_left: Decimal = Decimal(0)


@dataclass
class Ref:
    """La boleta o factura que se modifica, del sistema o importada, con las notas que ya tiene."""

    id: int
    external: bool
    kind: str
    series: str
    number: int
    label: str
    issued: date | datetime
    igv_mode: str
    total: Decimal
    rows: list[dict]
    notes: list[tuple[EDoc, EDocNote]] = field(default_factory=list)
    unify_notes: list[EDocExternal] = field(default_factory=list)


def own_ref(db: Session, d: EDoc) -> Ref:
    return Ref(d.id, False, d.kind, d.series, d.number, d.label, d.issued_at, d.igv_mode, Decimal(d.total), json.loads(d.items_json), of_docs(db, [d.id]).get(d.id, []))


def external_env(x: EDocExternal) -> str:
    """Con la empresa en pruebas, las notas sobre lo importado también son de prueba y no cuentan para las reales."""
    return BETA if x.issuer.environment == BETA else PROD


def external_ref(db: Session, x: EDocExternal) -> Ref:
    """El Excel de Unify no trae cantidades: todo el comprobante es una sola línea."""
    taxed = bool(x.taxable)
    row = {"code": "", "description": x.description or "Según comprobante", "quantity": 1, "price": x.total, "total": x.total,
           "base": x.taxable if taxed else x.exempt, "igv": x.igv, "line_id": None}
    N = EDocExternal
    linked = [n for n in db.scalars(select(N).where(N.issuer_id == x.issuer_id, N.kind.in_((CREDIT, DEBIT)), N.ref.like(f"%{x.series}-%{x.number}%")).order_by(N.id))
              if (m := re.fullmatch(r"\s*(\w{4})-(\d+)\s*", n.ref or "")) and (m[1], int(m[2])) == (x.series, x.number)]
    notes = [p for p in of_docs(db, [x.id], external=True).get(x.id, []) if p[0].environment == external_env(x)]
    return Ref(x.id, True, x.kind, x.series, x.number, x.label, x.issue_date, GRAVADO if taxed else EXONERADO, Decimal(x.total), [row], notes, linked)


def _voiding(n):
    return EDocNote.code.in_(VOIDS), n.kind == CREDIT, n.status.in_(VALID), edoc_voids.standing(n.id)


def not_voided():
    """Condición sobre EDoc: no está dado de baja ni lo anuló una nota de crédito aceptada por SUNAT."""
    if not ready():
        return edoc_voids.standing(EDoc.id)
    n = aliased(EDoc)
    return edoc_voids.standing(EDoc.id) & ~exists(select(EDocNote.edoc_id).join(n, n.id == EDocNote.edoc_id).where(EDocNote.ref_id == EDoc.id, *_voiding(n)).correlate(EDoc))


def not_voided_external(column):
    """Lo mismo para uno importado (``column``: su id). Las notas de prueba no lo anulan."""
    if not ready():
        return true()
    return column.not_in(select(EDocNote.external_id).join(EDoc, EDoc.id == EDocNote.edoc_id).where(EDocNote.external_id.is_not(None), EDoc.environment == PROD, *_voiding(EDoc)))


def of_docs(db: Session, ids: list[int], external: bool = False) -> dict[int, list[tuple[EDoc, EDocNote]]]:
    """Las notas de cada comprobante, de la más antigua a la más nueva, con ``void_status``: el estado de su baja, si se pidió."""
    out: dict[int, list[tuple[EDoc, EDocNote]]] = {}
    if ids and ready():
        key = EDocNote.external_id if external else EDocNote.ref_id
        for d, n, ref in db.execute(select(EDoc, EDocNote, key).join(EDocNote, EDocNote.edoc_id == EDoc.id).where(key.in_(ids)).order_by(EDoc.id)):
            out.setdefault(ref, []).append((d, n))
        voids = edoc_voids.of_docs(db, [d.id for pairs in out.values() for d, _ in pairs])
        for pairs in out.values():
            for d, _ in pairs:
                d.void_status = voids[d.id].status if d.id in voids else None  # una nota dada de baja ya no cuenta
    return out


def voided_by(notes: list[tuple[EDoc, EDocNote]], external: bool = False) -> str | None:
    return next((d.label for d, n in notes if d.kind == CREDIT and n.code in VOIDS and d.status in VALID and d.void_status != ACCEPTED and (not external or d.environment == PROD)), None)


def scope_of(ref: Ref, r: Reason) -> str:
    return AMOUNT if ref.external and r.scope == ITEMS else r.scope


def summary(ref: Ref, allowed: bool = True) -> NotesOut:
    credit, _ = left(ref)
    rows = [NoteRow(source="UNIFY", id=x.id, kind=x.kind, label=x.label, code_label=None, total=x.total, status=None, environment=PROD) for x in ref.unify_notes]
    rows += [NoteRow(code_label=REASONS[d.kind][n.code].label, **{k: getattr(d, k) for k in ("id", "kind", "label", "total", "status", "environment", "void_status")}) for d, n in ref.notes]
    can = ready() and allowed and credit > 0 and ref.kind in (BOLETA, FACTURA)
    return NotesOut(voided_by=voided_by(ref.notes, ref.external), notes=rows, credit_left=credit, reasons=[
        ReasonOut(kind=k, code=c, label=r.label, scope=scope_of(ref, r)) for k, group in REASONS.items() for c, r in group.items()
        if can and ref.kind in r.kinds and (r.scope != ALL or credit == ref.total)])


def left(ref: Ref) -> tuple[Decimal, list[int]]:
    """Cuánto se puede acreditar todavía: (importe, cantidad de cada producto). Las notas rechazadas no cuentan."""
    qty = [i["quantity"] for i in ref.rows]
    total = ref.total - sum((Decimal(x.total) for x in ref.unify_notes if x.kind == CREDIT), Decimal(0))
    for d, _ in ref.notes:
        if d.kind == CREDIT and d.status != REJECTED and d.void_status != ACCEPTED:
            total -= Decimal(d.total)
            for i in json.loads(d.items_json):
                if i.get("src") is not None:
                    qty[i["src"]] -= i["quantity"]
    return total, qty


def build(ref: Ref, kind: str, code: str, reason: str, quantities: dict[int, int],
          amount: Decimal | None) -> tuple[list[dict], Totals]:
    """Líneas y totales de una nota sobre ``ref``, ya comprobados contra lo que queda por acreditar."""
    r = REASONS[kind].get(code)
    if r is None or ref.kind not in r.kinds:
        raise NoteError("Ese motivo no corresponde a este tipo de comprobante")
    total_left, qty_left = left(ref)
    rows = ref.rows
    if scope_of(ref, r) == AMOUNT:
        if amount is None or amount <= 0:
            raise NoteError("Escribe el importe de la nota")
        items, totals = compute([("", reason, 1, amount)], ref.igv_mode)
        out = [{**asdict(items[0]), "line_id": None, "src": None}]
    else:
        if r.scope == ALL:
            if total_left != ref.total:
                raise NoteError(f"{ref.label} ya tiene una nota de crédito: usa «{REASONS[CREDIT]['07'].label}» o «{REASONS[CREDIT]['09'].label}» por lo que falta")
            quantities = dict(enumerate(qty_left))
        quantities = {k: v for k, v in quantities.items() if v > 0}
        if not quantities:
            raise NoteError("Elige al menos un producto")
        out, items = [], []
        for k, n in sorted(quantities.items()):
            if k not in range(len(rows)) or n > qty_left[k]:
                raise NoteError("La cantidad supera lo que queda por acreditar de ese producto")
            old = rows[k]
            if n == old["quantity"]:  # tal como salió, sin volver a redondear
                item = Item(old["code"], old["description"], n, *(Decimal(old[f]) for f in ("price", "total", "base", "igv")))
            else:
                item = compute([(old["code"], old["description"], n, Decimal(old["price"]))], ref.igv_mode)[0][0]
            items.append(item)
            out.append({**asdict(item), "line_id": old["line_id"], "src": k})
        base, igv = (sum((getattr(i, f) for i in items), Decimal("0.00")) for f in ("base", "igv"))
        zero, taxed = Decimal("0.00"), ref.igv_mode == GRAVADO
        totals = Totals(taxable=base if taxed else zero, exempt=zero if taxed else base, igv=igv, total=base + igv)
    if kind == CREDIT and totals.total > total_left:
        raise NoteError(f"El importe supera lo que queda por acreditar: S/ {total_left:.2f}")
    return out, totals
