"""Emisión electrónica: cálculo, firma, envío (con SUNAT simulado) y registro de la venta con comprobante."""

import base64
import io
import json
import struct
import zipfile
import zlib
from datetime import timedelta
from decimal import Decimal as D

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.serialization import pkcs12
from lxml import etree

from app.config import get_settings
from app.database import SessionLocal
from app.models import (
    Credit, EDoc, EDocWarehouse, InvUnit, InvUnitIdentifier, InvUnitTransfer, OrgLocation, Product, Sale, SaleDetail, Stock, StockTransference, StockTransferenceDetail, Warehouse,
)
from app.services import edocs as svc
from app.services import origin

RUC, CLIENT_RUC = "20000000001", "20100070970"
NS = {k or "i": v for k, v in svc.NS.items()}


def _cdr(code="0", text="ha sido aceptada", notes=()):
    xml = (f'<ar:ApplicationResponse xmlns:ar="urn:ar" xmlns:cbc="{NS["cbc"]}" xmlns:cac="{NS["cac"]}">'
           + "".join(f"<cbc:Note>{n}</cbc:Note>" for n in notes)
           + f"<cac:DocumentResponse><cac:Response><cbc:ResponseCode>{code}</cbc:ResponseCode><cbc:Description>{text}</cbc:Description></cac:Response></cac:DocumentResponse></ar:ApplicationResponse>")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("R-x.xml", xml)
    b = base64.b64encode(out.getvalue()).decode()
    return f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><r><applicationResponse>{b}</applicationResponse></r></s:Body></s:Envelope>'.encode()


def _fault(code, text="mensaje"):
    return (f'<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><s:Fault><faultcode>soap-env:Client.{code}</faultcode>'
            f"<faultstring>{text}</faultstring></s:Fault></s:Body></s:Envelope>").encode()


class Sunat:
    """Reemplazo de SUNAT: guarda lo recibido y responde lo que se le pida."""

    def __init__(self):
        self.calls, self.answer = [], _cdr()

    def __call__(self, url, body, action):
        self.calls.append((url, body, action))
        a = self.answer(url) if callable(self.answer) else self.answer
        if isinstance(a, Exception):
            raise a
        return a

    def xml(self):
        content = etree.fromstring(self.calls[-1][1]).find(".//contentFile").text
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(content))) as z:
            return z.namelist()[0], z.read(z.namelist()[0])


@pytest.fixture
def sunat(monkeypatch):
    s = Sunat()
    monkeypatch.setattr(svc, "_post", s)
    return s


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    """Certificado y usuario SOL inventados para las pruebas."""
    path = tmp_path_factory.mktemp("sunat")
    c = svc._beta_credentials(RUC)
    (path / f"{RUC}.p12").write_bytes(pkcs12.serialize_key_and_certificates(b"x", c.key, c.cert, None, serialization.BestAvailableEncryption(b"clave")))
    (path / f"{RUC}.env").write_text("CERT_PASSWORD=clave\nSOL_USER=PRUEBA01\nSOL_PASSWORD=a<b\n", encoding="utf-8")
    old, get_settings().sunat_dir = get_settings().sunat_dir, str(path)
    yield path
    get_settings().sunat_dir = old


def _verify(xml: bytes):
    """Verifica la firma desde los bytes, como lo hace quien la recibe."""
    root = etree.fromstring(xml)
    sig = root.find(".//ds:Signature", NS)
    info = etree.tostring(sig.find("ds:SignedInfo", NS), method="c14n")
    cert = x509.load_der_x509_certificate(base64.b64decode(sig.findtext(".//ds:X509Certificate", namespaces=NS)))
    cert.public_key().verify(base64.b64decode(sig.findtext("ds:SignatureValue", namespaces=NS)), info, padding.PKCS1v15(), hashes.SHA256())
    digest = sig.findtext(".//ds:DigestValue", namespaces=NS)
    sig.getparent().remove(sig)
    assert svc._digest(etree.tostring(root, method="c14n")) == digest
    return root


def _config(client, auth):
    r = client.get("/api/edocs/config", headers=auth)
    assert r.status_code == 200, r.json()
    return r.json()["data"]


def _env(client, auth, env):
    i = next(x for x in _config(client, auth)["issuers"] if x["ruc"] == RUC)
    return client.put(f"/api/edocs/issuers/{i['id']}", headers=auth, json={"name": i["name"], "address": "JR. PRUEBA 1", "environment": env})


def _own(client, auth, warehouse, issuer):
    return client.put(f"/api/edocs/warehouses/{warehouse}", headers=auth, json={"issuer_id": issuer})


