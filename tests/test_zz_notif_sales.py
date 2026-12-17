def test_contract_and_sale_notify():
    from app.realtime import realtime
    titles = [n["title"] for n in realtime.notifications()]
    # las pruebas anteriores registran contratos y ventas
    assert "Contrato registrado" in titles
    assert any(t.startswith("Venta con ") for t in titles)
