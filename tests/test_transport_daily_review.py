from services.transport_daily_review import summarize_days

UUID = "1ac51fc0-85bf-44e7-ae79-50b030a47c78"


def test_cross_midnight_and_duplicate():
    load = {"uuid": UUID, "tipo": "carga", "fecha_hora": "2026-11-01T23:00:00-06:00",
            "producto": "DIESEL", "litros": "123.45"}
    unload = {**load, "tipo": "descarga", "fecha_hora": "2026-11-02T01:00:00-06:00"}
    review = summarize_days(2026, 11, [load, load, unload])
    one, two, three = review["dias"][:3]
    assert len(review["dias"]) == 30
    assert one["litros_recepcion_documental"] == "123.45"
    assert one["recepciones_documentales"] == 1
    assert two["litros_entrega_documental"] == "123.45"
    assert three["estado"] == "sin_documentos"
    assert not any(d["descarga_sat_disponible"] for d in review["dias"])


def test_invalid_volume_and_conflict():
    movement = {"uuid": UUID, "tipo": "carga", "fecha_hora": "2026-11-01T12:00:00",
                "producto": "DIESEL", "litros": 100}
    result = summarize_days(2026, 11, [movement, {**movement, "litros": 101}, {**movement, "litros": "NaN"}])
    assert len(result["incidencias"]) == 2
    assert result["dias"][0]["recepciones_documentales"] == 1


def test_leap_year():
    assert len(summarize_days(2028, 2, [])["dias"]) == 29
