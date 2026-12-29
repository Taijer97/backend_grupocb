"""Notas de crédito y débito: XML, topes, permisos de reemisión y borrado de las de prueba (con SUNAT simulado)."""

from decimal import Decimal as D

import pytest

from app.database import SessionLocal
from app.models import EDoc, EDocNote
from app.services import edoc_notes
from tests.test_zz_edocs import CLIENT_RUC, NS, RUC, _cdr, _doc, _env, _fault, _point, _product, _sale, _verify, folder, sunat  # noqa: F401


def _note(client, auth, doc, **body):
    return client.post(f"/api/edocs/{doc}/notes", headers=auth, json={"kind": "07", "code": "01", "reason": "Se anuló la venta", **body})


def _get(client, auth, doc):
    return client.get(f"/api/edocs/{doc}", headers=auth).json()["data"]


@pytest.fixture
def prod(client, auth, sunat, folder):  # noqa: F811
    assert _env(client, auth, "PRODUCCION").status_code == 200
    return _point(client, auth)


def test_void_frees_the_sale(client, auth, sunat, prod):  # noqa: F811
    s = _sale(client, auth, prod).json()["data"]
    d = _doc(client, auth, s["id"])
    assert d["credit_left"] == d["total"] and {r["code"] for r in d["reasons"] if r["kind"] == "07"} == {"01", "06", "07", "09"}
    again = {"sale_id": s["id"], "issuer_id": prod}
    assert client.post("/api/edocs/emit", headers=auth, json=again).status_code == 409
    for wrong in ({"code": "02"}, {"code": "04", "amount": 5}, {"code": "99"}, {"reason": " "}, {"kind": "03"}):  # 02 y 04: solo facturas
        assert _note(client, auth, d["id"], **wrong).status_code == 422, wrong
    assert client.post(f"/api/edocs/{d['id']}/notes", json={}).status_code == 401
    sunat.answer = OSError("sin conexión")
    r = _note(client, auth, d["id"])
    assert r.status_code == 201, r.json()
    n = r.json()["data"]
    assert n["note"]["ref_label"] == d["label"] and (n["kind"], n["total"], n["igv"], n["client_name"]) == ("07", d["total"], d["igv"], d["client_name"])
    assert _get(client, auth, d["id"])["voided_by"] is None and _get(client, auth, d["id"])["reasons"] == []  # nada más por acreditar
    assert client.post("/api/edocs/emit", headers=auth, json=again).status_code == 409  # SUNAT aún no la aceptó
    assert _note(client, auth, d["id"]).status_code == 422
    sunat.answer = _cdr()
    assert client.post(f"/api/edocs/{n['id']}/send", headers=auth, json={}).json()["data"]["status"] == "ACEPTADO"
    name, xml = sunat.xml()
    assert name == f"{RUC}-07-{n['label'][:4]}-{int(n['label'][5:])}.xml"
    root = _verify(xml)
    ref = f"{d['label'][:4]}-{int(d['label'][5:])}"
    assert root.tag == "{urn:oasis:names:specification:ubl:schema:xsd:CreditNote-2}CreditNote"
    assert root.findtext("cac:DiscrepancyResponse/cbc:ReferenceID", namespaces=NS) == root.findtext("cac:BillingReference//cbc:ID", namespaces=NS) == ref
    assert root.findtext("cac:DiscrepancyResponse/cbc:ResponseCode", namespaces=NS) == "01" and root.findtext(".//cbc:DocumentTypeCode", namespaces=NS) == "03"
    assert root.find(".//cbc:InvoiceTypeCode", NS) is None and root.findtext("cac:CreditNoteLine/cbc:CreditedQuantity", namespaces=NS) == "1"
    assert _get(client, auth, d["id"])["voided_by"] == n["label"]
    rows = client.get(f"/api/edocs?sale_id={s['id']}", headers=auth).json()["data"]
    assert {r["label"]: r["voided_by"] for r in rows if r["kind"] == "03"} == {d["label"]: n["label"]}
    assert _note(client, auth, d["id"], kind="08", amount="5").status_code == 409  # ya está anulada
    assert _note(client, auth, n["id"]).status_code == 422  # una nota no modifica otra nota
    r = client.post("/api/edocs/emit", headers=auth, json=again)
    assert r.status_code == 201, r.json()
    assert client.get(f"/api/sales/{s['id']}", headers=auth).json()["data"]["number"] == r.json()["data"]["label"]  # muestra la boleta, no la nota
    assert client.delete(f"/api/edocs/{n['id']}", headers=auth).status_code == 409
    with SessionLocal() as db:
        assert db.get(EDocNote, n["id"]) is not None


