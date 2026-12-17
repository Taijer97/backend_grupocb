"""Lectura del reporte REM009 «Reporte de utilidad» que devuelve la UGEL con lo descontado por planilla.

Es un listado impreso de ancho fijo (Latin-1, CRLF, salto de página \\f), con la cabecera repetida en cada página:

    REM009.SQR                                    PERIODO: 12-2026
    CODIGO DE PLANILLA                            FECHA  :13/12/2026
    RZPAN       SERVIDOR          PLAZA APELLIDOS Y NOMBRES             G-S  Q TS F D NivMag  MULIPLESCB
    EN-18-2-460 1234567890-305008 0000 APELLIDOS NOMBRES                00-  72 2 2 * G      680.00

``SERVIDOR`` empieza con el código modular (10 dígitos). El nombre viene recortado a 31 caracteres y con la
Ñ escrita como «¥» (página de códigos DOS). Al final: ``TOTAL de Registros Procesados ...    425``.
El nombre del archivo empieza con el código de descuento de la entidad (p. ej. ``1535-CB-DIC2026.txt``).
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

LINE = re.compile(r"^(?P<rzpan>[A-Z]{2}-\S+)\s+(?P<codmod>\d{10})-\S+\s+\d{4}\s(?P<name>.{1,31}?)\s{2,}.*?\s(?P<amount>[\d,]+\.\d\d)\s*$")
PERIOD = re.compile(r"PERIODO:\s*(\d{1,2})-(\d{4})")
DATE = re.compile(r"FECHA\s*:\s*(\d{2}/\d{2}/\d{4})")
TOTAL = re.compile(r"TOTAL de Registros Procesados\D*(\d+)")
ENTITY = re.compile(r"\*\*\*\s*(.+?)\s*\*\*\*")


@dataclass
class UgelLine:
    codmod: str
    name: str
    amount: Decimal


@dataclass
class UgelReport:
    year: int
    month: int
    report_date: date | None
    entity: str | None
    discountcode: str | None
    declared_count: int | None
    record_count: int  # líneas leídas (un servidor con dos plazas cuenta dos)
    lines: list[UgelLine]


class UgelFormatError(ValueError):
    pass


def parse(filename: str, content: str) -> UgelReport:
    text = content.replace("¥", "Ñ").replace("\f", "\n")
    period = PERIOD.search(text)
    if not period:
        raise UgelFormatError("No parece un reporte de descuentos de la UGEL: falta la línea «PERIODO: MM-AAAA»")
    month, year = int(period[1]), int(period[2])
    if not 1 <= month <= 12:
        raise UgelFormatError(f"Periodo no válido: {period[0]}")
    d = DATE.search(text)
    total = TOTAL.search(text)
    entity = ENTITY.search(text)
    code = re.match(r"\s*(\d{3,5})\D", filename or "")
    lines: dict[str, UgelLine] = {}
    records = 0
    for raw in text.splitlines():
        m = LINE.match(raw.rstrip())
        if not m:
            continue
        records += 1
        amount = Decimal(m["amount"].replace(",", ""))
        line = lines.get(m["codmod"])
        if line:  # mismo servidor en dos plazas: se suma
            line.amount += amount
        else:
            lines[m["codmod"]] = UgelLine(m["codmod"], " ".join(m["name"].split()), amount)
    if not lines:
        raise UgelFormatError("El archivo no tiene líneas de descuento reconocibles")
    return UgelReport(
        year=year, month=month,
        report_date=datetime.strptime(d[1], "%d/%m/%Y").date() if d else None,
        entity=entity[1] if entity else None,
        discountcode=code[1] if code else None,
        declared_count=int(total[1]) if total else None,
        record_count=records,
        lines=list(lines.values()),
    )
