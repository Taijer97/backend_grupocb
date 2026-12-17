"""Averigua con qué fórmula guarda el sistema anterior la contraseña de un empleado.

Uso (desde backend/, con el .env apuntando a MySQL):

    uv run python -m app.tools.check_password <usuario o email>
    uv run python -m app.tools.check_password <usuario> --salt "<sal candidata>"

Pide la contraseña sin mostrarla, la compara con employee.passwd y dice qué valores poner en .env
(LEGACY_PASSWORD_FORMAT / LEGACY_PASSWORD_SALT). Solo LEE la base: abre la sesión en modo lectura
y no imprime ningún hash ni la contraseña.
"""

import argparse
import getpass
import hmac
import sys

from sqlalchemy import func, or_, select, text

from app.config import get_settings
from app.database import SessionLocal, engine
from app.models import Employee
from app.security import LEGACY_FORMATS, legacy_hash


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("usuario", help="apodo (nickname) o email del empleado")
    parser.add_argument("--salt", action="append", default=[], help="sal candidata (se puede repetir)")
    args = parser.parse_args()

    settings = get_settings()
    salts = list(dict.fromkeys([settings.legacy_password_salt, "", *args.salt]))

    with SessionLocal() as db:
        if engine.dialect.name == "mysql":
            db.execute(text("SET SESSION TRANSACTION READ ONLY"))
        name = args.usuario.strip().lower()
        users = db.scalars(select(Employee).where(
            or_(func.lower(Employee.nickname) == name, func.lower(Employee.email) == name))).all()
        if not users:
            print(f"No existe un empleado con apodo o email «{args.usuario}».")
            return 1
        user = sorted(users, key=lambda e: not e.active)[0]
        stored = (user.passwd or "").strip().lower()
        print(f"Empleado: {user.fullname} (id {user.id}) · activo: {'sí' if user.active else 'NO'}")
        if len(stored) != 32:
            print("Su contraseña guardada no es un MD5 de 32 caracteres: el sistema anterior usa otra fórmula.")
            return 2

        password = getpass.getpass("Contraseña del sistema actual (no se muestra): ")
        for salt in salts:
            for fmt in LEGACY_FORMATS:
                if fmt == "password" and salt:
                    continue
                if hmac.compare_digest(legacy_hash(password, fmt, salt), stored):
                    print("\n¡Coincide! Pon esto en backend/.env y reinicia la API:\n")
                    print(f"LEGACY_PASSWORD_FORMAT={fmt}")
                    if fmt != "password":
                        print(f"LEGACY_PASSWORD_SALT={salt}" if salt == settings.legacy_password_salt
                              else "LEGACY_PASSWORD_SALT=<la sal que pasaste con --salt>")
                    if not user.active:
                        print("\nOjo: el usuario está desactivado; aunque la clave sea correcta no podrá entrar.")
                    return 0

    print("\nNo coincide con ninguna fórmula probada (MD5 de: clave, sal+clave, clave+sal).")
    print("- Revisa que la contraseña sea la del sistema actual.")
    print("- Si conoces la sal (en el PHP del sistema actual, p. ej. _COOKIE_KEY_), pásala con --salt.")
    print("- Mientras tanto puedes usar el acceso de desarrollo (APP_ENV=development, ver README).")
    return 3


if __name__ == "__main__":
    sys.exit(main())
