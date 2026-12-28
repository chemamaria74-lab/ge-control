from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_service_invoice_modules_defer_annotations_for_render_python311():
    for relative_path in (
        "routes/facturas_mod/facturacion_sat_liqs.py",
        "routes/facturas_mod/facturas_servicio_dashboard.py",
    ):
        source = (ROOT / relative_path).read_text(encoding="utf-8")
        assert source.startswith("from __future__ import annotations\n")


def test_service_invoice_request_models_are_explicit():
    create_source = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    dashboard_source = (ROOT / "routes/facturas_mod/facturas_servicio_dashboard.py").read_text(encoding="utf-8")

    assert "FacturaServicioCreate, GenerarCovolRequest" in create_source
    assert "CancelacionViajeRequest as CancelacionFacturaServicioRequest" in dashboard_source


def test_carta_ingreso_persists_canonical_period_and_permit_columns():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")

    assert '"periodo_carta_ingreso": fecha_cfdi[:7]' in backend
    assert '"fecha_carta_ingreso": fecha_cfdi' in backend
    assert '"num_permiso_cne": carta_ingreso_permit' in backend
    assert 'value.get("permiso_cre")' in backend
    assert "and not carta_ingreso_permit" in backend
    assert "no tiene un permiso CRE/CNE transportista válido" in backend
    tolerant = backend.split("def _insert_factura_servicio_tolerant", 1)[1].split(
        "def _service_invoice_payment_defaults", 1
    )[0]
    assert '"num_permiso_cne"' in tolerant
    assert '"fecha_carta_ingreso"' in tolerant
    assert '"periodo_carta_ingreso"' in tolerant


def test_carta_ingreso_insert_fallback_keeps_new_fiscal_fields_in_metadata():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    tolerant = backend.split("def _insert_factura_servicio_tolerant", 1)[1].split(
        "def _service_invoice_payment_defaults", 1
    )[0]

    for field in ("num_permiso_cne", "fecha_carta_ingreso", "periodo_carta_ingreso"):
        assert f'"{field}"' in tolerant
    assert "metadata[key] = fallback.pop(key)" in tolerant
    assert "_fact_serv_is_missing_column_error(exc)" in tolerant
    assert "raise" in tolerant


def test_carta_ingreso_duplicate_check_tolerates_legacy_cancelation_schema():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    endpoint = backend.split("async def crear_factura_servicio", 1)[1].split(
        '@router.post("/tr/sat-sync/manual-xml")', 1
    )[0]

    # Las columnas estatus/cancelacion_* no existen en todos los despliegues.
    # Pedirlas explicitamente hace que PostgREST devuelva 500 antes de llegar
    # al PAC, especialmente al recuperar Cartas Porte historicas.
    assert '.select("id,status,estatus,cancelacion_status,cancelacion_resultado,metadata")' not in endpoint
    assert '.select("viaje_ids,status,estatus,cancelacion_status,cancelacion_resultado,metadata")' not in endpoint
    assert '_FACT_SERV_DUPLICATE_SELECT' in endpoint
    duplicate_select = backend.split("_FACT_SERV_DUPLICATE_SELECT =", 1)[1].split(")", 1)[0]
    assert "cancelacion_status" not in duplicate_select
    assert "cancelacion_resultado" not in duplicate_select
    assert '"id,status,metadata,viaje_ids"' in duplicate_select
    duplicate_block = endpoint.split("try:\n        ya_q", 1)[1].split("settings =", 1)[0]
    assert 'sb.table(_TBL_FACT_SERV).select("*")' not in duplicate_block
    assert "_fact_serv_relation_schema_missing(exc)" in endpoint
    assert "if not _fact_serv_relation_schema_missing(exc):" in endpoint


def test_carta_ingreso_duplicate_check_never_falls_back_on_timeout_or_5xx():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    helper = backend.split("def _fact_serv_relation_schema_missing", 1)[1].split(
        "def _fact_serv_calc_base", 1
    )[0]

    assert "tr_facturas_servicio_cartas" in helper
    assert "pgrst205" in helper
    assert "42p01" in helper
    return_expr = helper.split("return (", 1)[1]
    assert '"timeout"' not in return_expr
    assert '"pgrst500"' not in return_expr


