import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.database import Base, engine
from app.permissions import enforce_permissions
from app.realtime import invalidation_for, realtime
from app.store_scope import forget_scopes
from app.security import forget_auth
from app import audit
from app.routers import credit_eval, dev, edocs, edocs_external, expenses, icm, importing, live, menu_config, occasions, petty_cash, ploan_debt, ploans, trace
from app.routers import admin, analytics, auth, buys, categories, collections, deductions, lookups, locations_admin, monitoring, people, manufacturers, products, stock, suppliers, transfers, credits, contracts

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.dev_login_password and settings.app_env not in ("development", "test"):
        logging.getLogger("gnsis.auth").warning(
            "DEV_LOGIN_PASSWORD está definido pero APP_ENV=%r: el acceso de desarrollo queda DESACTIVADO.", settings.app_env)
    if settings.dev_login_enabled:
        logging.getLogger("gnsis.auth").warning(
            "Acceso de desarrollo ACTIVO para %r (APP_ENV=development). No usar en producción.", settings.dev_login_user)
    # Solo con SQLite local se crean tablas automáticamente. Con MySQL (base existente)
    # nunca se modifica el esquema al arrancar.
    if engine.dialect.name == "sqlite":
        Base.metadata.create_all(engine)
        _add_missing_sqlite_columns()
        expenses.ensure_default_categories()
        _ensure_dev_screens()
    await realtime.start()
    retry = asyncio.create_task(edocs.retry_loop())
    yield
    retry.cancel()
    await realtime.stop()
    await asyncio.to_thread(audit.flush)


def _ensure_dev_screens() -> None:
    """Demo SQLite creada antes del módulo Desarrollador: agrega sus pantallas (con MySQL, sql/2026-12-23_auditoria.sql)."""
    from app.database import SessionLocal
    from sqlalchemy import select

    from app.models import Profile, UserInterface
    from app.permissions import DEV_ROLE

    with SessionLocal() as db:
        if db.get(UserInterface, 1) and not db.scalar(select(Profile.id).where(Profile.name == DEV_ROLE)):
            db.add(Profile(name=DEV_ROLE))
            db.commit()
        if db.get(UserInterface, 1) and not db.get(UserInterface, 62):
            db.add(UserInterface(id=62, parent_id=1, name="Desarrollador", position=11))
            db.flush()
            db.add_all([UserInterface(id=63, parent_id=62, name="Estado de apartados", position=0),
                        UserInterface(id=64, parent_id=62, name="Auditoría", position=1)])
            db.commit()
        if db.get(UserInterface, 1) and not db.get(UserInterface, 18):  # demo anterior a la emisión electrónica
            db.add(UserInterface(id=18, parent_id=1, name="Emisión electrónica", position=9))
            db.flush()
            db.add_all([UserInterface(id=i, parent_id=18, name=n, position=p) for p, (i, n) in
                        enumerate([(19, "Boleta"), (41, "Factura"), (43, "Comprobantes"), (51, "Configuración de emisión")])])
            db.commit()


def _add_missing_sqlite_columns() -> None:
    """Base de demo SQLite creada con una versión anterior: agrega las columnas nuevas de los modelos (sin datos)."""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    default = f" DEFAULT '{col.server_default.arg}'" if col.server_default is not None else ""
                    conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}{default}'))
                    logging.getLogger("gnsis").info("SQLite: columna agregada %s.%s", table.name, col.name)


if len(settings.jwt_secret) < 32:  # con una clave corta o de ejemplo cualquiera podría fabricar sesiones
    raise RuntimeError("Configura JWT_SECRET en backend/.env con al menos 32 caracteres al azar "
                       "(por ejemplo: python -c \"import secrets; print(secrets.token_hex(32))\").")
_docs = settings.app_env == "development"  # la lista técnica de la API no se publica

app = FastAPI(
    title=f"{settings.app_name} API",
    version="0.1.0",
    docs_url="/api/docs" if _docs else None,
    redoc_url=None,
    openapi_url="/api/openapi.json" if _docs else None,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def no_store(request: Request, call_next):
    """Las respuestas de la API traen datos personales (DNI, montos, planillas): el navegador no debe
    guardarlas en su caché de disco ni reutilizarlas para otro usuario del mismo equipo.
    La caché rápida la maneja la aplicación en memoria (y solo datos de catálogo, ver frontend/src/lib/cache.ts)."""
    response = await call_next(request)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        forget_scopes()  # un cambio pudo tocar tiendas, roles o accesos: que se recalcule la tienda de cada usuario
        forget_auth()  # … y que se vuelva a validar el usuario y sus permisos
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store, private")
        response.headers.setdefault("Pragma", "no-cache")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


@app.middleware("http")
async def publish_changes(request: Request, call_next):
    """Después de cada escritura correcta avisa a las pantallas abiertas qué consultas deben refrescar."""
    response = await call_next(request)
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and response.status_code < 400:
        found = invalidation_for(request.url.path)
        if found and found[0]:
            by_id = None
            auth = request.headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                try:
                    import jwt
                    by_id = int(jwt.decode(auth[7:], settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sub"])
                except Exception:  # noqa: BLE001
                    pass
            realtime.invalidate(found[0], by_id=by_id, cache=found[1])
    return response


app.middleware("http")(audit.middleware)


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException):
    return JSONResponse({"success": False, "message": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    errors = [{"field": ".".join(str(p) for p in e["loc"][1:]), "message": e["msg"]} for e in exc.errors()]
    return JSONResponse({"success": False, "message": "Datos inválidos", "errors": errors}, status_code=422)


@app.get("/api/health")
def health():
    return {"success": True, "data": {"status": "ok", "realtime": realtime.mode, "connections": len(realtime.sockets)}}


@app.get("/api/config")
def public_config():
    return {"success": True, "data": {"app_name": settings.app_name, "company_name": settings.company_name, "tax_igv": settings.tax_igv}}


for r in (admin.router, analytics.router, auth.router, categories.router, manufacturers.router, products.router, lookups.router, suppliers.router, buys.router, stock.router, transfers.router, credits.router, contracts.router, collections.router, deductions.router, monitoring.router, locations_admin.router, people.router):
    app.include_router(r, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(live.router, prefix="/api")
app.include_router(trace.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(importing.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(menu_config.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(dev.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(occasions.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(icm.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(expenses.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(petty_cash.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(edocs_external.router, prefix="/api", dependencies=[Depends(enforce_permissions)])  # antes que /edocs/{id}
app.include_router(edocs.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(credit_eval.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
app.include_router(collections.loan_router, prefix="/api", dependencies=[Depends(enforce_permissions)])  # antes que /ploans/{id}
app.include_router(ploan_debt.router, prefix="/api", dependencies=[Depends(enforce_permissions)])  # antes que /ploans/{id}
app.include_router(ploans.router, prefix="/api", dependencies=[Depends(enforce_permissions)])
