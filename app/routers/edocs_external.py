"""Comprobantes emitidos en Unify (el sistema de facturación anterior), importados de su «Reporte de facturación» en Excel.

- Solo de consulta: no se envían a SUNAT. Se cruzan con los productos vendidos (services/unify_match.py): esos contratos cuentan
  como emitidos y no se vuelven a emitir.
- El Excel no dice de qué empresa es ni cómo respondió SUNAT. La empresa la elige quien importa; si los números ya existen con
  otro cliente o importe, o ya están en otra empresa, se rechaza el archivo completo.
- Volver a importar las mismas fechas no duplica nada.
"""

import io
import re
import unicodedata
import zipfile
from collections import Counter
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

import segno
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import and_, delete, func, insert, inspect, or_, select, update
from sqlalchemy.orm import Session, joinedload

from app import audit
from app.database import engine, get_db
from app.models import EDocExternal, EDocExternalLine, EDocIssuer, EDocNote, Employee, Sale, SaleDetail, Store
from app.realtime import realtime
from app.routers.credits import voucher
from app.schemas import ApiResponse
from app.security import get_current_user
from app.services import edocs as svc
from app.services import edoc_notes, unify_match
from app.services.xls import XlsError, read_rows
from app.store_scope import store_scope

router = APIRouter(prefix="/edocs/external", tags=["comprobantes de Unify"], dependencies=[Depends(get_current_user)])
SQL = "2026-12-28_comprobantes_unify.sql"
MAX_FILE = 40_000_000
CENT = Decimal("0.01")
X, L = EDocExternal, EDocExternalLine
_ready = False


def table_ready() -> bool:
    global _ready
    if not _ready:
        _ready = inspect(engine).has_table("edoc_external")
    return _ready


def bad(m: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, m)


class LoadedOut(BaseModel):
    """Lo que ya se importó de una empresa."""

    issuer_id: int
    name: str
    ruc: str
    count: int
    date_from: date | None
    date_to: date | None


class InfoOut(BaseModel):
    missing: str | None  # archivo SQL por ejecutar
    issuers: list[LoadedOut]
    linked: int = 0  # comprobantes cruzados con una venta


class ImportOut(BaseModel):
    total: int
    new: int
    existing: int
    date_from: date
    date_to: date
    amount: Decimal  # boletas, facturas y notas de débito, menos las notas de crédito
    kinds: dict[str, int]
    points: dict[str, int]
    last: dict[str, int]  # último número de cada serie
    linked: int | None = None  # comprobantes cruzados con una venta, de todo lo importado


class MatchOut(BaseModel):
    linked: int
    changed: int


class SaleLinkOut(BaseModel):
    sale_id: int
    credit_id: int | None
    number: str
    date: date
    items: list[str]
    by_serial: bool


class LinkIn(BaseModel):
    linked: bool


class ExternalOut(BaseModel):
    id: int
    kind: str
    label: str
    issue_date: date
    issuer_name: str
    issuer_ruc: str
    client_doc_type: str
    client_doc: str
    client_name: str
    taxable: Decimal
    exempt: Decimal
    igv: Decimal
    total: Decimal
    description: str | None
    point: str | None
    ref: str | None
    add_by: str | None
    add_time: datetime
    sales: list[SaleLinkOut] = []  # contratos o ventas a los que corresponde
    unlinked: bool = False  # una persona dijo que no correspondía
    # Para imprimirlo como los del sistema
    trade_name: str | None
    fiscal_address: str | None
    in_words: str
    qr_svg: str
    logo: str | None
    environment: str  # con qué ambiente saldrían sus notas
    igv_mode: str
    voided_by: str | None = None
    notes: list[edoc_notes.NoteRow] = []
    reasons: list[edoc_notes.ReasonOut] = []
    credit_left: Decimal = Decimal(0)


# ---------------------------------------------------------------- Lectura del Excel
def _key(v) -> str:
    text = unicodedata.normalize("NFD", str(v or "")).encode("ascii", "ignore").decode().upper()
    return re.sub(r"[^A-Z0-9]", "", text)


