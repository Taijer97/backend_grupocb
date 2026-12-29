"""Comprobantes electrónicos: cálculo del IGV, XML UBL 2.1, firma digital y envío a SUNAT (SEE del contribuyente).

Los secretos no están en la base ni pasan por el navegador. Por cada empresa, en la carpeta SUNAT_DIR del servidor:
- ``<RUC>.p12`` (o ``.pfx``): el certificado digital;
- ``<RUC>.env``: ``CERT_PASSWORD``, ``SOL_USER`` y ``SOL_PASSWORD`` (usuario secundario SOL).

En BETA (ambiente de pruebas de SUNAT, sin valor legal) no hacen falta: se firma con un certificado temporal y se usa
el usuario de pruebas que publica SUNAT.
"""

from __future__ import annotations

import base64
import io
import re
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from lxml import etree

from app.config import get_settings

CENT = Decimal("0.01")
IGV = Decimal("0.18")
PERU = timezone(timedelta(hours=-5))  # sin horario de verano
BOLETA, FACTURA, CREDIT, DEBIT = "03", "01", "07", "08"
KIND_LABEL = {BOLETA: "Boleta de venta electrónica", FACTURA: "Factura electrónica", CREDIT: "Nota de crédito electrónica", DEBIT: "Nota de débito electrónica"}
GRAVADO, EXONERADO = "GRAVADO", "EXONERADO"
OFF, BETA, PROD = "OFF", "BETA", "PRODUCCION"
# Estados: ver models.EDoc
PENDING, SENDING, ACCEPTED, OBSERVED, REJECTED, ERROR = "PENDIENTE", "ENVIANDO", "ACEPTADO", "OBSERVADO", "RECHAZADO", "ERROR"
BOLETA_ID_FROM = Decimal("700.00")  # por encima de este monto la boleta identifica al cliente

URLS = {BETA: "https://e-beta.sunat.gob.pe/ol-ti-itcpfegem-beta/billService",
        PROD: "https://e-factura.sunat.gob.pe/ol-ti-itcpfegem/billService"}
CONSULT_URL = "https://e-factura.sunat.gob.pe/ol-it-wsconscpegem/billConsultService"
TIMEOUT = 30


def now_pe() -> datetime:
    """Fecha y hora de Perú, sin importar la zona del servidor."""
    return datetime.now(PERU).replace(tzinfo=None, microsecond=0)


# ---------------------------------------------------------------- Validaciones y cálculo
def valid_ruc(ruc: str) -> bool:
    if not re.fullmatch(r"(10|15|16|17|20)\d{9}", ruc or ""):
        return False
    total = sum(int(d) * w for d, w in zip(ruc, (5, 4, 3, 2, 7, 6, 5, 4, 3, 2)))
    return (11 - total % 11) % 10 == int(ruc[10])


@dataclass
class Item:
    code: str
    description: str
    quantity: int
    price: Decimal  # unitario, con IGV incluido si es gravado
    total: Decimal
    base: Decimal  # valor de venta (sin IGV)
    igv: Decimal


@dataclass
class Totals:
    taxable: Decimal
    exempt: Decimal
    igv: Decimal
    total: Decimal


def compute(lines: list[tuple[str, str, int, Decimal]], igv_mode: str) -> tuple[list[Item], Totals]:
    """``lines``: (código, descripción, cantidad, precio). Los precios del sistema ya son los finales: si la operación es
    gravada, el IGV se saca de adentro; si es exonerada, el precio es el valor de venta."""
    items = []
    for code, desc, qty, price in lines:
        total = (price * qty).quantize(CENT, ROUND_HALF_UP)
        base = (total / (1 + IGV)).quantize(CENT, ROUND_HALF_UP) if igv_mode == GRAVADO else total
        items.append(Item(code, desc, qty, price, total, base, total - base))
    base = sum((i.base for i in items), Decimal("0.00"))
    igv = sum((i.igv for i in items), Decimal("0.00"))
    zero = Decimal("0.00")
    return items, Totals(taxable=base if igv_mode == GRAVADO else zero, exempt=zero if igv_mode == GRAVADO else base,
                         igv=igv, total=base + igv)


