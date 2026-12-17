"""Administración › Fechas especiales: adornos del sistema por Navidad, Año Nuevo, Fiestas Patrias, etc.

El administrador decide qué fechas se celebran, en qué días, con qué mensaje, y puede agregar fechas propias
(por ejemplo, el aniversario de la cooperativa). Se guarda en user_preference con id_employee = 0, como el menú."""

import json
import re
from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import UserPreference
from app.security import get_current_user

router = APIRouter(tags=["administración"], dependencies=[Depends(get_current_user)])
GLOBAL, KEY = 0, "occasions"

Theme = Literal["navidad", "anio_nuevo", "patrias", "corazones", "fiesta", "flores"]
Mode = Literal["auto", "on", "off"]
MMDD = re.compile(r"^(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")


class Occasion(BaseModel):
    key: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=40)
    theme: Theme = "fiesta"
    start: str | None = None  # MM-DD; vacío en fechas móviles (Día de la Madre/Padre) = se calcula cada año
    end: str | None = None
    mode: Mode = "auto"  # auto = solo en sus días; on = siempre (para probar); off = apagada
    message: str = Field(default="", max_length=120)
    custom: bool = False

    @field_validator("name", "message")
    @classmethod
    def _clean(cls, v: str) -> str:
        return " ".join((v or "").split())

    @field_validator("start", "end")
    @classmethod
    def _mmdd(cls, v: str | None) -> str | None:
        if v in (None, ""):
            return None
        if not MMDD.match(v):
            raise ValueError("Fecha inválida: usa MM-DD")
        return v


DEFAULTS: list[Occasion] = [
    Occasion(key="navidad", name="Navidad", theme="navidad", start="12-01", end="12-26", message="Que la paz y la unión llenen tu hogar."),
    Occasion(key="anio_nuevo", name="Año Nuevo", theme="anio_nuevo", start="12-30", end="01-03", message="Gracias por un año más de trabajo juntos."),
    Occasion(key="san_valentin", name="San Valentín", theme="corazones", start="02-13", end="02-14", message="Que no falten el amor y la amistad."),
    Occasion(key="dia_madre", name="Día de la Madre", theme="flores", message="Gracias a todas las mamás por su amor y su esfuerzo."),
    Occasion(key="dia_padre", name="Día del Padre", theme="corazones", message="Gracias a todos los papás por su ejemplo."),
    Occasion(key="san_juan", name="San Juan", theme="fiesta", start="06-23", end="06-24", message="Que disfrutes un buen juane en familia."),
    Occasion(key="patrias", name="Fiestas Patrias", theme="patrias", start="07-20", end="07-31", message="¡Viva el Perú!"),
    Occasion(key="maestro", name="Día del Maestro", theme="flores", start="07-06", end="07-06", message="Gracias a nuestros socios docentes por su vocación."),
]
MOVABLE = {"dia_madre": (5, 2), "dia_padre": (6, 3)}  # mes, n.º de domingo


def _nth_sunday(year: int, month: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


class OccasionsConfig(BaseModel):
    enabled: bool = True
    items: list[Occasion] = Field(default_factory=lambda: [o.model_copy() for o in DEFAULTS], max_length=40)

    @field_validator("items")
    @classmethod
    def _unique(cls, v: list[Occasion]) -> list[Occasion]:
        seen, out = set(), []
        for o in v:
            if o.key not in seen:
                seen.add(o.key)
                out.append(o)
        # Las fechas de fábrica nunca se pierden (se pueden apagar, no borrar)
        for d in DEFAULTS:
            if d.key not in seen:
                out.append(d.model_copy())
        return out


class ActiveOccasion(BaseModel):
    key: str
    name: str
    theme: Theme
    message: str
    start: date
    end: date


class OccasionsOut(OccasionsConfig):
    active: ActiveOccasion | None = None
    dates: dict[str, list[date]] = {}  # fechas de este año, para mostrarlas en la pantalla de administración


def _load(db: Session) -> OccasionsConfig:
    p = db.get(UserPreference, (GLOBAL, KEY))
    if not p:
        return OccasionsConfig()
    try:
        return OccasionsConfig(**json.loads(p.value_json))
    except (ValueError, TypeError):
        return OccasionsConfig()


def _range(o: Occasion, today: date) -> tuple[date, date] | None:
    """Días de la fecha especial que contienen o siguen a «today» (los rangos pueden cruzar el año)."""
    if o.key in MOVABLE and not (o.start and o.end):
        month, n = MOVABLE[o.key]
        day = _nth_sunday(today.year, month, n)
        return day - timedelta(days=2), day
    if not (o.start and o.end):
        return None
    for year in (today.year - 1, today.year):
        try:
            s = date(year, *map(int, o.start.split("-")))
            e = date(year + (1 if o.end < o.start else 0), *map(int, o.end.split("-")))
        except ValueError:  # 29 de febrero en año no bisiesto
            continue
        if s <= today <= e:
            return s, e
    s = date(today.year, *map(int, o.start.split("-")))
    return s, date(today.year + (1 if o.end < o.start else 0), *map(int, o.end.split("-")))


def _out(cfg: OccasionsConfig, today: date) -> OccasionsOut:
    out = OccasionsOut(**cfg.model_dump())
    active = None
    for o in cfg.items:
        r = _range(o, today)
        if r:
            out.dates[o.key] = list(r)
        if not cfg.enabled or o.mode == "off" or not r:
            continue
        if o.mode == "on" or r[0] <= today <= r[1]:
            cand = ActiveOccasion(key=o.key, name=o.name, theme=o.theme, message=o.message, start=r[0], end=r[1])
            # Si coinciden dos (Navidad y Año Nuevo), gana la de rango más corto: es la más específica
            if o.mode == "on" or active is None or (cand.end - cand.start) < (active.end - active.start):
                active = cand
                if o.mode == "on":
                    break
    out.active = active
    return out


@router.get("/occasions", response_model=OccasionsOut)
def get_occasions(db: Session = Depends(get_db)):
    """Lo leen todos: la fecha especial de hoy (si hay) decide los adornos."""
    return _out(_load(db), date.today())


@router.get("/admin/occasions", response_model=OccasionsOut)
def admin_get_occasions(db: Session = Depends(get_db)):
    return _out(_load(db), date.today())


@router.put("/admin/occasions", response_model=OccasionsOut)
def put_occasions(body: OccasionsConfig, db: Session = Depends(get_db)):
    p = db.get(UserPreference, (GLOBAL, KEY)) or UserPreference(employee_id=GLOBAL, key=KEY)
    p.value_json = body.model_dump_json()
    p.upd_time = datetime.now()
    db.add(p)
    db.commit()
    return _out(body, date.today())
