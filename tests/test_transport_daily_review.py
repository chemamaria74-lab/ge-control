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


def test_documentary_transit_across_months():
    load = {"uuid": UUID, "tipo": "carga", "fecha_hora": "2026-11-30T22:35:00",
            "producto": "Gas LP", "litros": "36283.17"}
    unload = {**load, "tipo": "descarga", "fecha_hora": "2026-12-01T01:35:00"}
    november = summarize_days(2026, 11, [load, unload])["dias"][-1]
    december = summarize_days(2026, 12, [load, unload])["dias"][0]
    assert november["transito_inicial_documentado"] == "0"
    assert november["transito_final_documentado"] == "36283.17"
    assert december["transito_inicial_documentado"] == "36283.17"
    assert december["transito_final_documentado"] == "0"
    assert november["balance_documental_cuadra"]
    assert december["balance_documental_cuadra"]
    assert december["existencias_finales_medidas"] is None
    assert not december["descarga_sat_disponible"]


def test_unpaired_or_conflicting_trip_is_not_assumed_balanced():
    load = {"uuid": UUID, "tipo": "carga", "fecha_hora": "2026-11-01T22:35:00",
            "producto": "Gas LP", "litros": "36283.17"}
    unload = {**load, "tipo": "descarga", "fecha_hora": "2026-11-02T01:35:00", "litros": "1"}
    for movements in ([load], [load, unload]):
        day = summarize_days(2026, 11, movements)["dias"][0]
        assert not day["balance_documental_cuadra"]
        assert day["viajes_pendientes_conciliacion"] == [UUID.upper()]
        assert day["existencias_finales_medidas"] is None


def test_december_26_27_documentary_reconciliation():
    base = {"producto": "Gas LP", "clave_producto": "PR12"}
    movements = []
    for uuid, volume, start, end in [
        ("1A9A80C6-EA53-401F-9580-DC0C4F39ADF5", "41652.25", "26T14:00:00", "26T17:00:00"),
        ("AAF24CE2-7593-4EA0-9B0B-CD58CC018974", "36283.17", "26T22:35:00", "27T01:35:00"),
        ("BBEE36F6-2943-4894-9283-753E3A4F49C9", "41624.27", "27T13:53:00", "27T18:53:00"),
        ("665636D6-96AF-4100-8E32-2E8150F2AF39", "36120.57", "27T18:17:00", "27T21:17:00"),
    ]:
        for kind, stamp in (("carga", start), ("descarga", end)):
            movements.append({**base, "uuid": uuid, "litros": volume, "tipo": kind,
                              "fecha_hora": "2026-12-" + stamp})
    day26, day27 = summarize_days(2026, 12, movements)["dias"][25:27]
    assert day26["transito_final_documentado"] == day27["transito_inicial_documentado"] == "36283.17"
    assert day27["litros_entrega_documental"] == "114028.01"
    assert day27["transito_final_documentado"] == "0"
    assert day26["balance_documental_cuadra"] and day27["balance_documental_cuadra"]