_U = ("", "UNO", "DOS", "TRES", "CUATRO", "CINCO", "SEIS", "SIETE", "OCHO", "NUEVE", "DIEZ", "ONCE", "DOCE", "TRECE", "CATORCE", "QUINCE",
      "DIECISEIS", "DIECISIETE", "DIECIOCHO", "DIECINUEVE", "VEINTE", "VEINTIUNO", "VEINTIDOS", "VEINTITRES", "VEINTICUATRO",
      "VEINTICINCO", "VEINTISEIS", "VEINTISIETE", "VEINTIOCHO", "VEINTINUEVE")
_D = ("", "", "", "TREINTA", "CUARENTA", "CINCUENTA", "SESENTA", "SETENTA", "OCHENTA", "NOVENTA")
_C = ("", "CIENTO", "DOSCIENTOS", "TRESCIENTOS", "CUATROCIENTOS", "QUINIENTOS", "SEISCIENTOS", "SETECIENTOS", "OCHOCIENTOS", "NOVECIENTOS")


def _hundreds(n: int) -> str:
    if n == 100:
        return "CIEN"
    r = n % 100
    rest = _U[r] if r < 30 else _D[r // 10] + (f" Y {_U[r % 10]}" if r % 10 else "")
    return " ".join(x for x in (_C[n // 100], rest) if x)


def _un(s: str) -> str:
    return re.sub(r"UNO$", "UN", s)


def in_words(v: Decimal) -> str:
    cents = int((v * 100).to_integral_value(ROUND_HALF_UP))
    n, c = divmod(cents, 100)
    mill, thou, rest = n // 1_000_000, n % 1_000_000 // 1000, n % 1000
    parts = []
    if mill:
        parts.append("UN MILLON" if mill == 1 else f"{_un(_hundreds(mill))} MILLONES")
    if thou:
        parts.append("MIL" if thou == 1 else f"{_un(_hundreds(thou))} MIL")
    if rest:
        parts.append(_hundreds(rest))
    return f"{' '.join(parts) or 'CERO'} CON {c:02d}/100 SOLES"


# ---------------------------------------------------------------- Certificado y usuario SOL
class EDocError(Exception):
    """Problema que el usuario puede corregir (falta el certificado, clave incorrecta…)."""


@dataclass
class Credentials:
    key: rsa.RSAPrivateKey
    cert: x509.Certificate
    username: str
    password: str


def secrets_dir() -> Path:
    return Path(get_settings().sunat_dir)


def _read_env(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            v = v.strip()
            out[k.strip()] = v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v
    return out


def _load_real(ruc: str) -> Credentials:
    if not re.fullmatch(r"\d{11}", ruc):  # el RUC forma el nombre del archivo
        raise EDocError("RUC no válido")
    folder = secrets_dir()
    p12 = next((p for p in (folder / f"{ruc}.p12", folder / f"{ruc}.pfx") if p.is_file()), None)
    env = folder / f"{ruc}.env"
    if p12 is None:
        raise EDocError(f"Falta el certificado digital {ruc}.p12 (o .pfx) en la carpeta «{folder.name}» del servidor.")
    if not env.is_file():
        raise EDocError(f"Falta el archivo {ruc}.env en la carpeta «{folder.name}» del servidor.")
    conf = _read_env(env)
    missing = [k for k in ("CERT_PASSWORD", "SOL_USER", "SOL_PASSWORD") if not conf.get(k)]
    if missing:
        raise EDocError(f"Falta completar {', '.join(missing)} en {ruc}.env.")
    try:
        key, cert, _ = pkcs12.load_key_and_certificates(p12.read_bytes(), conf["CERT_PASSWORD"].encode())
    except ValueError:
        raise EDocError("No se pudo abrir el certificado: revisa CERT_PASSWORD.") from None
    if cert is None or not isinstance(key, rsa.RSAPrivateKey):
        raise EDocError("El archivo no contiene un certificado con su clave privada RSA.")
    now = datetime.now(timezone.utc)
    if cert.not_valid_after_utc < now:
        raise EDocError(f"El certificado venció el {cert.not_valid_after_utc.astimezone(PERU):%d/%m/%Y}.")
    if cert.not_valid_before_utc > now:
        raise EDocError("El certificado todavía no está vigente.")
    user = conf["SOL_USER"].strip()
    return Credentials(key, cert, user if user.startswith(ruc) else ruc + user, conf["SOL_PASSWORD"])


_beta: dict[str, Credentials] = {}
_beta_lock = threading.Lock()


def _beta_credentials(ruc: str) -> Credentials:
    with _beta_lock:
        if ruc not in _beta:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            name = x509.Name([x509.NameAttribute(NameOID.COUNTRY_NAME, "PE"), x509.NameAttribute(NameOID.ORGANIZATION_NAME, "PRUEBAS BETA"),
                              x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, ruc), x509.NameAttribute(NameOID.COMMON_NAME, "PRUEBAS BETA")])
            now = datetime.now(timezone.utc)
            cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                    .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
                    .not_valid_after(now + timedelta(days=365)).sign(key, hashes.SHA256()))
            _beta[ruc] = Credentials(key, cert, f"{ruc}MODDATOS", "MODDATOS")  # usuario de pruebas que publica SUNAT
        return _beta[ruc]


def credentials(ruc: str, environment: str) -> Credentials:
    if environment == BETA:
        return _beta_credentials(ruc)
    if environment == PROD:
        return _load_real(ruc)
    raise EDocError("La empresa no tiene activada la emisión electrónica.")


def certificate_status(ruc: str) -> dict:
    """Para la pantalla de configuración: si está listo y hasta cuándo, sin mostrar ningún secreto."""
    try:
        c = _load_real(ruc)
    except (EDocError, OSError) as e:
        return {"ready": False, "message": str(e) if isinstance(e, EDocError) else "No se pudo leer la carpeta de certificados.", "expires": None}
    message = "Certificado y usuario SOL configurados."
    if ruc not in c.cert.subject.rfc4514_string():
        message += " Ojo: el certificado no menciona este RUC; confirma que sea de esta empresa."
    return {"ready": True, "message": message, "expires": c.cert.not_valid_after_utc.astimezone(PERU).date()}


# ---------------------------------------------------------------- Logo de la empresa en la impresión
LOGO_BYTES, LOGO_SIDE = 400_000, 1000
_PNG = b"\x89PNG\r\n\x1a\n"


def _logo_path(ruc: str) -> Path:
    return secrets_dir() / "logos" / f"{ruc}.png"


def logo(ruc: str) -> str | None:
    """El logo como «data:image/png;base64,…», o None si no hay (o no se puede leer: el comprobante se imprime igual)."""
    try:
        return "data:image/png;base64," + base64.b64encode(_logo_path(ruc).read_bytes()).decode()
    except OSError:
        return None


def save_logo(ruc: str, image: str | None) -> None:
    """Guarda el logo que preparó la pantalla (siempre PNG y ya reducido); None lo quita."""
    path = _logo_path(ruc)
    if image is None:
        path.unlink(missing_ok=True)
        return
    try:
        data = base64.b64decode(image.removeprefix("data:image/png;base64,"), validate=True)
    except ValueError:
        data = b""
    if not data.startswith(_PNG) or data[12:16] != b"IHDR" or not data.endswith(b"IEND\xaeB`\x82"):
        raise EDocError("El logo no es una imagen válida. Usa un archivo PNG o JPG.")
    if len(data) > LOGO_BYTES or not all(0 < int.from_bytes(data[i:i + 4]) <= LOGO_SIDE for i in (16, 20)):
        raise EDocError("El logo es demasiado grande.")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)  # quien imprime en ese momento ve el anterior o el nuevo, nunca uno a medias


# ---------------------------------------------------------------- XML UBL 2.1
NS = {
    None: "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
    "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
    "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2",
    "ds": "http://www.w3.org/2000/09/xmldsig#",
    "ext": "urn:oasis:names:specification:ubl:schema:xsd:CommonExtensionComponents-2",
}
_DS = "{%s}" % NS["ds"]
C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"


def _t(v: object, limit: int | None = None) -> str:
    """Texto seguro para el XML: sin saltos ni caracteres de control, escapado."""
    s = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f\ufffe\uffff]", " ", str(v or "")).split())
    return escape(s[:limit] if limit else s, {'"': "&quot;"})


def _tax_total(base: Decimal, igv: Decimal, mode: str, line: bool = False) -> str:
    code, name, kind = ("1000", "IGV", "VAT") if mode == GRAVADO else ("9997", "EXO", "VAT")
    extra = ""
    if line:
        extra = (f'<cbc:Percent>{"18.00" if mode == GRAVADO else "0.00"}</cbc:Percent>'
                 '<cbc:TaxExemptionReasonCode listAgencyName="PE:SUNAT" listName="Afectacion del IGV" '
                 f'listURI="urn:pe:gob:sunat:cpe:see:gem:catalogos:catalogo07">{"10" if mode == GRAVADO else "20"}</cbc:TaxExemptionReasonCode>')
    return (f'<cac:TaxTotal><cbc:TaxAmount currencyID="PEN">{igv}</cbc:TaxAmount><cac:TaxSubtotal>'
            f'<cbc:TaxableAmount currencyID="PEN">{base}</cbc:TaxableAmount><cbc:TaxAmount currencyID="PEN">{igv}</cbc:TaxAmount>'
            f'<cac:TaxCategory>{extra}<cac:TaxScheme><cbc:ID>{code}</cbc:ID><cbc:Name>{name}</cbc:Name>'
            f'<cbc:TaxTypeCode>{kind}</cbc:TaxTypeCode></cac:TaxScheme></cac:TaxCategory></cac:TaxSubtotal></cac:TaxTotal>')


def _payment_terms(rows) -> str:
    """Forma de pago de una factura. ``rows``: sus cuotas (fecha y monto); vacío es al contado."""
    def term(what: str, extra: str = "") -> str:
        return f"<cac:PaymentTerms><cbc:ID>FormaPago</cbc:ID><cbc:PaymentMeansID>{what}</cbc:PaymentMeansID>{extra}</cac:PaymentTerms>"
    if not rows:
        return term("Contado")
    money = '<cbc:Amount currencyID="PEN">{:.2f}</cbc:Amount>'.format
    return term("Credito", money(sum(r.amount for r in rows))) + "".join(
        term(f"Cuota{n:03d}", f"{money(r.amount)}<cbc:PaymentDueDate>{r.date:%Y-%m-%d}</cbc:PaymentDueDate>") for n, r in enumerate(rows, 1))


def build_xml(d) -> bytes:
    """XML sin firmar del comprobante ``d`` (models.EDoc, con ``issuer``, ``point`` e ``items`` ya cargados)."""
    iss, pt = d.issuer, d.point
    gravado = d.igv_mode == GRAVADO
    base = d.taxable if gravado else d.exempt
    notes = f'<cbc:Note languageLocaleID="1000">{_t(in_words(d.total))}</cbc:Note>'
    if not gravado:
        notes += ('<cbc:Note languageLocaleID="2001">BIENES TRANSFERIDOS EN LA AMAZONIA REGION SELVA PARA SER CONSUMIDOS EN LA MISMA</cbc:Note>')
    address = (f'<cac:RegistrationAddress>{f"<cbc:ID>{_t(pt.ubigeo)}</cbc:ID>" if pt.ubigeo else ""}'
               f'<cbc:AddressTypeCode>{_t(pt.establishment_code)}</cbc:AddressTypeCode>'
               f'{f"<cac:AddressLine><cbc:Line>{_t(pt.address, 200)}</cbc:Line></cac:AddressLine>" if pt.address else ""}'
               '<cac:Country><cbc:IdentificationCode>PE</cbc:IdentificationCode></cac:Country></cac:RegistrationAddress>')
    cus_address = (f'<cac:RegistrationAddress><cac:AddressLine><cbc:Line>{_t(d.client_address, 200)}</cbc:Line></cac:AddressLine>'
                   '</cac:RegistrationAddress>') if d.client_address else ""
    trade = f"<cac:PartyName><cbc:Name>{_t(iss.trade_name)}</cbc:Name></cac:PartyName>" if iss.trade_name else ""
    # Una nota es casi el mismo documento: cambian la raíz, los nombres de las líneas y el total, y dice qué comprobante modifica
    root, line_tag, qty_tag, total_tag = {CREDIT: ("CreditNote", "CreditNoteLine", "CreditedQuantity", "LegalMonetaryTotal"),
                                          DEBIT: ("DebitNote", "DebitNoteLine", "DebitedQuantity", "RequestedMonetaryTotal"),
                                          }.get(d.kind, ("Invoice", "InvoiceLine", "InvoicedQuantity", "LegalMonetaryTotal"))
    is_note = d.kind in (CREDIT, DEBIT)
    type_code = "" if is_note else f'<cbc:InvoiceTypeCode listID="0101">{d.kind}</cbc:InvoiceTypeCode>'
    modifies = (f'<cac:DiscrepancyResponse><cbc:ReferenceID>{d.note.ref}</cbc:ReferenceID><cbc:ResponseCode>{d.note.code}</cbc:ResponseCode>'
                f'<cbc:Description>{_t(d.note.reason, 250)}</cbc:Description></cac:DiscrepancyResponse><cac:BillingReference><cac:InvoiceDocumentReference>'
                f'<cbc:ID>{d.note.ref}</cbc:ID><cbc:DocumentTypeCode>{d.note.ref_kind}</cbc:DocumentTypeCode></cac:InvoiceDocumentReference></cac:BillingReference>'
                ) if is_note else ""
    terms = _payment_terms(d.terms) if d.kind == FACTURA else ""
    lines = ""
    for i, it in enumerate(d.items, 1):
        unit = (it.base / it.quantity).quantize(Decimal("0.0000000001"), ROUND_HALF_UP)
        lines += (
            f'<cac:{line_tag}><cbc:ID>{i}</cbc:ID><cbc:{qty_tag} unitCode="NIU">{it.quantity}</cbc:{qty_tag}>'
            f'<cbc:LineExtensionAmount currencyID="PEN">{it.base}</cbc:LineExtensionAmount>'
            f'<cac:PricingReference><cac:AlternativeConditionPrice><cbc:PriceAmount currencyID="PEN">{it.price}</cbc:PriceAmount>'
            '<cbc:PriceTypeCode>01</cbc:PriceTypeCode></cac:AlternativeConditionPrice></cac:PricingReference>'
            f'{_tax_total(it.base, it.igv, d.igv_mode, line=True)}'
            f'<cac:Item><cbc:Description>{_t(it.description, 500)}</cbc:Description>'
            f'{f"<cac:SellersItemIdentification><cbc:ID>{_t(it.code, 30)}</cbc:ID></cac:SellersItemIdentification>" if it.code else ""}</cac:Item>'
            f'<cac:Price><cbc:PriceAmount currencyID="PEN">{unit}</cbc:PriceAmount></cac:Price></cac:{line_tag}>')
    ns = " ".join(f'xmlns{":" + k if k else ""}="{v}"' for k, v in {**NS, None: NS[None].replace("Invoice", root)}.items())
    xml = (
        f'<{root} {ns}><ext:UBLExtensions><ext:UBLExtension><ext:ExtensionContent></ext:ExtensionContent></ext:UBLExtension></ext:UBLExtensions>'
        '<cbc:UBLVersionID>2.1</cbc:UBLVersionID><cbc:CustomizationID>2.0</cbc:CustomizationID>'
        f'<cbc:ID>{d.series}-{d.number}</cbc:ID><cbc:IssueDate>{d.issued_at:%Y-%m-%d}</cbc:IssueDate><cbc:IssueTime>{d.issued_at:%H:%M:%S}</cbc:IssueTime>'
        f'{type_code}{notes}<cbc:DocumentCurrencyCode>PEN</cbc:DocumentCurrencyCode>{modifies}'
        f'<cac:Signature><cbc:ID>{iss.ruc}</cbc:ID><cac:SignatoryParty><cac:PartyIdentification><cbc:ID>{iss.ruc}</cbc:ID></cac:PartyIdentification>'
        f'<cac:PartyName><cbc:Name>{_t(iss.name)}</cbc:Name></cac:PartyName></cac:SignatoryParty><cac:DigitalSignatureAttachment>'
        '<cac:ExternalReference><cbc:URI>#SignatureGnsis</cbc:URI></cac:ExternalReference></cac:DigitalSignatureAttachment></cac:Signature>'
        f'<cac:AccountingSupplierParty><cac:Party><cac:PartyIdentification><cbc:ID schemeID="6">{iss.ruc}</cbc:ID></cac:PartyIdentification>{trade}'
        f'<cac:PartyLegalEntity><cbc:RegistrationName>{_t(iss.name)}</cbc:RegistrationName>{address}</cac:PartyLegalEntity></cac:Party></cac:AccountingSupplierParty>'
        f'<cac:AccountingCustomerParty><cac:Party><cac:PartyIdentification><cbc:ID schemeID="{d.client_doc_type}">{_t(d.client_doc)}</cbc:ID></cac:PartyIdentification>'
        f'<cac:PartyLegalEntity><cbc:RegistrationName>{_t(d.client_name)}</cbc:RegistrationName>{cus_address}</cac:PartyLegalEntity></cac:Party></cac:AccountingCustomerParty>'
        f'{terms}{_tax_total(base, d.igv, d.igv_mode)}'
        f'<cac:{total_tag}><cbc:LineExtensionAmount currencyID="PEN">{base}</cbc:LineExtensionAmount>'
        f'<cbc:TaxInclusiveAmount currencyID="PEN">{d.total}</cbc:TaxInclusiveAmount><cbc:PayableAmount currencyID="PEN">{d.total}</cbc:PayableAmount></cac:{total_tag}>'
        f'{lines}</{root}>')
    return xml.encode("utf-8")


# ---------------------------------------------------------------- Firma (XMLDSig, RSA-SHA256)
def _parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)


