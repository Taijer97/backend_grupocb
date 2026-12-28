from datetime import date
from functools import lru_cache

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Gnsis 2"
    company_name: str = "CULTURAL CB"
    database_url: str = "sqlite:///./gnsis.db"
    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60 * 12
    cors_origins: str = "http://localhost:5180"
    tax_igv: float = 0.18

    # Redis (opcional): eventos en tiempo real entre procesos, avisos, bloqueos y caché. Vacío = en memoria.
    redis_url: str = ""

    # Entorno: "development" habilita el acceso de desarrollo (ver dev_login_*). Cualquier otro valor lo ignora.
    app_env: str = "production"

    # Contraseñas del sistema anterior: employee.passwd = MD5 de 32 caracteres.
    # La fórmula exacta se averigua con:  uv run python -m app.tools.check_password <usuario>
    legacy_password_salt: str = ""
    legacy_password_format: Literal["salt+password", "password+salt", "password"] = "salt+password"

    # Acceso de desarrollo (SOLO con APP_ENV=development): permite entrar como ese empleado con esta clave
    # mientras no se conozca la fórmula del sistema anterior. Nunca configurarlo en producción.
    dev_login_user: str = ""
    dev_login_password: str = ""

    # Lectura de boletas MINEDU por su QR (API read-boletas). El token va solo aquí (.env), nunca en el navegador.
    boleta_api_url: str = "https://read-boletas.jamuywasi.com/api/boleta"
    boleta_api_token: str = ""

    # Emisión electrónica: carpeta con el certificado y el usuario SOL de cada empresa (ver services/edocs.py)
    sunat_dir: str = "sunat"
    # Desde qué fecha de contrato se controla lo que falta emitir; vacío = todos (ver services/emission.py)
    edoc_control_from: date | None = None

    # Protección contra fuerza bruta: intentos fallidos permitidos por usuario antes de bloquear
    login_max_attempts: int = 5
    # … y por conexión (IP). Es más alto porque toda una sede sale a internet con la misma: frena a quien prueba
    # con muchos usuarios sin dejar fuera a los demás por los errores de uno.
    login_max_attempts_ip: int = 30
    login_lock_minutes: int = 5

    # Usuario administrador inicial (solo para seed de desarrollo)
    seed_admin_username: str = "admin"
    seed_admin_password: str = "admin123"

    @property
    def dev_login_enabled(self) -> bool:
        return self.app_env == "development" and bool(self.dev_login_user and self.dev_login_password)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
