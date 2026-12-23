import os

import pytest

# Base de datos aislada para pruebas (en memoria compartida, no toca gnsis.db)
os.environ["DATABASE_URL"] = "sqlite:///file:gnsis_test?mode=memory&cache=shared&uri=true"
os.environ["SEED_ADMIN_USERNAME"] = "admin"
os.environ["SEED_ADMIN_PASSWORD"] = "test-pass"
os.environ["LEGACY_PASSWORD_SALT"] = "sal-de-prueba"
os.environ["JWT_SECRET"] = "clave-solo-para-pruebas-" + "x" * 32
os.environ["REDIS_URL"] = "off"  # las pruebas no usan el Redis real (tiempo real en memoria)

from fastapi.testclient import TestClient  # noqa: E402

from app import seed  # noqa: E402
from app.main import app  # noqa: E402
from app import security  # noqa: E402

REAL_COST = security._N, security._R, security._P
security._N, security._P = 2**10, 1  # más liviano solo en las pruebas, que entran cientos de veces


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        seed.run()
        yield c


@pytest.fixture(scope="session")
def auth(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "test-pass"})
    assert r.status_code == 200
    return {"Authorization": "Bearer " + r.json()["data"]["access_token"]}