def _c14n(el) -> bytes:
    return etree.tostring(el, method="c14n", exclusive=False, with_comments=False)


def _digest(data: bytes) -> str:
    h = hashes.Hash(hashes.SHA256())
    h.update(data)
    return base64.b64encode(h.finalize()).decode()


def sign(xml: bytes, cred: Credentials) -> tuple[bytes, str]:
    """Devuelve el XML firmado y su valor resumen (el que va impreso y en el QR)."""
    root = etree.fromstring(xml, _parser())
    digest = _digest(_c14n(root))
    cert = base64.b64encode(cred.cert.public_bytes(serialization.Encoding.DER)).decode()
    sig = etree.fromstring(
        f'<ds:Signature xmlns:ds="{NS["ds"]}" Id="SignatureGnsis"><ds:SignedInfo><ds:CanonicalizationMethod Algorithm="{C14N}"/>'
        '<ds:SignatureMethod Algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"/><ds:Reference URI=""><ds:Transforms>'
        '<ds:Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/></ds:Transforms>'
        f'<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/><ds:DigestValue>{digest}</ds:DigestValue></ds:Reference></ds:SignedInfo>'
        f'<ds:SignatureValue/><ds:KeyInfo><ds:X509Data><ds:X509Certificate>{cert}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></ds:Signature>', _parser())
    root.find(".//ext:ExtensionContent", {"ext": NS["ext"]}).append(sig)
    # SignedInfo se firma ya dentro del documento: hereda sus espacios de nombres, igual que al verificarla
    value = cred.key.sign(_c14n(sig.find(f"{_DS}SignedInfo")), padding.PKCS1v15(), hashes.SHA256())
    sig.find(f"{_DS}SignatureValue").text = base64.b64encode(value).decode()
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8"), digest