def _point(client, auth, **over):
    c = _config(client, auth)
    issuer = next(x for x in c["issuers"] if x["ruc"] == RUC)
    p = next((x for x in c["points"] if x["issuer_id"] == issuer["id"]), None)
    body = {"issuer_id": issuer["id"], "store_id": 1, "address": "JR. PRUEBA 1", "ubigeo": "250101", "igv_mode": "GRAVADO",
            "ticket_series": "b001", "invoice_series": "F001", **over}
    r = client.put(f"/api/edocs/points/{p['id']}", headers=auth, json=body) if p else client.post("/api/edocs/points", headers=auth, json=body)
    assert r.status_code in (200, 201), r.json()
    assert _own(client, auth, 1, issuer["id"]).status_code == 200  # el almacén central es de esta empresa
    return next(x for x in r.json()["data"]["points"] if x["issuer_id"] == issuer["id"])["issuer_id"]


def _product(client, auth):
    p = next(x for x in client.get("/api/products?take=100", headers=auth).json()["data"] if x["code"] == "HOG-003")
    loc = next(x["id"] for x in client.get("/api/locations", headers=auth).json()["data"] if x["type_code"] == "STORE")
    with SessionLocal() as db:
        s = db.query(Stock).filter_by(product_id=p["id"], location_id=loc).one()
        s.quantity = max(s.quantity, 50)
        if not db.query(StockTransferenceDetail).filter_by(product_id=p["id"]).count():
            _move(db, 1, loc, p["id"])  # llegó del almacén central
        db.commit()
    return p["id"], loc


def _sale(client, auth, point=None, **over):
    pid, _ = _product(client, auth)
    body = {"voucher_type": "T", "store_id": 1, "date": svc.now_pe().date().isoformat(), "cus_name": "ANA & CÍA <X>", "cus_idn": "44556677",
            "lines": [{"product_id": pid, "quantity": 1, "price": "118.00"}], **over}
    if point:
        body["electronic"] = True
    return client.post("/api/sales", headers=auth, json=body)


def _doc(client, auth, sale_id):
    row = client.get(f"/api/edocs?sale_id={sale_id}", headers=auth).json()["data"][0]
    return client.get(f"/api/edocs/{row['id']}", headers=auth).json()["data"]


def test_ruc():
    assert svc.valid_ruc(CLIENT_RUC) and svc.valid_ruc(RUC)
    assert not svc.valid_ruc("20100070971") and not svc.valid_ruc("44556677") and not svc.valid_ruc("")


def test_totals():
    items, t = svc.compute([("A", "a", 3, D("9.99")), ("B", "b", 1, D("118.00"))], svc.GRAVADO)
    assert (items[0].total, items[0].base, items[0].igv) == (D("29.97"), D("25.40"), D("4.57"))
    assert (t.taxable, t.exempt, t.igv, t.total) == (D("125.40"), D("0.00"), D("22.57"), D("147.97"))
    _, t = svc.compute([("A", "a", 2, D("50.00"))], svc.EXONERADO)
    assert (t.taxable, t.exempt, t.igv, t.total) == (D("0.00"), D("100.00"), D("0.00"), D("100.00"))


@pytest.mark.parametrize("v,text", [("0.50", "CERO CON 50/100 SOLES"), ("100", "CIEN CON 00/100 SOLES"), ("21001.10", "VEINTIUN MIL UNO CON 10/100 SOLES"),
                                    ("1999.90", "MIL NOVECIENTOS NOVENTA Y NUEVE CON 90/100 SOLES"), ("1000000", "UN MILLON CON 00/100 SOLES")])
def test_words(v, text):
    assert svc.in_words(D(v)) == text


def test_setup_and_paper_still_works(client, auth, sunat):
    r = client.post("/api/edocs/issuers", headers=auth, json={"ruc": "20000000002", "name": "x"})
    assert r.status_code == 422
    r = client.post("/api/edocs/issuers", headers=auth, json={"ruc": RUC, "name": "Empresa de prueba"})
    assert r.status_code == 201 and r.json()["data"]["issuers"][0]["environment"] == "OFF"
    pid = _point(client, auth)
    assert client.get("/api/edocs/points?store_id=1", headers=auth).json()["total"] == 0  # apagada: no se ofrece
    assert _sale(client, auth, pid).status_code == 422
    assert _sale(client, auth).status_code == 422  # sin punto hace falta el número
    r = _sale(client, auth, voucher_series=77, voucher_num=1)
    assert r.status_code == 201 and r.json()["data"]["voucher"] == "Boleta 077-000001" and not sunat.calls


def test_production_needs_certificate(client, auth):
    r = _env(client, auth, "PRODUCCION")
    assert r.status_code == 422 and "certificado" in r.json()["message"]


