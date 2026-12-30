from services.gas_lp_inventory_control import build_station_ledger


def _station():
    return {"id": 7, "nombre": "Estación prueba", "cap_operativa_tanque": 5000}


def _transfer(day, liters):
    return {
        "id": day + str(liters), "status": "Vigente", "fecha_emision": day + "T10:00:00-06:00",
        "volumen_litros": liters, "tipo_operacion": "traspaso", "is_transfer": True,
        "metadata": {"tipo_operacion": "traspaso", "destino_facility_id": 7},
    }


def _sale(day, liters):
    return {"id": day + str(liters), "status": "Vigente", "fecha_emision": day + "T18:00:00-06:00", "volumen_litros": liters, "facility_id": 7, "metadata": {}}


def test_detects_negative_inventory_in_plain_language():
    ledger = build_station_ledger(facility=_station(), invoices=[_sale("2026-08-01", 700)], initial_inventory=500)
    assert ledger["current_inventory"] == -200.0
    assert ledger["alerts"][0]["estado"] == "negative"
    assert "Faltan litros" in ledger["alerts"][0]["mensaje"]


def test_detects_inventory_above_station_capacity():
    ledger = build_station_ledger(facility=_station(), invoices=[_transfer("2026-08-01", 5200)], initial_inventory=100)
    assert ledger["alerts"][0]["estado"] == "over_capacity"
    assert ledger["available_to_transfer"] == 0.0


def test_marks_multiple_transfers_on_the_same_day():
    ledger = build_station_ledger(facility=_station(), invoices=[_transfer("2026-08-01", 1000), _transfer("2026-08-01", 1000)], initial_inventory=500)
    assert ledger["alerts"][0]["estado"] == "multiple_transfers"


def test_subtracts_daily_self_consumption_from_station_inventory():
    movement = {
        "id": 91, "facility_id": 7, "fecha": "2026-08-01", "periodo": "2026-08",
        "tipo": "salida", "volumen_litros": 125, "es_autoconsumo": True,
        "file_path": "manual:autoconsumo",
    }
    ledger = build_station_ledger(facility=_station(), invoices=[], movements=[movement], initial_inventory=500)
    assert ledger["current_inventory"] == 375.0
    assert ledger["days"][0]["autoconsumo"] == 125.0


def test_transfer_uses_effective_operation_date_instead_of_cfdi_date():
    transfer = _transfer("2026-08-02", 300)
    transfer["metadata"]["fecha_operacion"] = "2026-08-01T21:15:00"
    ledger = build_station_ledger(facility=_station(), invoices=[transfer], initial_inventory=500)
    assert ledger["days"][0]["fecha"] == "2026-08-01"


def test_orders_same_day_movements_by_effective_time_and_tracks_balance():
    transfer = _transfer("2026-08-01", 300)
    transfer["metadata"]["fecha_operacion"] = "2026-08-01T18:00:00"
    sale = _sale("2026-08-01", 200)
    sale["fecha_emision"] = "2026-08-01T09:00:00"
    movement = {
        "id": 92, "facility_id": 7, "fecha": "2026-08-01",
        "fecha_operacion": "2026-08-01T12:00:00", "tipo": "salida",
        "volumen_litros": 50, "es_autoconsumo": True,
    }
    ledger = build_station_ledger(
        facility=_station(), invoices=[transfer, sale], movements=[movement], initial_inventory=500,
    )
    events = ledger["days"][0]["movimientos"]
    assert [event["tipo"] for event in events] == ["venta", "autoconsumo", "traspaso_recibido"]
    assert [event["inventario_despues"] for event in events] == [300.0, 250.0, 550.0]


def test_daily_close_carries_forward_the_theoretical_inventory():
    first_sale = _sale("2026-08-01", 100)
    second_sale = _sale("2026-08-02", 50)
    ledger = build_station_ledger(
        facility=_station(), invoices=[first_sale, second_sale],
        initial_inventory=1000,
    )
    assert ledger["days"][0]["inventario_teorico"] == 900.0
    assert ledger["days"][0]["inventario_final"] == 900.0
    assert ledger["days"][1]["inventario_inicio"] == 900.0
    assert ledger["days"][1]["inventario_final"] == 850.0