# ---------------------------------------------------------------- Envío a SUNAT
@dataclass
class Result:
    status: str
    code: str | None
    message: str
    cdr: bytes | None = None


def _post(url: str, body: bytes, action: str) -> bytes:
    """Llamada HTTP a SUNAT (las pruebas la reemplazan). Los errores SOAP llegan con código 500 y cuerpo XML."""
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": action})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:  # noqa: S310 — direcciones fijas https de SUNAT
            return r.read(5_000_000)
    except urllib.error.HTTPError as e:
        data = e.read(1_000_000)
        if b"Fault" in data:
            return data
        raise OSError(f"SUNAT respondió con el error {e.code}") from None


def _soap(cred: Credentials, body: str) -> bytes:
    return ('<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            'xmlns:ser="http://service.sunat.gob.pe" xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
            f'<soapenv:Header><wsse:Security><wsse:UsernameToken><wsse:Username>{escape(cred.username)}</wsse:Username>'
            f'<wsse:Password>{escape(cred.password)}</wsse:Password></wsse:UsernameToken></wsse:Security></soapenv:Header>'
            f'<soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>').encode()


def _text(root, name: str) -> str | None:
    el = next((e for e in root.iter() if isinstance(e.tag, str) and etree.QName(e).localname == name), None)
    return (el.text or "").strip() if el is not None else None


