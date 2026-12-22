from pathlib import Path


SOURCE = (Path(__file__).parents[1] / "static/js/control_facturacion.js").read_text()
TEMPLATE = (Path(__file__).parents[1] / "templates/control_administrativo_facturacion.html").read_text()


def test_publico_general_is_selected_without_persisting_a_catalog_client():
    function = SOURCE.split("async function usePublicClient()", 1)[1].split("function invalidate()", 1)[0]

    assert "rfc:'XAXX010101000'" in function
    assert "codigo_postal:state.config.codigo_postal" in function
    assert "regimen_fiscal:'616'" in function
    assert "uso_cfdi:'S01'" in function
    assert "virtual:true" in function
    assert "api('/clientes'" not in function
    assert "reloadPart('clients')" not in function


def test_virtual_publico_general_is_not_rendered_as_editable_catalog_row():
    function = SOURCE.split("function renderClients()", 1)[1].split("function renderProducts()", 1)[0]

    assert "!c.virtual" in function


def test_new_client_with_existing_rfc_reports_that_it_is_already_saved():
    editor = SOURCE.split("function openClient", 1)[1].split("function openProduct", 1)[0]

    assert "state.clients.find(row=>String(row.rfc||'').trim().toUpperCase()" in editor
    assert "if(existing)throw new Error('Este cliente ya está guardado.')" in editor
    assert "const targetId=id||existing?.id" not in editor


def test_invoice_screen_uses_one_step_automatic_validation_and_stamp():
    assert 'id="stampInvoice"' in TEMPLATE
    assert 'id="validateInvoice"' not in TEMPLATE
    assert 'id="stampDialog"' not in TEMPLATE
    assert "Escribe <b>TIMBRAR</b>" not in TEMPLATE
    assert '<input id="invoiceSerie" type="hidden">' in TEMPLATE
    assert '<input id="invoiceIsr" type="checkbox">' in TEMPLATE
    assert '<input id="invoiceIvaRetention" type="checkbox">' in TEMPLATE

    binding = SOURCE.split("function bind()", 1)[1].split("async function init()", 1)[0]
    assert "$('stampInvoice').onclick=validateInvoice" in binding
    assert "stampConfirm" not in binding


def test_today_table_only_shows_invoices_with_a_sat_uuid():
    render = SOURCE.split("function renderInvoices()", 1)[1].split("function invoiceBalance", 1)[0]

    assert "Boolean(String(row.uuid_sat||'').trim())" in render
    assert "${fiscalPill(row)}" in render
    assert "No hay facturas vigentes hoy." in render


def test_cancelled_and_pending_cancellations_do_not_inflate_summary_totals():
    summary = SOURCE.split("function renderAll()", 1)[1].split("function invoiceParty", 1)[0]

    assert "i.status==='timbrada'" in summary
    assert "cancelStatus" not in summary
    assert "${monthRows.length} factura${monthRows.length===1?'':'s'}" in summary
    assert "${money(sum(monthRows))} facturados" in summary


def test_stamp_button_is_reenabled_for_the_next_invoice():
    invalidate = SOURCE.split("function invalidate()", 1)[1].split("function buildPayload()", 1)[0]
    reset = SOURCE.split("function resetInvoice()", 1)[1].split("function field(", 1)[0]

    assert "button.disabled=false" in invalidate
    assert "button.textContent!=='Timbrando…'" in invalidate
    assert "$('stampInvoice').disabled=false" in reset
    assert "$('stampInvoice').textContent='Timbrar CFDI'" in reset


def test_global_invoice_issue_date_defaults_to_current_mexico_time():
    assert "const mexicoDateTimeLocal=" in SOURCE
    assert "timeZone:'America/Mexico_City'" in SOURCE
    assert "if(!$('globalIssueDate').value)$('globalIssueDate').value=mexicoDateTimeLocal()" in SOURCE
    assert "$('globalIssueDate').value=mexicoDateTimeLocal()" in SOURCE


