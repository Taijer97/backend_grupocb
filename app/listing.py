"""Orden y filtros por columna de las tablas de listado.

Cada lista declara sus columnas una vez y de ahí salen los parámetros de la consulta, ya validados::

    TABLE = Table([Supplier.name, Supplier.id], Supplier.id, name=Text(Supplier.name), total=Number(Buy.total), date=Day(Buy.date), state=Sort(Buy.status))

    def list_x(t: Listing = Depends(TABLE)): ...  t.where(stmt) ; t.order(stmt)

``sort`` es la columna, con «-» delante si es descendente. ``Text`` filtra por contenido (cada palabra, en cualquier orden),
``Number`` por rango (``total_min``, ``total_max``) y ``Day`` por fechas (``date_from``, ``date_to``); ``Sort`` solo ordena.
"""

import inspect
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi import Query


@dataclass(frozen=True)
class Sort:
    expr: Any
    having: bool = field(default=False, kw_only=True)  # es una suma o un conteo de la consulta agrupada

    def params(self, key: str) -> dict[str, tuple[type, str]]:
        return {}

    def conditions(self, key: str, values: dict[str, Any]) -> list:
        return []


@dataclass(frozen=True)
class Text(Sort):
    def params(self, key):
        return {key: (str, "contiene")}

    def conditions(self, key, values):
        return [self.expr.ilike(f"%{word}%") for word in (values[key] or "").split()]


@dataclass(frozen=True)
class Number(Sort):
    def params(self, key):
        return {f"{key}_min": (Decimal, "desde"), f"{key}_max": (Decimal, "hasta")}

    def conditions(self, key, values):
        lo, hi = values[f"{key}_min"], values[f"{key}_max"]
        return ([self.expr >= lo] if lo is not None else []) + ([self.expr <= hi] if hi is not None else [])


@dataclass(frozen=True)
class Day(Sort):
    def params(self, key):
        return {f"{key}_from": (date, "desde"), f"{key}_to": (date, "hasta")}

    def conditions(self, key, values):
        lo, hi = values[f"{key}_from"], values[f"{key}_to"]
        # hasta el final de ese día, también cuando la columna guarda la hora
        return ([self.expr >= lo] if lo else []) + ([self.expr < hi + timedelta(days=1)] if hi else [])


class Table:
    """Dependencia de FastAPI con los parámetros de todas las columnas."""

    def __init__(self, default: list, tie, **columns: Sort):
        self.default, self.tie, self.columns = default, tie, columns
        found = {"sort": (str | None, Query(None, pattern=f"^-?({'|'.join(columns)})$", description="Columna; con «-» delante, descendente"))}
        for key, col in columns.items():
            for name, (kind, text) in col.params(key).items():
                found[name] = (kind | None, Query(None, description=text))
        self.__signature__ = inspect.Signature([inspect.Parameter(n, inspect.Parameter.KEYWORD_ONLY, annotation=a, default=d) for n, (a, d) in found.items()])

    def __call__(self, **values) -> "Listing":
        return Listing(self, values)


@dataclass
class Listing:
    table: Table
    values: dict[str, Any]

    def conditions(self, having: bool = False) -> list:
        return [c for key, col in self.table.columns.items() if col.having == having for c in col.conditions(key, self.values)]

    def where(self, stmt):
        return stmt.where(*self.conditions()) if self.conditions() else stmt

    def having(self, stmt):
        return stmt.having(*self.conditions(having=True)) if self.conditions(having=True) else stmt

    def order(self, stmt):
        sort = self.values["sort"]
        if not sort:
            return stmt.order_by(*self.table.default)
        way = (lambda c: c.desc()) if sort.startswith("-") else (lambda c: c.asc())
        return stmt.order_by(way(self.table.columns[sort.lstrip("-")].expr), way(self.table.tie))
