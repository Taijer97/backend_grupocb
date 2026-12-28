"""De qué almacén salió cada producto vendido y, por eso, qué empresa debe emitir su comprobante.

La tienda vende de su propio stock, que le llega de los almacenes. Cada almacén es de una empresa (``edoc_warehouse``):

- Equipo con serie: el último almacén que lo envió a una tienda; si no tiene traslados, el almacén donde se compró.
- Producto sin serie: los almacenes que lo enviaron a la tienda (también a través de otras tiendas). Si son de varias
  empresas no hay cómo saberlo: lo elige quien registra.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    Buy, BuyDetail, EDocIssuer, EDocWarehouse, InvUnit, InvUnitTransfer, OrgLocation, StockTransference, StockTransferenceDetail,
)

OK, CHOOSE, UNASSIGNED = "OK", "ELEGIR", "SIN_EMPRESA"


@dataclass
class Line:
    key: int
    product_id: int
    quantity: int
    unit_ids: list[int] = field(default_factory=list)


@dataclass
class Part:
    """Una cantidad de una línea y su empresa. Una línea con equipos de dos empresas da dos partes."""

    key: int
    quantity: int
    issuer_id: int | None
    state: str  # OK | ELEGIR | SIN_EMPRESA
    options: list[int]
    warehouses: list[str]
    units: list[int] = field(default_factory=list)  # equipos con serie de esta parte


def _unit_warehouse(db: Session, unit_ids: list[int], warehouses: set[int]) -> dict[int, int]:
    if not unit_ids:
        return {}
    out = {u: loc for u, loc in db.execute(select(InvUnit.id, Buy.location_id).join(BuyDetail, BuyDetail.id == InvUnit.purchase_order_line_id)
                                           .join(Buy, Buy.id == BuyDetail.buy_id).where(InvUnit.id.in_(unit_ids))) if loc in warehouses}
    T, D = StockTransference, StockTransferenceDetail
    for u, src, dst in db.execute(select(InvUnitTransfer.unit_id, T.from_location_id, T.to_location_id)
                                  .join(D, D.id == InvUnitTransfer.inventory_transfer_line_id).join(T, T.id == D.transference_id)
                                  .where(InvUnitTransfer.unit_id.in_(unit_ids), T.deleted.is_(False)).order_by(T.id)):
        if src in warehouses and dst not in warehouses:
            out[u] = src
    return out


def _product_warehouses(db: Session, location_id: int, product_ids: set[int], warehouses: set[int], until: date | None) -> dict[int, set[int]]:
    if not product_ids:
        return {}
    T, D = StockTransference, StockTransferenceDetail
    conds = [D.product_id.in_(product_ids), T.deleted.is_(False)]
    if until:
        conds.append(T.date <= until)
    into: dict[tuple[int, int], set[int]] = defaultdict(set)  # (producto, destino) → orígenes
    for p, src, dst in db.execute(select(D.product_id, T.from_location_id, T.to_location_id).join(T, T.id == D.transference_id)
                                  .where(*conds).distinct()):
        into[p, dst].add(src)
    out: dict[int, set[int]] = {}
    for p in product_ids:
        found, seen, todo = set(), {location_id}, [location_id]
        while todo:
            for src in into.get((p, todo.pop()), ()):
                if src in warehouses:
                    found.add(src)
                elif src not in seen:
                    seen.add(src)
                    todo.append(src)
        out[p] = found or {s for (q, _), srcs in into.items() if q == p for s in srcs if s in warehouses}
    rest = [p for p, w in out.items() if not w]
    if rest:  # nunca se trasladó: dónde se compró
        for p, loc in db.execute(select(BuyDetail.product_id, Buy.location_id).join(Buy, Buy.id == BuyDetail.buy_id)
                                 .where(BuyDetail.product_id.in_(rest)).distinct()):
            if loc in warehouses:
                out[p].add(loc)
    return out


def split(db: Session, location_id: int, lines: list[Line], chosen: dict[int, int] | None = None, until: date | None = None) -> list[Part]:
    """Reparte las líneas entre empresas. ``chosen``: empresa elegida para una línea sin origen seguro."""
    chosen = chosen or {}
    names = dict(db.execute(select(OrgLocation.id, OrgLocation.name).where(OrgLocation.warehouse_id.is_not(None))).all())
    owner = dict(db.execute(select(EDocWarehouse.location_id, EDocWarehouse.issuer_id)).all())
    everyone = list(db.scalars(select(EDocIssuer.id).order_by(EDocIssuer.id)))
    units = _unit_warehouse(db, [u for ln in lines for u in ln.unit_ids], set(names))
    loose = {ln.product_id for ln in lines if len([u for u in ln.unit_ids if u in units]) < ln.quantity}
    products = _product_warehouses(db, location_id, loose, set(names), until)
    parts: dict[tuple, Part] = {}
    for ln in lines:
        groups: dict[frozenset, int] = defaultdict(int)
        mine: dict[frozenset, list[int]] = defaultdict(list)
        rest = frozenset(products.get(ln.product_id, ()))
        for u in ln.unit_ids:
            if u in units:
                groups[frozenset([units[u]])] += 1
            mine[frozenset([units[u]]) if u in units else rest].append(u)
        left = ln.quantity - sum(groups.values())
        if left > 0:
            groups[rest] += left
        for locs, qty in groups.items():
            owners = {owner.get(x) for x in locs}
            options = everyone if not locs else sorted(o for o in owners if o)
            if None in owners:
                state, issuer = UNASSIGNED, None
            elif len(owners) == 1:
                state, issuer = OK, options[0]
            else:
                issuer = chosen.get(ln.key) if chosen.get(ln.key) in options else None
                state = CHOOSE
            wh = sorted(names[x] for x in locs if state != UNASSIGNED or owner.get(x) is None)
            same = parts.get((ln.key, state, issuer, tuple(options)))
            if same:
                same.quantity += qty
                same.units += mine[locs]
                same.warehouses = sorted({*same.warehouses, *wh})
            else:
                parts[ln.key, state, issuer, tuple(options)] = Part(ln.key, qty, issuer, state, list(options), wh, mine[locs])
    return list(parts.values())