def test_schedule_editor_is_fully_catalog_driven():
    simplified = SOURCE.rsplit("function scheduleCatalogPayload", 1)[1]

    assert "selectField('dia_mes'" in simplified
    assert "selectField('cliente_id','Cliente'" in simplified
    assert "selectField('producto_id','Producto o servicio'" in simplified
    assert "Precio mensual sin IVA" not in simplified
    assert "Las retenciones se leen del cliente seleccionado" in simplified
    assert "cliente_id:Number(values.cliente_id)" in simplified
    assert "producto_id:Number(values.producto_id)" in simplified

    edit = simplified.split("function openScheduleEditor", 1)[1].split("init();", 1)[0]
    assert "email_destino','Correo de destino'" not in edit
    assert "descripcion_concepto','Descripción dinámica" not in edit
    assert "logo_slot','Logo del PDF'" not in edit
    assert "valor_unitario_override" not in edit
    assert "selectField('cliente_id','Cliente'" in edit
    assert "selectField('producto_id','Producto o servicio'" in edit
    assert "cliente_id:Number(values.cliente_id)" in edit
    assert "producto_id:Number(values.producto_id)" in edit


def test_fiscal_config_starts_as_a_summary_and_opens_only_for_editing():
    disclosure = SOURCE.split("function syncConfigDisclosure()", 1)[1].split("init();", 1)[0]

    assert "Editar configuración" in disclosure
    assert "Serie para próximas facturas" in disclosure
    assert "form.hidden=!editing" in disclosure
    assert "Cerrar sin guardar" in disclosure
    assert "state.config&&state.config!==previous" in disclosure
    assert "syncConfigDisclosure()" in disclosure
    assert "syncConfig任选Disclosure" not in SOURCE
    assert 'src="/static/js/control_facturacion.js?v=' in TEMPLATE


def test_invoice_documents_are_named_with_receiver_period_and_invoice_number():
    naming = SOURCE.split("function documentName", 1)[1].split("function invoicePeriod", 1)[0]

    assert "cfdi.Receptor" in naming
    assert "receiver.Nombre||receiver.Rfc" in naming
    assert "months[Number(period[2])-1]" in naming
    assert "row?.serie||cfdi.Serie,row?.folio||cfdi.Folio" in naming
    assert "function pdfDocumentName" in SOURCE
    assert "cfdi.Emisor" in SOURCE
    assert "`FACTURA_${safe(folio" in SOURCE
    assert "saveDocument(await protectedDocument(`/facturas/${id}/pdf`),pdfDocumentName(row))" in SOURCE
    assert "new File([blob]" not in SOURCE


def test_schedule_product_selector_explains_price_treatment_without_internal_id():
    binder = SOURCE.split("function bindScheduleFiscalPreview", 1)[1].split("function scheduleConceptPreview", 1)[0]

    assert "product.descripcion" in binder
    assert "product.precio_incluye_iva?'IVA incluido':'más IVA'" in binder
    assert "product.id" not in binder


def test_dense_tables_use_numeric_dates_and_compact_layout():
    assert "day:'2-digit',month:'2-digit',year:'numeric'" in SOURCE
    assert 'class="date-compact"' in SOURCE
    assert "calendarDate(row.fecha_vencimiento)" in SOURCE
    assert "compact-tables-20260902" in TEMPLATE


def test_sensitive_actions_use_branded_dialog_instead_of_browser_prompts():
    assert 'id="actionDialog"' in TEMPLATE
    assert "recipient=prompt(" not in SOURCE
    assert "const confirmation=prompt(" not in SOURCE
    assert "'Enviar factura por correo'" in SOURCE
    assert "'Reenviar factura por correo'" in SOURCE
    assert "title:'Ejecutar programación'" in SOURCE


