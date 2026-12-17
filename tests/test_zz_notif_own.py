def test_own_action_notification_is_listed_but_not_unread(client, auth):
    from app.realtime import realtime
    me = client.get("/api/auth/me", headers=auth).json()["data"]["id"]
    realtime.notify("Aviso propio", "prueba", exclude=[me])
    realtime.notify("Aviso de otro", "prueba", users=[me])
    data = client.get("/api/notifications", headers=auth).json()
    by_title = {n["title"]: n for n in data["data"]}
    assert by_title["Aviso propio"]["own"] is True and by_title["Aviso propio"]["unread"] is False
    assert by_title["Aviso de otro"]["own"] is False and by_title["Aviso de otro"]["unread"] is True