def test_partial_credit_and_debit(client, auth, sunat, prod):  # noqa: F811
    pid, _ = _product(client, auth)
    s = _sale(client, auth, prod, voucher_type="I", cus_idn=CLIENT_RUC, cus_address="AV. X 1",
              lines=[{"product_id": pid, "quantity": 3, "price": "33.33"}]).json()["data"]
    d = _doc(client, auth, s["id"])
    assert d["items"][0]["left"] == 3
    assert _note(client, auth, d["id"], code="07").status_code == 422  # sin productos
    assert _note(client, auth, d["id"], code="07", items={0: 4}).status_code == _note(client, auth, d["id"], code="07", items={5: 1}).status_code == 422
    r = _note(client, auth, d["id"], code="07", items={0: 2})
    assert r.status_code == 201 and D(r.json()["data"]["total"]) == D("66.66"), r.json()
    assert D(r.json()["data"]["taxable"]) + D(r.json()["data"]["igv"]) + D(r.json()["data"]["exempt"]) == D("66.66")
    now = _get(client, auth, d["id"])
    assert (now["items"][0]["left"], D(now["credit_left"]), now["voided_by"]) == (1, D("33.33"), None)
    assert "01" not in {x["code"] for x in now["reasons"] if x["kind"] == "07"}  # ya no se puede por el total
    assert _note(client, auth, d["id"]).status_code == _note(client, auth, d["id"], code="07", items={0: 2}).status_code == 422
    assert _note(client, auth, d["id"], code="04", amount="33.34").status_code == 422
    sunat.answer = _cdr("2335", "rechazado")
    assert _note(client, auth, d["id"], code="04", amount="33.33").status_code == 201
    assert D(_get(client, auth, d["id"])["credit_left"]) == D("33.33")  # la rechazada no descuenta
    sunat.answer = _fault("2017", "dato no válido")
    e = _note(client, auth, d["id"], code="09", amount="10", reason="Rebaja").json()["data"]
    sunat.answer = _cdr()
    e = client.post(f"/api/edocs/{e['id']}/send", headers=auth, json={"reason": "Rebaja acordada", "client_name": "OTRO"}).json()["data"]
    assert (e["status"], e["note"]["reason"], e["client_name"]) == ("ACEPTADO", "Rebaja acordada", d["client_name"])
    assert _verify(sunat.xml()[1]).findtext("cac:DiscrepancyResponse/cbc:Description", namespaces=NS) == "Rebaja acordada"
    r = _note(client, auth, d["id"], kind="08", code="01", amount="12.50", reason="Mora de noviembre")
    assert r.status_code == 201, r.json()
    root = _verify(sunat.xml()[1])
    assert root.tag.endswith("}DebitNote") and root.findtext("cac:RequestedMonetaryTotal/cbc:PayableAmount", namespaces=NS) == "12.50"
    assert root.findtext("cac:DebitNoteLine/cbc:DebitedQuantity", namespaces=NS) == "1" and root.find("cac:PaymentTerms", NS) is None
    now = _get(client, auth, d["id"])
    assert D(now["credit_left"]) == D("23.33") and len(now["notes"]) == 4  # la de débito no cambia lo acreditable
    assert client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": prod}).status_code == 409  # devolver no libera la venta


