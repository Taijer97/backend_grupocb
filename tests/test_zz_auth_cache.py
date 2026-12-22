"""La sesión validada y los permisos se recuerdan un rato (menos consultas a la BD) y se olvidan con cualquier escritura."""
from sqlalchemy import event

from app import permissions as P
from app import security as S
from app.database import engine


def _count_selects(fn):
    n = {"q": 0}

    def on(conn, cursor, statement, *a):
        if statement.lstrip().upper().startswith("SELECT"):
            n["q"] += 1

    event.listen(engine, "before_cursor_execute", on)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", on)
    return n["q"]


def test_session_and_perms_are_remembered(client, auth):
    S.forget_auth()
    first = _count_selects(lambda: client.get("/api/auth/me", headers=auth))
    again = _count_selects(lambda: client.get("/api/auth/me", headers=auth))
    assert again < first, (first, again)  # el segundo pedido ya no valida el usuario contra la BD


def test_any_write_forgets_them(client, auth):
    client.get("/api/auth/me", headers=auth)
    assert S._users and P._perms
    client.put("/api/auth/store", headers=auth, json={"store_id": None})  # cualquier escritura
    assert not S._users and not P._perms


def test_remembered_user_still_works_as_orm_object(client, auth):
    S.forget_auth()
    a = client.get("/api/auth/me", headers=auth).json()["data"]
    b = client.get("/api/auth/me", headers=auth).json()["data"]
    assert a == b
