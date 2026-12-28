"""Lector mínimo de Excel antiguo (.xls, BIFF8): solo los valores de la primera hoja.

openpyxl no abre .xls y el reporte de Unify viene así. Cubre lo que trae ese reporte (textos y números) y lo que
queda si alguien lo abre y lo vuelve a guardar en Excel (RK, MULRK, LABEL, resultados numéricos de fórmulas).
El archivo lo sube una persona: todo lo que no cuadre termina en ``XlsError``, nunca en un bucle sin fin.
"""

import struct

FREE = 0xFFFFFFFA  # desde aquí son marcas (fin de cadena, libre…), no sectores
MAX_CELLS = 5_000_000


class XlsError(ValueError):
    pass


def _workbook(b: bytes) -> bytes:
    """Saca el flujo «Workbook» del contenedor OLE2."""
    if b[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise XlsError("El archivo no es un Excel .xls")
    shift = struct.unpack_from("<H", b, 30)[0]
    if shift not in (9, 12):
        raise XlsError("Excel dañado")
    size = 1 << shift
    dir_start, _, cutoff, _, _, difat = struct.unpack_from("<IIIIII", b, 48)
    total = len(b) // size + 1

    def sector(i: int) -> bytes:
        return b[(i + 1) * size:(i + 2) * size].ljust(size, b"\0")

    per = size // 4
    heads = list(struct.unpack_from("<109I", b, 76))
    seen = 0
    while difat < FREE:  # archivos de más de ~7 MB
        nums = struct.unpack(f"<{per}I", sector(difat))
        heads += nums[:-1]
        difat = nums[-1]
        seen += 1
        if seen > total:
            raise XlsError("Excel dañado")
    fat: list[int] = []
    for i in heads:
        if i < FREE:
            if i > total:
                raise XlsError("Excel dañado")
            fat += struct.unpack(f"<{per}I", sector(i))

    def chain(i: int) -> bytes:
        out, n = [], 0
        while i < FREE:
            if i >= len(fat) or n > total:
                raise XlsError("Excel dañado")
            out.append(sector(i))
            i = fat[i]
            n += 1
        return b"".join(out)

    directory = chain(dir_start)
    for p in range(0, len(directory), 128):
        e = directory[p:p + 128]
        n = struct.unpack_from("<H", e, 64)[0]
        if e[:max(0, min(n, 64) - 2)].decode("utf-16le", "ignore") == "Workbook":
            start, length = struct.unpack_from("<II", e, 116)
            if length < cutoff:
                raise XlsError("El Excel está vacío")
            return chain(start)[:length]
    raise XlsError("El archivo no tiene una hoja de Excel legible")


def _records(wb: bytes, p: int = 0):
    while p + 4 <= len(wb):
        kind, n = struct.unpack_from("<HH", wb, p)
        yield kind, wb[p + 4:p + 4 + n], p
        p += 4 + n


def _strings(chunks: list[bytes]) -> list[str]:
    """Tabla de textos compartidos (SST). Un texto puede seguir en el registro siguiente, que repite el byte de formato."""
    count = struct.unpack_from("<I", chunks[0], 4)[0]
    c, p, out = 0, 8, []

    def take(n: int) -> bytes:
        nonlocal c, p
        got = b""
        while len(got) < n:
            if p >= len(chunks[c]):
                c, p = c + 1, 0
            part = chunks[c][p:p + n - len(got)]
            got += part
            p += len(part)
        return got

    for _ in range(count):
        if p >= len(chunks[c]):
            c, p = c + 1, 0
            if c >= len(chunks):
                break
        n, flags = struct.unpack("<HB", take(3))
        runs = struct.unpack("<H", take(2))[0] if flags & 8 else 0
        ext = struct.unpack("<I", take(4))[0] if flags & 4 else 0
        wide, text = flags & 1, ""
        while n:
            if p >= len(chunks[c]):
                c, p = c + 1, 0
                wide = chunks[c][0] & 1
                p = 1
            k = min(n, (len(chunks[c]) - p) // (2 if wide else 1))
            if k <= 0:
                raise XlsError("Excel dañado")
            raw = chunks[c][p:p + k * (2 if wide else 1)]
            text += raw.decode("utf-16le" if wide else "latin-1", "replace")
            p += len(raw)
            n -= k
        take(runs * 4 + ext)
        out.append(text)
    return out


def _rk(v: int) -> float:
    x = float((v if v < 1 << 31 else v - (1 << 32)) >> 2) if v & 2 else struct.unpack("<d", struct.pack("<II", 0, v & 0xFFFFFFFC))[0]
    return x / 100 if v & 1 else x


def read_rows(data: bytes) -> list[list]:
    """Filas de la primera hoja; las celdas vacías quedan en None."""
    try:
        return _rows(_workbook(data))
    except (struct.error, IndexError, MemoryError, OverflowError) as e:
        raise XlsError("Excel dañado") from e


def _rows(wb: bytes) -> list[list]:
    sheet, sst, last = None, [], None
    for kind, d, _ in _records(wb):
        if kind == 0x0809 and struct.unpack_from("<H", d, 0)[0] != 0x0600:
            raise XlsError("Versión de Excel demasiado antigua: ábrelo y guárdalo como .xlsx")
        if kind == 0x002F:
            raise XlsError("El Excel tiene contraseña")
        if kind == 0x0085 and sheet is None:
            sheet = struct.unpack_from("<I", d, 0)[0]
        if kind == 0x00FC or (kind == 0x003C and last == 0x00FC):
            sst.append(d)
            kind = 0x00FC
        last = kind
        if kind == 0x000A:
            break
    if sheet is None:
        raise XlsError("El Excel no tiene hojas")
    text = _strings(sst) if sst else []
    cells: dict[int, dict[int, object]] = {}
    n = 0
    for kind, d, _ in _records(wb, sheet):
        if kind == 0x000A:
            break
        if kind not in (0x00FD, 0x0203, 0x027E, 0x00BD, 0x0204, 0x0006):
            continue
        r, c = struct.unpack_from("<HH", d, 0)
        row = cells.setdefault(r, {})
        if kind == 0x00FD:
            row[c] = text[struct.unpack_from("<I", d, 6)[0]]
        elif kind == 0x0203:
            row[c] = struct.unpack_from("<d", d, 6)[0]
        elif kind == 0x027E:
            row[c] = _rk(struct.unpack_from("<I", d, 6)[0])
        elif kind == 0x00BD:
            for k in range((len(d) - 6) // 6):
                row[c + k] = _rk(struct.unpack_from("<I", d, 4 + k * 6 + 2)[0])
        elif kind == 0x0204:
            size, wide = struct.unpack_from("<HB", d, 6)
            row[c] = d[9:9 + size * (2 if wide & 1 else 1)].decode("utf-16le" if wide & 1 else "latin-1", "replace")
        elif d[12:14] != b"\xff\xff":
            row[c] = struct.unpack_from("<d", d, 6)[0]
        n += 1
        if n > MAX_CELLS:
            raise XlsError("El Excel es demasiado grande")
    if not cells:
        return []
    return [[cells.get(r, {}).get(c) for c in range(max(cells.get(r, {-1: 0})) + 1)] for r in range(max(cells) + 1)]
