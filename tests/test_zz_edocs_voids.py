"""Bajas ante SUNAT: comunicación de baja, resumen diario, plazo, ticket y efectos (con SUNAT simulado)."""

import base64
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.models import EDoc, EDocVoid
from app.routers import edocs
from app.services import edoc_voids
from tests.test_zz_edocs import CLIENT_RUC, NS, RUC, _cdr, _doc, _fault, _sale, _verify, folder, sunat  # noqa: F401
from tests.test_zz_edocs_notes import _get, _note, prod  # noqa: F401

SAC = {**NS, "sac": "urn:sunat:names:specification:ubl:peru:schema:xsd:SunatAggregateComponents-1"}
TICKET = b'<S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body><r><ticket>1700001</ticket></r></S:Body></S:Envelope>'


def _state(code: str, cdr: bytes | None = None) -> bytes:
    content = ""
    if cdr:  # el mismo zip que devuelve sendBill
        from lxml import etree
        content = f"<content>{etree.fromstring(cdr).find('.//{*}applicationResponse').text}</content>"
        base64.b64decode(content[9:-10])
    return (f'<S:Envelope xmlns:S="http://schemas.xmlsoap.org/soap/envelope/"><S:Body><r><status>{content}<statusCode>{code}</statusCode></status></r></S:Body></S:Envelope>').encode()


@pytest.fixture
def tray(sunat, monkeypatch):  # noqa: F811
    """SUNAT con tickets: ``tray.state`` es lo que responde al consultarlos; ``tray.sent``, lo enviado."""
    monkeypatch.setattr(edocs, "VOID_WAIT", 0)

    def post(url, body, action):
        if action == "urn:getStatus":
            if isinstance(tray.state, Exception):
                raise tray.state
            return tray.state
        if action == "urn:sendSummary":
            sunat.calls.append((url, body, action))
            if isinstance(tray.ticket, Exception):
                raise tray.ticket
            tray.sent.append(sunat.xml())
            return tray.ticket
        return sunat(url, body, action)
    from app.services import edocs as svc
    monkeypatch.setattr(svc, "_post", post)
    tray.state, tray.ticket, tray.sent = _state("0", _cdr()), TICKET, []
    return tray


def _void(client, auth, doc, reason="Se emitió por error"):
    return client.post(f"/api/edocs/{doc}/void", headers=auth, json={"reason": reason})


def test_ticket_goes_in_daily_summary(client, auth, tray, prod):  # noqa: F811
    s = _sale(client, auth, prod).json()["data"]
    d = _doc(client, auth, s["id"])
    assert d["void_until"] and d["void_block"] is None and d["void"] is None
    assert client.post(f"/api/edocs/{d['id']}/void", json={"reason": "abc"}).status_code == 401 and _void(client, auth, d["id"], " ").status_code == 422
    assert client.post(f"/api/edocs/{d['id']}/void/check", headers=auth).status_code == 409
    tray.state = _state("98")  # SUNAT todavía no termina
    assert _void(client, auth, d["id"]).status_code == 201
    now = _get(client, auth, d["id"])
    assert (now["void_status"], now["void"]["label"][:3], now["reasons"]) == ("PROCESO", "RC-", [])
    again = {"sale_id": s["id"], "issuer_id": prod}
    assert client.post("/api/edocs/emit", headers=auth, json=again).status_code == 409  # sigue siendo válido
    assert _void(client, auth, d["id"]).status_code == _note(client, auth, d["id"]).status_code == 409
    name, xml = tray.sent[0]
    root = _verify(xml)
    assert name == f"{RUC}-{now['void']['label']}.xml" and root.tag.endswith("}SummaryDocuments")
    line = root.find("sac:SummaryDocumentsLine", SAC)
    assert line.findtext("cac:Status/cbc:ConditionCode", namespaces=SAC) == "3" and line.findtext("cbc:DocumentTypeCode", namespaces=SAC) == "03"
    assert line.findtext("cbc:ID", namespaces=SAC) == f"{d['label'][:4]}-{int(d['label'][5:])}" and line.findtext("sac:TotalAmount", namespaces=SAC) == d["total"]
    assert line.findtext(".//cac:TaxCategory/cbc:Percent", namespaces=SAC) == "18.00"  # sin la tasa, SUNAT responde el error 2992
    assert client.get(f"/api/edocs/{d['id']}/void.xml", headers=auth).status_code == 404
    tray.state = OSError("sin conexión")
    assert client.post(f"/api/edocs/{d['id']}/void/check", headers=auth).json()["data"]["void_status"] == "PROCESO"
    tray.state = _state("0", _cdr())
    r = client.post(f"/api/edocs/{d['id']}/void/check", headers=auth).json()["data"]
    assert r["void_status"] == "ACEPTADO" and r["void"]["has_cdr"] and "Ya está" in r["void_block"] and len(tray.sent) == 1
    assert client.get(f"/api/edocs/{d['id']}/void.xml", headers=auth).status_code == 200
    rows = client.get(f"/api/edocs?sale_id={s['id']}", headers=auth).json()["data"]
    assert [x["void_status"] for x in rows] == ["ACEPTADO"]
    assert next(x for x in client.get("/api/sales?take=50", headers=auth).json()["data"] if x["id"] == s["id"])["edoc_voided"] is True
    assert client.get("/api/credits/emission", headers=auth).status_code == 200
    assert _note(client, auth, d["id"]).status_code == 409
    r = client.post("/api/edocs/emit", headers=auth, json=again)  # se puede emitir otra vez
    assert r.status_code == 201, r.json()
    assert client.post("/api/edocs/emit", headers=auth, json=again).status_code == 409
    d2 = r.json()["data"]["id"]
    assert _void(client, auth, d2).status_code == 201  # la segunda del día lleva el número siguiente
    assert int(_get(client, auth, d2)["void"]["label"].rsplit("-", 1)[1]) == int(now["void"]["label"].rsplit("-", 1)[1]) + 1


