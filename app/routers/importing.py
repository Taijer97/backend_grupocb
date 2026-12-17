"""Administración › Importar datos: docentes e instituciones educativas desde .csv o .xlsx.

Acepta el formato del sistema anterior (fila 1: TEA/IE, fila 3: campos, datos desde la fila 5) y uno simple
con una fila de encabezados (como la plantilla que se descarga aquí). Primero se revisa (vista previa con lo
que se creará, actualizará o tiene errores) y luego se confirma: solo se guardan las filas válidas.
"""

import base64
import csv
import io
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Agreement, Customer, Employee, Ubigeo, Workcenter
from app.routers.people import TeacherIn, WorkcenterIn, _fullname1
from app.security import get_current_user

router = APIRouter(prefix="/admin/import", tags=["administración"], dependencies=[Depends(get_current_user)])

KINDS = {"docentes", "instituciones"}

# campo → encabezados aceptados (el primero es el de la plantilla)
TEACHER_COLS: dict[str, list[str]] = {
    "dni": ["DNI"],
    "lastpatname": ["AP. PATERNO", "APELLIDO PATERNO"],
    "lastmatname": ["AP. MATERNO", "APELLIDO MATERNO"],
    "firstname": ["NOMBRES"],
    "sex": ["SEXO", "id_sex"],
    "birthday": ["F. NAC", "FECHA NACIMIENTO", "FECHA DE NACIMIENTO"],
    "workcenter": ["CENTRO DE TRABAJO", "INSTITUCION", "INSTITUCIÓN EDUCATIVA"],
    "ca_modularcode": ["COD. MODULAR", "CODIGO MODULAR", "CÓDIGO MODULAR"],
    "ca_appointmentcode": ["COD. CARGO", "CODIGO CARGO"],
    "ca_conditioncode": ["CONDICIÓN(A|C)", "CONDICION", "CONDICIÓN"],
    "ca_codofin": ["CODOFIN"],
    "ca_income": ["ING. NETO (S/.)", "INGRESO NETO"],
    "ca_netincome": ["DESCUENTO (S/.)", "DESCUENTO"],
    "ca_creditlimit": ["LIQUIDEZ (S/.)", "LIQUIDEZ"],
    "agreement_id": ["ID CONVENIO", "CONVENIO"],
    "district": ["ID DISTRITO", "UBIGEO", "DISTRITO"],
    "phonemobile": ["CELULAR"],
    "address": ["DIRECCIÓN", "DIRECCION"],
}
SCHOOL_COLS: dict[str, list[str]] = {
    "name": ["NOMBRE", "INSTITUCIÓN EDUCATIVA", "INSTITUCION"],
    "agreement_id": ["ID CONVENIO", "CONVENIO"],
    "district": ["ID DISTRITO", "UBIGEO", "DISTRITO"],
    "address": ["DIRECCIÓN", "DIRECCION"],
    "reference": ["REFERENCIA"],
}
LEGACY_FIELDS = {  # nombres de campo del formato anterior → los nuestros
    "workcenter": "workcenter", "id_sex": "sex", "id_district": "district", "id_agreement": "agreement_id",
}


class ImportIn(BaseModel):
    filename: str = Field(max_length=200)
    content_b64: str = Field(max_length=15_000_000)  # ~10 MB


class ImportRow(BaseModel):
    row: int
    action: str  # CREATE | UPDATE | ERROR | SKIP
    key: str
    label: str
    message: str | None = None


class ImportOut(BaseModel):
    kind: str
    total: int
    create: int
    update: int
    errors: int
    rows: list[ImportRow]
    applied: bool = False


def _norm(s: str) -> str:
    return " ".join(str(s or "").replace("﻿", "").split()).upper()