def test_beta_from_sale(client, auth, sunat):
    assert _env(client, auth, "BETA").status_code == 200
    pid = _point(client, auth)
    assert _sale(client, auth, pid).status_code == 422  # en pruebas la venta va con talonario
    sale = _sale(client, auth, voucher_series=77, voucher_num=2).json()["data"]
    for n in (1, 2):  # las pruebas se pueden repetir
        r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": sale["id"], "issuer_id": pid})
        assert r.status_code == 201, r.json()
        assert r.json()["data"]["label"] == f"B001-{n:06d}"
    url, body, action = sunat.calls[0]
    assert "e-beta" in url and b"20000000001MODDATOS" in body and action == "urn:sendBill"
    name, xml = sunat.xml()
    assert name == f"{RUC}-03-B001-2.xml"
    root = _verify(xml)
    assert root.findtext("cbc:ID", namespaces=NS) == "B001-2"
    assert root.findtext("cac:LegalMonetaryTotal/cbc:PayableAmount", namespaces=NS) == "118.00"
    assert root.findtext("cac:TaxTotal/cbc:TaxAmount", namespaces=NS) == "18.00"
    assert root.findtext("cac:AccountingCustomerParty//cbc:RegistrationName", namespaces=NS) == "ANA & CÍA <X>"
    assert root.find("cac:PaymentTerms", NS) is None
    d = _doc(client, auth, sale["id"])
    assert d["status"] == "ACEPTADO" and d["has_cdr"] and "<svg" in d["qr_svg"] and d["in_words"].startswith("CIENTO DIECIOCHO")
    assert client.get(f"/api/sales/{sale['id']}", headers=auth).json()["data"]["number"] == "077-000002"


def test_corrections_only_on_the_receipt(client, auth, sunat):
    """Al emitir se corrigen cliente, descripción y precio (con motivo); la venta queda como estaba."""
    assert _env(client, auth, "BETA").status_code == 200
    pid = _point(client, auth)
    sale = _sale(client, auth, voucher_series=77, voucher_num=9).json()["data"]
    line = client.get(f"/api/edocs/sale/{sale['id']}/split", headers=auth).json()["data"]["parts"][0]["line"]
    body = {"sale_id": sale["id"], "issuer_id": pid}
    for wrong in ({"client_doc": "123"}, {"client_name": "  "}, {"descriptions": {line: " "}}):
        assert client.post("/api/edocs/emit", headers=auth, json={**body, **wrong}).status_code == 422
    r = client.post("/api/edocs/emit", headers=auth, json={**body, "client_doc": "87654321", "client_name": " josé  pérez ", "client_address": "jr. nuevo 5",
                                                           "descriptions": {line: "Texto <corregido>\n uno"}})
    assert r.status_code == 201, r.json()
    d = r.json()["data"]
    assert (d["client_doc"], d["client_name"], d["client_address"]) == ("87654321", "JOSÉ PÉREZ", "JR. NUEVO 5")
    assert d["items"][0]["description"] == "Texto <corregido> uno" and D(d["total"]) == D(sale["total"])
    root = _verify(sunat.xml()[1])
    assert root.findtext("cac:AccountingCustomerParty//cbc:RegistrationName", namespaces=NS) == "JOSÉ PÉREZ"
    assert root.findtext("cac:InvoiceLine/cac:Item/cbc:Description", namespaces=NS) == "Texto <corregido> uno"
    after = client.get(f"/api/sales/{sale['id']}", headers=auth).json()["data"]
    assert (after["cus_name"], after["cus_idn"], after["lines"]) == (sale["cus_name"], sale["cus_idn"], sale["lines"])
    with SessionLocal() as db:
        from app.models import AuditLog
        log = db.query(AuditLog).filter(AuditLog.path == "/api/edocs/emit", AuditLog.status == 201).order_by(AuditLog.id.desc()).first()
        text = json.dumps([getattr(log, c.key) for c in AuditLog.__table__.columns if hasattr(log, c.key)], default=str, ensure_ascii=False)
        assert "JOSÉ PÉREZ" in text and "Texto <corregido> uno" in text
    for wrong in ({"prices": {line: "90.00"}}, {"prices": {line: "0"}, "price_reason": "motivo"}, {"prices": {line: "1.234"}, "price_reason": "motivo"}):
        assert client.post("/api/edocs/emit", headers=auth, json={**body, **wrong}).status_code == 422
    r = client.post("/api/edocs/emit", headers=auth, json={**body, "prices": {line: "90.00"}, "price_reason": "Descuento al contado"})
    assert r.status_code == 201, r.json()
    root = _verify(sunat.xml()[1])
    assert root.findtext("cac:LegalMonetaryTotal/cbc:PayableAmount", namespaces=NS) == "90.00" == str(D(r.json()["data"]["total"]))
    assert client.get(f"/api/sales/{sale['id']}", headers=auth).json()["data"]["total"] == sale["total"]
    with SessionLocal() as db:
        log = db.query(AuditLog).filter(AuditLog.path == "/api/edocs/emit", AuditLog.status == 201).order_by(AuditLog.id.desc()).first()
        assert "Descuento al contado" in log.changes and "90.00" in log.changes
        assert json.loads(db.get(EDoc, r.json()["data"]["id"]).items_json)[0]["covers"] == float(sale["total"])