def read_cdr(zipped: bytes) -> Result:
    """Constancia de recepción: 0 = aceptado; con notas = observado; 2000 a 3999 = rechazado."""
    with zipfile.ZipFile(io.BytesIO(zipped)) as z:
        info = next((i for i in z.infolist() if i.filename.lower().endswith(".xml")), None)
        if info is None or info.file_size > 5_000_000:
            raise ValueError("constancia sin XML")
        cdr = z.read(info)
    root = etree.fromstring(cdr, _parser())
    code = _text(root, "ResponseCode")
    if code is None:
        raise ValueError("constancia sin código")
    message = _text(root, "Description") or ""
    notes = [e.text.strip() for e in root.iter() if isinstance(e.tag, str) and etree.QName(e).localname == "Note" and e.text and e.text.strip()]
    accepted = code == "0" or (code.isdigit() and int(code) >= 4000)
    status = REJECTED if not accepted else OBSERVED if notes or code != "0" else ACCEPTED
    return Result(status, code, "\n".join([message, *notes]).strip(), cdr)


def _fault(root) -> Result | None:
    if _text(root, "Fault") is None:
        return None
    raw_code, message = _text(root, "faultcode") or "", _text(root, "faultstring") or "Error de SUNAT"
    m = re.search(r"(\d{3,4})\s*$", raw_code) or re.search(r"^\s*(\d{3,4})\b", message)
    code = str(int(m.group(1))) if m else None
    detail = _text(root, "message")
    if detail and detail != message:
        message = f"{message}: {detail}"
    n = int(code) if code else 0
    if n == 0 or n in (100, 109) or 130 <= n <= 138:
        return Result(PENDING, code, message)  # SUNAT no pudo procesarlo ahora: se reintenta con el mismo archivo
    return Result(ERROR, code, message)  # no lo recibió: se corrige y se reenvía con el mismo número


