"""Protege con scrypt las contraseñas que siguen en MD5. Cada usuario conserva la suya; no se muestra ninguna.

    uv run python -m app.tools.upgrade_passwords             # solo cuenta, no cambia nada
    uv run python -m app.tools.upgrade_passwords --aplicar

Requiere sql/2026-12-23_contrasenas.sql. Se cierran las sesiones abiertas: todos vuelven a entrar una vez.
No se puede deshacer, y el sistema anterior no podrá leer estas contraseñas.
"""

import re
import sys

from sqlalchemy import select, update

from app.database import SessionLocal, engine
from app.models import Employee
from app.security import is_strong, strengthen, strong_allowed


def run(apply: bool) -> dict[str, int]:
    with SessionLocal() as db:
        rows = db.execute(select(Employee.id, Employee.passwd)).all()
        old = [(i, p) for i, p in rows if not is_strong(p) and re.fullmatch(r"[0-9a-fA-F]{32}", (p or "").strip())]
        out = {"usuarios": len(rows), "ya_protegidos": sum(is_strong(p) for _, p in rows), "por_proteger": len(old), "protegidos_ahora": 0}
        out["formato_desconocido"] = out["usuarios"] - out["ya_protegidos"] - len(old)
        if not apply:
            return out
        if not strong_allowed():
            raise SystemExit("Primero amplía la columna: sql/2026-12-23_contrasenas.sql")
        for i, p in old:  # solo si nadie la cambió mientras tanto
            out["protegidos_ahora"] += db.execute(update(Employee).where(Employee.id == i, Employee.passwd == p)
                                                  .values(passwd=strengthen(p))).rowcount
        db.commit()
        return out


if __name__ == "__main__":
    print(f"Base: {engine.url.database}")
    for k, v in run("--aplicar" in sys.argv[1:]).items():
        print(f"  {k.replace('_', ' ')}: {v}")