COLUMNS = {"date": "FECHADOCUMENTO", "kind": "BOLFACT", "series": "SERIE", "number": "NUMERO", "ref_date": "RFECHA", "ref_kind": "RDOC",
           "ref": "RNUMERO", "doc_type": "DOC", "doc": "NUMERORUC", "name": "RAZONSOCIAL", "taxable": "BIMP", "igv": "IGV",
           "exempt": "EXONERADO", "total": "TOTAL", "description": "GLOSA", "point": "PUNTODEVENTA"}
OPTIONAL = {"ref_date", "ref_kind", "ref", "description", "point"}


def _text(v) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return "" if v is None else str(v).strip()


def _date(v) -> date:
    if isinstance(v, datetime):
        return v.date()
    return datetime.strptime(_text(v), "%d/%m/%Y").date()


def _money(v) -> Decimal:
    x = Decimal(_text(v).replace(",", "") or "0")
    if not x.is_finite() or abs(x) >= 10**10:
        raise InvalidOperation
    return x.quantize(CENT)


def parse(data: bytes) -> list[dict]:
    if len(data) > MAX_FILE:
        raise bad("El archivo pesa más de 40 MB: descárgalo por periodos más cortos")
    try:
        if data[:2] == b"PK":  # lo abrieron en Excel y lo guardaron como .xlsx
            from openpyxl import load_workbook
            rows = [list(r) for r in load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True)]
        else:
            rows = read_rows(data)
    except XlsError as e:
        raise bad(f"{e}. Sube el Excel de Unify: Reportes › Facturación") from e
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as e:
        raise bad("No se pudo abrir el Excel. Sube el de Unify: Reportes › Facturación") from e
    if not rows:
        raise bad("El Excel está vacío")
    head = {_key(v): i for i, v in reversed(list(enumerate(rows[0])))}
    where = {k: head.get(c) for k, c in COLUMNS.items()}
    if lost := [c for k, c in COLUMNS.items() if where[k] is None and k not in OPTIONAL]:
        raise bad(f"No parece el reporte de facturación de Unify: falta la columna {lost[0]}")
    out: dict[tuple, dict] = {}
    for n, row in enumerate(rows[1:], 2):
        get = lambda k: row[where[k]] if where[k] is not None and where[k] < len(row) else None  # noqa: B023, E731
        if not _text(get("number")):
            continue  # filas en blanco
        try:
            kind = _text(get("kind")).zfill(2)
            series, number, doc_type, doc = _text(get("series")).upper(), int(_text(get("number"))), _text(get("doc_type")), _text(get("doc"))
            if kind not in ("01", "03", "07", "08") or not 1 <= len(series) <= 4 or not 0 < number < 10**9 or len(doc_type) > 1 or len(doc) > 15:
                raise ValueError
            if doc.isdigit():  # Excel les quita los ceros de adelante
                doc = doc.zfill({"1": 8, "6": 11}.get(doc_type, 0))
            ref = _text(get("ref"))
            when = _date(get("date"))
            money = {k: _money(get(k)) for k in ("taxable", "igv", "exempt", "total")}
        except (ValueError, InvalidOperation) as e:
            raise bad(f"No se entiende la fila {n} del Excel. No se importó nada") from e
        r = dict(kind=kind, series=series, number=number, issue_date=when, client_doc_type=doc_type or "0", client_doc=doc or "-",
                 client_name=_text(get("name"))[:255] or "—", **money, description=_text(get("description"))[:15000] or None,
                 point=_text(get("point"))[:64] or None, ref=ref[:64] if ref not in ("", "-") else None)
        key = (kind, series, number)
        if key in out and _same(out[key]) != _same(r):
            raise bad(f"El Excel trae dos veces el número {series}-{number} con datos distintos")
        out.setdefault(key, r)
    if not out:
        raise bad("El Excel no trae comprobantes en esas fechas")
    return list(out.values())


def _same(r: dict) -> tuple:
    return r["client_doc"], r["total"], r["issue_date"]


