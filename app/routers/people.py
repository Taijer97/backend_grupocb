"""Base de datos › Docentes (tabla ``customer``) e Instituciones educativas (centros de trabajo, ``workcenter``).

Reglas tomadas del sistema anterior (``Gnsis.view.customer.*``, ``Gnsis.view.workcenter.*``) y de sus datos:

- Nombres y apellidos en MAYÚSCULAS. ``fullname1`` = «PATERNO MATERNO NOMBRES» y ``fullname2`` =
  «NOMBRES PATERNO MATERNO» (así está el 99 % de los registros); se recalculan al guardar.
- DNI de 8 dígitos (obligatorio), código modular de 10, código de nombramiento de 6, CODOFIN de 9 y CIP de 8.
  DNI, código modular y correo son únicos (índices únicos de la base).
- Los socios que se registran desde esta pantalla son de tipo ``T`` (docente), como todos los de 2024 en adelante.
- «Es cliente» (``is_customer``) lo marca el primer crédito; aquí solo se muestra.
- Si el convenio cobra con formato PNP se piden CODOFIN y CIP en vez de código modular y de nombramiento.
- Un centro de trabajo pertenece a un convenio; al elegirlo en el docente se toma su convenio.
- Un docente o un centro de trabajo solo se pueden eliminar si nadie los usa (créditos, ventas o docentes).
"""

import re
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database import get_db, parallel
from app.listing import Listing, Number, Sort, Table, Text
from app.models import Agreement, Credit, Customer, Employee, Sale, Ubigeo, Workcenter
from app.routers.contracts import _debts
from app.schemas import ApiList, UbigeoOut
from app.security import get_current_user

router = APIRouter(tags=["base de datos"], dependencies=[Depends(get_current_user)])

SEX = {"M", "F", "U"}
CONDITIONS = {"A", "C", "U"}


def _upper(v: str | None) -> str | None:
    return " ".join(v.split()).upper() if v else v


def _digits(n: int, label: str):
    def check(v: str | None) -> str | None:
        v = (v or "").strip()
        if not v:
            return None
        if not (v.isdigit() and len(v) == n):
            raise ValueError(f"{label} debe tener {n} dígitos")
        return v
    return check


def _opt(v: str | None) -> str | None:
    v = (v or "").strip()
    return v or None


# ---------------- Esquemas ----------------
class WorkcenterIn(BaseModel):
    agreement_id: int
    name: str = Field(min_length=2, max_length=256)
    ubigeo_id: int
    address: str | None = Field(None, max_length=256)
    reference: str | None = Field(None, max_length=256)

    _u = field_validator("name", "address", "reference")(lambda cls, v: _upper(v) or None)


class WorkcenterOut(BaseModel):
    id: int
    agreement_id: int | None
    agreement: str | None
    name: str
    address: str | None
    reference: str | None
    ubigeo: UbigeoOut | None
    teachers: int = 0


