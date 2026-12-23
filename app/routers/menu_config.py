"""Administración › Menú de inicio: ocultar o renombrar opciones del menú para todos los usuarios.

Se guarda en user_preference con id_employee = 0 (configuración global del sistema nuevo)."""

import json
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import UserPreference
from app.security import get_current_user

router = APIRouter(tags=["administración"], dependencies=[Depends(get_current_user)])
GLOBAL, KEY, DEV_KEY = 0, "menu", "modules"


class MenuConfig(BaseModel):
    hidden: list[str] = Field(default_factory=list, max_length=200)  # rutas ocultas
    labels: dict[str, str] = Field(default_factory=dict)  # ruta → nombre a mostrar
    order: list[str] = Field(default_factory=list, max_length=60)  # orden de los grupos (por nombre)

    @field_validator("hidden")
    @classmethod
    def _paths(cls, v: list[str]) -> list[str]:
        return sorted({p for p in v if p.startswith("/") and len(p) <= 120 and p != "/"})

    @field_validator("labels")
    @classmethod
    def _labels(cls, v: dict[str, str]) -> dict[str, str]:
        out = {}
        for k, val in v.items():
            val = " ".join((val or "").split())[:40]
            if k.startswith("/") and len(k) <= 120 and val:
                out[k] = val
        return out


class MenuConfigOut(MenuConfig):
    dev: dict[str, str] = {}  # apartados en desarrollo → aviso (Desarrollador › Estado de apartados)


def _save(db: Session, key: str, value: str) -> None:
    p = db.get(UserPreference, (GLOBAL, key)) or UserPreference(employee_id=GLOBAL, key=key)
    p.value_json = value
    p.upd_time = datetime.now()
    db.add(p)


def save_menu(db: Session, cfg: MenuConfig) -> None:
    _save(db, KEY, cfg.model_dump_json())


def load_dev(db: Session) -> dict[str, str]:
    p = db.get(UserPreference, (GLOBAL, DEV_KEY))
    try:
        return {str(k): str(v) for k, v in json.loads(p.value_json).items()} if p else {}
    except (ValueError, TypeError, AttributeError):
        return {}


def save_dev(db: Session, dev: dict[str, str]) -> None:
    _save(db, DEV_KEY, json.dumps(dev, ensure_ascii=False))


def _load(db: Session) -> MenuConfig:
    p = db.get(UserPreference, (GLOBAL, KEY))
    if not p:
        return MenuConfig()
    try:
        return MenuConfig(**json.loads(p.value_json))
    except (ValueError, TypeError):
        return MenuConfig()


@router.get("/menu-config", response_model=MenuConfigOut)
def get_menu(db: Session = Depends(get_db)):
    """Lo leen todos: el menú lateral aplica estos cambios."""
    return MenuConfigOut(**_load(db).model_dump(), dev=load_dev(db))


@router.get("/admin/menu", response_model=MenuConfig)
def admin_get_menu(db: Session = Depends(get_db)):
    return _load(db)


@router.put("/admin/menu", response_model=MenuConfig)
def put_menu(body: MenuConfig, db: Session = Depends(get_db)):
    save_menu(db, body)
    db.commit()
    return body