def _compare(db: Session, issuer: EDocIssuer, rows: list[dict]) -> list[dict]:
    """Los que faltan. Rechaza el archivo si parece de otra empresa."""
    lo, hi = min(r["issue_date"] for r in rows), max(r["issue_date"] for r in rows)
    mine: dict[tuple, tuple] = {}
    for k, s, n, doc, total, when in db.execute(select(X.kind, X.series, X.number, X.client_doc, X.total, X.issue_date).where(X.issuer_id == issuer.id)):
        mine[k, s, n] = (doc, total, when)
    for r in rows:
        old = mine.get((r["kind"], r["series"], r["number"]))
        if old and old != _same(r):
            raise HTTPException(status.HTTP_409_CONFLICT, f"El {r['series']}-{r['number']} ya está importado en {issuer.name} con otros datos. "
                                                          "Revisa que hayas elegido la empresa correcta. No se importó nada")
    others = {(k, s, n, doc, total): name for k, s, n, doc, total, name in db.execute(
        select(X.kind, X.series, X.number, X.client_doc, X.total, EDocIssuer.name).join(EDocIssuer, EDocIssuer.id == X.issuer_id)
        .where(X.issuer_id != issuer.id, X.issue_date.between(lo, hi)))}
    for r in rows:
        if name := others.get((r["kind"], r["series"], r["number"], r["client_doc"], r["total"])):
            raise HTTPException(status.HTTP_409_CONFLICT, f"El {r['series']}-{r['number']} ya está importado en {name}: el Excel parece de esa empresa. No se importó nada")
    return [r for r in rows if (r["kind"], r["series"], r["number"]) not in mine]


def _summary(rows: list[dict], new: int) -> ImportOut:
    last: dict[str, int] = {}
    for r in rows:
        last[r["series"]] = max(last.get(r["series"], 0), r["number"])
    return ImportOut(total=len(rows), new=new, existing=len(rows) - new, date_from=min(r["issue_date"] for r in rows), date_to=max(r["issue_date"] for r in rows),
                     amount=sum((-abs(r["total"]) if r["kind"] == "07" else r["total"] for r in rows), Decimal("0.00")),
                     kinds=dict(Counter(r["kind"] for r in rows)), points=dict(Counter(r["point"] or "—" for r in rows).most_common()), last=last)


def _issuer(db: Session, issuer_id: int, scope: int | None, lock: bool = False) -> EDocIssuer:
    if scope is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo quien ve todas las tiendas puede hacerlo")
    if not table_ready():
        raise HTTPException(status.HTTP_409_CONFLICT, f"Falta ejecutar sql/{SQL} en la base de datos.")
    q = select(EDocIssuer).where(EDocIssuer.id == issuer_id)
    issuer = db.scalar(q.with_for_update() if lock else q)
    if issuer is None:
        raise bad("Elige la empresa")
    return issuer


FILE = Body(..., media_type="application/octet-stream")


# ---------------------------------------------------------------- Rutas
@router.get("", response_model=ApiResponse[InfoOut])
def info(db: Session = Depends(get_db)):
    if not inspect(engine).has_table("edoc_issuer"):
        return ApiResponse(data=InfoOut(missing="2026-12-28_emision_electronica.sql", issuers=[]))
    ready = table_ready()
    got = {i: (n, a, b) for i, n, a, b in db.execute(select(X.issuer_id, func.count(), func.min(X.issue_date), func.max(X.issue_date)).group_by(X.issuer_id))} if ready else {}
    rows = []
    for i in db.scalars(select(EDocIssuer).order_by(EDocIssuer.id)):
        n, a, b = got.get(i.id, (0, None, None))
        rows.append(LoadedOut(issuer_id=i.id, name=i.name, ruc=i.ruc, count=n, date_from=a, date_to=b))
    linked = db.scalar(select(func.count(func.distinct(L.external_id))).where(L.excluded.is_(False))) if ready and unify_match.ready() else 0
    return ApiResponse(data=InfoOut(missing=SQL if not ready else None if unify_match.ready() else unify_match.SQL, issuers=rows, linked=linked or 0))