def test_carta_porte_timbradas_keeps_light_trip_enrichment():
    source = (ROOT / "routes/transporte_v2.py").read_text(encoding="utf-8")

    assert "productos_json" in source
    assert "defaults_json" in source
    assert '"origen_nombre": origen_nombre' in source
    assert '"destino_nombre": destino_nombre' in source
    assert '"operador_nombre": operador_nombre' in source
    assert '"vehiculo_alias": vehiculo_alias' in source
    assert '"producto": producto_nombre' in source


def test_carta_ingreso_email_comes_only_from_current_client_catalog():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")

    assert "email: cliente.email_facturacion || cliente.email || ''" in frontend
    assert "meta.email_receptor" not in frontend
    assert "meta.cliente_email" not in frontend
    assert "if (service.email) receptorPreview.email = service.email" in frontend
    assert "${service.email ? `<label class=\"trv2-form-wide\">" in frontend
    assert "const email = String(service.email || '')" in frontend
    assert "Captura un email fiscal/comercial válido antes de timbrar." not in frontend
    assert "email_receptor = _service_invoice_catalog_email(cliente_cfg)" in backend
    assert "if xml_content and email_receptor:" in backend
    assert "cliente_sin_correo" in backend


def test_carta_ingreso_action_layout_keeps_td_as_table_cell():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    styles = (ROOT / "static/css/transporte_v2.css").read_text(encoding="utf-8")

    assert '<td class="trv2-service-actions">' not in frontend
    assert '<td class="trv2-service-action-cell">' in frontend
    assert '<div class="trv2-service-actions">' in frontend
    assert ".trv2-service-action-cell{text-align:center}" in styles


