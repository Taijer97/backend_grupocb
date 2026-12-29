"""Baja de comprobantes ante SUNAT, para los que se emitieron por error y no se entregaron al cliente.

- Facturas y sus notas: comunicación de baja (RA). Boletas y sus notas: resumen diario (RC) con el estado «anulado».
- El envío no se responde al momento: SUNAT da un ticket y después se consulta con él.
- Plazo: 7 días calendario desde el día siguiente a la emisión. Pasado ese tiempo se anula con una nota de crédito.
"""

from datetime import date, timedelta

from sqlalchemy import exists, inspect, select, true
from sqlalchemy.orm import Session

from app.database import engine
from app.models import EDoc, EDocVoid
from app.services import edocs as svc
from app.services.edocs import ACCEPTED, ERROR, REJECTED

SQL = "2026-12-28_comunicacion_baja.sql"
SUMMARY, NOTICE = "RC", "RA"
WAITING = "PROCESO"  # SUNAT dio el ticket y todavía no responde
FAILED = (REJECTED, ERROR)  # no procedió: se puede volver a pedir
DAYS = 7
NAMES = {SUMMARY: "Resumen diario", NOTICE: "Comunicación de baja"}
_ready = False


def ready() -> bool:
    global _ready
    if not _ready:
        _ready = inspect(engine).has_table("edoc_void")
    return _ready


def standing(column):
    """Condición: el comprobante (``column``: su id) no está dado de baja."""
    if not ready():
        return true()
    return ~exists(select(EDocVoid.id).where(EDocVoid.edoc_id == column, EDocVoid.status == ACCEPTED).correlate_except(EDocVoid))


def of_docs(db: Session, ids: list[int]) -> dict[int, EDocVoid]:
    """La última baja pedida de cada comprobante."""
    if not ids or not ready():
        return {}
    return {v.edoc_id: v for v in db.scalars(select(EDocVoid).where(EDocVoid.edoc_id.in_(ids)).order_by(EDocVoid.id))}


def deadline(d: EDoc) -> date:
    return d.issued_at.date() + timedelta(days=DAYS)


def _head(v: EDocVoid, root: str, custom: str, reference: date) -> str:
    iss = v.issuer
    ns = " ".join(f'xmlns{":" + k if k else ""}="{u}"' for k, u in {
        None: f"urn:sunat:names:specification:ubl:peru:schema:xsd:{root}-1", "cac": svc.NS["cac"], "cbc": svc.NS["cbc"], "ds": svc.NS["ds"], "ext": svc.NS["ext"],
        "sac": "urn:sunat:names:specification:ubl:peru:schema:xsd:SunatAggregateComponents-1"}.items())
    return (f'<{root} {ns}><ext:UBLExtensions><ext:UBLExtension><ext:ExtensionContent></ext:ExtensionContent></ext:UBLExtension></ext:UBLExtensions>'
            f'<cbc:UBLVersionID>2.0</cbc:UBLVersionID><cbc:CustomizationID>{custom}</cbc:CustomizationID><cbc:ID>{v.label}</cbc:ID>'
            f'<cbc:ReferenceDate>{reference:%Y-%m-%d}</cbc:ReferenceDate><cbc:IssueDate>{v.day:%Y-%m-%d}</cbc:IssueDate>'
            f'<cac:Signature><cbc:ID>{iss.ruc}</cbc:ID><cac:SignatoryParty><cac:PartyIdentification><cbc:ID>{iss.ruc}</cbc:ID></cac:PartyIdentification>'
            f'<cac:PartyName><cbc:Name>{svc._t(iss.name)}</cbc:Name></cac:PartyName></cac:SignatoryParty><cac:DigitalSignatureAttachment>'
            '<cac:ExternalReference><cbc:URI>#SignatureGnsis</cbc:URI></cac:ExternalReference></cac:DigitalSignatureAttachment></cac:Signature>'
            f'<cac:AccountingSupplierParty><cbc:CustomerAssignedAccountID>{iss.ruc}</cbc:CustomerAssignedAccountID><cbc:AdditionalAccountID>6</cbc:AdditionalAccountID>'
            f'<cac:Party><cac:PartyLegalEntity><cbc:RegistrationName>{svc._t(iss.name)}</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingSupplierParty>')


def build_xml(v: EDocVoid, d: EDoc, modifies: tuple[str, str] | None) -> bytes:
    """``modifies``: si ``d`` es una nota, (tipo, serie-número) de la boleta que modifica."""
    day = d.issued_at.date()
    if v.kind == NOTICE:
        return (_head(v, "VoidedDocuments", "1.0", day) + f'<sac:VoidedDocumentsLine><cbc:LineID>1</cbc:LineID><cbc:DocumentTypeCode>{d.kind}</cbc:DocumentTypeCode>'
                f'<sac:DocumentSerialID>{d.series}</sac:DocumentSerialID><sac:DocumentNumberID>{d.number}</sac:DocumentNumberID>'
                f'<sac:VoidReasonDescription>{svc._t(v.reason, 100)}</sac:VoidReasonDescription></sac:VoidedDocumentsLine></VoidedDocuments>').encode()
    taxed = d.igv_mode == svc.GRAVADO
    ref = (f'<cac:BillingReference><cac:InvoiceDocumentReference><cbc:ID>{modifies[1]}</cbc:ID><cbc:DocumentTypeCode>{modifies[0]}</cbc:DocumentTypeCode>'
           '</cac:InvoiceDocumentReference></cac:BillingReference>') if modifies else ""
    money = 'currencyID="PEN"'
    return (_head(v, "SummaryDocuments", "1.1", day) + f'<sac:SummaryDocumentsLine><cbc:LineID>1</cbc:LineID><cbc:DocumentTypeCode>{d.kind}</cbc:DocumentTypeCode>'
            f'<cbc:ID>{d.series}-{d.number}</cbc:ID><cac:AccountingCustomerParty><cbc:CustomerAssignedAccountID>{svc._t(d.client_doc)}</cbc:CustomerAssignedAccountID>'
            f'<cbc:AdditionalAccountID>{d.client_doc_type}</cbc:AdditionalAccountID></cac:AccountingCustomerParty>{ref}'
            f'<cac:Status><cbc:ConditionCode>3</cbc:ConditionCode></cac:Status><sac:TotalAmount {money}>{d.total}</sac:TotalAmount>'
            f'<sac:BillingPayment><cbc:PaidAmount {money}>{d.taxable if taxed else d.exempt}</cbc:PaidAmount><cbc:InstructionID>{"01" if taxed else "02"}</cbc:InstructionID></sac:BillingPayment>'
            f'<cac:TaxTotal><cbc:TaxAmount {money}>{d.igv}</cbc:TaxAmount><cac:TaxSubtotal><cbc:TaxAmount {money}>{d.igv}</cbc:TaxAmount><cac:TaxCategory><cbc:Percent>18.00</cbc:Percent><cac:TaxScheme>'
            '<cbc:ID>1000</cbc:ID><cbc:Name>IGV</cbc:Name><cbc:TaxTypeCode>VAT</cbc:TaxTypeCode></cac:TaxScheme></cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>'
            '</sac:SummaryDocumentsLine></SummaryDocuments>').encode()