@router.post("/preview", response_model=ApiResponse[ImportOut])
def preview(issuer_id: int = Query(...), data: bytes = FILE, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """Qué trae el Excel, sin guardar nada."""
    issuer = _issuer(db, issuer_id, scope)
    rows = parse(data)
    return ApiResponse(data=_summary(rows, len(_compare(db, issuer, rows))))


@router.post("/import", response_model=ApiResponse[ImportOut], status_code=201)
def do_import(issuer_id: int = Query(...), data: bytes = FILE, db: Session = Depends(get_db), user: Employee = Depends(get_current_user),
              scope: int | None = Depends(store_scope)):
    rows = parse(data)
    with realtime.lock([f"edoc-external:{issuer_id}"], "Otra persona está importando comprobantes de esta empresa"):
        issuer = _issuer(db, issuer_id, scope, lock=True)
        new = _compare(db, issuer, rows)
        now, by = datetime.now().replace(microsecond=0), user.fullname
        for k in range(0, len(new), 1000):
            db.execute(insert(X), [{**r, "issuer_id": issuer.id, "add_by": by, "add_time": now} for r in new[k:k + 1000]])
        out = _summary(rows, len(new))
        if unify_match.ready():
            out.linked, _ = unify_match.run(db, by)
        audit.note("edoc_external", issuer.id, {"importados de Unify": [None, len(new)], "empresa": [None, issuer.name],
                                                "periodo": [None, f"{out.date_from:%d/%m/%Y} al {out.date_to:%d/%m/%Y}"]})
        db.commit()
    return ApiResponse(data=out)


@router.delete("/issuer/{issuer_id}", response_model=ApiResponse[int])
def remove_all(issuer_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    """Quita todo lo importado de una empresa (p. ej. si se eligió la equivocada). No toca Unify ni lo emitido aquí."""
    issuer = _issuer(db, issuer_id, scope, lock=True)
    if edoc_notes.ready() and db.scalar(select(EDocNote.edoc_id).join(X, X.id == EDocNote.external_id).where(X.issuer_id == issuer.id).limit(1)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Ya se emitieron notas sobre comprobantes importados de esta empresa: no se pueden quitar")
    if unify_match.ready():
        db.execute(delete(L).where(L.external_id.in_(select(X.id).where(X.issuer_id == issuer.id))))
    n = db.execute(delete(X).where(X.issuer_id == issuer.id)).rowcount
    audit.note("edoc_external", issuer.id, {"importados de Unify": [n, 0], "empresa": [issuer.name, issuer.name]})
    db.commit()
    return ApiResponse(data=n)


def _run_match(db: Session, user: Employee) -> MatchOut:
    if not unify_match.ready():
        raise HTTPException(status.HTTP_409_CONFLICT, f"Falta ejecutar sql/{unify_match.SQL} en la base de datos.")
    linked, changed = unify_match.run(db, user.fullname)
    return MatchOut(linked=linked, changed=changed)


@router.post("/match", response_model=ApiResponse[MatchOut])
def match(db: Session = Depends(get_db), user: Employee = Depends(get_current_user), scope: int | None = Depends(store_scope)):
    """Vuelve a cruzar todo con las ventas (p. ej. si se cargaron contratos después de importar)."""
    if scope is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo quien ve todas las tiendas puede hacerlo")
    with realtime.lock(["edoc-external:match"], "Otra persona está cruzando los comprobantes"):
        out = _run_match(db, user)
        audit.note("edoc_external", 0, {"comprobantes con venta": [None, out.linked], "enlaces cambiados": [None, out.changed]})
        db.commit()
    return ApiResponse(data=out)


def _points_of(db: Session, store_id: int) -> list[str]:
    """Sedes de Unify («PUCALLPA») que corresponden a la tienda («TIENDA C&B-PUCALLPA»)."""
    store = (db.scalar(select(Store.name).where(Store.id == store_id)) or "").upper()
    return [p for p in db.scalars(select(X.point).where(X.point.is_not(None)).distinct()) if p.strip() and p.strip().upper() in store]


def of_store(db: Session, store_id: int):
    """Condición: los importados de una tienda. Son los de sus ventas y, si no tienen venta, los emitidos en su sede."""
    here = X.point.in_(_points_of(db, store_id))
    if not unify_match.ready():
        return here
    sold = (select(L.external_id).join(SaleDetail, SaleDetail.id == L.saledetail_id).join(Sale, Sale.id == SaleDetail.sale_id)
            .where(L.excluded.is_(False), Sale.deleted.is_(False)))
    return or_(X.id.in_(sold.where(Sale.store_id == store_id)), and_(here, X.id.not_in(sold)))


def _get(db: Session, external_id: int, scope: int | None) -> ExternalOut:
    d = db.scalar(select(X).where(X.id == external_id).options(joinedload(X.issuer))) if table_ready() else None
    sales: dict[int, SaleLinkOut] = {}
    unlinked = False
    if d is not None and unify_match.ready():
        for sale, name, rule, excluded in db.execute(
                select(Sale, SaleDetail.description, L.rule, L.excluded).join(SaleDetail, SaleDetail.sale_id == Sale.id)
                .join(L, L.saledetail_id == SaleDetail.id).where(L.external_id == d.id, Sale.deleted.is_(False)).order_by(Sale.id, SaleDetail.id)):
            if excluded:
                unlinked = True
                continue
            row = sales.setdefault(sale.id, SaleLinkOut(sale_id=sale.id, credit_id=sale.credit_id, number=voucher(sale.voucher_series, sale.voucher_num),
                                                        date=sale.date, items=[], by_serial=False))
            row.items.append(name or "—")
            row.by_serial |= rule == unify_match.SERIAL
    # Con una sola tienda: los que tienen venta (también se abren desde el contrato) y los emitidos en su sede
    if d is None or scope is not None and not sales and d.point not in _points_of(db, scope):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comprobante no encontrado")
    # El QR lleva los datos del comprobante; el valor resumen queda vacío porque el Excel no lo trae
    view = SimpleNamespace(**{k: getattr(d, k) for k in ("issuer", "kind", "series", "number", "igv", "total", "client_doc_type", "client_doc")}, issued_at=d.issue_date, digest="")
    own = {"issuer_name": d.issuer.name, "issuer_ruc": d.issuer.ruc, "trade_name": d.issuer.trade_name, "fiscal_address": d.issuer.address,
           "in_words": svc.in_words(d.total), "logo": svc.logo(d.issuer.ruc), "sales": list(sales.values()), "unlinked": unlinked,
           "qr_svg": segno.make(svc.qr_text(view), error="m", micro=False).svg_inline(scale=1, border=2, omitsize=True)}
    ref = edoc_notes.external_ref(db, d)
    own |= {"environment": edoc_notes.external_env(d), "igv_mode": ref.igv_mode, **dict(edoc_notes.summary(ref))}
    return ExternalOut(**{k: getattr(d, k) for k in ExternalOut.model_fields if k not in own}, **own)


@router.get("/{external_id}", response_model=ApiResponse[ExternalOut])
def get_external(external_id: int, db: Session = Depends(get_db), scope: int | None = Depends(store_scope)):
    return ApiResponse(data=_get(db, external_id, scope))


@router.put("/{external_id}/link", response_model=ApiResponse[ExternalOut])
def set_link(external_id: int, body: LinkIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user), scope: int | None = Depends(store_scope)):
    """Corrige el cruce: «no corresponde» a esos productos (vuelven a quedar sin emitir), o deshace esa corrección."""
    before = _get(db, external_id, scope)
    if body.linked:
        db.execute(delete(L).where(L.external_id == external_id, L.excluded.is_(True)))
        _run_match(db, user)
    else:
        db.execute(update(L).where(L.external_id == external_id).values(excluded=True, upd_by=user.fullname, upd_time=datetime.now().replace(microsecond=0)))
    db.flush()
    after = _get(db, external_id, None)
    text = lambda x: ", ".join(s.number for s in x.sales) or "ninguna"  # noqa: E731
    audit.note("edoc_external", external_id, {f"venta de {before.label}": [text(before), text(after)]})
    db.commit()
    return ApiResponse(data=after)
