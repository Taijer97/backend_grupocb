"""Trazabilidad: buscar un equipo por serie/IMEI y ver compra, traslados y a quién se vendió."""


from sqlalchemy import select

from app.database import SessionLocal
from app.models import InvUnit, InvUnitIdentifier


def test_trace_unit_by_imei(client, auth):
    with SessionLocal() as db:
        value = db.scalar(select(InvUnitIdentifier.value).join(InvUnit, InvUnit.id == InvUnitIdentifier.unit_id)
                          .where(InvUnit.purchase_order_line_id.is_not(None)).limit(1))
    assert value, "hay equipos con serie comprados"
    hits = client.get("/api/trace/units", headers=auth, params={"q": value}).json()
    assert hits, "el seed tiene equipos con IMEI"
    assert {h["status"] for h in hits} <= {"IN_STOCK", "SOLD", "DELETED"}
    for h in hits:
        t = client.get(f"/api/trace/units/{h['unit_id']}", headers=auth).json()
        assert t["unit_id"] == h["unit_id"] and t["events"]
        assert t["events"][0]["kind"] == "PURCHASE" and t["purchase"]
        if t["status"] == "SOLD":
            assert t["sale"]["customer"] and any(e["kind"] == "SALE" for e in t["events"])
    assert client.get("/api/trace/units", headers=auth, params={"q": "no-existe-xyz"}).json() == []
    assert client.get("/api/trace/units/999999", headers=auth).status_code == 404
