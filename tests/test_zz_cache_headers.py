def test_api_responses_are_not_stored(client, auth):
    for path in ("/api/health", "/api/credits", "/api/menu-config"):
        r = client.get(path, headers=auth)
        assert r.headers["cache-control"] == "no-store, private" and r.headers["pragma"] == "no-cache", path
    r = client.get("/api/credits")  # también las respuestas de error (sin sesión)
    assert r.status_code == 401 and r.headers["cache-control"] == "no-store, private"