def _read_table(body: ImportIn) -> list[list[str]]:
    try:
        raw = base64.b64decode(body.content_b64, validate=True)
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Archivo no válido") from None
    name = body.filename.lower()
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            ws = load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active
        except Exception:  # noqa: BLE001
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No se pudo leer el Excel (.xlsx)") from None
        out = []
        for r in ws.iter_rows(values_only=True):
            out.append(["" if v is None else (v.strftime("%Y-%m-%d") if isinstance(v, (date, datetime)) else
                                             (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v))) for v in r])
        return out
    if not name.endswith((".csv", ".txt")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Sube un archivo .csv o .xlsx")
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:4000]
    delim = ";" if sample.count(";") > sample.count(",") else ","
    return [r for r in csv.reader(io.StringIO(text), delimiter=delim)]


def _records(table: list[list[str]], cols: dict[str, list[str]], legacy_key: str) -> list[tuple[int, dict[str, str]]]:
    """Filas como dict campo → valor, con el número de fila del archivo."""
    table = [r for r in table]
    if not table:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El archivo está vacío")
    if _norm(table[0][0] if table[0] else "") in {"TEA", "IE"}:  # formato del sistema anterior
        if _norm(table[0][0]) != legacy_key:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El archivo es de otro tipo de datos")
        fields = [LEGACY_FIELDS.get(f.strip(), f.strip()) for f in (table[2] if len(table) > 2 else [])]
        start = 4
    else:
        aliases = {_norm(a): f for f, names in cols.items() for a in [*names, f]}
        fields = [aliases.get(_norm(h), "") for h in table[0]]
        if not any(fields):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                "No se reconocen los encabezados. Usa la plantilla de «Descargar formato».")
        start = 1
    out = []
    for i, r in enumerate(table[start:], start=start + 1):
        if not any(str(v).strip() for v in r):
            continue
        out.append((i, {f: str(v).strip() for f, v in zip(fields, r) if f}))
    if len(out) > 20000:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Máximo 20,000 filas por archivo")
    return out


def _num(v: str | None) -> Decimal | None:
    v = (v or "").replace("S/", "").replace(",", "").strip()
    if not v:
        return None
    try:
        return Decimal(v)
    except InvalidOperation:
        raise ValueError(f"«{v}» no es un número") from None


def _date(v: str | None) -> date | None:
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(v[:10], fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Fecha «{v}» no válida (usa dd/mm/aaaa)")


class _Ctx:
    def __init__(self, db: Session):
        self.ubigeo = {u.codeubigeo: u.id for u in db.scalars(select(Ubigeo))}
        self.ubigeo_ids = set(self.ubigeo.values())
        self.agreements = set(db.scalars(select(Agreement.id)))
        self.wc_by_name: dict[str, list[Workcenter]] = {}
        for w in db.scalars(select(Workcenter)):
            self.wc_by_name.setdefault(_norm(w.name), []).append(w)

    def ubigeo_id(self, v: str | None) -> int | None:
        v = (v or "").strip()
        if not v:
            return None
        if not v.isdigit():
            raise ValueError(f"Ubigeo «{v}» no válido")
        n = int(v)
        if n in self.ubigeo:
            return self.ubigeo[n]
        raise ValueError(f"El distrito (ubigeo) {v} no existe")

    def agreement(self, v: str | None) -> int | None:
        v = (v or "").strip()
        if not v:
            return None
        if not v.isdigit() or int(v) not in self.agreements:
            raise ValueError(f"El convenio {v} no existe")
        return int(v)


def _err(e: Exception) -> str:
    if isinstance(e, ValidationError):
        return "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg'].replace('Value error, ', '')}" for err in e.errors())
    return str(e)