class TeacherIn(BaseModel):
    dni: str
    lastpatname: str = Field(min_length=1, max_length=40)
    lastmatname: str = Field("", max_length=40)
    firstname: str = Field(min_length=1, max_length=35)
    sex: str = "U"
    birthday: date | None = None
    ubigeo_id: int | None = None
    address: str | None = Field(None, max_length=256)
    phone: str | None = Field(None, max_length=16)
    phonemobile: str | None = Field(None, max_length=16)
    email: str | None = Field(None, max_length=128)
    workcenter_id: int | None = None
    cw_appointment: str | None = Field(None, max_length=64)
    ca_income: Decimal | None = Field(None, ge=0, le=99999.99)
    ca_netincome: Decimal | None = Field(None, ge=0, le=99999.99)
    ca_creditlimit: Decimal | None = Field(None, ge=-99999.99, le=99999.99)
    ca_conditioncode: str | None = "A"
    agreement_id: int | None = None
    ca_modularcode: str | None = None
    ca_appointmentcode: str | None = None
    ca_codofin: str | None = None
    ca_cip: str | None = None
    note: str | None = None

    _names = field_validator("lastpatname", "lastmatname", "firstname")(lambda cls, v: _upper(v) or "")
    _texts = field_validator("address", "cw_appointment")(lambda cls, v: _upper(v) or None)
    _cm = field_validator("ca_modularcode")(lambda cls, v: _digits(10, "El código modular")(v))
    _ap = field_validator("ca_appointmentcode")(lambda cls, v: _digits(6, "El código de nombramiento")(v))
    _cf = field_validator("ca_codofin")(lambda cls, v: _digits(9, "El CODOFIN")(v))
    _cip = field_validator("ca_cip")(lambda cls, v: _digits(8, "El CIP")(v))
    _o = field_validator("phone", "phonemobile", "note")(lambda cls, v: _opt(v))

    @field_validator("dni")
    @classmethod
    def _dni(cls, v: str) -> str:
        v = _digits(8, "El DNI")(v)
        if not v:
            raise ValueError("El DNI es obligatorio")
        return v

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v):
        v = (v or "").strip().lower() or None
        if v and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v):
            raise ValueError("Correo no válido")
        return v

    @field_validator("sex")
    @classmethod
    def _sex(cls, v: str) -> str:
        if v not in SEX:
            raise ValueError("Sexo no válido")
        return v

    @field_validator("ca_conditioncode")
    @classmethod
    def _cond(cls, v: str | None) -> str | None:
        if v and v not in CONDITIONS:
            raise ValueError("Condición no válida")
        return v or None


class TeacherRow(BaseModel):
    id: int
    fullname: str  # PATERNO MATERNO NOMBRES
    dni: str | None
    codmod: str | None
    agreement: str | None
    workcenter: str | None
    condition: str | None
    sex: str
    income: Decimal | None
    netincome: Decimal | None
    creditlimit: Decimal | None
    credits: int
    is_customer: bool


class TeacherCredit(BaseModel):
    id: int
    date: date
    number: str
    agreement: str | None
    amount: Decimal
    debt: Decimal


class TeacherOut(BaseModel):
    id: int
    dni: str | None
    lastpatname: str
    lastmatname: str
    firstname: str
    fullname: str
    sex: str
    birthday: date | None
    ubigeo: UbigeoOut | None
    address: str | None
    phone: str | None
    phonemobile: str | None
    email: str | None
    workcenter: WorkcenterOut | None
    cw_appointment: str | None
    ca_income: Decimal | None
    ca_netincome: Decimal | None
    ca_creditlimit: Decimal | None
    ca_conditioncode: str | None
    agreement_id: int | None
    agreement: str | None
    collection_format: str | None
    ca_modularcode: str | None
    ca_appointmentcode: str | None
    ca_codofin: str | None
    ca_cip: str | None
    note: str | None
    is_customer: bool
    type: str
    credits: list[TeacherCredit]
    add_by: str | None
    add_time: str | None
    upd_by: str | None
    upd_time: str | None


# ---------------- Centros de trabajo ----------------
def _wc_out(w: Workcenter, teachers: int = 0) -> WorkcenterOut:
    return WorkcenterOut(id=w.id, agreement_id=w.agreement_id, agreement=w.agreement.shortname if w.agreement else None,
                         name=w.name, address=w.address, reference=w.reference,
                         ubigeo=UbigeoOut.model_validate(w.ubigeo) if w.ubigeo else None, teachers=teachers)


def _of(col, model, fk):
    """Un dato de la tabla relacionada, solo si se ordena o filtra por él (sin JOIN en las demás consultas)."""
    return select(col).where(model.id == fk).correlate(fk.class_).scalar_subquery()


WORKCENTERS = Table([Workcenter.name, Workcenter.id], Workcenter.id, agreement=Sort(_of(Agreement.shortname, Agreement, Workcenter.agreement_id)),
                    name=Text(Workcenter.name), district=Text(_of(Ubigeo.district, Ubigeo, Workcenter.ubigeo_id)), address=Text(Workcenter.address),
                    reference=Text(Workcenter.reference),
                    teachers=Number(select(func.count()).select_from(Customer).where(Customer.workcenter_id == Workcenter.id).correlate(Workcenter).scalar_subquery()))