def test_carta_ingreso_view_exposes_carta_porte_relationship_and_date_mode():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    template = (ROOT / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")
    dashboard = (ROOT / "routes/facturas_mod/facturas_servicio_dashboard.py").read_text(encoding="utf-8")

    assert 'value="invoice" selected>Mes de Carta Ingreso' in template
    assert 'value="carta_porte">Mes de Carta Porte' in template
    assert "<th>Fecha CP</th>" not in template
    assert "<th>Carta Porte</th><th>Carta Ingreso</th>" in template
    assert "TRV2_SERVICE_MONTH_MODE === 'carta_porte'" in frontend
    assert "trv2ServiceInvoiceCartaPorteDate(item)" in frontend
    assert 'row.get("viaje_id")' in dashboard
    assert 'row.get("cfdi_relacionados")' in dashboard


def test_carta_ingreso_dashboard_and_sat_report_share_canonical_period():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    dashboard = (ROOT / "routes/facturas_mod/facturas_servicio_dashboard.py").read_text(encoding="utf-8")
    shell = (ROOT / "templates/transporte_v2.html").read_text(encoding="utf-8")

    assert 'q = q.eq("periodo_carta_ingreso", periodo)' in dashboard
    assert 'row.get("fecha_carta_ingreso")' in dashboard
    assert '/api/tr-v2/facturas-servicio?periodo=${encodeURIComponent(TRV2_SERVICE_MONTH)}' in frontend
    assert "trv2ServiceFilterInvoicesByMonth" in frontend
    assert '"viaje_ids_facturados": _active_service_invoice_trip_ids' in dashboard
    assert "trv2WriteServiceBilledTripIds(invoices?.viaje_ids_facturados || [])" in frontend
    assert "carta-ingreso-canonical-period-20260915" in shell


def test_pending_service_invoices_use_server_canonical_relationships():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    dashboard = (ROOT / "routes/facturas_mod/facturas_servicio_dashboard.py").read_text(encoding="utf-8")

    pending = frontend.split("function trv2ServicePendingRows", 1)[1].split(
        "function trv2ServiceFilterPendingRowsForView", 1
    )[0]
    assert "TRV2_SERVICE_BILLED_TRIP_IDS" in pending
    assert "activeInvoices.flatMap" not in pending
    helper = dashboard.split("def _active_service_invoice_trip_ids", 1)[1].split(
        "def _enrich_facturas_servicio_with_trip_data", 1
    )[0]
    assert "_fact_serv_invoice_cancelada(invoice)" in helper
    assert "_factura_servicio_viaje_ids(invoice)" in helper
    assert "_TBL_FACT_SERV_CARTAS" in helper


def test_carta_ingreso_cancellation_persists_canonical_lowercase_status():
    dashboard = (ROOT / "routes/facturas_mod/facturas_servicio_dashboard.py").read_text(encoding="utf-8")
    release = dashboard.split("def _liberar_carta_ingreso_cancelada", 1)[1].split(
        '@router.post("/tr/facturas-servicio/{factura_id}/cancelar")', 1
    )[0]
    cancel_endpoint = dashboard.split(
        '@router.post("/tr/facturas-servicio/{factura_id}/cancelar")', 1
    )[1].split(
        '@router.post("/tr/facturas-servicio/{factura_id}/liberar-cancelada-manual")', 1
    )[0]

    assert 'update_payload = {**update_payload, "status": "cancelada"}' in release
    assert '{"status": "cancelada", "metadata": meta}' in release
    assert '{"status": "Cancelada", "metadata": meta}' not in release
    assert '{"status": "Cancelada"}' not in release
    assert '"status": "cancelada"' in cancel_endpoint


def test_pending_service_invoices_load_all_trips_for_selected_month():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    trips = (ROOT / "static/js/transporte_v2/30_viajes.js").read_text(encoding="utf-8")
    backend = (ROOT / "routes/transporte_v2.py").read_text(encoding="utf-8")

    assert "trv2LoadTrips(TRV2_SERVICE_MONTH)" in frontend
    assert "async function trv2LoadTrips(periodo = '')" in trips
    assert "?periodo=${encodeURIComponent(normalizedPeriod)}" in trips
    list_endpoint = backend.split("async def transporte_v2_listar_viajes", 1)[1].split(
        '@router.post("/tr-v2/viajes")', 1
    )[0]
    assert "periodo: Optional[str]" in list_endpoint
    assert 'query.like("fecha_hora_salida", f"{periodo}%")' in list_endpoint


def test_carta_porte_filters_wait_for_search_button():
    frontend = (ROOT / "static/js/transporte_v2/50_carta_porte.js").read_text(encoding="utf-8")
    template = (ROOT / "templates/transporte_v2/_body.html").read_text(encoding="utf-8")

    assert "async function trv2SearchStampedCartaPorte()" in frontend
    assert "TRV2_CP_STAMPED_SEARCH_APPLIED = TRV2_CP_STAMPED_SEARCH" in frontend
    assert 'onclick="trv2SearchStampedCartaPorte()"' in template
    search_setter = frontend.split("function trv2SetCpStampedSearch", 1)[1].split("}", 1)[0]
    assert "trv2RenderStampedCartaPorteList" not in search_setter


def test_carta_ingreso_pdf_download_preserves_fiscal_filename():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    dashboard = (ROOT / "routes/facturas_mod/facturas_servicio_dashboard.py").read_text(encoding="utf-8")
    fiscal_pdf = (ROOT / "services/fiscal_pdf.py").read_text(encoding="utf-8")

    assert "trv2OpenServiceArtifact(${Number(item.id)}, 'pdf', true)" in frontend
    assert "operational_context = _carta_porte_pdf_operational_context" in dashboard
    assert "operational_context=operational_context" in fiscal_pdf


def test_carta_ingreso_excel_includes_operational_columns():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")

    for header in (
        "Fecha de descarga",
        "Producto",
        "ID CRE",
        "Permiso origen",
        "Permiso destino",
        "Costo del flete",
        "Kilos",
        "Litros",
    ):
        assert header in frontend
    assert "trv2ServiceInvoiceDownloadDate(item)" in frontend
    assert "trv2ServiceInvoiceProduct(item)" in frontend
    assert "trv2ServiceInvoiceTripValues(item, 'id_cre')" in frontend
    assert "vehiculoCatalogo.id_cre" in frontend
    assert "`Cartas Ingreso ${monthName} ${year}.xls`" in frontend
    assert "trv2ServiceInvoiceTripValues(item, 'permiso_origen')" in frontend
    assert "trv2ServiceInvoiceTripValues(item, 'permiso_destino')" in frontend
    assert "trv2ServiceInvoiceFreightCost(item)" in frontend
    assert "'Fecha CP'" not in frontend
    assert "'UUID ingreso'" not in frontend
    assert "trv2ExcelNumber(trv2ServiceInvoiceFreightCost(item), 'currency')" in frontend
    assert "trv2ExcelNumber(item.total, 'currency')" in frontend
    assert "if (fromTrips.length) return fromTrips.join(', ')" in frontend
    carta_porte_helper = frontend.split("function trv2ServiceInvoiceCartaPorte", 1)[1].split("function trv2ServiceInvoiceRouteValue", 1)[0]
    assert "uuid_carta_porte" not in carta_porte_helper


def test_carta_ingreso_folio_sequence_works_without_optional_schema_columns():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    shell = (ROOT / "templates/transporte_v2.html").read_text(encoding="utf-8")

    folio_helper = backend.split("def _next_carta_ingreso_folio", 1)[1].split("@router.get", 1)[0]
    assert '.select("id,metadata")' in folio_helper
    assert 'select("serie_folio,folio_cfdi' not in folio_helper
    assert 'meta.get("folio_solicitado")' in folio_helper
    assert "(max_num + 1) if max_num else (max_row_id + 1)" in folio_helper
    assert "function trv2ServiceInvoiceFiscalFolio" in frontend
    assert "`${folio} · Reg. ${Number(item.id)}`" in frontend
    assert "carta-ingreso-canonical-period-20260915" in shell


def test_carta_ingreso_folio_lookup_does_not_download_historical_xml():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    helper = backend.split("def _next_carta_ingreso_folio", 1)[1].split("@router.get", 1)[0]

    assert '.select("id,metadata")' in helper
    assert "xml_content" not in helper
    assert "fiscal_pdf_info" not in helper


def test_destination_permission_belongs_only_to_installation():
    frontend = (ROOT / "static/js/transporte_v2/80_catalogos.js").read_text(encoding="utf-8")
    backend = (ROOT / "routes/transporte_v2.py").read_text(encoding="utf-8")

    client_form = frontend.split("clientes: [", 1)[1].split("],", 1)[0]
    client_ui = frontend.split("clientes: {", 1)[1].split("},", 1)[0]
    assert "Permiso destino (CRE)" not in client_form
    assert "Con permiso destino" not in client_ui
    assert "data.permiso_cre || cliente?.permiso_cre || ''" not in frontend
    client_config = backend.split('"clientes": {', 1)[1].split('},', 1)[0]
    assert '"permiso_cre"' not in client_config
    assert 'scoped["permiso_cre"] = ""' not in backend


def test_transportista_permission_editor_distinguishes_edit_from_create():
    frontend = (ROOT / "static/js/transporte_v2/85_administracion.js").read_text(encoding="utf-8")

    assert "title.textContent = 'Editar permiso CRE transportista'" in frontend
    assert "title.textContent = 'Nuevo permiso CRE transportista'" in frontend
    assert '>Ya desactivado</button>' in frontend


def test_closed_control_volume_month_does_not_block_carta_ingreso_stamping():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    create_source = backend.split("async def crear_factura_servicio", 1)[1].split(
        "@router.", 1
    )[0]

    assert "tr_covol_month_closures" not in create_source
    assert "El mes ya está cerrado para estas Cartas Porte" not in create_source
    assert "Carta Ingreso fiscal puede emitirse después del cierre" in create_source


def test_supabase_timeout_expires_before_gunicorn_and_returns_retryable_503():
    supabase_config = (ROOT / "supabase_config.py").read_text(encoding="utf-8")
    main = (ROOT / "main.py").read_text(encoding="utf-8")

    assert "read=35.0" in supabase_config
    assert "write=35.0" in supabase_config
    assert "timeout=120" not in supabase_config
    assert "@app.exception_handler(httpx.TimeoutException)" in main
    assert "status_code=503" in main
    assert 'headers={"Retry-After": "5"}' in main
    assert "Recarga el estado de la Carta Ingreso antes de volver a intentar" in main
    assert "class _RetrySafeGetTransport" in supabase_config
    assert "_shared_postgrest_transport = _RetrySafeGetTransport()" in supabase_config
    assert "transport=_shared_postgrest_transport" in supabase_config
    assert "max_connections=40" in supabase_config
    assert "max_keepalive_connections=20" in supabase_config
    assert "transport=_RetrySafeGetTransport()" not in supabase_config
    assert "def shutdown_supabase_transport()" in supabase_config
    assert "shutdown_supabase_transport()" in main
    assert 'request.method == "GET"' in supabase_config
    assert "response.status_code >= 500" in supabase_config
    assert "@app.exception_handler(APIError)" in main
    assert "no se envió el timbrado al PAC" in main


def test_transporte_session_refresh_updates_runtime_token_and_rejects_malformed_url_token():
    state = (ROOT / "static/js/transporte_v2/00_state.js").read_text(encoding="utf-8")
    init = (ROOT / "static/js/transporte_v2/90_init.js").read_text(encoding="utf-8")
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    shell = (ROOT / "templates/transporte_v2.html").read_text(encoding="utf-8")

    assert "ge:token-refreshed" in state
    assert "TRV2_TOKEN = refreshed" in state
    assert "refreshed.split('.').length === 3" in state
    assert "urlToken.split('.').length === 3" in init
    assert "params.delete('token')" in init
    assert "history.replaceState" in init
    assert 'token.count(".") != 2' in backend
    assert "Sesión inválida. Vuelve a iniciar sesión." in backend
    assert "auth-refresh-20261109" in shell


def test_carta_ingreso_validator_has_no_legacy_routes_core_dependency():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    validator = backend.split("def _validar_datos_cfdi_receptor", 1)[1].split("\ndef ", 1)[0]

    assert "from routes.core" not in validator
    assert "RFC receptor inválido para CFDI 4.0" in validator
    assert "Régimen fiscal receptor" in validator


def test_carta_ingreso_hot_path_avoids_redundant_database_roundtrips():
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    folio = backend.split("def _next_carta_ingreso_folio", 1)[1].split("@router.get", 1)[0]
    create = backend.split("async def crear_factura_servicio", 1)[1].split(
        '@router.post("/tr/sat-sync/manual-xml")', 1
    )[0]
    event = backend.split("def _registrar_evento", 1)[1].split("def _base_cartas", 1)[0]

    assert '.limit(50)' in folio
    assert '.limit(1000)' not in folio
    assert '"idempotency_key": idempotency_key' in create
    assert create.index("_fact_serv_issuance_key(") < create.index("timbrar_cfdi(")
    assert 'if merged_metadata == initial_metadata and not email_receptor:' in create
    assert '"event_type": tipo' in event
    assert '"actor_type": actor_tipo' in event
    assert '"actor_tipo": actor_tipo' not in event


def test_carta_ingreso_success_renders_before_background_reconciliation():
    frontend = (ROOT / "static/js/transporte_v2/55_facturas_servicio.js").read_text(encoding="utf-8")
    backend = (ROOT / "routes/facturas_mod/facturacion_sat_liqs.py").read_text(encoding="utf-8")
    confirm = frontend.split("async function trv2ConfirmServiceInvoice", 1)[1].split(
        "async function trv2OmitServiceInvoice", 1
    )[0]

    assert "optimisticInvoice" in confirm
    assert "sync_pending: true" in confirm
    assert "trv2RenderServiceInvoices();" in confirm
    assert "requestAnimationFrame" in confirm
    assert "invoiceOnly: true" in confirm
    assert "!options.invoiceOnly" in frontend
    assert "Actualizando…" in frontend
    assert '"folio": folio_carta_ingreso' in backend
