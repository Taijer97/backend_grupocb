"""Comprobantes importados del Excel de Unify (.xls antiguo o .xlsx). Los datos son inventados."""

import io
import struct
from datetime import date
from decimal import Decimal as D

import pytest
from openpyxl import Workbook

from app.database import SessionLocal
from app.models import AuditLog, Credit, EDocExternal, EDocExternalLine, EDocIssuer, InvUnit, InvUnitIdentifier, Product, Sale, SaleDetail
from app.services.xls import XlsError, read_rows

HEAD = ["Fecha Documento", "Fecha Venc. Opcional", "BOL/FACT", "Serie", "Número", "R.Fecha", "R.Doc", "R.Número", "Doc", "NUMERO RUC", "Razón Social",
        "B.Imp.", "I.G.V.", "Exonerado", "Total", "Glosa", "Punto de venta"]


def _r(number, doc="01234567", total=1500.0, day="03/12/2026", kind="03", series="B001", ref="-", doc_type=1.0, glosa="IMPRESORA\nN° Serie: ABC123", point="PUCALLPA"):
    return [day, day, kind, series, f"{number:08d}", None, None, ref, doc_type, doc, "CLIENTE ÑANDÚ", 0.0, 0.0, total, total, glosa, point]


def _difat(nf: int) -> int:
    return max(0, -(-(nf - 109) // 127))


def _xls(rows, chunk=8000) -> bytes:
    """Un .xls como el de Unify: textos en la tabla compartida (partida en registros CONTINUE) y números sueltos."""
    rec = lambda t, d: struct.pack("<HH", t, len(d)) + d  # noqa: E731
    texts = list(dict.fromkeys(v for r in rows for v in r if isinstance(v, str)))
    index = {t: i for i, t in enumerate(texts)}
    sst, cont = struct.pack("<II", len(texts), len(texts)), []
    for t in texts:
        wide = any(ord(c) > 255 for c in t)
        body = t.encode("utf-16le" if wide else "latin-1")
        sst += struct.pack("<HB", len(t), wide)
        if len(sst) + len(body) > chunk:  # el texto sigue en el registro siguiente, que repite el formato
            cut = 2 * (len(t) // 2) if wide else len(t) // 2
            cont.append(sst + body[:cut])
            sst, body = bytes([wide]), body[cut:]
        sst += body
    cont.append(sst)
    bof = lambda k: rec(0x809, struct.pack("<HHHHII", 0x600, k, 0, 0, 0, 0))  # noqa: E731
    glob = lambda pos: bof(5) + rec(0x85, struct.pack("<IHBB", pos, 0, 1, 0) + b"H") + rec(0xFC, cont[0]) + b"".join(rec(0x3C, c) for c in cont[1:]) + rec(0xA, b"")  # noqa: E731
    sheet = bytearray(bof(16))
    for i, r in enumerate(rows):
        for j, v in enumerate(r):
            if isinstance(v, str):
                sheet += rec(0xFD, struct.pack("<HHHI", i, j, 0, index[v]))
            elif v is not None:
                sheet += rec(0x203, struct.pack("<HHHd", i, j, 0, v))
    wb = glob(len(glob(0))) + sheet + rec(0xA, b"")
    size = max(len(wb), 4096)
    wb = wb.ljust(size, b"\0")
    n = -(-size // 512)
    nf = next(k for k in range(1, 1000) if k * 128 >= n + 1 + k + _difat(k))
    wb = wb.ljust(n * 512, b"\0")
    fat = [i + 1 for i in range(n)]
    fat[-1] = 0xFFFFFFFE
    fat += [0xFFFFFFFE] + [0xFFFFFFFD] * nf + [0xFFFFFFFC] * _difat(nf)
    fat += [0xFFFFFFFF] * (nf * 128 - len(fat))
    entry = lambda name, kind, start, length: (name.encode("utf-16le").ljust(64, b"\0") + struct.pack("<HBB", len(name) * 2 + 2, kind, 1) + b"\xff" * 12  # noqa: E731
                                               + b"\0" * 36 + struct.pack("<IQ", start, length))
    directory = (entry("Root Entry", 5, 0xFFFFFFFE, 0) + entry("Workbook", 2, 0, size)).ljust(512, b"\0")
    header = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\0" * 10
              + struct.pack("<IIIIIIII", nf, n, 0, 4096, 0xFFFFFFFE, 0, n + 1 + nf if _difat(nf) else 0xFFFFFFFE, _difat(nf))
              + b"".join(struct.pack("<I", n + 1 + k if k < nf else 0xFFFFFFFF) for k in range(109)))
    more = b""  # sectores de la FAT que no caben en la cabecera: archivos de más de ~7 MB
    for j in range(_difat(nf)):
        ids = [n + 1 + k for k in range(109 + j * 127, min(nf, 109 + (j + 1) * 127))]
        more += struct.pack("<128I", *ids, *[0xFFFFFFFF] * (127 - len(ids)), n + 1 + nf + j + 1 if j + 1 < _difat(nf) else 0xFFFFFFFE)
    return header + wb + directory + struct.pack(f"<{nf * 128}I", *fat) + more


def _xlsx(rows) -> bytes:
    wb = Workbook()
    for r in rows:
        wb.active.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@pytest.fixture
def issuers(client):
    with SessionLocal() as db:
        ids = []
        for ruc, name in (("20999999991", "UNIFY UNO"), ("20999999992", "UNIFY DOS")):
            i = db.query(EDocIssuer).filter_by(ruc=ruc).first() or EDocIssuer(ruc=ruc, name=name, environment="OFF")
            db.add(i)
            db.flush()
            ids.append(i.id)
        db.commit()
    yield ids
    with SessionLocal() as db:
        db.query(EDocExternal).delete()
        db.query(EDocIssuer).filter(EDocIssuer.id.in_(ids)).delete()
        db.commit()


def _send(client, auth, issuer, data, step="import"):
    return client.post(f"/api/edocs/external/{step}?issuer_id={issuer}", headers={**auth, "Content-Type": "application/octet-stream"}, content=data)


def test_reader():
    rows = [HEAD] + [_r(k, glosa=f"PRODUCTO {k} " + ("☑" if k % 3 == 0 else "x") * 90) for k in range(1, 400)]
    for chunk in (8000, 2011, 900):
        assert read_rows(_xls(rows, chunk)) == rows
    big = [HEAD] + [_r(k, glosa=f"{k} " + "producto " * 850) for k in range(1, 1100)]
    assert len(_xls(big)) > 8_000_000 and read_rows(_xls(big)) == big
    good = _xls(rows)
    for wrong in (b"", b"hola", good[:300], good[:5000], b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\xff" * 2000):
        with pytest.raises(XlsError):
            read_rows(wrong)


def test_import(client, auth, issuers):
    one, two = issuers
    rows = [HEAD, [], _r(9), _r(10, 41234567.0, 2300.5, glosa="LAPTOP"), _r(231, 20123456789.0, 13000.0, "07/12/2026", "01", "F001", doc_type=6.0),
            _r(33, 20123456789.0, 13000.0, "07/12/2026", "07", "FC01", "F001-00000229", 6.0, point="CONTAMANA")]
    r = _send(client, auth, one, _xls(rows), "preview")
    assert r.status_code == 200, r.json()
    d = r.json()["data"]
    assert (d["total"], d["new"], d["existing"], d["amount"], d["date_from"], d["date_to"]) == (4, 4, 0, "3800.50", "2026-12-03", "2026-12-07")
    assert d["last"] == {"B001": 10, "F001": 231, "FC01": 33} and d["points"] == {"PUCALLPA": 3, "CONTAMANA": 1}
    with SessionLocal() as db:
        assert db.query(EDocExternal).count() == 0  # la revisión no guarda
    assert _send(client, auth, one, _xls(rows)).json()["data"]["new"] == 4
    r = _send(client, auth, one, _xlsx([*rows, _r(11)])).json()["data"]  # guardado como .xlsx y con fechas repetidas
    assert (r["new"], r["existing"]) == (1, 4)

    get = lambda **q: client.get("/api/edocs", headers=auth, params=q).json()  # noqa: E731
    own, unify = get(source="SISTEMA"), get(source="UNIFY")
    assert unify["total"] == 5 and get()["total"] == own["total"] + 5
    assert [x["label"] for x in unify["data"]] == ["F001-000231", "FC01-000033", "B001-000011", "B001-000010", "B001-000009"]
    assert unify["data"][4] | {"id": 0} == unify["data"][4] | {"id": 0, "source": "UNIFY", "client_doc": "01234567", "client_name": "CLIENTE ÑANDÚ", "sale_id": None, "status": None}
    assert get(q="abc123")["total"] == 4 and get(q="B001-10", source="UNIFY")["total"] == 1 and get(kind="07", source="UNIFY")["total"] == 1
    assert get(source="UNIFY", state="ACEPTADO")["total"] == get(source="UNIFY", environment="BETA")["total"] == 0
    assert get(source="UNIFY", date_from="2026-12-07")["total"] == 2 and get(source="UNIFY", issuer_id=two)["total"] == 0
    seen = [(x["source"], x["id"]) for p in range(1, 60) for x in get(page=p, take=3)["data"]]
    assert len(seen) == len(set(seen)) == get()["total"]

    d = client.get(f"/api/edocs/external/{unify['data'][1]['id']}", headers=auth).json()["data"]
    assert (d["kind"], d["ref"], d["point"], d["client_doc"]) == ("07", "F001-00000229", "CONTAMANA", "20123456789")
    info = client.get("/api/edocs/external", headers=auth).json()["data"]
    assert info["missing"] is None and next(i for i in info["issuers"] if i["issuer_id"] == one)["count"] == 5

    # empresa equivocada, en los dos sentidos
    assert _send(client, auth, two, _xls(rows)).status_code == 409
    assert _send(client, auth, one, _xls([HEAD, _r(12), _r(9, "07654321")])).status_code == 409
    with SessionLocal() as db:
        assert db.query(EDocExternal).count() == 5
        assert db.query(AuditLog).filter(AuditLog.title == "Importó comprobantes de Unify").count() == 2
    assert client.delete(f"/api/edocs/external/issuer/{one}", headers=auth).json()["data"] == 5
    assert get()["total"] == own["total"]


def test_rejects(client, auth, issuers):
    for data in (b"", b"hola", _xls([HEAD]), _xls([["Fecha", "Total"], ["1", 2.0]]), _xls([HEAD, _r(1, kind="99")]), _xls([HEAD, _r(1, day="ayer")]),
                 _xls([HEAD, _r(1), _r(1, total=9.0)]), b"PK\x03\x04roto"):
        assert _send(client, auth, issuers[0], data).status_code == 422, data[:20]
    assert _send(client, auth, 99999, _xls([HEAD, _r(1)])).status_code == 422
    assert _send(client, {}, issuers[0], _xls([HEAD, _r(1)])).status_code == 401
    with SessionLocal() as db:
        assert db.query(EDocExternal).count() == 0


def _contract(db, n, day, dni, prices, serial=None):
    """Un contrato inventado con sus productos; ``serial`` va en el primero."""
    s0 = db.query(Sale).filter(Sale.credit_id.is_not(None)).first()
    c0 = db.get(Credit, s0.credit_id)
    copy = lambda o, **k: type(o)(**{a.key: getattr(o, a.key) for a in type(o).__mapper__.column_attrs if a.key != "id"} | k)  # noqa: E731
    c = copy(c0, date=day, voucher_num=880000 + n, contract_id=None, deleted=False, paid=False)
    db.add(c)
    db.flush()
    s = copy(s0, date=day, voucher_num=880000 + n, credit_id=c.id, cus_idn=dni, customer_id=s0.customer_id, deleted=False)
    db.add(s)
    db.flush()
    ids = []
    for p in prices:
        ln = SaleDetail(sale_id=s.id, product_id=db.query(Product.id).first()[0], quantity=1, price=p, total=p, description=f"PRODUCTO {p}")
        db.add(ln)
        db.flush()
        ids.append(ln.id)
    if serial:
        i = db.query(InvUnitIdentifier).join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id).filter(InvUnit.sales_order_line_id.is_(None)).first()
        db.get(InvUnit, i.unit_id).sales_order_line_id = ids[0]
        i.value = serial
    db.commit()
    return c.id, s.id, ids


@pytest.fixture
def contracts(client, issuers):
    with SessionLocal() as db:
        free = db.query(InvUnitIdentifier.id, InvUnitIdentifier.value, InvUnitIdentifier.unit_id).join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id).filter(InvUnit.sales_order_line_id.is_(None)).first()
        d = date(2026, 12, 3)
        made = [_contract(db, 1, d, "71000001", [1500, 900], "ZZ-SERIE77"), _contract(db, 2, d, "71000002", [2000, 700]), _contract(db, 3, d, "71000003", [450]),
                _contract(db, 4, date(2026, 10, 1), "71000004", [610, 620])]
    yield made
    with SessionLocal() as db:
        db.query(EDocExternalLine).delete()
        if free:
            db.get(InvUnitIdentifier, free[0]).value = free[1]
            db.get(InvUnit, free[2]).sales_order_line_id = None
        for c, s, lines in made:
            db.query(SaleDetail).filter(SaleDetail.sale_id == s).delete()
            db.query(Sale).filter(Sale.id == s).delete()
            db.query(Credit).filter(Credit.id == c).delete()
        db.commit()


def test_match_with_contracts(client, auth, issuers, contracts):
    one = issuers[0]
    (c1, s1, l1), (c2, s2, l2), (c3, s3, l3), (c4, _, _) = contracts
    counts = lambda: {x["state"]: x["count"] for x in client.get("/api/credits/emission", headers=auth).json()["data"]["states"]}  # noqa: E731
    credit = lambda c: client.get(f"/api/credits/{c}", headers=auth).json()["data"]  # noqa: E731
    start = counts()
    assert credit(c1)["emission"] == "SIN_EMITIR" and credit(c4)["emission"] == "SIN_EMITIR"  # todos los contratos, sin límite de fecha
    assert client.get("/api/credits/emission", headers=auth).json()["data"]["since"] is None
    rows = [HEAD,
            _r(1, "71000001", 1490.0, "05/12/2026", glosa="IMPRESORA\nN° Serie: ZZSERIE77"),  # por serie, aunque el importe difiera
            _r(2, "71000002", 2700.0, "20/12/2026"),  # los dos productos juntos
            _r(3, "71000003", 450.0, "04/12/2026"), _r(4, "20123456789", 450.0, "05/12/2026", "07", "BC01", "B001-00000003", 6.0),  # anulada
            _r(5, "71000003", 451.0, "04/12/2026"), _r(6, "71000004", 620.0, "02/10/2026")]
    r = _send(client, auth, one, _xls(rows)).json()["data"]
    assert (r["new"], r["linked"]) == (6, 3)
    a, b, c, old = (credit(x) for x in (c1, c2, c3, c4))
    assert (a["emission"], b["emission"], c["emission"], old["emission"]) == ("PARCIAL", "EMITIDO", "SIN_EMITIR", "PARCIAL")
    assert {D(ln["price"]): (ln["emission"], ln["edocs"]) for ln in a["lines"]} == {D(1500): ("EMITIDO", ["B001-000001"]), D(900): ("SIN_EMITIR", [])}
    now = counts()  # el de octubre también cuenta
    assert (now["EMITIDO"], now["PARCIAL"], now["SIN_EMITIR"]) == (start["EMITIDO"] + 1, start["PARCIAL"] + 2, start["SIN_EMITIR"] - 3)
    for state, n in now.items():
        assert client.get("/api/credits", headers=auth, params={"emission": state}).json()["total"] == n

    # se ve en el contrato y no se puede volver a emitir
    docs = client.get("/api/edocs", headers=auth, params={"sale_id": s2}).json()["data"]
    assert [(d["source"], d["label"]) for d in docs] == [("UNIFY", "B001-000002")]
    parts = client.get(f"/api/edocs/sale/{s1}/split", headers=auth).json()["data"]["parts"]
    assert {p["line"]: p["issued"] for p in parts} == {l1[0]: "B001-000001", l1[1]: None}

    # repetir no cambia nada; una corrección se respeta hasta deshacerla
    assert client.post("/api/edocs/external/match", headers=auth).json()["data"] == {"linked": 3, "changed": 0}
    url = f"/api/edocs/external/{docs[0]['id']}"
    d = client.get(url, headers=auth).json()["data"]
    assert "SETECIENTOS" in d["in_words"] and d["qr_svg"].startswith("<svg") and d["issuer_ruc"]  # lo que necesita la impresión
    assert (d["sales"][0]["credit_id"], len(d["sales"][0]["items"]), d["sales"][0]["by_serial"], d["unlinked"]) == (c2, 2, False, False)
    r = client.put(f"{url}/link", headers=auth, json={"linked": False}).json()["data"]
    assert r["sales"] == [] and r["unlinked"] and credit(c2)["emission"] == "SIN_EMITIR"
    assert client.post("/api/edocs/external/match", headers=auth).json()["data"]["linked"] == 2
    r = client.put(f"{url}/link", headers=auth, json={"linked": True}).json()["data"]
    assert len(r["sales"]) == 1 and credit(c2)["emission"] == "EMITIDO"
    assert client.get("/api/edocs/external", headers=auth).json()["data"]["linked"] == 3
    client.delete(f"/api/edocs/external/issuer/{one}", headers=auth)
    assert credit(c2)["emission"] == "SIN_EMITIR" and counts() == start


def test_each_store_sees_its_own(client, auth, issuers, contracts):
    """Con una tienda elegida: los de sus ventas y, sin venta, los emitidos en su sede."""
    from app.models import Store

    (_, s1, _), *_ = contracts
    with SessionLocal() as db:
        first = db.get(Sale, s1).store_id
        base = db.get(Store, first)
        other = Store(**{a.key: getattr(base, a.key) for a in Store.__mapper__.column_attrs if a.key not in ("id", "name")}, name="TIENDA DE PUCALLPA")
        db.add(other)
        db.commit()
        other = other.id
    try:
        rows = [HEAD, _r(1, "71000001", 1500.0, "05/12/2026"), _r(2, "79999999", 33.0, "05/12/2026"), _r(3, "79999999", 34.0, "05/12/2026", point="LIMA")]
        assert _send(client, auth, issuers[0], _xls(rows)).json()["data"]["linked"] == 1  # las tres primeras salieron en Pucallpa, menos la de Lima

        def seen(store):
            assert client.put("/api/auth/store", headers=auth, json={"store_id": store}).status_code == 200
            data = client.get("/api/edocs", headers=auth, params={"source": "UNIFY"}).json()
            assert data["total"] == len(data["data"])
            return {x["label"]: client.get(f"/api/edocs/external/{x['id']}", headers=auth).status_code for x in data["data"]}

        assert seen(first) == {"B001-000001": 200}  # se vendió en esta tienda, aunque salió en otra sede
        assert seen(other) == {"B001-000002": 200}
        assert len(seen(None)) == 3
        with SessionLocal() as db:
            lima = db.query(EDocExternal.id).filter_by(point="LIMA").scalar()
        seen(other)
        assert client.get(f"/api/edocs/external/{lima}", headers=auth).status_code == 404
    finally:
        client.put("/api/auth/store", headers=auth, json={"store_id": None})
        with SessionLocal() as db:
            db.query(Store).filter(Store.id == other).delete()
            db.commit()
