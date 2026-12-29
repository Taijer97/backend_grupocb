"""Cruce de los comprobantes importados de Unify con los productos vendidos.

1. Número de serie o IMEI que aparece en la descripción del comprobante, si es el mismo cliente (o, con otro cliente, si además
   el importe es igual y la fecha cercana).
2. Mismo DNI o RUC, y el importe exacto de uno o más productos de una sola venta, con 31 días de diferencia como máximo; gana la más cercana.

Cada producto va con un solo comprobante. Las boletas anuladas con una nota de crédito (en Unify, por el total; o desde aquí) no cuentan. Se puede repetir
cuando se quiera: solo cambia lo que haga falta y respeta lo que una persona marcó como «no corresponde».
"""

import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from itertools import combinations

from sqlalchemy import delete, insert, inspect, select, tuple_
from sqlalchemy.orm import Session

from app.database import engine
from app.models import Customer, EDocExternal, EDocExternalLine, InvUnit, InvUnitIdentifier, Sale, SaleDetail
from app.services import edoc_notes

SQL = "2026-12-28_cruce_unify.sql"
SERIAL, AMOUNT = "S", "I"
SERIAL_DAYS, WINDOWS = 366, (3, 10, 31)
MAX_LINES = 9  # combinaciones de productos por venta
X, L = EDocExternal, EDocExternalLine
_ready = False


def ready() -> bool:
    global _ready
    if not _ready:
        _ready = inspect(engine).has_table("edoc_external_line")
    return _ready


def _norm(v: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (v or "").upper())


def _tokens(text: str | None) -> set[str]:
    up = (text or "").upper()
    return {w for t in (up, re.sub(r"[-/.](?=[A-Z0-9])", "", up)) for w in re.findall(r"[A-Z0-9]{6,}", t)}


