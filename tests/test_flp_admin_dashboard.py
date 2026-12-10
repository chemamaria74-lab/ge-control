import asyncio
import os


os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-anon-key")


def _mock_tenant_context():
    from services.tenant_context import TenantContext

    return TenantContext(
        auth_user_id="user-1",
        data_user_id="user-1",
        tenant_id="tenant-1",
        perfil_id=8,
        company_id=8,
        sections=frozenset({"gas_lp"}),
        roles=frozenset({"admin"}),
    )


def test_ventas_analytics_includes_live_invoices_without_closed_report(monkeypatch):
    import routes.analytics as analytics
    import routes.history as history

    monkeypatch.setattr(analytics, "_auth", lambda _authorization: ("user-1", "token"))
    monkeypatch.setattr(analytics, "_require_perfil", lambda *_args: 8)
    monkeypatch.setattr(
        analytics,
        "resolve_tenant_context",
        lambda *_args, **_kwargs: _mock_tenant_context(),
    )
    monkeypatch.setattr(analytics, "get_reports", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(analytics, "get_records_for_year", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        history,
        "_history_invoice_records",
        lambda *_args, **_kwargs: {
            "entradas": [],
            "salidas": [{
                "tipo": "salida",
                "fecha": "2026-07-10",
                "volumen_litros": 376244.19,
                "importe": 3013120.86,
                "uuid": "VIGENTE-JULIO",
                "file_path": "gas_lp_facturas:1:venta:1011",
            }],
            "cancelled_uuids": [],
        },
    )

    response = asyncio.run(analytics.get_ventas_analytics(
        year=2026,
        facility_id=1011,
        authorization="Bearer token",
        x_perfil_id="8",
    ))
    payload = __import__("json").loads(response.body)
    july = payload["monthly"][6]

    assert july["litros"] == 376244.19
    assert july["pesos"] == 3013120.86
    assert july["has_report"] is False
    assert july["has_activity"] is True
    assert july["is_closed"] is False


def test_ventas_analytics_removes_cancelled_uuid_from_stored_records(monkeypatch):
    import routes.analytics as analytics
    import routes.history as history

    monkeypatch.setattr(analytics, "_auth", lambda _authorization: ("user-1", "token"))
    monkeypatch.setattr(analytics, "_require_perfil", lambda *_args: 8)
    monkeypatch.setattr(
        analytics,
        "resolve_tenant_context",
        lambda *_args, **_kwargs: _mock_tenant_context(),
    )
    monkeypatch.setattr(analytics, "get_reports", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        analytics,
        "get_records_for_year",
        lambda *_args, **_kwargs: {"2026-07": {
            "entradas": [], "salidas": [{
                "tipo": "salida", "fecha": "2026-07-01", "volumen_litros": 5000,
                "importe": 50000, "uuid": "CANCELADA", "file_path": "xml:old",
            }],
        }},
    )
    monkeypatch.setattr(
        history,
        "_history_invoice_records",
        lambda *_args, **_kwargs: {
            "entradas": [], "salidas": [], "cancelled_uuids": ["CANCELADA"],
        },
    )

    response = asyncio.run(analytics.get_ventas_analytics(
        year=2026,
        facility_id=1011,
        authorization="Bearer token",
        x_perfil_id="8",
    ))
    payload = __import__("json").loads(response.body)

    assert payload["monthly"][6]["litros"] == 0
    assert payload["monthly"][6]["has_activity"] is False


def test_report_closure_supports_explicit_and_legacy_months():
    from services.database import report_is_closed

    assert report_is_closed({"periodo": "2026-07", "status": "closed"}) is True
    assert report_is_closed({"periodo": "2000-01", "status": "draft"}) is False
    assert report_is_closed(None, "2000-01") is False


def test_live_invoice_enriches_persisted_delivery_with_edit_action():
    from routes.history import _merge_derived_records

    persisted = {"entradas": [], "salidas": [{
        "tipo": "salida", "uuid": "SALE-1", "volumen_litros": 1200,
        "facility_id": 10, "file_path": "xml:original",
    }]}
    live = {"entradas": [], "salidas": [{
        "tipo": "salida", "uuid": "SALE-1", "volumen_litros": 1200,
        "facility_id": 10, "invoice_id": 77, "origin_editable": True,
        "file_path": "gas_lp_facturas:77:venta:10",
    }]}

    merged = _merge_derived_records(persisted, live)

    assert len(merged["salidas"]) == 1
    assert merged["salidas"][0]["invoice_id"] == 77
    assert merged["salidas"][0]["origin_editable"] is True


def test_reassigned_uuid_is_removed_from_old_facility_snapshot():
    from routes.history import _merge_derived_records

    snapshot = {"entradas": [], "salidas": [{
        "tipo": "salida", "uuid": "MOVED-1", "volumen_litros": 900,
        "facility_id": 10, "file_path": "report-json:MOVED-1",
    }]}

    merged = _merge_derived_records(
        snapshot,
        {"entradas": [], "salidas": [], "cancelled_uuids": ["MOVED-1"]},
    )

    assert merged["salidas"] == []


def test_invoice_summary_uses_current_station_for_previously_reassigned_sale():
    from routes.internal_users_mod.facturas import _gas_lp_compact_factura_for_list

    factura = _gas_lp_compact_factura_for_list({
        "id": 77,
        "facility_id": 20,
        "origen_nombre": "Planta y Bodega Aure Gas",
        "metadata": {"facility_id": 10, "origen_nombre": "Planta y Bodega Aure Gas"},
    }, {20: "Estación Zacatecas"})

    assert factura["origen_nombre"] == "Estación Zacatecas"


def test_history_capacity_uses_admin_total_before_legacy_mirror(monkeypatch):
    import routes.history as history

    monkeypatch.setattr(history, "get_facility", lambda *_args, **_kwargs: {
        "id": 10,
        "cap_total_tanque": 250000,
        "capacidad_tanque": 180000,
    })

    _settings, capacity = history._apply_facility_settings({}, "owner-1", 8, 10)

    assert capacity == 250000


def test_history_capacity_falls_back_to_legacy_mirror(monkeypatch):
    import routes.history as history

    monkeypatch.setattr(history, "get_facility", lambda *_args, **_kwargs: {
        "id": 10,
        "cap_total_tanque": None,
        "capacidad_tanque": 180000,
    })

    _settings, capacity = history._apply_facility_settings({}, "owner-1", 8, 10)

    assert capacity == 180000


def test_admin_inventory_control_uses_admin_scope_for_all_installations(monkeypatch):
    import json
    import routes.history as history
    import routes.internal_users_mod.core as internal_core

    monkeypatch.setattr(history, "_auth", lambda _authorization: ("admin-1", "token-1"))
    monkeypatch.setattr(history, "_deny_assistant_reports", lambda *_args: None)
    monkeypatch.setattr(history, "_require_perfil", lambda *_args: 8)
    monkeypatch.setattr(history, "resolve_profile_scope", lambda *_args, **_kwargs: {
        "data_user_id": "owner-1", "tenant_id": "tenant-1",
    })
    monkeypatch.setattr(history, "get_facilities", lambda *_args, **_kwargs: [
        {"id": 10, "nombre": "Planta", "tipo_instalacion": "planta"},
        {"id": 20, "nombre": "Estación Zacatecas", "tipo_instalacion": "estacion"},
    ])

    class Query:
        data = [{"id": 8, "user_id": "owner-1", "tenant_id": "tenant-1", "nombre": "Gas", "rfc": "XAXX010101000", "activo": True}]
        def select(self, *_args): return self
        def eq(self, *_args): return self
        def limit(self, *_args): return self
        def execute(self): return self
    class Admin:
        def table(self, *_args): return Query()
    monkeypatch.setattr(history, "get_supabase_admin", lambda: Admin())
    monkeypatch.setattr(internal_core, "_gas_lp_company_facturas_rows", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(history, "get_reports", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(history, "build_station_ledger", lambda facility, **_kwargs: {
        "current_inventory": 100 if facility["id"] == 10 else -5222.18,
        "capacity": 5000, "available_to_transfer": 4900,
        "alerts": [], "days": [{"fecha": "2026-08-27", "inventario_final": 100}],
    })

    response = asyncio.run(history.inventory_control(
        periodo="2026-08",
        facility_id=None,
        authorization="Bearer token",
        x_perfil_id="8",
    ))
    payload = json.loads(response.body)

    assert [row["facility"]["nombre"] for row in payload["stations"]] == ["Planta", "Estación Zacatecas"]
    assert payload["stations"][0]["ledger"]["current_inventory"] == 100


def test_snapshot_does_not_restore_delivery_reassigned_by_uuid(monkeypatch):
    import routes.history as history

    monkeypatch.setattr(history, "get_records", lambda *_args, **_kwargs: {
        "entradas": [],
        "salidas": [{"uuid": "MOVED-UUID", "facility_id": 20}],
    })
    snapshot = {
        "entradas": [],
        "salidas": [
            {"uuid": "MOVED-UUID", "facility_id": 10},
            {"uuid": "STAYS-HERE", "facility_id": 10},
        ],
    }

    filtered = history._remove_snapshot_rows_reassigned_to_other_facility(
        snapshot, "owner-1", "2026-07", 10, 8,
    )

    assert [row["uuid"] for row in filtered["salidas"]] == ["STAYS-HERE"]


def test_bulk_delivery_route_precedes_dynamic_invoice_route():
    import routes.history as history

    paths = [route.path for route in history.router.routes]

    assert "/history/{periodo}/deliveries/bulk-origin" in paths
    assert paths.index("/history/{periodo}/deliveries/bulk-origin") < paths.index(
        "/history/{periodo}/deliveries/{invoice_id}/origin"
    )


def test_bulk_delivery_payload_limits_selection_size():
    import pytest
    from pydantic import ValidationError
    from routes.history import BulkDeliveryOriginPayload

    payload = BulkDeliveryOriginPayload(
        source_facility_id=10,
        facility_id=20,
        uuids=["UUID-1", "UUID-2"],
    )
    assert payload.uuids == ["UUID-1", "UUID-2"]

    with pytest.raises(ValidationError):
        BulkDeliveryOriginPayload(
            source_facility_id=10,
            facility_id=20,
            uuids=[],
        )
