"""WebSocket de tiempo real y avisos (campanita)."""

import asyncio
import json

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database import SessionLocal, get_db
from app.models import Employee
from app.permissions import user_perms
from app.realtime import Client, can_see, is_own, realtime
from app.security import get_current_user, session_user

router = APIRouter(tags=["tiempo real"])


class NotificationOut(BaseModel):
    id: str
    at: str
    title: str
    body: str = ""
    link: str | None = None
    tone: str = "info"
    unread: bool = False
    own: bool = False  # lo generó una acción propia


class NotificationsOut(BaseModel):
    success: bool = True
    data: list[NotificationOut]
    unread: int
    mode: str  # redis | memoria


@router.get("/notifications", response_model=NotificationsOut)
def my_notifications(db: Session = Depends(get_db), user: Employee = Depends(get_current_user)):
    perms = user_perms(db, user.id)
    seen = realtime.last_seen(user.id) or ""
    mine = []
    for n in realtime.notifications():
        if not can_see(n, user.id, perms):
            continue
        own = is_own(n, user.id)
        mine.append(NotificationOut(**{k: n.get(k) for k in ("id", "at", "title", "body", "link", "tone")},
                                    unread=not own and n["at"] > seen, own=own))
        if len(mine) == 50:
            break
    return NotificationsOut(data=mine, unread=sum(n.unread for n in mine), mode=realtime.mode)


@router.post("/notifications/seen")
def mark_seen(user: Employee = Depends(get_current_user)):
    return {"success": True, "data": {"seen": realtime.mark_seen(user.id)}}


def _auth(token: str):
    """Usuario y permisos del token (el primer mensaje del socket, para no ponerlo en la URL)."""
    with SessionLocal() as db:
        session = session_user(db, token)
        if session is None or session[1]:  # con contraseña provisional aún no puede usar el sistema
            return None
        return session[0].id, user_perms(db, session[0].id)


@router.websocket("/ws")
async def ws(socket: WebSocket):
    """Protocolo: el cliente envía ``{"type": "auth", "token": "..."}``; el servidor responde
    ``{"type": "ready", "mode": ...}`` y luego le envía los eventos. ``{"type": "ping"}`` → ``{"type": "pong"}``."""
    await socket.accept()
    try:
        first = json.loads(await asyncio.wait_for(socket.receive_text(), timeout=10))
        token = str(first.get("token", ""))
        who = await asyncio.to_thread(_auth, token) if first.get("type") == "auth" else None
    except WebSocketDisconnect:
        return  # cerró la pestaña o recargó antes de identificarse: ya no hay a quién responder
    except (asyncio.TimeoutError, ValueError):
        who = None
    if who is None:
        try:
            await socket.close(code=4401, reason="Sesión no válida")
        except (WebSocketDisconnect, RuntimeError):
            pass  # se fue mientras se revisaba el token
        return
    realtime.sockets[socket] = Client(*who)
    try:
        await socket.send_text(json.dumps({"type": "ready", "mode": realtime.mode}))
        while True:
            msg = json.loads(await socket.receive_text())
            if msg.get("type") == "ping":
                if await asyncio.to_thread(_auth, token) is None:  # venció, cambió la contraseña o lo desactivaron
                    await socket.close(code=4000, reason="Sesión terminada")  # vuelve a conectar si tiene una sesión nueva
                    break
                await socket.send_text('{"type":"pong"}')
    except (WebSocketDisconnect, ValueError, RuntimeError):
        pass
    finally:
        realtime.sockets.pop(socket, None)