def test_delete_only_tests(client, auth, sunat):
    rows = client.get("/api/edocs?environment=BETA&take=250", headers=auth).json()
    d = rows["data"][0]
    url = f"/api/edocs/{d['id']}"
    for env, st in (("PRODUCCION", "ACEPTADO"), ("PRODUCCION", "RECHAZADO"), ("BETA", "ENVIANDO")):
        with SessionLocal() as db:
            x = db.get(EDoc, d["id"])
            x.environment, x.status = env, st
            db.commit()
        assert client.delete(url, headers=auth).status_code == 409
        assert client.get(url, headers=auth).status_code == 200
    with SessionLocal() as db:
        db.get(EDoc, d["id"]).status = "ACEPTADO"
        db.commit()
    assert client.delete(url).status_code == 401
    assert client.delete(url, headers=auth).status_code == 200
    assert client.get(url, headers=auth).status_code == client.delete(url, headers=auth).status_code == 404
    assert client.get("/api/edocs?environment=BETA", headers=auth).json()["total"] == rows["total"] - 1
    assert client.get(f"/api/sales/{d['sale_id']}", headers=auth).status_code == 200  # la venta sigue igual


def test_production_sale(client, auth, sunat, folder):
    assert _env(client, auth, "PRODUCCION").status_code == 200
    pid = _point(client, auth, igv_mode="EXONERADO", ticket_start=40)
    yesterday = (svc.now_pe().date() - timedelta(days=1)).isoformat()
    assert _sale(client, auth, pid, date=yesterday).status_code == 422
    r = _sale(client, auth, pid, cus_idn="", lines=[{"product_id": _product(client, auth)[0], "quantity": 1, "price": "700.01"}])
    assert r.status_code == 422 and "700" in r.json()["message"]
    sunat.answer = OSError("sin conexión")
    r = _sale(client, auth, pid)
    assert r.status_code == 201, r.json()
    s = r.json()["data"]
    assert s["voucher"] == "Boleta B001-000040" and s["edoc_status"] == "PENDIENTE"  # sigue la numeración y la venta queda
    with SessionLocal() as db:
        x = db.get(Sale, s["id"])
        assert x.voucher_series is None and x.voucher_num is None
        first = db.query(EDoc).filter_by(sale_id=s["id"]).one().xml
    d = _doc(client, auth, s["id"])
    assert d["status"] == "PENDIENTE" and "sin conexión" in d["sunat_message"]
    sunat.answer = _cdr(notes=["4252 - dato opcional"])
    r = client.post(f"/api/edocs/{d['id']}/send", headers=auth, json={})
    assert r.json()["data"]["status"] == "OBSERVADO" and "4252" in r.json()["data"]["sunat_message"]
    assert "e-factura" in sunat.calls[-1][0] and f"{RUC}PRUEBA01".encode() in sunat.calls[-1][1] and b"a&lt;b" in sunat.calls[-1][1]
    _, xml = sunat.xml()
    assert xml.decode() == first  # se reenvía el mismo archivo
    root = _verify(xml)
    assert root.findtext(".//cbc:TaxExemptionReasonCode", namespaces=NS) == "20" and [n.get("languageLocaleID") for n in root.findall("cbc:Note", NS)] == ["1000", "2001"]
    assert client.post(f"/api/edocs/{d['id']}/send", headers=auth, json={}).status_code == 409
    for q in ("q=B001-40", "number=B001-000040&voucher_type=T", "q=b001-000040"):
        assert s["id"] in [x["id"] for x in client.get(f"/api/sales?{q}", headers=auth).json()["data"]], q
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": pid})
    assert r.status_code == 409
    assert client.get(f"/api/edocs/{d['id']}/file.xml", headers=auth).content.decode() == first
    assert client.get(f"/api/edocs/{d['id']}/file.xml?cdr=true", headers=auth).status_code == 200