def test_only_accepted_and_tests_are_deletable(client, auth, sunat, prod, monkeypatch):  # noqa: F811
    sunat.answer = OSError("sin conexión")
    d = _doc(client, auth, _sale(client, auth, prod).json()["data"]["id"])
    assert d["reasons"] == [] and _note(client, auth, d["id"]).status_code == 409
    sunat.answer = _cdr()
    client.post(f"/api/edocs/{d['id']}/send", headers=auth, json={})
    assert _env(client, auth, "BETA").status_code == 200
    r = _note(client, auth, d["id"])
    assert r.status_code == 422 and "producción" in r.json()["message"]
    s = _sale(client, auth, voucher_series=77, voucher_num=501).json()["data"]
    t = client.post("/api/edocs/emit", headers=auth, json={"sale_id": s["id"], "issuer_id": prod}).json()["data"]
    n = _note(client, auth, t["id"]).json()["data"]
    assert n["environment"] == "BETA" and "e-beta" in sunat.calls[-1][0]
    r = client.delete(f"/api/edocs/{t['id']}", headers=auth)
    assert r.status_code == 409 and n["label"] in r.json()["message"]
    assert client.delete(f"/api/edocs/{n['id']}", headers=auth).status_code == client.delete(f"/api/edocs/{t['id']}", headers=auth).status_code == 200
    with SessionLocal() as db:
        assert db.get(EDocNote, n["id"]) is None
    monkeypatch.setattr(edoc_notes, "missing_sql", lambda: edoc_notes.SQL)
    monkeypatch.setattr(edoc_notes, "ready", lambda: False)  # antes de ejecutar el SQL, lo demás funciona igual
    assert _get(client, auth, d["id"])["reasons"] == []
    assert _note(client, auth, d["id"]).json()["message"].count(edoc_notes.SQL) == 1
    assert client.get("/api/credits/emission", headers=auth).status_code == client.get("/api/edocs", headers=auth).status_code == 200


def test_contract_tag_after_void(client, auth):
    """El contrato vuelve a «Sin emitir» cuando SUNAT acepta la anulación de su boleta, y no con una devolución."""
    with SessionLocal() as db:
        from app.models import Sale
        d = db.query(EDoc).join(Sale, Sale.id == EDoc.sale_id).filter(Sale.voucher_type == "C", EDoc.environment == "PRODUCCION", EDoc.kind == "03", EDoc.status == "ACEPTADO").first()
        if d is None:
            pytest.skip("la demo no tiene un contrato emitido")
        credit = db.get(Sale, d.sale_id).credit_id
        n = EDoc(**{c.key: getattr(d, c.key) for c in EDoc.__mapper__.column_attrs if c.key != "id"})
        n.kind, n.number = "07", 900001
        db.add(n)
        db.flush()
        db.add(EDocNote(edoc_id=n.id, ref_id=d.id, code="01", reason="prueba"))
        db.commit()
        for code, status, want in (("01", "ACEPTADO", "SIN_EMITIR"), ("01", "PENDIENTE", "EMITIDO"), ("06", "ACEPTADO", "EMITIDO")):
            db.get(EDocNote, n.id).code, db.get(EDoc, n.id).status = code, status
            db.commit()
            row = client.get("/api/credits", headers=auth, params={"id": credit}).json()["data"][0]
            assert row["emission"] == want
            lines = client.get(f"/api/credits/{credit}", headers=auth).json()["data"]["lines"]
            assert {ln["emission"] for ln in lines if not ln["refinanced_credit_id"]} == {want}
        db.delete(db.get(EDocNote, n.id))
        db.flush()
        db.delete(db.get(EDoc, n.id))
        db.commit()