def test_invoice_goes_in_voided_documents(client, auth, tray, prod):  # noqa: F811
    s = _sale(client, auth, prod, voucher_type="I", cus_idn=CLIENT_RUC, cus_address="AV. X 1").json()["data"]
    d = _doc(client, auth, s["id"])
    tray.state = _state("99", _cdr("2375", "Fecha de emisión no coincide"))
    assert _void(client, auth, d["id"], "Error en el RUC & nombre").status_code == 201
    now = _get(client, auth, d["id"])
    assert (now["void_status"], now["void"]["sunat_code"], now["void_block"]) == ("RECHAZADO", "2375", None) and now["reasons"]  # sigue válido
    root = _verify(tray.sent[0][1])
    line = root.find("sac:VoidedDocumentsLine", SAC)
    assert root.tag.endswith("}VoidedDocuments") and now["void"]["label"].startswith("RA-") and root.findtext("cbc:ReferenceDate", namespaces=NS) == d["issued_at"][:10]
    assert [line.findtext(t, namespaces=SAC) for t in ("cbc:DocumentTypeCode", "sac:DocumentSerialID", "sac:DocumentNumberID", "sac:VoidReasonDescription")] == [
        "01", d["label"][:4], str(int(d["label"][5:])), "Error en el RUC & nombre"]
    tray.ticket = _fault("0402", "La numeracion ya existe")
    assert _void(client, auth, d["id"]).status_code == 201
    assert _get(client, auth, d["id"])["void_status"] == "ERROR"
    tray.ticket = OSError("sin conexión")
    assert _void(client, auth, d["id"]).status_code == 201
    assert _get(client, auth, d["id"])["void_status"] == "PENDIENTE"
    tray.ticket, tray.state = TICKET, _state("0", _cdr())
    with SessionLocal() as db:  # el reintento automático la toma pasados unos minutos
        v = db.scalar(select(EDocVoid).where(EDocVoid.edoc_id == d["id"], EDocVoid.status == "PENDIENTE"))
        assert v.id not in edocs.pending_voids()
        v.add_time -= timedelta(hours=1)
        db.commit()
        vid = v.id
    assert vid in edocs.pending_voids()
    edocs.process_void(vid)
    assert _get(client, auth, d["id"])["void_status"] == "ACEPTADO" and vid not in edocs.pending_voids()


def test_deadline_and_notes(client, auth, tray, prod):  # noqa: F811
    s = _sale(client, auth, prod).json()["data"]
    d = _doc(client, auth, s["id"])
    n = _note(client, auth, d["id"]).json()["data"]
    assert _get(client, auth, d["id"])["voided_by"] == n["label"]
    r = _void(client, auth, d["id"])
    assert r.status_code == 409 and n["label"] in r.json()["message"]
    assert _void(client, auth, n["id"]).status_code == 201  # la nota sí: la boleta vuelve a valer
    root = _verify(tray.sent[-1][1])
    ref = root.find("sac:SummaryDocumentsLine/cac:BillingReference/cac:InvoiceDocumentReference", SAC)
    assert ref.findtext("cbc:ID", namespaces=SAC) == f"{d['label'][:4]}-{int(d['label'][5:])}" and ref.findtext("cbc:DocumentTypeCode", namespaces=SAC) == "03"
    now = _get(client, auth, d["id"])
    assert now["voided_by"] is None and now["credit_left"] == d["total"] and now["reasons"] and now["notes"][0]["void_status"] == "ACEPTADO"
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": prod}).status_code == 409
    n2 = _note(client, auth, d["id"]).json()["data"]  # otra anulación y una boleta nueva: la nota ya no se puede deshacer
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": prod}).status_code == 201
    assert "se emitió" in _get(client, auth, n2["id"])["void_block"] and _void(client, auth, n2["id"]).status_code == 409
    other = _doc(client, auth, _sale(client, auth, prod).json()["data"]["id"])
    for days, ok in ((8, False), (7, True)):
        with SessionLocal() as db:
            x = db.get(EDoc, other["id"])
            x.issued_at = edocs.svc.now_pe() - timedelta(days=days)
            db.commit()
        assert (_get(client, auth, other["id"])["void_block"] is None) is ok
        assert _void(client, auth, other["id"]).status_code == (201 if ok else 409)


def test_without_table(client, auth, tray, prod, monkeypatch):  # noqa: F811
    d = _doc(client, auth, _sale(client, auth, prod).json()["data"]["id"])
    monkeypatch.setattr(edoc_voids, "ready", lambda: False)
    now = _get(client, auth, d["id"])
    assert now["void_until"] is None and now["reasons"] and edoc_voids.SQL in _void(client, auth, d["id"]).json()["message"]
    assert client.get("/api/edocs", headers=auth).status_code == client.get("/api/sales", headers=auth).status_code == 200
    assert edocs.pending_voids() == []