def test_canonical_ledger_is_the_only_source_when_available():
    canonical = [
        {"id": 1, "source_id": 10, "facility_id": 7, "effective_at": "2026-08-01T08:00:00-06:00", "movement_type": "receipt", "direction": 1, "liters": 600, "_canonical_ledger": True},
        {"id": 2, "source_id": 11, "facility_id": 7, "effective_at": "2026-08-01T12:00:00-06:00", "movement_type": "self_consumption", "direction": -1, "liters": 100, "_canonical_ledger": True},
        {"id": 3, "source_id": 12, "facility_id": 7, "effective_at": "2026-08-01T18:00:00-06:00", "movement_type": "sale", "direction": -1, "liters": 200, "_canonical_ledger": True},
    ]
    ledger = build_station_ledger(
        facility=_station(), invoices=[_sale("2026-08-01", 200)],
        movements=canonical, initial_inventory=1000,
    )
    assert ledger["current_inventory"] == 1300.0
    assert ledger["days"][0]["recepciones"] == 600.0
    assert ledger["days"][0]["autoconsumo"] == 100.0
    assert ledger["days"][0]["ventas"] == 200.0



def test_opening_carries_closed_october_through_november_without_report(monkeypatch):
    from routes.internal_users_mod import core
    from services import gas_lp_initial_inventory as inventory

    reports = [
        {"periodo": "2026-10", "status": "closed", "vol_existencias": "3799.55"},
    ]
    movements = [
        {"facility_id": 8, "effective_at": "2026-11-10", "movement_type": "transfer_in",
         "direction": 1, "liters": "41365", "_canonical_ledger": True},
        {"facility_id": 8, "effective_at": "2026-11-28", "movement_type": "sale",
         "direction": -1, "liters": "44612.966", "_canonical_ledger": True},
        {"facility_id": 9, "effective_at": "2026-11-28", "movement_type": "sale",
         "direction": -1, "liters": "9000", "_canonical_ledger": True},
    ]
    def load_movements(_db, _user, month, *, require_canonical):
        assert month == "2026-11"
        assert require_canonical
        return movements

    monkeypatch.setattr(inventory, "get_reports", lambda *args, **kwargs: reports)
    monkeypatch.setattr(core, "_gas_lp_admin_facilities", lambda user: [{"id": 8}])
    monkeypatch.setattr(core, "get_supabase_admin", lambda: object())
    monkeypatch.setattr(core, "_gas_lp_inventory_movements", load_movements)

    user = {"owner_user_id": "owner", "perfil_id": 5}
    assert inventory.resolve_initial_inventory(user, "2026-12", 8) == {
        "value": 551.584, "source": "previous_calculated_report",
        "source_month": "2026-10", "pending": False,
    }
    reports.insert(0, {"periodo": "2026-12", "inventario_inicial": 0})
    assert inventory.resolve_initial_inventory(user, "2026-12", 8) == {
        "value": 0.0, "source": "current_report", "pending": False,
    }



def test_transfer_capacity_blocks_overflow_and_missing_inventory(monkeypatch):
    from routes.internal_users_mod import core
    from services import gas_lp_initial_inventory as inventory

    opening = {"value": 6806.584, "source": "previous_calculated_report", "pending": False}
    monkeypatch.setattr(inventory, "resolve_initial_inventory", lambda *_: opening)
    monkeypatch.setattr(core, "_gas_lp_inventory_movements", lambda *_, **__: [])
    station = {"id": 8, "capacidad_tanque": 5000}

    result = core._gas_lp_transfer_inventory_check(object(), {}, station, 1)
    assert result["ok"] is False
    assert result["available"] == 0
    assert result["code"] == "gas_lp_inventory_over_capacity"

    opening["value"] = 4900
    assert core._gas_lp_transfer_inventory_check(object(), {}, station, 100)["ok"]
    assert not core._gas_lp_transfer_inventory_check(object(), {}, station, 100.001)["ok"]

    opening["pending"] = True
    assert not core._gas_lp_transfer_inventory_check(object(), {}, station, 1)["ok"]


def test_assistant_transfer_theoretical_over_capacity_is_warning_only():
    from routes.internal_users_mod.timbrado import _assistant_transfer_inventory_warning

    over_capacity = {"ok": False, "code": "gas_lp_inventory_over_capacity", "current": 10176.18, "capacity": 5000, "available": 0}
    warning = _assistant_transfer_inventory_warning("asistente_facturacion", over_capacity)
    assert warning == {**over_capacity, "policy": "warning_only"}
    assert over_capacity["ok"] is False
    assert not _assistant_transfer_inventory_warning("admin", over_capacity)
    for code in ("gas_lp_inventory_initial_pending", "gas_lp_inventory_unavailable", "gas_lp_inventory_ok"):
        assert not _assistant_transfer_inventory_warning("asistente_facturacion", {"code": code})