def _teachers(db: Session, recs, user: Employee, apply: bool) -> list[ImportRow]:
    ctx = _Ctx(db)
    by_dni = {c.dni: c for c in db.scalars(select(Customer).where(Customer.dni.is_not(None)))}
    seen: set[str] = set()
    out: list[ImportRow] = []
    for row, r in recs:
        dni = (r.get("dni") or "").strip()
        if dni.isdigit() and len(dni) == 7:  # Excel quita el cero inicial del DNI
            dni = "0" + dni
        label = " ".join(x for x in (r.get("lastpatname"), r.get("lastmatname"), r.get("firstname")) if x)
        try:
            if dni in seen:
                raise ValueError("DNI repetido en el archivo")
            seen.add(dni)
            agreement_id = ctx.agreement(r.get("agreement_id"))
            wc_id = None
            wc = (r.get("workcenter") or "").strip()
            if wc:
                if wc.isdigit() and int(wc) in {w.id for ws in ctx.wc_by_name.values() for w in ws}:
                    wc_id = int(wc)
                else:
                    cands = ctx.wc_by_name.get(_norm(wc), [])
                    if agreement_id:
                        cands = [w for w in cands if w.agreement_id == agreement_id] or cands
                    if not cands:
                        raise ValueError(f"La institución «{wc}» no existe (impórtala primero)")
                    wc_id = cands[0].id
            existing = by_dni.get(dni)
            sex = (r.get("sex") or "U").strip().upper()[:1] or "U"
            data = TeacherIn(
                dni=dni, lastpatname=r.get("lastpatname") or (existing.lastpatname if existing else ""),
                lastmatname=r.get("lastmatname") or (existing.lastmatname if existing else ""),
                firstname=r.get("firstname") or (existing.firstname if existing else ""),
                sex=sex if sex in {"M", "F", "U"} else "U", birthday=_date(r.get("birthday")),
                ubigeo_id=ctx.ubigeo_id(r.get("district")), address=r.get("address") or None,
                phonemobile=r.get("phonemobile") or None, workcenter_id=wc_id,
                ca_income=_num(r.get("ca_income")), ca_netincome=_num(r.get("ca_netincome")),
                ca_creditlimit=_num(r.get("ca_creditlimit")),
                ca_conditioncode=((r.get("ca_conditioncode") or "A").strip().upper()[:1] or "A"),
                agreement_id=agreement_id, ca_modularcode=r.get("ca_modularcode") or None,
                ca_appointmentcode=r.get("ca_appointmentcode") or None, ca_codofin=r.get("ca_codofin") or None,
            )
            if data.ca_modularcode:
                other = db.scalar(select(Customer.id).where(Customer.ca_modularcode == data.ca_modularcode,
                                                            Customer.dni != dni))
                if other:
                    raise ValueError(f"El código modular ya es de otro cliente (id {other})")
            action = "UPDATE" if existing else "CREATE"
            if apply:
                c = existing or Customer()
                vals = data.model_dump(exclude_unset=False)
                for k, v in vals.items():
                    if v is None and existing is not None:
                        continue  # una celda vacía no borra lo que ya hay
                    setattr(c, k, v)
                if data.workcenter_id and not data.agreement_id:
                    c.agreement_id = c.agreement_id or next((w.agreement_id for ws in ctx.wc_by_name.values()
                                                             for w in ws if w.id == data.workcenter_id), None)
                c.lastmatname = c.lastmatname or ""
                c.fullname1 = _fullname1(c)
                c.fullname2 = " ".join(x for x in (c.firstname, c.lastpatname, c.lastmatname) if x)
                if existing is None:
                    c.type, c.id_group, c.add_by, c.is_customer, c.active = "T", 1, user.fullname, False, False
                    by_dni[dni] = c
                c.upd_by = user.fullname
                db.add(c)
            out.append(ImportRow(row=row, action=action, key=dni, label=label or (existing.fullname1 if existing else "")))
        except Exception as e:  # noqa: BLE001
            out.append(ImportRow(row=row, action="ERROR", key=dni or "—", label=label, message=_err(e)))
    return out


