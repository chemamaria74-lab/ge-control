from services.transport_daily_review import summarize_days, sat_daily_zip_name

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


def test_daily_filename_and_invalid_date():
    assert sat_daily_zip_name("2026-11-01", "AAAA010101AAA", "XAX010101000", "TRA-0002", UUID) == (
        "D_1AC51FC0-85BF-44E7-AE79-50B030A47C78_AAAA010101AAA_XAX010101000_2026-11-01_TRA-0002_TRA_JSON.zip")
    try:
        sat_daily_zip_name("2026-11-31", "AAAA010101AAA", "XAX010101000", "TRA-0002", UUID)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid date accepted")


def test_lpg_legacy_and_unmeasured_inventory():
    movement = {"uuid": UUID, "tipo": "carga", "fecha_hora": "2026-11-01T12:00:00",
                "producto": "Gas LP", "clave_producto": "PR14", "litros": "100"}
    result = summarize_days(2026, 11, [movement], modalidad="PER48")
    day = result["dias"][0]
    assert day["productos"][0]["clave_producto"] == "PR12"
    assert day["existencias_iniciales_medidas"] is None
    assert day["existencias_finales_medidas"] is None
    assert not day["descarga_sat_disponible"]
    result = summarize_days(2026, 11, [{**movement, "producto": "Propano"}], modalidad="PER48")
    assert result["dias"][0]["productos"][0]["clave_producto"] == "PR14"
    assert result["incidencias"]