def test_every_document_download_uses_the_authenticated_company_request():
    helper = SOURCE.split("async function protectedDocument", 1)[1].split("function setView", 1)[0]

    assert "credentials:'sameчай-origin'" not in helper
    assert "credentials:'same-origin'" in helper
    assert "headers:authHeaders(false,state.profileId)" in helper
    assert "window.GESessionTimeout?.expire()" in helper
    assert "await protectedDocument(`/facturas/${id}/pdf`)" in SOURCE
    assert "await protectedDocument(`/facturas/${id}/xml`)" in SOURCE


def test_business_action_401_does_not_blindly_destroy_a_valid_session():
    api_helper = SOURCE.split("async function api", 1)[1].split("async function protectedDocument", 1)[0]

    assert "credentials:'same-origin'" in api_helper
    assert "location.replace('/login/control-administrativo" not in api_helper
    assert "response.status===401" in api_helper


def test_schedule_day_options_do_not_repeat_the_same_number():
    select_helper = SOURCE.split("function selectField", 1)[1].split("function enhanceProductEditor", 1)[0]

    assert "String(code)===String(text)?esc(text)" in select_helper


def test_schedule_editor_shows_the_client_specific_final_total_before_stamping():
    schedule_ui = SOURCE.rsplit("function scheduleCatalogPayload", 1)[1].split("function syncConfigDisclosure", 1)[0]

    assert "function scheduleFiscalPreview" in schedule_ui
    assert "client.retencion_isr" in schedule_ui
    assert "client.retencion_iva" in schedule_ui
    assert "Total estimado para" in schedule_ui
    assert "bindScheduleFiscalPreview" in schedule_ui


def test_client_edits_refresh_linked_schedule_taxes_and_schedule_views_use_current_catalogs():
    backend = (Path(__file__).parents[1] / "routes/general_facturacion.py").read_text(encoding="utf-8")
    client_update = backend.split("async def update_general_client", 1)[1].split("@router.delete", 1)[0]
    schedule_list = backend.split("async def listar_programaciones", 1)[1].split("@router.post(\"/programaciones\")", 1)[0]
    preview = backend.split("async def vista_previa_programacion_pdf", 1)[1].split("@router.post(\"/programaciones/{programacion_id}/ejecutar\")", 1)[0]

    assert "_schedule_cfdi_from_catalogs(" in client_update
    assert '"payload_json": cfdi' in client_update
    assert "_schedule_cfdi_from_catalogs(" in schedule_list
    assert 'schedule["payload_json"] = cfdi' in schedule_list
    assert "_schedule_cfdi_from_catalogs(" in preview
    assert 'preview_schedule = {**schedule, "payload_json": current_cfdi}' in preview


def test_products_catalog_has_no_business_specific_cleaning_importer():
    assert "Agregar catálogo de limpieza" not in TEMPLATE
    assert "importCleaningProducts" not in TEMPLATE
    assert "importCleaningProducts" not in SOURCE
    assert "Catálogo de limpieza agregado" not in SOURCE


def test_sat_catalog_fields_are_real_searchable_dropdowns():
    styles = (Path(__file__).parents[1] / "static/css/control_facturacion_actions.css").read_text(encoding="utf-8")

    assert "function satCatalogField" in SOURCE
    assert "function bindSatComboboxes" in SOURCE
    assert 'data-sat-combo="${kind}"' in SOURCE
    assert 'placeholder="Buscar por clave o descripción"' in SOURCE
    assert "state.satProductCatalog" in SOURCE
    assert "state.satUnitCatalog" in SOURCE
    assert "<datalist" not in SOURCE
    assert ".sat-combobox-panel" in styles
    assert ".sat-combobox-option" in styles


