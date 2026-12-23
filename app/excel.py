"""Texto seguro en los Excel que descarga el sistema."""

from collections.abc import Iterable

from openpyxl.cell import WriteOnlyCell


def plain(ws, values: Iterable) -> list:
    """Fila lista para ``ws.append`` en la que ningún texto se vuelve fórmula.

    openpyxl guarda como fórmula cualquier texto que empiece con «=»: un nombre o una nota escritos así se ejecutarían
    al abrir el archivo. Aquí quedan como texto tal cual. Las fórmulas propias (totales) se agregan sin pasar por aquí.
    """
    out = []
    for v in values:
        if isinstance(v, str) and v.startswith("="):
            cell = WriteOnlyCell(ws, value=v)
            cell.data_type = "s"
            cell.quotePrefix = True  # sigue siendo texto aunque se edite la celda en Excel
            v = cell
        out.append(v)
    return out
