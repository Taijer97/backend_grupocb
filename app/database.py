from collections.abc import Iterator
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings

settings = get_settings()

connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine_kwargs: dict = {"connect_args": connect_args}
if settings.database_url.startswith("mysql"):
    # Cada ida y vuelta a MySQL cuesta lo que tarde la red (con la base remota, ~180 ms). Por eso:
    # - sin pool_pre_ping (un «ping» extra antes de cada petición); en su lugar las conexiones se renuevan
    #   cada 5 min, mucho antes de que MySQL o la red las corten por inactividad;
    # - pool más grande: al abrir una pantalla el navegador pide varias cosas a la vez, y abrir una
    #   conexión nueva cuesta varias idas y vueltas.
    engine_kwargs.update(pool_recycle=300, pool_size=15, max_overflow=15)
else:
    engine_kwargs["pool_pre_ping"] = True
if "mode=memory" in settings.database_url or ":memory:" in settings.database_url:
    engine_kwargs["poolclass"] = StaticPool  # pruebas: una sola conexión en memoria
engine = create_engine(settings.database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def parallel(db: Session, *jobs):
    """Ejecuta consultas independientes A LA VEZ, cada una con su propia conexión, y devuelve sus resultados en orden.
    Con la BD remota cada consulta cuesta ~200 ms de red: así una pantalla con 5 consultas tarda lo que la más
    lenta, no la suma. Cada job recibe una sesión y debe devolver valores simples (tuplas, números), no objetos
    del ORM. Fuera de MySQL (pruebas con SQLite) se ejecutan una tras otra con la sesión ``db``."""
    if db.get_bind().dialect.name != "mysql" or len(jobs) < 2:
        return [job(db) for job in jobs]
    from concurrent.futures import ThreadPoolExecutor

    def run(job):
        with SessionLocal() as own:
            return job(own)

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))