def test_invoice_error_fix_and_rejection(client, auth, sunat, folder):
    pid = _point(client, auth)
    inv = {"voucher_type": "I", "cus_address": "AV. X 1"}
    assert _sale(client, auth, pid, **inv, cus_idn="20100070971").status_code == 422
    sunat.answer = _fault("2017", "El numero de documento del receptor no existe")
    s = _sale(client, auth, pid, **inv, cus_idn=CLIENT_RUC).json()["data"]
    d = _doc(client, auth, s["id"])
    assert (d["status"], d["sunat_code"], d["label"]) == ("ERROR", "2017", "F001-000001")
    sunat.answer = _cdr("2335", "rechazado")
    r = client.post(f"/api/edocs/{d['id']}/send", headers=auth, json={"client_doc": CLIENT_RUC, "client_name": "nuevo sac", "client_address": "av. y 2"})
    assert r.json()["data"]["status"] == "RECHAZADO" and r.json()["data"]["client_name"] == "NUEVO SAC"
    root = _verify(sunat.xml()[1])
    assert root.findtext("cac:PaymentTerms/cbc:PaymentMeansID", namespaces=NS) == "Contado"
    sunat.answer = _cdr()
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": pid})
    assert r.status_code == 201 and r.json()["data"]["label"] == "F001-000002"
    assert client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]["number"] == "F001-000002"


def test_lost_answer_recovers_cdr(client, auth, sunat, folder):
    pid = _point(client, auth)
    ok = _cdr().replace(b"applicationResponse", b"content")
    sunat.answer = lambda url: ok if "Consult" in url else _fault("1033", "registrado previamente")
    d = _doc(client, auth, _sale(client, auth, pid).json()["data"]["id"])
    assert d["status"] == "ACEPTADO" and sunat.calls[-1][2] == "urn:getStatusCdr"


def test_transient_fault_stays_pending(client, auth, sunat, folder):
    sunat.answer = _fault("0109", "servicio no disponible")
    d = _doc(client, auth, _sale(client, auth, _point(client, auth)).json()["data"]["id"])
    assert d["status"] == "PENDIENTE"


def test_failed_issue_does_not_register_sale(client, auth, sunat, folder):
    pid = _point(client, auth)
    pw = folder / f"{RUC}.env"
    text = pw.read_text(encoding="utf-8")
    pw.write_text(text.replace("clave", "otra"), encoding="utf-8")
    pid_, loc = _product(client, auth)
    with SessionLocal() as db:
        before = (db.query(Sale).count(), db.query(Stock).filter_by(product_id=pid_, location_id=loc).one().quantity)
    r = _sale(client, auth, pid)
    pw.write_text(text, encoding="utf-8")
    assert r.status_code == 422 and "CERT_PASSWORD" in r.json()["message"]
    with SessionLocal() as db:
        assert before == (db.query(Sale).count(), db.query(Stock).filter_by(product_id=pid_, location_id=loc).one().quantity)


def test_contract_and_paper_sale(client, auth, sunat, folder):
    pid = _point(client, auth)
    paper = _sale(client, auth, voucher_series=77, voucher_num=3).json()["data"]
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": paper["id"], "issuer_id": pid}).status_code == 409
    with SessionLocal() as db:
        ref = db.query(SaleDetail).filter(SaleDetail.credit_id.is_not(None)).first()
        assert ref is not None
        sale = db.get(Sale, ref.sale_id)
        store, sid = sale.store_id, sale.id
        expected = sum(ln.total for ln in sale.lines if ln.credit_id is None)
        assert db.get(Credit, sale.credit_id) is not None
    if store != 1 or not expected:
        pytest.skip("el contrato de la demo es de otra tienda")
    parts = client.get(f"/api/edocs/sale/{sid}/split", headers=auth).json()["data"]["parts"]
    chosen = {p["line"]: pid for p in parts if p["state"] == "ELEGIR"}  # productos de la demo sin historial de traslados
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": sid, "issuer_id": pid, "chosen": chosen})
    assert r.status_code == 201, r.json()
    assert D(r.json()["data"]["total"]) == expected and r.json()["data"]["kind"] == "03"


def _tag(client, auth, credit, **params):
    rows = client.get("/api/credits", headers=auth, params={"id": credit, **params}).json()["data"]
    return rows[0]["emission"] if rows else "—"


