"""Cálculo de préstamos personales, igual que GNSIS NEXT (deducido de sus préstamos reales):

- Interés simple que se cobra una sola vez sobre el monto: interés = monto × tasa %, sin importar el número
  de cuotas (S/ 400 al 17 % en 2 cuotas → interés S/ 68, cuotas de 234 = 200 capital + 34 interés).
- Capital e interés se reparten en partes iguales; la última cuota absorbe el redondeo (GNSIS NEXT lo perdía:
  S/ 200 en 17 cuotas daba 233.92 en vez de 234).
- La primera cuota vence el «día de pago» del mes siguiente a la aprobación (más los meses de gracia); si el mes
  no tiene ese día, el último día del mes.
"""

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")


def r2(v: Decimal) -> Decimal:
    return v.quantize(CENT, ROUND_HALF_UP)


@dataclass
class Row:
    num: int
    due_date: date
    capital: Decimal
    interest: Decimal

    @property
    def total(self) -> Decimal:
        return self.capital + self.interest


def add_months(d: date, months: int, day: int) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(day, calendar.monthrange(y, m)[1]))


def schedule(amount: Decimal, rate: Decimal, count: int, payment_day: int, start: date, grace: int = 0) -> list[Row]:
    return split(amount, r2(amount * rate / 100), count, payment_day, start, grace)


def split(amount: Decimal, interest: Decimal, count: int, payment_day: int, start: date, grace: int = 0) -> list[Row]:
    """Reparte un capital y un interés ya conocidos en partes iguales (la primera vence el mes siguiente a ``start``)."""
    def part(total: Decimal) -> Decimal:
        p = r2(total / count)
        # con montos muy chicos el redondeo hacia arriba se pasaría del total
        return p if p * (count - 1) <= total else (total / count).quantize(CENT, ROUND_DOWN)
    cap, inte = part(amount), part(interest)
    rows = []
    for n in range(1, count + 1):
        last = n == count
        rows.append(Row(n, add_months(start, n + grace, payment_day),
                        amount - cap * (count - 1) if last else cap, interest - inte * (count - 1) if last else inte))
    return rows
