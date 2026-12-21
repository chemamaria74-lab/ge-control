import asyncio
import os
from pathlib import Path

import pytest
from fastapi import HTTPException

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "dummy")

from routes import transporte_v2
from routes.transporte_v2 import (
    _detect_xml_document,
    _expand_client_contact_metadata,
    _normalize_catalog_row,
    _normalize_permiso_row,
    _operator_load_invoice_folio,
    _operator_payment_dates,
    _operator_payment_tariff_for_trip,
    _operator_trip_quantity_summary,
    _operator_tariff_payload,
    _permiso_payload,
    _permiso_product_family_match,
    _stamp_internal_product_keys,
    _validate_catalog_payload,
)


def test_tr_viajes_insert_removes_ui_aliases_before_postgrest():
    row = {
        "user_id": "user-a",
        "chofer_id": 1,
        "vehiculo_id": 2,
        "nombre_origen": "Origen",
        "nombre_destino": "Destino",
        "cliente_id": 3,
        "operador_id": 1,
        "producto_id": 4,
        "origen": "Origen",
        "destino": "Destino",
        "fecha_salida": "2026-10-12T10:00:00",
        "fecha_llegada_estimada": "2026-10-12T12:00:00",
        "volumen_litros": 1000,
        "peso_kg": 540,
        "estatus": "borrador",
        "metadata": {"source": "ui"},
    }

    cleaned = transporte_v2._strip_tr_viajes_legacy_columns(row)

    assert cleaned == {
        "user_id": "user-a",
        "chofer_id": 1,
        "vehiculo_id": 2,
        "nombre_origen": "Origen",
        "nombre_destino": "Destino",
    }


def test_operator_update_uses_canonical_updated_at_column(monkeypatch):
    captured = {}

    def fake_update(_token, table, row, item_id, uid, perfil_id):
        captured.update({"table": table, "row": row})
        return [{"id": item_id, "user_id": uid, "perfil_id": perfil_id, **row}]

    monkeypatch.setattr(transporte_v2, "_update_catalog_row", fake_update)
    monkeypatch.setattr(transporte_v2, "_audit", lambda *_args, **_kwargs: None)

    result = transporte_v2._update_catalog_item(
        "token", "user-a", 410, "operadores", 20, {"nombre": "Operador actualizado"},
    )

    assert result["ok"] is True
    assert captured["table"] == transporte_v2.TBL_OPERADORES
    assert captured["row"]["nombre"] == "Operador actualizado"
    assert captured["row"]["updated_at"]


def test_operator_payment_uses_merchandise_invoice_folio_instead_of_uuid():
    row = {"id_ccp": "CCC5FAC5-0E39-408E-ACEF-961F2E092248", "uuid_cfdi": "UUID-CARTA-PORTE"}
    meta = {"documento_detectado": {"folio_display": "FE 111596", "uuid": "UUID-FACTURA"}}

    assert _operator_load_invoice_folio(row, meta) == "FE 111596"


def test_operator_payment_does_not_fall_back_to_carta_porte_uuid():
    row = {"id_ccp": "CCC5FAC5-0E39-408E-ACEF-961F2E092248", "uuid_cfdi": "UUID-CARTA-PORTE"}

    assert _operator_load_invoice_folio(row, {}) == "Sin folio de factura"


def test_operator_with_trip_history_is_sent_to_safe_deactivation(monkeypatch):
    class Query:
        def select(self, *_args): return self
        def eq(self, *_args): return self
        def limit(self, *_args): return self
        def execute(self): return type("Result", (), {"data": [{"id": 77}]})()

    class Supabase:
        def table(self, name):
            assert name == transporte_v2.TBL_VIAJES
            return Query()

    monkeypatch.setattr(transporte_v2, "_sb", lambda _token: Supabase())

    message = transporte_v2._catalog_usage_error("token", "user-1", 9, "operadores", 12)

    assert message == (
        "Este chofer tiene historial y no puede eliminarse. "
        "Usa Dar de baja para conservar sus viajes, pagos y bitácoras."
    )