def _schools(db: Session, recs, apply: bool) -> list[ImportRow]:
    ctx = _Ctx(db)
    out: list[ImportRow] = []
    seen: set[tuple] = set()
    for row, r in recs:
        name = _norm(r.get("name"))
        try:
            agreement_id = ctx.agreement(r.get("agreement_id"))
            ubigeo_id = ctx.ubigeo_id(r.get("district"))
            if not agreement_id:
                raise ValueError("Falta el ID de convenio")
            if not ubigeo_id:
                raise ValueError("Falta el distrito (ubigeo)")
            data = WorkcenterIn(agreement_id=agreement_id, name=name, ubigeo_id=ubigeo_id,
                                address=r.get("address") or None, reference=r.get("reference") or None)
            k = (data.name, agreement_id, ubigeo_id)
            if k in seen:
                raise ValueError("Repetida en el archivo")
            seen.add(k)
            existing = next((w for w in ctx.wc_by_name.get(data.name, []) if w.agreement_id == agreement_id
                             and w.ubigeo_id == ubigeo_id), None)
            if apply:
                w = existing or Workcenter(agreement_id=agreement_id, name=data.name, ubigeo_id=ubigeo_id)
                if data.address:
                    w.address = data.address
                if data.reference:
                    w.reference = data.reference
                db.add(w)
                if existing is None:
                    ctx.wc_by_name.setdefault(data.name, []).append(w)
            out.append(ImportRow(row=row, action="UPDATE" if existing else "CREATE", key=str(agreement_id), label=data.name))
        except Exception as e:  # noqa: BLE001
            out.append(ImportRow(row=row, action="ERROR", key=r.get("agreement_id") or "—", label=name, message=_err(e)))
    return out


def _run(kind: str, body: ImportIn, db: Session, user: Employee, apply: bool) -> ImportOut:
    if kind not in KINDS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tipo de importación no válido")
    table = _read_table(body)
    recs = _records(table, TEACHER_COLS if kind == "docentes" else SCHOOL_COLS, "TEA" if kind == "docentes" else "IE")
    rows = _teachers(db, recs, user, apply) if kind == "docentes" else _schools(db, recs, apply)
    if apply:
        if any(r.action == "ERROR" for r in rows) and not any(r.action != "ERROR" for r in rows):
            db.rollback()
        else:
            db.commit()
    else:
        db.rollback()
    c = lambda a: sum(1 for r in rows if r.action == a)  # noqa: E731
    return ImportOut(kind=kind, total=len(rows), create=c("CREATE"), update=c("UPDATE"), errors=c("ERROR"),
                     rows=rows, applied=apply)


@router.post("/{kind}/preview", response_model=ImportOut)
def preview(kind: str, body: ImportIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Revisa el archivo sin guardar nada."""
    return _run(kind, body, db, user, apply=False)


@router.post("/{kind}", response_model=ImportOut)
def run_import(kind: str, body: ImportIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    """Importa: crea o actualiza las filas válidas; las filas con error se omiten."""
    return _run(kind, body, db, user, apply=True)


@router.get("/{kind}/format.csv")
def template(kind: str):
    if kind not in KINDS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tipo de importación no válido")
    cols = TEACHER_COLS if kind == "docentes" else SCHOOL_COLS
    example = (["12345678", "PEREZ", "GOMEZ", "JUAN CARLOS", "M", "15/03/1980", "IE 64001", "1012345678", "123456", "A",
                "123456789", "2500.00", "300.00", "800.00", "7", "250301", "987654321", "JR. LIMA 123"]
               if kind == "docentes" else ["IE 64001", "7", "250301", "JR. LIMA 123", "FRENTE A LA PLAZA"])
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow([names[0] for names in cols.values()])
    w.writerow(example)
    return Response(("﻿" + buf.getvalue()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="formato-{kind}.csv"'})


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    return {"docentes": db.scalar(select(func.count()).select_from(Customer).where(Customer.dni.is_not(None))) or 0,
            "instituciones": db.scalar(select(func.count()).select_from(Workcenter)) or 0}