def _zip(name: str, xml: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{name}.xml", xml)
    return out.getvalue()


def _consult(ruc: str, kind: str, series: str, number: int, cred: Credentials) -> Result | None:
    """Pide la constancia de un comprobante que SUNAT ya tenía (la respuesta del primer envío se perdió en el camino)."""
    body = (f"<ser:getStatusCdr><rucComprobante>{ruc}</rucComprobante><tipoComprobante>{kind}</tipoComprobante>"
            f"<serieComprobante>{series}</serieComprobante><numeroComprobante>{number}</numeroComprobante></ser:getStatusCdr>")
    root = etree.fromstring(_post(CONSULT_URL, _soap(cred, body), "urn:getStatusCdr"), _parser())
    content = _text(root, "content")
    return read_cdr(base64.b64decode(content)) if content else None


def send_bill(*, ruc: str, kind: str, series: str, number: int, environment: str, xml: bytes, digest: str, cred: Credentials) -> Result:
    name = f"{ruc}-{kind}-{series}-{number}"
    body = (f"<ser:sendBill><fileName>{name}.zip</fileName><contentFile>{base64.b64encode(_zip(name, xml)).decode()}</contentFile></ser:sendBill>")
    try:
        root = etree.fromstring(_post(URLS[environment], _soap(cred, body), "urn:sendBill"), _parser())
        fault = _fault(root)
        if fault and fault.code in ("1032", "1033") and environment == PROD:  # ya estaba registrado en SUNAT
            found = _consult(ruc, kind, series, number, cred)
            return found or Result(ERROR, fault.code, f"{fault.message}. Revisa este número en SUNAT Operaciones en Línea antes de volver a emitir.")
        if fault:
            return fault
        content = _text(root, "applicationResponse")
        if not content:
            return Result(PENDING, None, "SUNAT respondió sin constancia. Vuelve a enviarlo.")
        return read_cdr(base64.b64decode(content))
    except (OSError, ValueError, etree.XMLSyntaxError, zipfile.BadZipFile) as e:
        return Result(PENDING, None, f"No se obtuvo respuesta de SUNAT ({e}). Queda pendiente y se vuelve a intentar.")


def send_summary(*, name: str, environment: str, xml: bytes, cred: Credentials) -> tuple[str | None, Result | None]:
    """Envía una comunicación de baja o un resumen diario. Devuelve (ticket, None) o (None, qué pasó)."""
    body = (f"<ser:sendSummary><fileName>{name}.zip</fileName><contentFile>{base64.b64encode(_zip(name, xml)).decode()}</contentFile></ser:sendSummary>")
    try:
        root = etree.fromstring(_post(URLS[environment], _soap(cred, body), "urn:sendSummary"), _parser())
        if fault := _fault(root):
            return None, fault
        ticket = _text(root, "ticket")
        return (ticket, None) if ticket else (None, Result(PENDING, None, "SUNAT respondió sin ticket. Se vuelve a intentar."))
    except (OSError, ValueError, etree.XMLSyntaxError) as e:
        return None, Result(PENDING, None, f"No se obtuvo respuesta de SUNAT ({e}). Se vuelve a intentar.")


def ticket_status(*, ticket: str, environment: str, cred: Credentials) -> Result:
    """Qué pasó con un envío que dio ticket. PENDIENTE: SUNAT aún no termina, o no se le pudo preguntar."""
    body = f"<ser:getStatus><ticket>{escape(ticket)}</ticket></ser:getStatus>"
    try:
        root = etree.fromstring(_post(URLS[environment], _soap(cred, body), "urn:getStatus"), _parser())
        if fault := _fault(root):
            return Result(PENDING, fault.code, fault.message)
        code, content = (_text(root, "statusCode") or "").lstrip("0") or "0", _text(root, "content")
        if code == "98":
            return Result(PENDING, code, "SUNAT todavía lo está procesando.")
        if content:
            return read_cdr(base64.b64decode(content))
        if code == "0":
            return Result(PENDING, code, "SUNAT respondió sin constancia. Se vuelve a consultar.")
        return Result(ERROR, code, "SUNAT no pudo procesarlo.")
    except (OSError, ValueError, etree.XMLSyntaxError, zipfile.BadZipFile) as e:
        return Result(PENDING, None, f"No se obtuvo respuesta de SUNAT ({e}). Se vuelve a consultar.")


def qr_text(d) -> str:
    return "|".join([d.issuer.ruc, d.kind, d.series, str(d.number), str(d.igv), str(d.total), f"{d.issued_at:%Y-%m-%d}",
                     d.client_doc_type, d.client_doc, d.digest or ""]) + "|"