def test_operator_catalog_uses_safe_deactivation_language():
    frontend = (Path(__file__).parents[1] / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")

    assert "Dar de baja" in frontend
    assert "Chofer dado de baja. Su historial se conservó." in frontend
    assert "name === 'operadores' ? ''" in frontend


def test_origin_installation_uses_physical_permit_not_supplier_commercial_permit():
    frontend = (Path(__file__).parents[1] / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")

    assert "proveedor?.permiso_almacenamiento_terminal || data.permiso_cre" in frontend
    assert "proveedor?.permiso_cre ||" not in frontend
    assert "Permiso regulatorio del punto físico" in frontend


def test_operator_deactivation_revokes_portal_access_and_payroll_history_keeps_ui_state():
    root = Path(__file__).parents[1]
    backend = Path(transporte_v2.__file__).read_text(encoding="utf-8")
    payments = (root / "static/js/transporte_v2/60_operator_payments.js").read_text(encoding="utf-8")
    carta_porte = (root / "static/js/transporte_v2/50_carta_porte.js").read_text(encoding="utf-8")
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")

    deactivate_source = backend.split("def _deactivate_catalog_item(", 1)[1].split(
        "def _catalog_usage_error", 1
    )[0]
    assert 'update = {"status": "eliminado", "session_hash": None' in deactivate_source
    assert '.eq("chofer_id", item_id)' in deactivate_source
    assert 'chofer.get("activo") is False' in backend
    assert '"pagado_en": row.get("paid_at") or row.get("created_at")' in backend
    assert "TRV2_OPERATOR_PAYMENT_HISTORY_LOADED" in payments
    assert "item.pagado_en" in payments
    assert 'id="trv2-cp-stamped-actions"' in template
    assert "actions.hidden = filter !== 'todas'" in carta_porte


def test_operator_payment_prefers_invoice_series_and_number_over_generic_detected_folio():
    meta = {"documento_detectado": {"serie": "FE", "folio_numero": "112320", "folio_display": "CO 707169"}}

    assert _operator_load_invoice_folio({}, meta) == "FE 112320"


def test_operator_payment_tariff_prefers_operator_override_over_route_default():
    tariffs = [
        {"id": 1, "ruta_id": 9, "operador_id": None, "tarifa": 700, "vigencia_desde": "2026-01-01"},
        {"id": 2, "ruta_id": 9, "operador_id": 4, "tarifa": 850, "vigencia_desde": "2026-06-01"},
    ]

    selected = _operator_payment_tariff_for_trip(tariffs, operador_id=4, ruta_id=9, trip_date="2026-07-13")

    assert selected["id"] == 2
    assert selected["tarifa"] == 850


def test_operator_tariff_is_separate_and_supports_three_payment_modes():
    for mode in ("viaje", "kilometro", "hora"):
        row = _operator_tariff_payload({"ruta_id": 3, "modalidad": mode, "tarifa": 125.50})
        assert row["ruta_id"] == 3
        assert row["modalidad"] == mode
        assert row["tarifa"] == 125.50


def test_operator_tariff_is_permanent_without_validity_dates():
    row = _operator_tariff_payload({
        "ruta_id": 3, "modalidad": "viaje", "tarifa": 1680,
        "vigencia_desde": "2026-01-01", "vigencia_hasta": "2026-01-31",
    })

    assert row["vigencia_desde"] is None
    assert row["vigencia_hasta"] is None


def test_operator_payment_uses_carta_porte_product_quantities():
    summary = _operator_trip_quantity_summary({
        "volumen_total_litros": 41149.15,
        "productos_json": '[{"descripcion":"Gas LP","cantidad_litros":41149.15,"peso_kg":21707}]',
    })

    assert summary["producto"] == "Gas LP"
    assert summary["litros"] == 41149.15
    assert summary["kilos"] == 21707


def test_operator_license_expiration_is_preserved_from_catalog_metadata():
    row = _normalize_catalog_row("operadores", {
        "id": 7,
        "nombre": "Operador",
        "licencia": "AGS0007441",
        "tipo_licencia": "E",
        "metadata": {"vencimiento_licencia": "2027-11-12"},
    })

    assert row["vencimiento_licencia"] == "2027-11-12"


def test_operator_payment_date_range_is_inclusive_of_last_day():
    start, exclusive_end = _operator_payment_dates("2026-07-01", "2026-07-15")

    assert start.isoformat().startswith("2026-07-01")
    assert exclusive_end.isoformat().startswith("2026-07-16")


def test_operator_payment_screen_replaces_invoice_reconciliation():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/60_operator_payments.js").read_text(encoding="utf-8")

    section = template.split('id="trv2-tab-conciliacion"', 1)[1].split('id="trv2-tab-reportes-sat"', 1)[0]
    admin_section = template.split('id="trv2-tab-administracion"', 1)[1]
    assert "Nómina operadores" in template
    assert "Nómina de operadores" in section
    assert "> Por pagar</button>" in section
    assert "> Pagados</button>" in section
    assert "> Configuración</button>" in section
    assert section.count('data-payroll-workspace="pending"') == 1
    assert section.count('data-payroll-workspace="history"') == 1
    assert section.count('data-payroll-workspace="config"') == 1
    assert 'data-payment-tab="baja-laboral"' not in section
    assert 'data-payment-panel="baja-laboral" hidden' in section
    assert "trv2CalculateTermination" in frontend
    assert "Facturas" not in section
    assert "Cartas Porte" not in section
    assert 'data-payment-tab="tarifas"' in section
    assert 'data-payment-panel="tarifas"' in section
    assert 'data-payment-tab="ruta"' not in section
    assert 'data-tab="operadores-ruta"' in template
    assert 'id="trv2-operator-dashboard-main-list"' in template
    assert 'data-admin-tab="operadores-ruta"' not in admin_section
    assert 'data-admin-panel="operadores-ruta"' not in admin_section
    assert "operator-payments/preview" in frontend
    assert "operator-payments/export.xlsx" in frontend
    assert "trv2CreateOperatorTariffFromDetail" in frontend
    assert "Editar tarifa" in frontend
    assert "Pago por banco (base)" in section
    assert "Pago en efectivo" in section
    assert 'data-operator-tariff-family="gas_lp"' in section
    assert 'data-operator-tariff-family="petroliferos"' in section
    assert "Base configurada" not in section
    assert "Vigencia desde" not in section
    assert 'id="trv2-payment-review-modal"' in template
    assert "trv2UpdateOperatorTripExpense" in frontend
    assert "trv2PrepareSelectedOperatorPayment" in frontend
    assert 'id="trv2-payment-detail-panel"' in template
    assert "Descripción del gasto" in section
    assert "trv2CloseOperatorPaymentDetail" in frontend
    shell = (root / "templates/transporte_v2.html").read_text(encoding="utf-8")
    assert 'data-payment-tab="bases"' in section
    assert 'id="trv2-payroll-bases-table"' in section
    assert "trv2SaveOperatorPayrollBases" in frontend
    assert "trv2OperatorPayrollBase" in frontend
    assert "bases_json" in frontend
    assert "60_operator_payments.js?v=transport-payroll-catalogs-20260729f" in shell
    assert 'id="trv2-payment-history-table"' in section
    assert "operator-payments/history" in frontend
    assert "trv2ExportHistoricalOperatorPayment" in frontend
    payment_tabs = section.split('aria-label="Pago y seguimiento de operadores"', 1)[1].split("</nav>", 1)[0]
    assert 'data-payroll-workspace="pending"' in payment_tabs
    assert 'data-payroll-workspace="history"' in payment_tabs
    assert 'data-payroll-workspace="config"' in payment_tabs
    assert 'id="trv2-payment-history-from"' in section
    assert 'id="trv2-payment-history-to"' in section
    assert 'id="trv2-payment-history-operator"' in section
    assert "Todos los pendientes (últimos 12 meses)" in section
    assert "Pendientes desde" in section
    assert "trv2SetOperatorPaymentView('liquidaciones')" in frontend
    history_source = Path(transporte_v2.__file__).read_text(encoding="utf-8").split(
        'def transporte_v2_operator_payments_history(', 1
    )[1].split('@router.post("/tr-v2/operator-payments/generate")', 1)[0]
    assert '.in_("status"' not in history_source
    assert '== "pago_operador"' in history_source


def test_transport_admin_mobile_shell_and_module_scoped_logout_contract():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    css = (root / "static/css/transporte_v2.css").read_text(encoding="utf-8")
    api = (root / "static/js/transporte_v2/10_api.js").read_text(encoding="utf-8")
    operator = (root / "static/js/transporte_v2/operator_portal.js").read_text(encoding="utf-8")
    timeout = (root / "static/js/session_timeout.js").read_text(encoding="utf-8")

    assert 'class="trv2-topbar-session"' in template
    assert 'class="trv2-topbar-actions"' in template
    assert "@media(max-width:560px)" in css
    assert ".trv2-modal{width:100%;max-height:100dvh;min-height:100dvh" in css
    assert ".trv2-form input,.trv2-form select,.trv2-form textarea{font-size:16px}" in css
    assert "location.href = '/transporte-v2/login-admin?next=/transporte-v2/admin'" in api
    assert "location.href = '/transporte-v2/login-operador?next=/transporte-v2/operador'" in operator
    assert "function moduleLoginTarget()" in timeout
    assert "if (path.startsWith('/transporte-v2'))" in timeout
    assert "async function sessionIsInvalid()" in timeout
    assert "await sessionIsInvalid()" in timeout
    assert "/static/js/session_timeout.js?v=" in (root / "templates/transporte_v2.html").read_text(encoding="utf-8")


def test_catalog_bootstrap_validates_once_and_expands_routes_without_extra_queries(monkeypatch):
    auth_calls = []
    access_calls = []
    catalog_calls = []

    monkeypatch.setattr(transporte_v2, "_auth", lambda authorization: auth_calls.append(authorization) or ("user-1", "token-1"))
    monkeypatch.setattr(
        transporte_v2,
        "_require_profile_if_present",
        lambda uid, token, perfil_id: access_calls.append((uid, token, perfil_id)),
    )

    items = {
        "origenes": [{"id": 10, "nombre": "Terminal", "cp": "98057", "rfc": "AAA010101AAA"}],
        "destinos": [{"id": 20, "nombre": "Cliente", "cp": "98604", "rfc": "BBB010101BBB"}],
        "rutas": [{"id": 30, "origen_id": 10, "destino_id": 20, "distancia_km": 100}],
    }

    def fake_select(token, uid, name, perfil_id, *, expand_routes=True):
        catalog_calls.append((token, uid, name, perfil_id, expand_routes))
        return {"ok": True, "items": items.get(name, []), "read_only": True}

    monkeypatch.setattr(transporte_v2, "_select_catalog", fake_select)

    result = transporte_v2.transporte_v2_catalogos_bootstrap(
        authorization="Bearer token-1",
        perfil_id=7,
    )

    assert auth_calls == ["Bearer token-1"]
    assert access_calls == [("user-1", "token-1", 7)]
    assert {call[2] for call in catalog_calls} == set(transporte_v2.TRV2_BOOTSTRAP_CATALOGS)
    assert all(call[4] is False for call in catalog_calls)
    route = result["catalogs"]["rutas"]["items"][0]
    assert route["origen"] == "Terminal"
    assert route["destino"] == "Cliente"
    assert route["cp_origen"] == "98057"
    assert route["cp_destino"] == "98604"


def test_catalog_frontend_uses_bootstrap_with_individual_fallback():
    source = (Path(__file__).parents[1] / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")

    assert "'/api/tr-v2/catalogos/bootstrap'" in source
    assert "if (bootstrap?.ok && bootstrap.catalogs)" in source
    assert "`/api/tr-v2/catalogos/${name}`" in source


def test_catalogos_no_conservan_buscador_global_que_oculte_registros():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")
    shell = (root / "templates/transporte_v2.html").read_text(encoding="utf-8")

    assert "trv2-catalog-search" not in template
    assert "trv2-catalog-search" not in frontend
    assert "No hay resultados para la búsqueda." not in frontend
    assert "route-operator-default-20261217b" in shell


def test_cartas_ingreso_priorizan_tarifa_de_ruta_aunque_varie_producto_operativo():
    source = (Path(__file__).parents[1] / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")

    assert "const matchedRoute = routeExact || routeText" in source
    assert "const hasRouteText = Boolean" in source
    assert "if (!matchedRoute && Number(item.producto_id || 0)" in source
    assert "if (hasRouteText && !routeText) return null" in source
    assert "if (routeText) score += 220" in source
    assert "else if (routeExact) score += 120" in source


def test_carta_ingreso_historica_permite_tarifa_manual_sin_recrear_ruta():
    root = Path(__file__).parents[1]
    source = (root / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    shell = (root / "templates/transporte_v2.html").read_text(encoding="utf-8")

    assert "trv2OpenServiceDetail(tripId, true, true)" in source
    assert "override_tarifa: tarifa" in source
    assert "Ruta o destino histórico ya no disponible" in source
    assert "${!tariff ?" in source
    assert "transporte_v2.css?v=quarterly-reports-20261019a" in shell


def test_resumen_cartas_ingreso_distingue_estimado_facturado_y_pendiente_pago():
    root = Path(__file__).parents[1]
    source = (root / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")

    assert "estimado por facturar" in source
    assert "Ya facturado:" in source
    assert "Pendiente de pago:" in source
    assert "pendiente_pago_total" in source
    assert "Number(item.saldo ?? item.total ?? 0)" in source


def test_guardar_tarifa_de_ruta_actualiza_duplicados_y_recarga_sin_cache():
    root = Path(__file__).parents[1]
    backend = (root / "routes/transporte_v2.py").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")

    assert '.eq("ruta_id", row["ruta_id"])' in backend
    upsert = backend[backend.index("def _upsert_route_tariff_from_payload"):backend.index("def _resolve_tariff_calculation")]
    resolver = backend[backend.index("def _resolve_tariff_calculation"):backend.index("def _fetch_catalog_row_for_route")]
    assert '.eq("activo", True)' in upsert
    assert '.eq("producto_id", int(producto_id))' not in upsert
    assert '.eq("producto_id", int(producto_id))' not in resolver
    assert '.limit(1)' in resolver
    assert "trv2LoadServiceTariffs({force: true})" in frontend


def test_catalogo_operadores_muestra_vigencia_de_licencias():
    root = Path(__file__).parents[1]
    source = (root / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")

    assert "['Vencidas', 'license_expired']" in source
    assert "['Por vencer', 'license_expiring']" in source
    assert "['Vigentes', 'license_valid']" in source
    assert "function trv2OperatorLicenseStatus" in source
    assert "if (days < 0)" in source
    assert "if (days <= warningDays)" in source
    assert "key === 'license_status'" in source


def test_transporte_client_email_survives_in_metadata_fallback():
    row = _expand_client_contact_metadata({"email_facturacion": "cliente@example.com"})

    assert row["email"] == "cliente@example.com"
    assert row["email_facturacion"] == "cliente@example.com"
    assert row["metadata"]["email_facturacion"] == "cliente@example.com"
    assert _normalize_catalog_row("clientes", {"metadata": row["metadata"]})["email_facturacion"] == "cliente@example.com"


def test_client_legacy_permission_is_not_exposed_as_destination_permission():
    normalized = _normalize_catalog_row("clientes", {
        "nombre": "Cliente",
        "permiso_cre": "LP/LEGACY/CLIENTE",
        "metadata": {"permiso_cre": "LP/LEGACY/METADATA"},
    })

    assert "permiso_cre" not in normalized
    assert "permiso_cre" not in normalized["metadata"]


def test_transportista_petroliferos_permission_covers_gasoline_and_diesel_only():
    payload = _permiso_payload(
        {
            "rfc": "OEMR710420FCA",
            "nombre": "RUTH ORNELAS MUÑOZ",
            "tipo": "Transportista",
            "producto": "Petrolíferos",
            "permiso_cre": "LP/18755/TRA/2016",
        },
        {},
    )
    row = _normalize_permiso_row(
        {
            "rfc": "OEMR710420FCA",
            "nombre": "RUTH",
            "tipo": "Transportista",
            "producto": "Petrolíferos",
            "permiso_cre": "LP/18755/TRA/2016",
            "metadata": payload["metadata"],
        }
    )

    assert row["producto"] == "Petrolíferos"
    assert payload["metadata"]["familias_producto"] == ["petroliferos"]
    assert _permiso_product_family_match(row, "Magna")
    assert _permiso_product_family_match(row, "Premium")
    assert _permiso_product_family_match(row, "Diésel")
    assert not _permiso_product_family_match(row, "Gas LP")


def test_legacy_permission_row_without_family_columns_normalizes():
    row = _normalize_permiso_row(
        {
            "rfc": "OEMR710420FCA",
            "nombre": "RUTH",
            "tipo": "Transportista",
            "producto": "Petrolíferos",
            "permiso_cre": "LP/18755/TRA/2016",
            "metadata": {},
        }
    )

    assert row["familias_producto"] == ["petroliferos"]
    assert row["productos_permitidos"] == ["Magna", "Premium", "Diésel"]


def test_xml_document_analysis_does_not_require_pdf_kilos_variable():
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<cfdi:Comprobante xmlns:cfdi="http://www.sat.gob.mx/cfd/4" xmlns:tfd="http://www.sat.gob.mx/TimbreFiscalDigital" Version="4.0" Serie="FE" Folio="123" Fecha="2026-07-09T10:00:00" TipoDeComprobante="I">
  <cfdi:Emisor Rfc="MME141110IJ9" Nombre="MGC MEXICO"/>
  <cfdi:Receptor Rfc="DGC010101AAA" Nombre="DISTRIBUIDORA DE GAS DEL CANON"/>
  <cfdi:Conceptos>
    <cfdi:Concepto ClaveProdServ="15111510" Cantidad="1000" ClaveUnidad="LTR" Descripcion="GAS LP"/>
  </cfdi:Conceptos>
  <cfdi:Complemento>
    <tfd:TimbreFiscalDigital UUID="11111111-2222-3333-4444-555555555555"/>
  </cfdi:Complemento>
</cfdi:Comprobante>"""

    result = _detect_xml_document(xml)

    assert result["detected"]["uuid"] == "11111111-2222-3333-4444-555555555555"
    assert result["detected"]["peso_kg_detectado_explicito"] is False
    assert result["detected"]["cantidad_litros"] == 1000


def test_pdf_document_analysis_prefers_explicit_kg_label_over_catalog_estimate(monkeypatch):
    text = """
PROPANE SERVICES
REG.FED.DE CONT. PSE170512969
SR.(ES) ALFA GAS
R.F.C. AGA9603186X8
FACTURA FOLIO FE 113458
41,110.17 15111510 GAS L.P LP/20740/COM/2017 LTR L 5.485818 02 225,522.91
04/08/2026
8009655210
Zapotlanejo
PG:3535
KG: 21,300
Folio Fiscal: 1D047DD8-73C6-4A19-8F39-0BC8C250EF99
"""
    monkeypatch.setattr(transporte_v2, "_extract_pdf_text", lambda _content: (text, []))

    result = transporte_v2._detect_pdf_document(b"%PDF")

    assert result["detected"]["cantidad_litros"] == 41110.17
    assert result["detected"]["peso_kg"] == 21300
    assert result["detected"]["kilos"] == 21300
    assert result["detected"]["peso_kg_detectado_explicito"] is True
    assert result["detected"]["peso_kg_estimado"] is False


@pytest.mark.parametrize("weight_line, expected_kg", [
    ("EQUIVALENCIA EN TONELADAS 18.977 DENSIDAD 525.380", 18977),
    ("TONELADAS: 18.610 DENSIDAD: 516.750", 18610),
])
def test_pdf_document_analysis_reads_pemex_fl_layout(monkeypatch, weight_line, expected_kg):
    text = f"""FACTURA NÚMERO: FOLIO FL 123456
R.F.C.: PME380607P35
FECHA Y HORA DE CERTIFICACIÓN:
20.11.2026 01:31:23
CLIENTE
CLIENTE DE PRUEBA
MÉXICO CP 99300
R.F.C. Clave de cliente
AAA010101AAA CC00001
Fecha de documento Lugar de expedición
20.11.2026 01:28:15 11300
TOTAL PRODUCTO 36,120.52 Litros Gas Licuado LP 240,035.90
IVA Tasa 0.160000 38,405.74
( IMPORTE EN LETRA 64 /100 M.N ) 278,441.64
{weight_line}
"""
    monkeypatch.setattr(transporte_v2, "_extract_pdf_text", lambda _: (text, []))
    detected = transporte_v2._detect_document_metadata(b"%PDF", "carga.pdf", "application/pdf")["detected"]
    assert detected["proveedor_nombre"] == "PETROLEOS MEXICANOS"
    assert detected["folio"] == "FL 123456"
    assert detected["fecha_factura"] == "20/11/2026 01:28:15"
    assert detected["fecha_certificacion"] == "20/11/2026 01:31:23"
    assert detected["receptor_nombre"] == "CLIENTE DE PRUEBA"
    assert detected["cp_receptor"] == "99300"
    assert detected["kilos"] == expected_kg
    assert detected["peso_kg_detectado_explicito"] is True
    assert detected["peso_kg_estimado"] is False
    assert (detected["subtotal"], detected["iva"], detected["importe_carga"]) == (240035.90, 38405.74, 278441.64)


def test_pdf_document_analysis_accepts_propane_apache_fop_layout(monkeypatch):
    text = """
PROPANE SERVICES
PSE170512969
Factura
I - Ingreso
Serie Folio
116014
Fecha y hora de emisión
01/10/2026 10:49:46
601 Régimen General de Ley Personas Morales Lugar de expedición: 64060
Información del Cliente Uso del CFDI Información adicional
GAS LUX G01 - Adquisición de mercancias No. de Certificado: 00001000000709900139
R.F.C.: GLU760309457
Domicilio Fiscal Receptor: C.P.99300 Moneda: MXN Tipo de Cambio: 1
Método de Pago: PPD - Pago en parcialidades o diferido
Forma de Pago: 99 - Por definir
Régimen Receptor: 601 - General de Ley Personas Morales
S E C C I Ó N D E C O N C E P T O S D E L C O M P R O B A N T E
Código Descripción Cantidad Clave Unidad Valor Unitario Importe Descuento
LP/20740/COM/2017 GAS LP
Código SAT: 15111510 Unidad: L
Objeto Impuesto: 02 - Sí objeto de impuesto.
40761.51
BaseImp:
LTR
$ 248184.850506 $ + 6.09 IVA $ 248,184.85 16 % $ 0.00 $ 39,709.58
Sub Total + Impuestos Trasladados - Descuento = Total
$ 248,184.85 Base: $248,184.85 IVA 16 % $ 39,709.58 $ 0.00 $ 287,894.43
Folio Fiscal
5cd40dd7-f64d-4a12-a465-af831b0a7b37
"""
    monkeypatch.setattr(transporte_v2, "_extract_pdf_text", lambda _content: (text, []))

    result = transporte_v2._detect_pdf_document(b"%PDF")
    detected = result["detected"]

    assert detected["folio"] == "116014"
    assert detected["fecha_factura"] == "01/10/2026 10:49:46"
    assert detected["cliente_nombre"] == "GAS LUX"
    assert detected["cliente_rfc"] == "GLU760309457"
    assert detected["cantidad_litros"] == 40761.51
    assert detected["subtotal"] == 248184.85
    assert detected["iva"] == 39709.58
    assert detected["total"] == 287894.43
    assert detected["importe_carga"] == 287894.43
    assert detected["permiso"] == "P/20740/COM/2017"
    assert detected["lugar_expedicion"] == "64060"
    assert detected["regimen_emisor"] == "601"
    assert detected["metodo_pago"] == "PPD"
    assert detected["forma_pago"] == "99"
    assert detected["uso_cfdi"] == "G01"


def test_pdf_document_analysis_reads_intersim_hyphenated_customer_rfc(monkeypatch):
    text = """Tel.: (871)-7506131 RFC: INT1206211R2
INTERSIM
Tipo Comp.: IA1161776 FACTURA
2729714/12/2026 16:04:51
Lugar de Expedición Fecha del Documento
FACTURADO A RFC:
GAS LUX
GLU-760309-457
15111510 LT GAS LP $6.653300 $268,873.16 $43,019.71 40412 02
FOLIO REM.: B1194860 DESTINO: PLANTA JEREZ EQUIVALENCIA EN KILOS: 20206.00 DENSIDAD 0.5000
SUBTOTAL: $282,007.06
$45,121.13 IVA 16%:
$327,128.19 TOTAL:
||1.1|84566FCD-8C69-454D-8E1F-841F80C14586|2026-12-14T16:17:58|PPD101129EA3||
"""
    monkeypatch.setattr(transporte_v2, "_extract_pdf_text", lambda _content: (text, []))

    detected = transporte_v2._detect_pdf_document(b"%PDF")["detected"]

    assert detected["proveedor_nombre"] == "INTERSIM"
    assert detected["proveedor_rfc"] == "INT1206211R2"
    assert detected["cliente_nombre"] == "GAS LUX"
    assert detected["cliente_rfc"] == "GLU760309457"
    assert detected["cliente_rfc"] != "PPD101129EA3"
    assert detected["folio"] == "A1161776"
    assert detected["litros"] == 40412
    assert detected["importe_carga"] == 268873.16
    assert detected["subtotal"] == 282007.06
    assert detected["iva"] == 45121.13
    assert detected["total"] == 327128.19
    assert detected["lugar_expedicion"] == "27297"
    assert detected["fecha_factura"] == "14/12/2026 16:04:51"


def test_route_catalog_exposes_default_operator_from_metadata():
    route = _normalize_catalog_row(
        "rutas",
        {
            "id": 7,
            "nombre": "Intersim - Lux",
            "metadata": {"operador_predeterminado_id": 19},
        },
    )

    assert route["operador_predeterminado_id"] == 19


def test_diesel_defaults_to_clave_sat_15101505_for_stamping():
    internal, subproducto, clave_sat = _stamp_internal_product_keys(
        {"descripcion": "DIESEL", "tipo_producto": "Diésel"},
        {},
    )

    assert internal == "PR05"
    assert subproducto == "SP6"
    assert clave_sat == "15101505"


def test_diesel_legacy_15101507_still_maps_to_pr05():
    internal, subproducto, clave_sat = _stamp_internal_product_keys(
        {"clave_producto": "15101507", "descripcion": "DIESEL"},
        {},
    )

    assert internal == "PR05"
    assert subproducto == "SP6"
    assert clave_sat == "15101507"


def test_trailer_catalog_exposes_capacity_at_ninety_percent_for_carta_porte_pdf():
    row = _normalize_catalog_row(
        "remolques",
        {
            "alias": "PG-3329 S",
            "placas": "49UK1B",
            "subtipo_rem": "CTR001",
            "capacidad_litros": 36000,
            "metadata": {"fabricante": "SEMASA", "anio": 2007, "numero_serie": "24947"},
        },
    )
    frontend = Path("static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")
    backend = Path("routes/transporte_v2.py").read_text(encoding="utf-8")

    assert row["capacidad_litros"] == 36000
    assert row["fabricante"] == "SEMASA"
    assert row["anio"] == 2007
    assert row["numero_serie"] == "24947"
    assert "Capacidad del tanque al 90% (litros)" in frontend
    assert "Serie / número de fabricación" in frontend
    assert "['Capacidad 90%', 'capacidad_litros']" in frontend
    assert '"capacidad_litros", "activo", "metadata"' in backend


def test_transport_installations_require_valid_cre_permit():
    assert "permiso_cre" in transporte_v2.CATALOG_CONFIG["origenes"]["required"]
    assert "permiso_cre" in transporte_v2.CATALOG_CONFIG["destinos"]["required"]

    with pytest.raises(HTTPException) as exc:
        _validate_catalog_payload("destinos", {"nombre": "Cliente Norte", "permiso_cre": "x"})

    assert exc.value.status_code == 400
    assert "formato inválido" in str(exc.value.detail)


def test_transport_company_selector_requests_validation_instead_of_direct_activation():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/10_api.js").read_text(encoding="utf-8")
    migration = (root / "migrations/transporte_company_activation_requests_deferred_20260728.sql").read_text(encoding="utf-8")

    assert "Solicitar otra empresa" in template
    assert "GE Control valide RFC, contrato y suscripción" in template
    assert "/api/tr-v2/admin/company-requests" in frontend
    assert "tr_company_activation_requests" in migration
    assert "status text not null default 'pendiente'" in migration


def test_direct_transport_profile_creation_is_blocked_pending_ge_control_validation(monkeypatch):
    from routes import perfiles

    monkeypatch.setattr(perfiles, "_auth", lambda _authorization: ("user-1", "token"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(perfiles.create_perfil(
            perfiles.PerfilPayload(nombre="Empresa nueva", rfc="AAA010101AAA"),
            authorization="Bearer token",
            module="transporte",
        ))

    assert exc.value.status_code == 403
    assert "validación de RFC, contrato y suscripción" in str(exc.value.detail)


def test_transport_subscription_is_visible_from_superadmin_and_retention_is_preserved():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/85_administracion.js").read_text(encoding="utf-8")
    backend = Path(transporte_v2.__file__).read_text(encoding="utf-8")
    revoke_source = backend.split("async def transporte_v2_operator_access_delete(", 1)[1].split(
        '@router.post("/tr-v2/operator/login")', 1
    )[0]

    assert "Plan y suscripción" in template
    assert 'data-admin-panel="suscripcion"' in template
    assert 'id="trv2-onboarding-checklist"' not in template
    assert "/api/tr-v2/admin/subscription-summary" in frontend
    assert '"commercial_superadmin"' in backend
    assert '"pending_reconciliation"' in backend
    assert "timbres_included_monthly" in backend
    assert '"retention_days": 365' in revoke_source
    assert ".delete()" not in revoke_source
    assert '"session_hash": None' in revoke_source


def test_transport_expensive_views_are_search_driven_and_payroll_menu_is_not_duplicated():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    shell = (root / "templates/transporte_v2.html").read_text(encoding="utf-8")
    api_js = (root / "static/js/transporte_v2/10_api.js").read_text(encoding="utf-8")
    payroll_js = (root / "static/js/transporte_v2/60_operator_payments.js").read_text(encoding="utf-8")
    admin_js = (root / "static/js/transporte_v2/85_administracion.js").read_text(encoding="utf-8")

    assert "onclick=\"trv2SearchOperatorPayments()\"" in template
    assert "Presiona Buscar para consultar los pagos realizados." in payroll_js
    assert "trv2LoadOperatorPayments({search: true});" not in payroll_js.split(
        "function trv2SetPayrollWorkspace", 1
    )[1].split("function trv2SetPaymentPeriodView", 1)[0]
    assert "if (TRV2_OPERATOR_PAYMENT_PERIOD_VIEW === 'historial') trv2LoadOperatorPaymentHistory();" not in payroll_js
    assert "trv2LoadOperatorDashboard();" not in api_js.split("function trv2SwitchTab", 1)[1].split(
        "function trv2ValidTab", 1
    )[0]
    assert "setTimeout(() =>" not in admin_js.split("async function trv2LoadOperatorDashboard", 1)[1].split(
        "async function trv2AdminFinalizeTrip", 1
    )[0]
    assert 'data-payment-config-nav hidden style="display:none"' in template
    assert shell.count("/static/js/transporte_v2/10_api.js?v=") == 1
    assert shell.count("/static/js/transporte_v2/85_administracion.js?v=") == 1
    assert shell.count("quarterly-reports-20261019a") == 1
    assert shell.count("/static/js/transporte_v2/70_control_volumetrico.js?v=") == 1
    assert "transport-payroll-catalogs-20260729f" in shell


def test_external_sat_upload_uses_document_type_instead_of_manual_load_unload():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/70_control_volumetrico.js").read_text(encoding="utf-8")
    backend = Path(transporte_v2.__file__).read_text(encoding="utf-8")

    assert 'id="trv2-cv-external-document-type"' not in template
    assert "CFDI de ingreso con complemento Carta Porte" in template
    assert "Subir carga" not in template
    assert "Subir entrega" not in template
    assert "form.append('tipo_documento', TRV2_CV_EXTERNAL_DOCUMENT_TYPE)" in frontend
    assert "const TRV2_CV_EXTERNAL_DOCUMENT_TYPE = 'carta_ingreso'" in frontend
    assert 'for movement_type in ("carga", "descarga")' in backend
    assert '"document_type": document_type' in backend
    assert 'expected_type = "I" if document_type == "carta_ingreso" else "T"' in backend
    assert 'existing_meta.get("document_type") == "carta_ingreso"' in backend


def test_sat_zip_download_does_not_close_or_require_closed_month():
    root = Path(__file__).parents[1]
    template = (root / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    frontend = (root / "static/js/transporte_v2/70_control_volumetrico.js").read_text(encoding="utf-8")
    backend = Path(transporte_v2.__file__).read_text(encoding="utf-8")

    assert "Descargar reporte SAT" in template
    assert 'onclick="trv2GenerateCvReport()">Descargar ZIP</button>' in template
    assert "Descargar JSON" not in template
    assert "Cerrar y descargar ZIP" not in template
    assert "async function trv2DownloadCvZip()" not in frontend
    assert "cerrar-mes" not in frontend
    generate_body = backend.split("def transporte_v2_generar_control_volumetrico", 1)[1]
    assert "Primero cierra el mes" not in generate_body


def test_sat_review_keeps_stamped_income_when_linked_trip_is_outside_ui_cache():
    root = Path(__file__).parents[1]
    frontend = (root / "static/js/transporte_v2/70_control_volumetrico.js").read_text(encoding="utf-8")
    backend = Path(transporte_v2.__file__).read_text(encoding="utf-8")

    movement_builder = frontend.split("function trv2BuildCvMovements", 1)[1].split(
        "function trv2CvMovementPermit", 1
    )[0]
    assert "const linkedTrip =" in movement_builder
    assert "const baseRow = linkedTrip ||" in movement_builder
    assert "if (!baseRow) return null" not in movement_builder
    assert '"fecha_hora_llegada": movements[1].get("fecha_hora_salida")' in backend
    assert '"num_permiso_cne": selected_permiso' in backend