def _find(db: Session) -> dict[tuple[int, int], str]:
    """{(comprobante, producto vendido): regla}."""
    docs = db.execute(select(X.id, X.issuer_id, X.kind, X.series, X.number, X.issue_date, X.client_doc, X.total, X.description, X.ref).where(edoc_notes.not_voided_external(X.id))).all()
    if not docs:
        return {}
    credit = {(d.issuer_id, m[1], int(m[2]), d.total) for d in docs if d.kind == "07" and (m := re.fullmatch(r"\s*(\w{4})-(\d+)\s*", d.ref or ""))}
    docs = sorted((d for d in docs if d.kind in ("01", "03") and (d.issuer_id, d.series, d.number, d.total) not in credit),
                  key=lambda d: (d.issue_date, d.issuer_id, d.number))
    since = date(min(d.issue_date for d in docs).year - 1, 1, 1) if docs else date.today()
    skip = {(a, b) for a, b in db.execute(select(L.external_id, L.saledetail_id).where(L.excluded.is_(True)))}

    sales: dict[int, tuple[date, set[str]]] = {}
    lines: dict[int, list[tuple[int, Decimal]]] = defaultdict(list)
    info: dict[int, tuple[int, int, Decimal]] = {}  # producto → (venta, cantidad, importe)
    for sid, when, idn, dni, ln, price, qty in db.execute(
            select(Sale.id, Sale.date, Sale.cus_idn, Customer.dni, SaleDetail.id, SaleDetail.price, SaleDetail.quantity)
            .join(SaleDetail, SaleDetail.sale_id == Sale.id).outerjoin(Customer, Customer.id == Sale.customer_id)
            .where(Sale.deleted.is_(False), Sale.date >= since, SaleDetail.credit_id.is_(None), SaleDetail.price > 0, SaleDetail.quantity > 0)
            .order_by(Sale.id, SaleDetail.id)):
        sales[sid] = (when, {s for s in ((idn or "").strip(), (dni or "").strip()) if s})
        amount = (Decimal(price) * qty).quantize(Decimal("0.01"))
        lines[sid].append((ln, amount))
        info[ln] = (sid, qty, amount)
    by_client: dict[str, list[int]] = defaultdict(list)
    for sid, (_, ids) in sales.items():
        for i in ids:
            by_client[i].append(sid)
    serials: dict[str, set[tuple[int, int]]] = defaultdict(set)  # serie → (producto, equipo)
    for ln, unit, value in db.execute(select(InvUnit.sales_order_line_id, InvUnit.id, InvUnitIdentifier.value)
                                      .join(InvUnitIdentifier, InvUnitIdentifier.unit_id == InvUnit.id).where(InvUnit.sales_order_line_id.is_not(None))):
        if ln in info and len(key := _norm(value)) >= 6:
            serials[key].add((ln, unit))

    free, out, done = set(info), {}, set()

    def take(d, found, rule: str) -> None:
        for ln in found:
            free.discard(ln)
            out[d.id, ln] = rule
        done.add(d.id)

    for d in docs:
        units: dict[int, set[int]] = defaultdict(set)
        for t in _tokens(d.description) & serials.keys():
            for ln, unit in serials[t]:
                units[ln].add(unit)
        found = [ln for ln, us in units.items() if ln in free and (d.id, ln) not in skip and len(us) >= info[ln][1]]
        same = [ln for ln in found if d.client_doc in sales[info[ln][0]][1] and abs((d.issue_date - sales[info[ln][0]][0]).days) <= SERIAL_DAYS]
        if not same and found and sum(info[ln][2] for ln in found) == d.total and all(abs((d.issue_date - sales[info[ln][0]][0]).days) <= WINDOWS[-1] for ln in found):
            same = found
        if same:
            take(d, same, SERIAL)

    for window in WINDOWS:
        for d in docs:
            if d.id in done:
                continue
            near = sorted((gap, sid) for sid in by_client.get(d.client_doc, ()) if (gap := abs((d.issue_date - sales[sid][0]).days)) <= window)
            for _, sid in near:
                left = [x for x in lines[sid] if x[0] in free and (d.id, x[0]) not in skip][:MAX_LINES]
                pick = next((c for k in range(1, len(left) + 1) for c in combinations(left, k) if sum(x[1] for x in c) == d.total), None)
                if pick:
                    take(d, [x[0] for x in pick], AMOUNT)
                    break
    return out


def run(db: Session, by: str) -> tuple[int, int]:
    """Actualiza el cruce (no hace commit). Devuelve (comprobantes con venta, enlaces que cambiaron)."""
    want = _find(db)
    have = {(a, b): r for a, b, r in db.execute(select(L.external_id, L.saledetail_id, L.rule).where(L.excluded.is_(False)))}
    gone, new = [k for k in have if want.get(k) != have[k]], [k for k in want if have.get(k) != want[k]]
    for i in range(0, len(gone), 500):
        db.execute(delete(L).where(tuple_(L.external_id, L.saledetail_id).in_(gone[i:i + 500])))
    now = datetime.now().replace(microsecond=0)
    for i in range(0, len(new), 1000):
        db.execute(insert(L), [{"external_id": a, "saledetail_id": b, "rule": want[a, b], "excluded": False, "upd_by": by, "upd_time": now} for a, b in new[i:i + 1000]])
    return len({a for a, _ in want}), len(gone) + len(new)


def of_sale(db: Session, sale_id: int) -> list[tuple[EDocExternal, dict[int, int]]]:
    """Comprobantes de Unify de una venta, con la cantidad que lleva cada producto."""
    if not ready():
        return []
    out: dict[int, tuple[EDocExternal, dict[int, int]]] = {}
    for d, ln, qty in db.execute(select(X, SaleDetail.id, SaleDetail.quantity).join(L, L.external_id == X.id).join(SaleDetail, SaleDetail.id == L.saledetail_id)
                                 .where(SaleDetail.sale_id == sale_id, L.excluded.is_(False), edoc_notes.not_voided_external(X.id)).order_by(X.id)):
        out.setdefault(d.id, (d, {}))[1][ln] = qty
    return list(out.values())