def test_contract_tags(client, auth, folder, monkeypatch):
    """Etiqueta del contrato y de cada producto: lista, filtro, contadores, detalle y Excel dicen lo mismo."""
    from app.config import get_settings
    with SessionLocal() as db:
        d = db.query(EDoc).join(Sale, Sale.id == EDoc.sale_id).filter(Sale.voucher_type == "C", EDoc.environment == "PRODUCCION").first()
        if d is None:
            pytest.skip("el contrato de la demo es de otra tienda")
        doc, sale = d.id, db.get(Sale, d.sale_id)
        credit, when = sale.credit_id, db.get(Credit, sale.credit_id).date
        amount = d.total

    def state(status=None, total=None, env=None, controlled=True):
        with SessionLocal() as db:
            d = db.get(EDoc, doc)
            d.status, d.total, d.environment = status or "ACEPTADO", total or amount, env or "PRODUCCION"
            db.commit()
        tag = _tag(client, auth, credit)
        counts = {s["state"]: s["count"] for s in client.get("/api/credits/emission", headers=auth).json()["data"]["states"]}
        for s, n in counts.items():
            r = client.get("/api/credits", headers=auth, params={"emission": s}).json()
            assert r["total"] == n and all(c["emission"] == s for c in r["data"])
            assert _tag(client, auth, credit, emission=s) == (s if s == tag and controlled else "—")
        return tag

    monkeypatch.setattr(get_settings(), "edoc_control_from", when)
    assert state() == "EMITIDO"
    lines = client.get(f"/api/credits/{credit}", headers=auth).json()["data"]["lines"]
    assert all(ln["emission"] is None if ln["refinanced_credit_id"] else (ln["emission"], len(ln["edocs"])) == ("EMITIDO", 1) for ln in lines)
    assert state("PENDIENTE") == state("ERROR") == "POR_CONFIRMAR"
    assert state("RECHAZADO") == state(env="BETA") == "SIN_EMITIR"  # ni el rechazado ni el de prueba cuentan
    assert state(total=amount - 1) == "PARCIAL"
    missing = {s["state"]: D(s["missing"]) for s in client.get("/api/credits/emission", headers=auth).json()["data"]["states"]}
    assert missing["PARCIAL"] == 1 and missing["EMITIDO"] == 0
    for params in ({}, {"emission": "PARCIAL"}):
        assert client.get("/api/credits/export.xlsx", headers=auth, params=params).status_code == 200
    with SessionLocal() as db:  # emitido con un precio menor: igual cubre todo el contrato
        d = db.get(EDoc, doc)
        plain = d.items_json
        d.items_json = json.dumps([{**i, **({"covers": float(amount)} if n == 0 else {})} for n, i in enumerate(json.loads(plain))])
        db.commit()
    assert state(total=amount - 50) == "EMITIDO"
    with SessionLocal() as db:
        db.get(EDoc, doc).items_json = plain
        db.commit()
    # Antes de la fecha de control: solo tiene etiqueta si hay comprobante real, y no entra en los contadores ni en su filtro
    monkeypatch.setattr(get_settings(), "edoc_control_from", when + timedelta(days=1))
    assert state(controlled=False) == "EMITIDO" and state(env="BETA", controlled=False) is None
    assert client.get(f"/api/credits/{credit}", headers=auth).json()["data"]["lines"][0]["emission"] is None
    assert state(controlled=False) == "EMITIDO"


def _png(w=2, h=1):
    def chunk(k, d):
        return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))
    raw = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff" * 3 * w) * h)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(raw).decode()


def test_logo(client, auth, folder):
    issuer = _point(client, auth)
    url = f"/api/edocs/issuers/{issuer}/logo"
    svg = "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode()
    for image in ("x", svg, _png()[:-8], _png(1001, 1), "A" * 600_000):
        assert client.put(url, headers=auth, json={"image": image}).status_code == 422
    assert client.put("/api/edocs/issuers/9999/logo", headers=auth, json={"image": _png()}).status_code == 404
    r = client.put(url, headers=auth, json={"image": _png()})
    assert r.status_code == 200, r.json()
    assert {i["id"]: i["logo"] for i in r.json()["data"]["issuers"]}[issuer] == _png()
    row = next(d for d in client.get("/api/edocs", headers=auth).json()["data"] if d["issuer_ruc"] == RUC)
    assert client.get(f"/api/edocs/{row['id']}", headers=auth).json()["data"]["logo"] == _png()
    assert client.put(url, headers=auth, json={"image": None}).status_code == 200
    assert client.get(f"/api/edocs/{row['id']}", headers=auth).json()["data"]["logo"] is None


def test_secrets_never_leave_the_server(client, auth, folder):
    text = json.dumps(_config(client, auth))
    assert "a<b" not in text and "clave" not in text.lower() and "PRUEBA01" not in text


# ------------------------------------------------- Productos de almacenes de distintas empresas
def _move(db, src, dst, product, unit=None):
    t = StockTransference(from_location_id=src, to_location_id=dst, date=svc.now_pe().date(), detail_json="[]", deleted=False)
    db.add(t)
    db.flush()
    d = StockTransferenceDetail(transference_id=t.id, product_id=product, quantity=1)
    db.add(d)
    db.flush()
    if unit:
        db.add(InvUnitTransfer(unit_id=unit, inventory_transfer_line_id=d.id))