@router.get("/workcenters", response_model=ApiList[WorkcenterOut])
def list_workcenters(
    t: Listing = Depends(WORKCENTERS),
    q: str | None = None,
    agreement_id: int | None = None,
    ubigeo_id: int | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(50, ge=1, le=250),
    db: Session = Depends(get_db),
):
    stmt = select(Workcenter)
    if q:
        words = q.split()
        for w in words:
            stmt = stmt.where(or_(Workcenter.name.ilike(f"%{w.upper()}%"), Workcenter.address.ilike(f"%{w.upper()}%"), Workcenter.reference.ilike(f"%{w.upper()}%")))
    if agreement_id:
        stmt = stmt.where(Workcenter.agreement_id == agreement_id)
    if ubigeo_id:
        stmt = stmt.where(Workcenter.ubigeo_id == ubigeo_id)
    stmt = t.where(stmt)
    total = db.scalar(select(func.count()).select_from(stmt.with_only_columns(Workcenter.id).subquery())) or 0
    rows = db.scalars(t.order(stmt.options(selectinload(Workcenter.agreement), selectinload(Workcenter.ubigeo)))
                      .offset((page - 1) * take).limit(take)).all()
    counts = dict(db.execute(select(Customer.workcenter_id, func.count()).where(Customer.workcenter_id.in_([w.id for w in rows]))
                             .group_by(Customer.workcenter_id)).all()) if rows else {}
    return ApiList(data=[_wc_out(w, counts.get(w.id, 0)) for w in rows], total=total)