def test_manual_invoice_uses_cfdi_cent_rounding_and_allows_period_description():
    calculation = SOURCE.split("function calculateTotals", 1)[1].split("function syncInvoicePaymentForMethod", 1)[0]
    payload = SOURCE.split("function buildPayload", 1)[1].split("async function validateInvoice", 1)[0]

    assert "const roundMoney=" in SOURCE
    discount_calculation = SOURCE.split("function invoiceDiscountAmounts", 1)[1].split("function calculateTotals", 1)[0]
    assert "unitBase=c.includeIva&&rate?price/(1+rate):price" in discount_calculation
    assert "taxableBase=roundMoney(Math.max(0,row.base-calculation.discounts[index]))" in calculation
    assert "row.includesIva&&row.rate&&!calculation.discount" in calculation
    assert "roundMoney(row.gross-row.base):roundMoney(taxableBase*row.rate)" in calculation
    assert "roundMoney(base*isrRate)" in calculation
    assert "roundMoney(base*ivaRetentionRate)" in calculation
    assert 'data-field="description"' in SOURCE
    assert "c.description||p?.descripcion" in payload
    assert "descripcion:description" in payload
    assert "descuento_porcentaje:discountPercentage" in payload
    assert "invoiceDiscountPercent" in SOURCE


def test_facturation_bootstrap_is_single_and_static_javascript_is_revalidated():
    main = (Path(__file__).parents[1] / "main.py").read_text(encoding="utf-8")

    assert SOURCE.count("async function init()") == 1
    assert "globalMonth.addEventListener('change',invalidate)" in SOURCE
    assert "if(stampPayment)" in SOURCE
    assert 'request.url.path.startswith("/static/js/")' in main
    assert 'response.headers["Cache-Control"] = "no-cache, must-revalidate"' in main
    assert 'src="/static/js/control_facturacion.js?v=' in TEMPLATE


def test_successful_stamp_with_email_problem_is_a_warning_not_an_error():
    styles = (Path(__file__).parents[1] / "static/css/control_facturacion_actions.css").read_text(encoding="utf-8")

    assert "status==='warn'?'warn':status?'ok':'bad'" in SOURCE
    assert "delivery.error?'warn':true" in SOURCE
    assert ".message.warn" in styles


def test_global_percentage_discount_is_separate_from_aligned_concept_rows():
    styles = (Path(__file__).parents[1] / "static/css/control_facturacion_actions.css").read_text(encoding="utf-8")

    assert 'id="invoiceDiscountPercent"' in TEMPLATE
    assert 'data-field="discount"' not in SOURCE
    assert ".discount-percent-row" in styles
    summary = TEMPLATE.split('class="card invoice-summary"', 1)[1].split('class="card today-card"', 1)[0]
    concepts = TEMPLATE.split('class="card invoice-step concepts-card"', 1)[1].split('class="invoice-side"', 1)[0]
    assert 'id="invoiceDiscountPercent"' in summary
    assert 'id="invoiceDiscountPercent"' not in concepts
    assert ".concept-row { grid-template-columns:" in styles
    assert "align-items:start" in styles
    assert ".concept-row > .icon-btn { margin-top:29px; }" in styles


def test_visible_invoice_delivery_status_refreshes_without_manual_search():
    refresh = SOURCE.split("function refreshVisibleData()", 1)[1].split("async function init()", 1)[0]
    init = SOURCE.split("async function init()", 1)[1].split("function scheduleCatalogPayload", 1)[0]

    assert "active==='invoices'" in refresh
    assert "reloadPart('invoices')" in refresh
    assert "active==='schedules'" in refresh
    assert "visibilitychange" in init
    assert "window.addEventListener('focus',refreshVisibleData)" in init
    assert "setInterval(refreshVisibleData,15000)" in init



def test_public_invoice_exposes_and_sends_selected_global_month():
    assert '<div id="globalFields" hidden>' in TEMPLATE
    assert '<input id="globalMonth" type="month"' in TEMPLATE
    assert "$('globalFields').hidden=!isPublic" in SOURCE
    assert "$('globalMonth').required=isPublic" in SOURCE
    assert "informacion_global_meses:isGlobal?period[1]:null" in SOURCE
    assert "informacion_global_anio:isGlobal?Number(period[0]):null" in SOURCE