@pytest.fixture(scope="module")
def mixed(client, auth):
    """Otra empresa con su almacén, y productos nuevos: a (central), b (el otro), ab (los dos), u1 y u2 (equipos de cada uno)."""
    _, store = _product(client, auth)
    ruc = next(r for r in (f"2000000{n:04d}" for n in range(20, 60)) if svc.valid_ruc(r))
    r = client.post("/api/edocs/issuers", headers=auth, json={"ruc": ruc, "name": "Otra empresa", "address": "JR. OTRA 2", "environment": "BETA"})
    other = next(i["id"] for i in r.json()["data"]["issuers"] if i["ruc"] == ruc)
    with SessionLocal() as db:
        w = Warehouse(name="ALMACEN DOS")
        db.add(w)
        db.flush()
        loc = OrgLocation(location_type_id=1, warehouse_id=w.id, code="ALMACEN DOS", short_name="ALMACEN DOS", name="ALMACEN DOS")
        db.add(loc)
        base = db.query(Product).filter_by(code="HOG-003").one()
        ids = {}
        for k in ("a", "b", "ab", "u"):
            p = Product(category_id=base.category_id, manufacturer_id=base.manufacturer_id, combinationgroup_id=base.combinationgroup_id, code=f"MIX-{k}", name=f"Mixto {k}", tracking_type="UNIT" if k == "u" else "NONE")
            db.add(p)
            db.flush()
            ids[k] = p.id
            db.add(Stock(location_id=store, type="S", store_id=1, product_id=p.id, quantity=50))
        db.flush()
        for k, src in (("a", 1), ("b", loc.id), ("ab", 1), ("ab", loc.id)):
            _move(db, src, store, ids[k])
        for k, src in (("u1", 1), ("u2", loc.id)):
            u = InvUnit(product_id=ids["u"], location_id=store, created_by=1, updated_by=1)
            db.add(u)
            db.flush()
            ids[k] = u.id
            _move(db, src, store, ids["u"], u.id)
            db.add(InvUnitIdentifier(unit_id=u.id, product_id=ids["u"], template_line_id=2, value=f"IMEI-DE-{k}", created_by=1, updated_by=1))
        db.commit()
        ids["loc"] = loc.id
    return {**ids, "other": other, "ruc": ruc, "store": store}


def _ln(product, price, **kw):
    return {"product_id": product, "quantity": 1, "price": price, **kw}


def _docs(client, auth, sale_id):
    return sorted(client.get(f"/api/edocs?sale_id={sale_id}", headers=auth).json()["data"], key=lambda d: d["id"])


def test_split_and_missing_setup(client, auth, mixed):
    m, mine = mixed, _point(client, auth)
    url = f"/api/edocs/split?store_id=1&line={m['a']}:2:&line={m['b']}:1:&line={m['ab']}:1:&line={m['u']}:2:{m['u1']}.{m['u2']}"
    parts = client.get(url, headers=auth).json()["data"]["parts"]
    got = [(p["line"], p["quantity"], p["issuer_id"], p["state"]) for p in parts]
    assert got == [(0, 2, mine, "OK"), (1, 1, None, "SIN_EMPRESA"), (2, 1, None, "SIN_EMPRESA"), (3, 1, mine, "OK"), (3, 1, None, "SIN_EMPRESA")]
    assert parts[1]["warehouses"] == ["ALMACEN DOS"]
    r = _sale(client, auth, True, lines=[_ln(m["b"], "10.00")])
    assert r.status_code == 422 and "ALMACEN DOS" in r.json()["message"]
    assert _own(client, auth, m["loc"], m["other"]).status_code == 200
    parts = client.get(url, headers=auth).json()["data"]["parts"]
    assert [(p["line"], p["issuer_id"], p["state"]) for p in parts] == [(0, mine, "OK"), (1, m["other"], "OK"), (2, None, "ELEGIR"), (3, mine, "OK"), (3, m["other"], "OK")]
    assert _own(client, auth, m["store"], mine).status_code == 404  # una tienda no es un almacén


