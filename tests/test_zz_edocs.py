"""Emisión electrónica: cálculo, firma, envío (con SUNAT simulado) y registro de la venta con comprobante."""

import base64
import io
import json
import zipfile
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
from app.models import Credit, EDoc, Sale, SaleDetail, Stock
from app.services import edocs as svc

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


def _point(client, auth, **over):
    c = _config(client, auth)
    issuer = next(x for x in c["issuers"] if x["ruc"] == RUC)
    p = next((x for x in c["points"] if x["issuer_id"] == issuer["id"]), None)
    body = {"issuer_id": issuer["id"], "store_id": 1, "address": "JR. PRUEBA 1", "ubigeo": "250101", "igv_mode": "GRAVADO",
            "ticket_series": "b001", "invoice_series": "F001", **over}
    r = client.put(f"/api/edocs/points/{p['id']}", headers=auth, json=body) if p else client.post("/api/edocs/points", headers=auth, json=body)
    assert r.status_code in (200, 201), r.json()
    return next(x for x in r.json()["data"]["points"] if x["issuer_id"] == issuer["id"])["id"]


def _product(client, auth):
    p = next(x for x in client.get("/api/products?take=100", headers=auth).json()["data"] if x["code"] == "HOG-003")
    loc = next(x["id"] for x in client.get("/api/locations", headers=auth).json()["data"] if x["type_code"] == "STORE")
    with SessionLocal() as db:
        s = db.query(Stock).filter_by(product_id=p["id"], location_id=loc).one()
        s.quantity = max(s.quantity, 50)
        db.commit()
    return p["id"], loc


def _sale(client, auth, point=None, **over):
    pid, _ = _product(client, auth)
    body = {"voucher_type": "T", "store_id": 1, "date": svc.now_pe().date().isoformat(), "cus_name": "ANA & CÍA <X>", "cus_idn": "44556677",
            "lines": [{"product_id": pid, "quantity": 1, "price": "118.00"}], **over}
    if point:
        body["point_id"] = point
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
        r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": sale["id"], "point_id": pid})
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
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "point_id": pid})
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
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "point_id": pid})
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
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": paper["id"], "point_id": pid}).status_code == 409
    with SessionLocal() as db:
        ref = db.query(SaleDetail).filter(SaleDetail.credit_id.is_not(None)).first()
        assert ref is not None
        sale = db.get(Sale, ref.sale_id)
        store, sid = sale.store_id, sale.id
        expected = sum(ln.total for ln in sale.lines if ln.credit_id is None)
        assert db.get(Credit, sale.credit_id) is not None
    if store != 1 or not expected:
        pytest.skip("el contrato de la demo es de otra tienda")
    r = client.post("/api/edocs/emit", headers=auth, json={"sale_id": sid, "point_id": pid})
    assert r.status_code == 201, r.json()
    assert D(r.json()["data"]["total"]) == expected and r.json()["data"]["kind"] == "03"


def test_secrets_never_leave_the_server(client, auth, folder):
    text = json.dumps(_config(client, auth))
    assert "a<b" not in text and "clave" not in text.lower() and "PRUEBA01" not in text