def _check_wc(db: Session, body: WorkcenterIn) -> None:
    if db.get(Agreement, body.agreement_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Convenio no válido")
    if db.get(Ubigeo, body.ubigeo_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El ubigeo no existe")


def _save_wc(db: Session, w: Workcenter, body: WorkcenterIn) -> WorkcenterOut:
    _check_wc(db, body)
    dup = db.scalar(select(Workcenter.id).where(Workcenter.agreement_id == body.agreement_id, Workcenter.name == body.name,
                                                Workcenter.ubigeo_id == body.ubigeo_id, Workcenter.id != (w.id or 0)))
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Ya existe «{body.name}» en ese convenio y distrito (id {dup})")
    w.agreement_id, w.name, w.ubigeo_id, w.address, w.reference = body.agreement_id, body.name, body.ubigeo_id, body.address, body.reference
    db.add(w)
    db.commit()
    db.refresh(w)
    teachers = db.scalar(select(func.count()).select_from(Customer).where(Customer.workcenter_id == w.id)) or 0
    return _wc_out(w, teachers)


@router.post("/workcenters", response_model=WorkcenterOut, status_code=status.HTTP_201_CREATED)
def create_workcenter(body: WorkcenterIn, db: Session = Depends(get_db)):
    return _save_wc(db, Workcenter(), body)


@router.put("/workcenters/{wc_id}", response_model=WorkcenterOut)
def update_workcenter(wc_id: int, body: WorkcenterIn, db: Session = Depends(get_db)):
    w = db.get(Workcenter, wc_id)
    if w is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Institución no encontrada")
    return _save_wc(db, w, body)


@router.delete("/workcenters/{wc_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_workcenter(wc_id: int, db: Session = Depends(get_db)):
    w = db.get(Workcenter, wc_id)
    if w is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Institución no encontrada")
    used = db.scalar(select(func.count()).select_from(Customer).where(Customer.workcenter_id == wc_id)) or 0
    if used:
        raise HTTPException(status.HTTP_409_CONFLICT, f"No se puede eliminar: {used} docente(s) trabajan ahí")
    db.delete(w)
    db.commit()


# ---------------- Docentes ----------------
def _fullname1(c: Customer) -> str:
    return " ".join(x for x in (c.lastpatname, c.lastmatname, c.firstname) if x)


TEACHERS = Table([Customer.fullname1, Customer.id], Customer.id, name=Text(Customer.fullname1), dni=Text(Customer.dni), codmod=Text(Customer.ca_modularcode),
                 agreement=Sort(_of(Agreement.shortname, Agreement, Customer.agreement_id)), workcenter=Text(_of(Workcenter.name, Workcenter, Customer.workcenter_id)),
                 income=Number(Customer.ca_income), netincome=Number(Customer.ca_netincome), creditlimit=Number(Customer.ca_creditlimit),
                 credits=Number(select(func.count()).select_from(Credit).where(Credit.customer_id == Customer.id, func.coalesce(Credit.deleted, False).is_(False))
                                .correlate(Customer).scalar_subquery()), state=Sort(Customer.ca_conditioncode))


@router.get("/teachers", response_model=ApiList[TeacherRow])
def list_teachers(
    t: Listing = Depends(TEACHERS),
    q: str | None = Query(None, description="Nombre, DNI o código modular"),
    agreement_id: int | None = None,
    workcenter_id: int | None = None,
    condition: str | None = Query(None, pattern="^[ACU]$"),
    is_customer: bool | None = None,
    page: int = Query(1, ge=1),
    take: int = Query(50, ge=1, le=250),
    db: Session = Depends(get_db),
):
    stmt = select(Customer)
    text_ = (q or "").strip()
    if text_.isdigit():
        stmt = stmt.where(or_(Customer.dni.startswith(text_), Customer.ca_modularcode.startswith(text_)))
    elif text_:
        for w in text_.split():
            stmt = stmt.where(Customer.fullname1.ilike(f"%{w.upper()}%"))  # se guardan en mayúsculas
    if agreement_id:
        stmt = stmt.where(Customer.agreement_id == agreement_id)
    if workcenter_id:
        stmt = stmt.where(Customer.workcenter_id == workcenter_id)
    if condition:
        stmt = stmt.where(Customer.ca_conditioncode == condition)
    if is_customer is not None:
        stmt = stmt.where(func.coalesce(Customer.is_customer, False).is_(is_customer))
    stmt = t.where(stmt)

    def page_rows(sess: Session) -> list[TeacherRow]:
        customers = sess.scalars(t.order(stmt.options(joinedload(Customer.agreement), joinedload(Customer.workcenter)))
                                 .offset((page - 1) * take).limit(take)).unique().all()
        counts = dict(sess.execute(select(Credit.customer_id, func.count()).where(
            Credit.customer_id.in_([c.id for c in customers]), func.coalesce(Credit.deleted, False).is_(False))
            .group_by(Credit.customer_id)).all()) if customers else {}
        return [TeacherRow(
            id=c.id, fullname=c.fullname1 or _fullname1(c), dni=c.dni, codmod=c.ca_modularcode,
            agreement=c.agreement.shortname if c.agreement else None, workcenter=c.workcenter.name if c.workcenter else None,
            condition=c.ca_conditioncode, sex=c.sex or "U", income=c.ca_income, netincome=c.ca_netincome,
            creditlimit=c.ca_creditlimit, credits=counts.get(c.id, 0), is_customer=bool(c.is_customer),
        ) for c in customers]

    # El total y la página (con convenio e institución en JOIN y luego los créditos) van a la vez (database.parallel).
    # Contarlo en la misma consulta (COUNT(*) OVER ()) obliga a ordenar a todos los docentes: es más lento.
    total, data = parallel(db, lambda sess: sess.scalar(stmt.with_only_columns(func.count(Customer.id))) or 0, page_rows)
    return ApiList(data=data, total=total)


def _teacher_out(db: Session, c: Customer) -> TeacherOut:
    credits = db.scalars(select(Credit).where(Credit.customer_id == c.id, func.coalesce(Credit.deleted, False).is_(False))
                         .options(selectinload(Credit.agreement)).order_by(Credit.date.desc(), Credit.id.desc())).all()
    debts = _debts(db, [cr.id for cr in credits])
    wc = c.workcenter
    return TeacherOut(
        id=c.id, dni=c.dni, lastpatname=c.lastpatname, lastmatname=c.lastmatname or "", firstname=c.firstname,
        fullname=c.fullname1 or _fullname1(c), sex=c.sex or "U", birthday=c.birthday,
        ubigeo=UbigeoOut.model_validate(c.ubigeo) if c.ubigeo else None, address=c.address, phone=c.phone,
        phonemobile=c.phonemobile, email=c.email, workcenter=_wc_out(wc) if wc else None, cw_appointment=c.cw_appointment,
        ca_income=c.ca_income, ca_netincome=c.ca_netincome, ca_creditlimit=c.ca_creditlimit, ca_conditioncode=c.ca_conditioncode,
        agreement_id=c.agreement_id, agreement=c.agreement.shortname if c.agreement else None,
        collection_format=c.agreement.collection_format if c.agreement else None,
        ca_modularcode=c.ca_modularcode, ca_appointmentcode=c.ca_appointmentcode, ca_codofin=c.ca_codofin, ca_cip=c.ca_cip,
        note=c.note, is_customer=bool(c.is_customer), type=c.type,
        credits=[TeacherCredit(id=cr.id, date=cr.date, number=f"{cr.voucher_series or 0:03d}-{cr.voucher_num or 0:07d}",
                               agreement=cr.agreement.shortname if cr.agreement else None, amount=cr.amount,
                               debt=debts.get(cr.id, Decimal("0.00"))) for cr in credits],
        add_by=c.add_by, add_time=c.add_time.isoformat(sep=" ", timespec="minutes") if c.add_time else None,
        upd_by=c.upd_by, upd_time=c.upd_time.isoformat(sep=" ", timespec="minutes") if c.upd_time else None,
    )


def _get_teacher(db: Session, customer_id: int) -> Customer:
    c = db.get(Customer, customer_id)
    if c is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Docente no encontrado")
    return c


@router.get("/teachers/{customer_id}", response_model=TeacherOut)
def get_teacher(customer_id: int, db: Session = Depends(get_db)):
    return _teacher_out(db, _get_teacher(db, customer_id))


def _save_teacher(db: Session, user: Employee, c: Customer, body: TeacherIn) -> TeacherOut:
    for field, value, label in (("dni", body.dni, "DNI"), ("ca_modularcode", body.ca_modularcode, "código modular"),
                                ("email", body.email, "correo")):
        if value:
            other = db.scalar(select(Customer).where(getattr(Customer, field) == value, Customer.id != (c.id or 0)))
            if other:
                raise HTTPException(status.HTTP_409_CONFLICT,
                                    f"Ese {label} ya es de {other.fullname1 or _fullname1(other)} (id {other.id})")
    if body.ubigeo_id and db.get(Ubigeo, body.ubigeo_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "El ubigeo no existe")
    agreement_id = body.agreement_id
    if body.workcenter_id:
        wc = db.get(Workcenter, body.workcenter_id)
        if wc is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Institución educativa no válida")
        agreement_id = agreement_id or wc.agreement_id
    if agreement_id and db.get(Agreement, agreement_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Convenio no válido")

    data = body.model_dump()
    data["agreement_id"] = agreement_id
    for k, v in data.items():
        setattr(c, k, v)
    c.lastmatname = body.lastmatname or ""
    c.fullname1 = _fullname1(c)
    c.fullname2 = " ".join(x for x in (c.firstname, c.lastpatname, c.lastmatname) if x)
    if not c.id:
        c.type, c.id_group, c.add_by = "T", 1, user.fullname
        c.is_customer, c.active = False, False
    c.upd_by = user.fullname
    db.add(c)
    db.commit()
    db.refresh(c)
    return _teacher_out(db, c)


@router.post("/teachers", response_model=TeacherOut, status_code=status.HTTP_201_CREATED)
def create_teacher(body: TeacherIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    return _save_teacher(db, user, Customer(), body)


@router.put("/teachers/{customer_id}", response_model=TeacherOut)
def update_teacher(customer_id: int, body: TeacherIn, db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    return _save_teacher(db, user, _get_teacher(db, customer_id), body)


@router.delete("/teachers/{customer_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_teacher(customer_id: int, db: Session = Depends(get_db)):
    c = _get_teacher(db, customer_id)
    credits = db.scalar(select(func.count()).select_from(Credit).where(Credit.customer_id == customer_id)) or 0
    sales = db.scalar(select(func.count()).select_from(Sale).where(Sale.customer_id == customer_id)) or 0
    if credits or sales:
        raise HTTPException(status.HTTP_409_CONFLICT, "No se puede eliminar: tiene créditos o ventas registrados")
    db.delete(c)
    db.commit()