def test_note_on_imported(client, auth, sunat, prod):  # noqa: F811
    """Sobre una boleta de Unify: de prueba no afecta a la real; de verdad la anula y libera el contrato."""
    from datetime import date, datetime

    from app.models import EDocExternal, EDocExternalLine, EDocIssuer, Sale, SaleDetail
    with SessionLocal() as db:
        issuer = db.query(EDocIssuer).filter_by(ruc=RUC).one().id
        taken = db.query(EDoc.sale_id).filter(EDoc.sale_id.is_not(None))
        line = (db.query(SaleDetail).join(Sale, Sale.id == SaleDetail.sale_id)
                .filter(Sale.voucher_type == "C", Sale.deleted.is_(False), SaleDetail.credit_id.is_(None), SaleDetail.price > 0, Sale.id.not_in(taken)).first())
        sale, credit, total = line.sale_id, db.get(Sale, line.sale_id).credit_id, line.price * line.quantity

        def add(number, total, kind="03", series="B001", ref=None):
            x = EDocExternal(issuer_id=issuer, kind=kind, series=series, number=number, issue_date=date(2026, 12, 3), client_doc_type="1", client_doc="44556677",
                             client_name="CLIENTE Ñ", taxable=0, exempt=total, igv=0, total=total, description="LAPTOP\nSerie: X1", point="NINGUNO", ref=ref, add_time=datetime(2026, 12, 28))
            db.add(x)
            db.flush()
            return x.id
        full, part = add(7001, total), add(7002, D("500.00"))
        used = [full, part, add(3, D("200.00"), "07", "BC01", "B001-00007002"), add(60, D("1.00"), "07", "B001")]
        for ln in db.query(SaleDetail).filter_by(sale_id=sale, credit_id=None):
            db.add(EDocExternalLine(external_id=full, saledetail_id=ln.id, rule="I"))
        db.commit()
    url = "/api/edocs/external/{}".format
    get = lambda i: client.get(url(i), headers=auth).json()["data"]  # noqa: E731
    note = lambda i, **b: client.post(url(i) + "/notes", headers=auth, json={"kind": "07", "code": "01", "reason": "Se anuló", **b})  # noqa: E731
    tag = lambda: client.get("/api/credits", headers=auth, params={"id": credit}).json()["data"][0]["emission"]  # noqa: E731
    before = tag()
    assert before in ("EMITIDO", "PARCIAL") and client.post(url(full) + "/notes", json={}).status_code == 401

    assert _env(client, auth, "BETA").status_code == 200
    t = note(full)
    assert t.status_code == 201, t.json()
    t = t.json()["data"]
    assert (t["environment"], t["sale_id"], t["note"]["ref_external"], t["note"]["ref_label"]) == ("BETA", sale, True, "B001-007001")
    root = _verify(sunat.xml()[1])
    assert root.findtext("cac:BillingReference//cbc:ID", namespaces=NS) == "B001-7001" and root.findtext("cac:CreditNoteLine//cbc:Description", namespaces=NS) == "LAPTOP Serie: X1"
    assert get(full)["voided_by"] is None and tag() == before
    assert _env(client, auth, "PRODUCCION").status_code == 200
    assert D(get(full)["credit_left"]) == total  # la de prueba no descuenta de la real

    p = get(part)  # Unify ya le hizo una nota de crédito por 200
    assert D(p["credit_left"]) == 300 and [n["source"] for n in p["notes"]] == ["UNIFY"]
    assert {r["code"]: r["scope"] for r in p["reasons"] if r["kind"] == "07"} == {"07": "MONTO", "09": "MONTO"}
    assert note(part).status_code == note(part, code="07", amount="300.01").status_code == note(used[2]).status_code == 422
    r = note(part, code="07", amount="300", reason="Devolvió la laptop").json()["data"]
    assert (_get(client, auth, r["id"])["status"], r["sale_id"], r["label"]) == ("ACEPTADO", None, "B001-000061")  # sigue después de las que hizo Unify con esa serie
    assert get(part)["reasons"] == [] and _get(client, auth, r["id"])["note"]["code"] == "07"

    found = client.get("/api/edocs", headers=auth, params={"notable": True, "q": "B001-7001"}).json()
    assert [(x["source"], x["id"]) for x in found["data"]] == [("UNIFY", full)]
    n = note(full).json()["data"]
    assert n["environment"] == "PRODUCCION" and get(full)["voided_by"] == n["label"]
    assert tag() == "SIN_EMITIR" and note(full, kind="08", code="01", amount="5").status_code == 409
    assert client.get("/api/edocs", headers=auth, params={"notable": True, "q": "B001-7001"}).json()["total"] == 0
    row = next(x for x in client.get("/api/edocs", headers=auth, params={"q": "B001-7001"}).json()["data"])
    assert row["voided_by"] == n["label"]
    assert client.delete(f"/api/edocs/external/issuer/{issuer}", headers=auth).status_code == 409
    with SessionLocal() as db:
        ids = [i for i, in db.query(EDocNote.edoc_id).filter(EDocNote.external_id.is_not(None))]
        db.query(EDocNote).filter(EDocNote.edoc_id.in_(ids)).delete()
        db.query(EDoc).filter(EDoc.id.in_(ids)).delete()
        db.query(EDocExternalLine).filter(EDocExternalLine.external_id.in_(used)).delete()
        db.query(EDocExternal).filter(EDocExternal.id.in_(used)).delete()
        db.commit()