def test_mixed_sale(client, auth, sunat, folder, mixed):
    m, mine = mixed, _point(client, auth)
    both = [_ln(m["a"], "100.00"), _ln(m["b"], "50.00")]
    r = _sale(client, auth, True, lines=both)
    assert r.status_code == 422 and "punto de emisión" in r.json()["message"]
    point = {"issuer_id": m["other"], "store_id": 1, "address": "JR. OTRA 2", "igv_mode": "EXONERADO", "ticket_series": "B001", "invoice_series": "F001"}
    assert client.post("/api/edocs/points", headers=auth, json=point).status_code == 201
    assert client.post("/api/edocs/points", headers=auth, json={**point, "ticket_series": "B002", "invoice_series": "F002"}).status_code == 409
    r = _sale(client, auth, True, lines=both)
    assert r.status_code == 422 and "pruebas" in r.json()["message"]  # una empresa aún no está en producción
    for ext in ("p12", "env"):
        (folder / f"{m['ruc']}.{ext}").write_bytes((folder / f"{RUC}.{ext}").read_bytes())
    r = client.put(f"/api/edocs/issuers/{m['other']}", headers=auth, json={"name": "OTRA", "address": "JR. OTRA 2", "environment": "PRODUCCION"})
    assert r.status_code == 200, r.json()
    # Dos empresas, y un equipo de cada una en la misma línea
    lines = [*both, {"product_id": m["u"], "quantity": 2, "price": "30.00", "unit_ids": [m["u1"], m["u2"]]}]
    r = _sale(client, auth, True, lines=[*lines, _ln(m["ab"], "5.00")])
    assert r.status_code == 422 and "elige qué empresa" in r.json()["message"]
    r = _sale(client, auth, True, lines=[*lines, _ln(m["ab"], "5.00", issuer_id=m["other"])])
    assert r.status_code == 201, r.json()
    sid = r.json()["data"]["id"]
    s, docs = client.get(f"/api/sales/{sid}", headers=auth).json()["data"], _docs(client, auth, sid)
    assert {(d["issuer_ruc"], D(d["total"])) for d in docs} == {(RUC, D("130.00")), (m["ruc"], D("85.00"))}
    for d, k in zip(sorted(docs, key=lambda d: d["issuer_ruc"] != RUC), ("u1", "u2")):  # cada empresa lleva solo la serie de su equipo
        texts = [i["description"] for i in client.get(f"/api/edocs/{d['id']}", headers=auth).json()["data"]["items"]]
        assert f"MIXTO U - IMEI: IMEI-DE-{k}" in [t.upper().replace(k.upper(), k) for t in texts], texts
    assert D(s["total"]) == sum(D(d["total"]) for d in docs) and s["edoc_status"] == "ACEPTADO"
    assert all(d["label"] in s["number"] for d in docs) and " y " in s["number"]
    parts = client.get(f"/api/edocs/sale/{s['id']}/split", headers=auth).json()["data"]["parts"]
    assert sorted(p["description"][-10:] for p in parts if "IMEI" in p["description"]) == ["IMEI-DE-u1", "IMEI-DE-u2"]
    assert len(parts) == 5 and all(p["issued"] and p["issuer_id"] for p in parts)
    for i in (mine, m["other"]):
        assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": i}).status_code in (409, 422)


def test_one_company_rejected(client, auth, sunat, folder, mixed):
    m, mine = mixed, _point(client, auth)
    sunat.answer = _cdr("2335", "rechazado")
    s = _sale(client, auth, True, lines=[_ln(m["a"], "100.00"), _ln(m["b"], "50.00")]).json()["data"]
    assert s["edoc_id"]
    sunat.answer = _cdr()
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": m["other"]})
    assert r.status_code == 201 and D(r.json()["data"]["total"]) == D("50.00")
    assert client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]["edoc_status"] == "RECHAZADO"  # falta la otra
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": m["other"]}).status_code == 409
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": mine}).status_code == 201
    assert client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]["edoc_status"] == "ACEPTADO"


def test_chosen_line_cannot_be_issued_twice(client, auth, sunat, folder, mixed):
    m, mine = mixed, _point(client, auth)
    s = _sale(client, auth, True, lines=[_ln(m["ab"], "9.00", issuer_id=mine)]).json()["data"]
    line = client.get(f"/api/edocs/sale/{s['id']}/split", headers=auth).json()["data"]["parts"][0]["line"]
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": m["other"], "chosen": {line: m["other"]}})
    assert r.status_code == 409


def test_origin_through_another_store(client, auth, mixed):
    """Lo que llega desde otra tienda es del almacén que se lo dio a ella."""
    m = mixed
    with SessionLocal() as db:
        far = OrgLocation(location_type_id=2, store_id=None, code="LEJOS", short_name="LEJOS", name="LEJOS")
        db.add(far)
        db.flush()
        _move(db, m["store"], far.id, m["b"])
        _move(db, far.id, m["store"], m["b"])
        parts = origin.split(db, far.id, [origin.Line(0, m["b"], 1)])
        assert [(p.state, p.issuer_id) for p in parts] == [("OK", m["other"])]
        assert db.query(EDocWarehouse).count() == 2
        db.rollback()
