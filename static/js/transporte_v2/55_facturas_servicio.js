const TRV2_SERVICE_TARIFF_KEY = 'trv2_service_tariffs';
const TRV2_SERVICE_INVOICE_KEY = 'trv2_service_invoices';
let TRV2_SERVICE_TAB = 'pendientes';
let TRV2_SERVICE_TARIFFS = [];
let TRV2_SERVICE_INVOICES = [];
let TRV2_SERVICE_BILLED_TRIP_IDS = new Set();
let TRV2_SERVICE_INVOICE_BUSY = false;
let TRV2_SERVICE_MONTH = trv2ServiceDefaultMonth();
let TRV2_SERVICE_MONTH_MODE = 'invoice';
let TRV2_SERVICE_PRODUCT_FILTER = 'gas_lp';
let TRV2_SERVICE_LOADED = false;
let trv2ServiceLoadedScope = null;
const TRV2_SERVICE_SEARCH = {pendientes: '', facturadas: '', pago: ''};
const TRV2_SERVICE_SEARCHED = {pendientes: false, facturadas: false, pago: false};

function trv2ServiceDefaultMonth() {
  return trv2ServiceMxDate(new Date()).slice(0, 7);
}

let trv2ServiceViewProfile = null;

function trv2SaveServiceView() {
  const profile = TRV2_PERFIL?.id;
  if (!profile) return;
  try {
    sessionStorage.setItem(`trv2_service_view:${profile}`, JSON.stringify({
      period: TRV2_SERVICE_MONTH,
      mode: TRV2_SERVICE_MONTH_MODE,
      tab: TRV2_SERVICE_TAB,
      product: TRV2_SERVICE_PRODUCT_FILTER,
      search: TRV2_SERVICE_SEARCH,
      searched: Object.values(TRV2_SERVICE_SEARCHED).some(Boolean),
    }));
  } catch (_error) {
    // La búsqueda también funciona si el navegador bloquea el almacenamiento.
  }
}

function trv2PrepareServiceInvoiceTab() {
  const profile = TRV2_PERFIL?.id;
  if (!profile) return;
  let resumeSearch = false;
  if (trv2ServiceViewProfile !== profile) {
    trv2ServiceViewProfile = profile;
    let saved;
    try {
      saved = JSON.parse(sessionStorage.getItem(`trv2_service_view:${profile}`));
    } catch (_error) {}
    TRV2_SERVICE_MONTH = saved?.period === '' || /^\d{4}-\d{2}$/.test(saved?.period)
      ? saved.period : trv2ServiceDefaultMonth();
    TRV2_SERVICE_MONTH_MODE = saved?.mode === 'carta_porte' ? 'carta_porte' : 'invoice';
    TRV2_SERVICE_TAB = ['pendientes', 'facturadas', 'pago'].includes(saved?.tab) ? saved.tab : 'pendientes';
    TRV2_SERVICE_PRODUCT_FILTER = saved?.product === 'petroliferos' ? 'petroliferos' : 'gas_lp';
    for (const key of Object.keys(TRV2_SERVICE_SEARCH)) {
      TRV2_SERVICE_SEARCH[key] = typeof saved?.search?.[key] === 'string' ? saved.search[key] : '';
      TRV2_SERVICE_SEARCHED[key] = false;
      const input = document.getElementById(`trv2-service-search-${key}`);
      if (input) input.value = TRV2_SERVICE_SEARCH[key];
    }
    trv2SetServiceInvoiceTab(TRV2_SERVICE_TAB, {save: false});
    resumeSearch = saved?.searched === true;
  }
  const monthInput = document.getElementById('trv2-service-month');
  const monthMode = document.getElementById('trv2-service-month-mode');
  if (monthMode) monthMode.value = TRV2_SERVICE_MONTH ? TRV2_SERVICE_MONTH_MODE : '';
  if (monthInput) {
    monthInput.hidden = !TRV2_SERVICE_MONTH;
    monthInput.value = TRV2_SERVICE_MONTH || trv2ServiceDefaultMonth();
  }
  if (resumeSearch) {
    trv2RenderServiceUnsearched();
    return trv2SearchServiceInvoices(undefined, {restore: true});
  }
  trv2RenderServiceInvoices();
}

function trv2RenderServiceUnsearched() {
  const target = document.getElementById('trv2-service-invoice-kpis');
  if (target) target.innerHTML = `
    <article><span>Pendientes de Facturar</span><strong>0</strong></article>
    <article><span>Facturadas</span><strong>0</strong></article>
    <article><span>Pendientes de pago</span><strong>0</strong></article>
  `;
  const dashboard = document.getElementById('trv2-service-family-dashboard');
  if (dashboard) dashboard.innerHTML = '';
  ['pendientes', 'facturadas', 'pago'].forEach(key => {
    const table = document.getElementById(`trv2-service-table-${key}`);
    if (table) table.hidden = true;
  });
  const results = document.getElementById('trv2-service-results');
  if (results) results.classList.add('trv2-awaiting-search');
}

function trv2ServiceStorageKey(base) {
  return `${base}_${TRV2_PERFIL?.id || 'sin_perfil'}`;
}

function trv2ReadServiceTariffs() {
  return Array.isArray(TRV2_SERVICE_TARIFFS) ? TRV2_SERVICE_TARIFFS : [];
}

function trv2WriteServiceTariffs(items) {
  TRV2_SERVICE_TARIFFS = items || [];
  if (typeof TRV2_CATALOGS !== 'undefined') TRV2_CATALOGS.tarifas = items || [];
}

function trv2ReadServiceInvoices() {
  return Array.isArray(TRV2_SERVICE_INVOICES) ? TRV2_SERVICE_INVOICES : [];
}

function trv2WriteServiceInvoices(items) {
  TRV2_SERVICE_INVOICES = items || [];
}

function trv2WriteServiceBilledTripIds(items) {
  TRV2_SERVICE_BILLED_TRIP_IDS = new Set((items || []).map(Number).filter(Boolean));
}

function trv2ServiceNorm(value) {
  return String(value || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .replace(/\s+/g, ' ')
    .trim().toUpperCase();
}

function trv2ServiceMoney(value) {
  return Number(value || 0).toLocaleString('es-MX', {style: 'currency', currency: 'MXN'});
}

function trv2ServiceNumber(value, decimals = 2) {
  return Number(value || 0).toLocaleString('es-MX', {maximumFractionDigits: decimals});
}

function trv2ServiceMxDate(value) {
  if (!value) return '';
  const raw = String(value || '').trim();
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
  const date = value instanceof Date ? value : new Date(raw);
  if (!Number.isNaN(date.getTime())) {
    return new Intl.DateTimeFormat('en-CA', {
      timeZone: 'America/Mexico_City',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).format(date);
  }
  return raw.slice(0, 10);
}

function trv2ServiceTripMeta(row, key) {
  return (row?.metadata || {})[key] || '';
}

function trv2ServiceSetMonth(value = '') {
  TRV2_SERVICE_MONTH = String(value || '').slice(0, 7);
  const mode = document.getElementById('trv2-service-month-mode');
  if (mode) mode.value = TRV2_SERVICE_MONTH ? TRV2_SERVICE_MONTH_MODE : '';
  Object.keys(TRV2_SERVICE_SEARCHED).forEach(key => { TRV2_SERVICE_SEARCHED[key] = false; });
  trv2RenderServiceUnsearched();
  trv2SaveServiceView();
}

function trv2ServiceSetMonthMode(value = '') {
  const input = document.getElementById('trv2-service-month');
  TRV2_SERVICE_MONTH_MODE = ['invoice', 'carta_porte'].includes(value) ? value : 'invoice';
  if (input) input.hidden = !value;
  TRV2_SERVICE_MONTH = value
    ? (String(input?.value || '').slice(0, 7) || trv2ServiceDefaultMonth())
    : '';
  if (input && value) input.value = TRV2_SERVICE_MONTH;
  Object.keys(TRV2_SERVICE_SEARCHED).forEach(key => { TRV2_SERVICE_SEARCHED[key] = false; });
  trv2RenderServiceUnsearched();
  trv2SaveServiceView();
}

let trv2ServiceSearchInFlight = false;

async function trv2SearchServiceInvoices(tab, {restore = false} = {}) {
  const targetTab = tab || TRV2_SERVICE_TAB;
  if (tab && TRV2_SERVICE_SEARCHED[targetTab]
      && trv2ServiceLoadedScope?.profile === TRV2_PERFIL?.id
      && trv2ServiceLoadedScope?.period === TRV2_SERVICE_MONTH
      && trv2ServiceLoadedScope?.mode === TRV2_SERVICE_MONTH_MODE) {
    trv2SetServiceInvoiceTab(targetTab);
    trv2RenderServiceGeneratedTables();
    return;
  }
  if (trv2ServiceSearchInFlight) return;
  const profile = TRV2_PERFIL?.id;
  const period = TRV2_SERVICE_MONTH;
  const mode = TRV2_SERVICE_MONTH_MODE;
  const button = document.getElementById('trv2-service-period-search');
  const originalLabel = button?.innerHTML;
  trv2ServiceSearchInFlight = true;
  if (button) {
    button.disabled = true;
    button.textContent = 'Buscando…';
  }
  try {
    const loaded = await trv2LoadServiceInvoices({force: !restore, reuseCatalogs: true});
    if (!loaded || profile !== TRV2_PERFIL?.id || period !== TRV2_SERVICE_MONTH || mode !== TRV2_SERVICE_MONTH_MODE) return;
    for (const key of ['pendientes', 'facturadas', 'pago']) {
      TRV2_SERVICE_SEARCHED[key] = true;
      const table = document.getElementById(`trv2-service-table-${key}`);
      if (table) table.hidden = false;
    }
    document.getElementById('trv2-service-results')?.classList.remove('trv2-awaiting-search');
    TRV2_SERVICE_TAB = targetTab;
    trv2RenderServiceInvoices();
  } catch (error) {
    if (profile === TRV2_PERFIL?.id && period === TRV2_SERVICE_MONTH) {
      trv2Toast(trv2MessageText(error?.message || 'No se pudo consultar Cartas Ingreso.'), 'error');
    }
  } finally {
    trv2ServiceSearchInFlight = false;
    if (button) {
      button.disabled = false;
      button.innerHTML = originalLabel;
    }
  }
}

function trv2ServiceRowMonth(row = {}) {
  const service = trv2ServiceTripData(row);
  return trv2ServiceMxDate(service.fecha || row.fecha_timbrado || row.created_at || '').slice(0, 7);
}

function trv2ServiceIsCancelled(row = {}) {
  const meta = row.metadata || {};
  if (row.carta_porte_cancelada === true || meta.carta_porte_cancelada === true) return true;
  const cancelData = meta.cancelacion_carta_porte || row.cancelacion_resultado || {};
  const cancelStatus = String(row.cancelacion_status || cancelData.status || '').toLowerCase();
  const rejected = cancelData.operativa === true || cancelStatus.includes('operativa') || cancelStatus.includes('error') || cancelStatus.includes('rechaz');
  if (rejected) return false;
  const text = [
    row.status, row.estatus, row.carta_porte_status,
    meta.status, meta.estatus, meta.carta_porte_status,
    meta.cancelada_at, meta.cancelacion_carta_porte ? 'cancelada' : '',
  ].join(' ').toLowerCase();
  return text.includes('cancel');
}

function trv2ServiceTripUuid(row = {}) {
  const meta = row.metadata || {};
  return row.uuid_cfdi || meta.uuid_carta_porte || meta.carta_porte_uuid || meta.cfdi_uuid || meta.uuid_cfdi || '';
}

function trv2ServiceIsStamped(row = {}) {
  const uuid = trv2ServiceTripUuid(row);
  const status = String(row.estatus || row.status || trv2ServiceTripMeta(row, 'estatus') || trv2ServiceTripMeta(row, 'status') || '').toLowerCase();
  return Boolean(uuid && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(uuid)) || status.includes('timbr');
}

function trv2ServiceIsOmitted(row = {}) {
  const meta = row.metadata || {};
  const status = String(row.factura_servicio_status || meta.factura_servicio_status || '').toLowerCase();
  return meta.factura_servicio_omitida === true
    || row.factura_servicio_omitida === true
    || status === 'omitida'
    || status === 'no_facturar';
}

function trv2ServiceTripLabel(row, catalogName, metaKey) {
  if (typeof trv2TripRelatedLabel === 'function') return trv2TripRelatedLabel(row, catalogName, metaKey);
  return trv2ServiceTripMeta(row, metaKey);
}

function trv2ServiceCartaPorteNumber(seriesValue = '', folioValue = '') {
  const series = String(seriesValue || '').trim().replace(/-+$/g, '');
  const folio = String(folioValue || '').trim().replace(/^-+/g, '');
  if (!folio) return series && series.toUpperCase() !== 'T' ? series : '';
  if (!series || series.toUpperCase() === folio.toUpperCase()) return folio;
  const normalizedSeries = series.replace(/[^A-Z0-9]/gi, '').toUpperCase();
  const normalizedFolio = folio.replace(/[^A-Z0-9]/gi, '').toUpperCase();
  if (normalizedFolio && normalizedSeries.endsWith(normalizedFolio)) return series;
  return `${series}-${folio}`;
}

function trv2ServiceTripData(row = {}) {
  const ruta = trv2FindCatalog?.('rutas', row.ruta_id) || {};
  const producto = trv2FindCatalog?.('productos', row.producto_id || row.producto_operacion_id) || {};
  const meta = row.metadata || {};
  const rutaMeta = ruta.metadata && typeof ruta.metadata === 'object' ? ruta.metadata : {};
  const cartaMeta = meta.carta_porte && typeof meta.carta_porte === 'object' ? meta.carta_porte : {};
  const origenMeta = meta.origen_instalacion && typeof meta.origen_instalacion === 'object' ? meta.origen_instalacion : {};
  const destinoMeta = meta.destino_instalacion && typeof meta.destino_instalacion === 'object' ? meta.destino_instalacion : {};
  const proveedorId = Number(meta.proveedor_id || meta.proveedor_origen_id || 0) || null;
  const productoId = Number(row.producto_id || row.producto_operacion_id || meta.producto_id || 0) || null;
  const origenId = Number(row.origen_id || meta.origen_id || ruta.origen_id || rutaMeta.origen_id || 0) || null;
  const destinoId = Number(row.destino_id || meta.destino_id || ruta.destino_id || rutaMeta.destino_id || 0) || null;
  const vehiculoId = Number(row.vehiculo_id || meta.vehiculo_id || 0) || null;
  const proveedor = trv2FindCatalog?.('proveedores', proveedorId) || {};
  const origenCatalogo = trv2FindCatalog?.('origenes', origenId) || {};
  const destinoCatalogo = trv2FindCatalog?.('destinos', destinoId) || {};
  const clienteDestinoId = Number(destinoCatalogo.cliente_id || destinoCatalogo.metadata?.cliente_id || 0) || null;
  const clienteId = clienteDestinoId || Number(row.cliente_id || meta.cliente_id || 0) || null;
  const cliente = trv2FindCatalog?.('clientes', clienteId) || {};
  const vehiculoCatalogo = trv2FindCatalog?.('vehiculos', vehiculoId) || {};
  const origen = row.origen || ruta.origen || trv2ServiceTripMeta(row, 'origen') || '';
  const destino = row.destino || ruta.destino || trv2ServiceTripMeta(row, 'destino') || '';
  const productoNombre = producto.descripcion || row.producto_descripcion || trv2ServiceTripMeta(row, 'producto_descripcion') || '';
  const noCartaPorte = trv2ServiceCartaPorteNumber(
    row.serie_carta_porte || row.serie || meta.serie_carta_porte || meta.serie || 'T',
    row.folio_carta_porte || row.folio || meta.folio_carta_porte || meta.folio,
  );
  return {
    id: Number(row.id || 0),
    ruta_id: Number(row.ruta_id || meta.ruta_id || 0) || null,
    proveedor_id: proveedorId,
    proveedor: proveedor.nombre || meta.proveedor_nombre || meta.emisor_nombre || '',
    cliente_id: clienteId,
    producto_id: productoId,
    origen_id: origenId,
    destino_id: destinoId,
    vehiculo_id: vehiculoId,
    fecha: row.fecha_salida || row.fecha_hora_salida || row.created_at || '',
    fecha_descarga: row.fecha_hora_llegada || row.fecha_llegada_estimada || row.fecha_llegada || meta.fecha_hora_llegada || meta.fecha_llegada_estimada || meta.fecha_llegada || '',
    cliente: cliente.nombre || (clienteDestinoId ? destinoCatalogo.cliente_nombre : row.cliente_nombre || trv2ServiceTripMeta(row, 'cliente_nombre')) || '',
    rfc: cliente.rfc || (clienteDestinoId ? '' : trv2ServiceTripMeta(row, 'cliente_rfc')) || '',
    // El catálogo de clientes es la única fuente vigente del correo. No revivir
    // correos históricos guardados en el viaje después de borrarlos del catálogo.
    email: cliente.email_facturacion || cliente.email || '',
    origen,
    destino,
    distancia_km: Number(row.distancia_km || ruta.distancia_km || meta.distancia_km || 0),
    producto: productoNombre,
    litros: Number(row.volumen_litros || row.volumen_total_litros || 0),
    kilos: Number(row.peso_kg || 0),
    chofer: trv2ServiceTripLabel(row, 'operadores', 'operador_nombre') || '',
    vehiculo: trv2ServiceTripLabel(row, 'vehiculos', 'vehiculo_alias') || '',
    unidad_id: vehiculoCatalogo.numero_economico || vehiculoCatalogo.alias || meta.unidad_id || meta.numero_economico || meta.vehiculo_numero_economico || meta.vehiculo_alias || (vehiculoId ? String(vehiculoId) : ''),
    id_cre: vehiculoCatalogo.id_cre || meta.id_cre || meta.id_cre_vehiculo || '',
    permiso_origen: meta.permiso_origen || meta.origen_permiso || meta.permiso_cre_origen || meta.origen_permiso_cre || meta.proveedor_permiso || cartaMeta.permiso_origen || origenMeta.permiso_cre || origenMeta.permiso || origenCatalogo.permiso_cre || origenCatalogo.permiso || proveedor.permiso_cre || proveedor.permiso || ruta.permiso_origen || rutaMeta.permiso_origen || ruta.permiso_cre || rutaMeta.permiso_cre || '',
    permiso_destino: destinoCatalogo.permiso_cre || destinoCatalogo.permiso || destinoMeta.permiso_cre || destinoMeta.permiso || ruta.permiso_destino || rutaMeta.permiso_destino || rutaMeta.permiso_cre_destino || '',
    uuid_carta_porte: trv2ServiceTripUuid(row),
    no_carta_porte: noCartaPorte,
  };
}

function trv2ServiceProductFamily(service = {}) {
  const product = trv2FindCatalog?.('productos', service.producto_id) || {};
  const text = trv2ServiceNorm([
    service.producto,
    product.descripcion,
    product.nombre,
    product.tipo_producto,
    product.clave_producto,
    product.clave_subproducto,
  ].filter(Boolean).join(' '));
  if (text.includes('GAS L') || text.includes('GAS LP') || text.includes('GAS LICUADO') || text.includes('15111510')) return 'gas_lp';
  if (text.includes('MAGNA') || text.includes('PREMIUM') || text.includes('DIESEL') || text.includes('DIÉSEL') || text.includes('GASOLINA') || text.includes('151015')) return 'petroliferos';
  return '';
}

function trv2ServiceFamilyLabel(value = '') {
  return value === 'petroliferos' ? 'Petrolíferos' : 'Gas LP';
}

function trv2ServiceInvoiceFamily(item = {}) {
  const meta = item.metadata || {};
  const explicitFamily = trv2ServiceNorm([
    item.producto_familia,
    item.familia_producto,
    meta.producto_familia,
    meta.familia_producto,
  ].filter(Boolean).join(' '));
  if (explicitFamily.includes('GAS_LP') || explicitFamily.includes('GAS LP')) return 'gas_lp';
  if (explicitFamily.includes('PETROL')) return 'petroliferos';
  const text = [
    item.producto,
    item.producto_nombre,
    item.producto_descripcion,
    item.descripcion,
    item.concepto,
    meta.producto,
    meta.producto_nombre,
    meta.producto_descripcion,
    meta.mercancia_descripcion,
    meta.bienes_transp,
    meta.tipo_producto,
    Array.isArray(item.conceptos) ? JSON.stringify(item.conceptos) : '',
    Array.isArray(meta.conceptos) ? JSON.stringify(meta.conceptos) : '',
  ].filter(Boolean).join(' ');
  return trv2ServiceProductFamily({producto: text, producto_id: item.producto_id || meta.producto_id});
}

function trv2ServiceFamilyStats(rows = [], invoices = []) {
  const tariffs = trv2ReadServiceTariffs();
  const stats = {
    gas_lp: {pendientes: 0, pendiente_total: 0, litros: 0, kilos: 0, facturadas: 0, facturado_total: 0, pendientes_pago: 0, pendiente_pago_total: 0},
    petroliferos: {pendientes: 0, pendiente_total: 0, litros: 0, kilos: 0, facturadas: 0, facturado_total: 0, pendientes_pago: 0, pendiente_pago_total: 0},
  };
  rows.forEach(row => {
    const service = trv2ServiceTripData(row);
    const family = trv2ServiceProductFamily(service);
    if (!stats[family]) return;
    const tariff = trv2ServiceTariffForRow(row, tariffs);
    const calc = trv2ServiceCalc(tariff?.tarifa || 0, service, tariff);
    stats[family].pendientes += 1;
    stats[family].pendiente_total += Number(calc.total || 0);
    stats[family].litros += Number(service.litros || 0);
    stats[family].kilos += Number(service.kilos || 0);
  });
  invoices.filter(item => !trv2ServiceInvoiceIsCancelled(item)).forEach(item => {
    const family = trv2ServiceInvoiceFamily(item);
    if (!stats[family]) return;
    stats[family].facturadas += 1;
    stats[family].facturado_total += Number(item.total || 0);
    if (trv2ServicePaymentStatus(item) !== 'pagada') {
      stats[family].pendientes_pago += 1;
      stats[family].pendiente_pago_total += Number(item.saldo ?? item.total ?? 0);
    }
  });
  return stats;
}

function trv2RenderServiceFamilyDashboard() {
  const target = document.getElementById('trv2-service-family-dashboard');
  if (!target) return;
  const stats = trv2ServiceFamilyStats(
    trv2ServicePendingRows(),
    trv2ServiceFilterInvoicesByMonth(trv2ReadServiceInvoices()),
  );
  target.innerHTML = ['gas_lp', 'petroliferos'].map(family => {
    const item = stats[family] || {};
    return `
      <button class="trv2-service-family-card ${TRV2_SERVICE_PRODUCT_FILTER === family ? 'active' : ''}" type="button" onclick="trv2SetServiceProductFilter('${family}')">
        <span>${trv2Esc(trv2ServiceFamilyLabel(family))}</span>
        <strong>${trv2ServiceMoney(item.pendiente_total || 0)} <b>estimado por facturar</b></strong>
        <em>${Number(item.pendientes || 0)} viajes pendientes · ${trv2ServiceNumber(item.litros || 0)} L</em>
        <small>Ya facturado: ${Number(item.facturadas || 0)} · ${trv2ServiceMoney(item.facturado_total || 0)}</small>
        <small>Pendiente de pago: ${Number(item.pendientes_pago || 0)} · ${trv2ServiceMoney(item.pendiente_pago_total || 0)}</small>
      </button>
    `;
  }).join('');
}

function trv2ServiceFilterRowsByProduct(rows = []) {
  if (!TRV2_SERVICE_PRODUCT_FILTER) return rows;
  return rows.filter(row => trv2ServiceProductFamily(trv2ServiceTripData(row)) === TRV2_SERVICE_PRODUCT_FILTER);
}

function trv2ServiceFilterInvoicesByProduct(invoices = []) {
  if (!TRV2_SERVICE_PRODUCT_FILTER) return invoices;
  return invoices.filter(item => trv2ServiceInvoiceFamily(item) === TRV2_SERVICE_PRODUCT_FILTER);
}

function trv2SetServiceProductFilter(value = 'gas_lp') {
  TRV2_SERVICE_PRODUCT_FILTER = value || 'gas_lp';
  trv2SaveServiceView();
  trv2RenderServicePendingTable();
  trv2RenderServiceGeneratedTables();
  trv2RenderServiceFamilyDashboard();
}

function trv2SetServiceSearch(tab = TRV2_SERVICE_TAB, value = '') {
  const key = ['pendientes', 'facturadas', 'pago'].includes(tab) ? tab : TRV2_SERVICE_TAB;
  TRV2_SERVICE_SEARCH[key] = String(value || '');
  trv2SaveServiceView();
  if (key === 'pendientes') trv2RenderServicePendingTable();
  else trv2RenderServiceGeneratedTables();
}

function trv2ServiceActiveSearch(tab = TRV2_SERVICE_TAB) {
  return trv2ServiceNorm(TRV2_SERVICE_SEARCH[tab] || '');
}

function trv2ServiceMatchSearch(values = [], tab = TRV2_SERVICE_TAB) {
  const query = trv2ServiceActiveSearch(tab);
  if (!query) return true;
  return trv2ServiceNorm(values.filter(Boolean).join(' ')).includes(query);
}

function trv2ServiceInvoiceMonth(item = {}) {
  return trv2ServiceMxDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || item.fecha_timbrado || '').slice(0, 7);
}

function trv2ServiceInvoiceCartaPorteDates(item = {}) {
  const meta = item.metadata || {};
  const fromTrips = trv2ServiceInvoiceTripData(item).map(service => service.fecha).filter(Boolean);
  const fallback = meta.fecha_carta_porte || meta.fecha_salida || item.fecha_carta_porte;
  return [...new Set([...fromTrips, ...(item.fechas_cartas_porte || []), fallback].filter(Boolean))];
}

function trv2ServiceInvoiceCartaPorteDate(item = {}) {
  return trv2ServiceInvoiceCartaPorteDates(item)
    .map(value => trv2ServiceMxDate(value))
    .filter(Boolean)
    .join(', ');
}

function trv2ServiceInvoiceTrips(item = {}) {
  const ids = Array.isArray(item.viaje_ids) ? item.viaje_ids : [item.viaje_id];
  return ids
    .map(id => (TRV2_TRIPS || []).find(row => Number(row.id) === Number(id)))
    .filter(Boolean);
}

function trv2ServiceInvoiceTripData(item = {}) {
  return trv2ServiceInvoiceTrips(item).map(row => trv2ServiceTripData(row));
}

function trv2ServiceInvoiceTripValues(item = {}, key = '') {
  return [...new Set(trv2ServiceInvoiceTripData(item).map(service => service[key]).filter(Boolean))].join(', ');
}

function trv2ServiceInvoiceProduct(item = {}) {
  const fromTrips = trv2ServiceInvoiceTripValues(item, 'producto');
  if (fromTrips) return fromTrips;
  const meta = item.metadata || {};
  return [...new Set([
    item.producto,
    item.producto_nombre,
    item.producto_descripcion,
    meta.producto,
    meta.producto_nombre,
    meta.producto_descripcion,
    meta.mercancia_descripcion,
  ].filter(Boolean).map(value => String(value).trim()).filter(Boolean))].join(', ');
}

function trv2ServiceInvoiceDownloadDate(item = {}) {
  return [...new Set(trv2ServiceInvoiceTripData(item)
    .map(service => service.fecha_descarga)
    .filter(Boolean)
    .map(value => typeof trv2DisplayDate === 'function'
      ? trv2DisplayDate(value, {withTime: true})
      : trv2ServiceMxDate(value)))]
    .join(', ');
}

function trv2ServiceInvoiceFreightCost(item = {}) {
  const meta = item.metadata || {};
  const calc = item.calculo_json && typeof item.calculo_json === 'object' ? item.calculo_json : {};
  const metaCalc = meta.calculo_servicio && typeof meta.calculo_servicio === 'object' ? meta.calculo_servicio : {};
  return Number(item.subtotal ?? meta.subtotal ?? calc.subtotal ?? metaCalc.subtotal ?? 0);
}

function trv2ServiceInvoiceFiscalFolio(item = {}) {
  const meta = item.metadata || {};
  const explicit = item.serie_folio || item.folio_cfdi || meta.serie_folio || meta.folio_cfdi || item.folio || item.folio_factura || item.numero_factura || item.no_factura;
  if (explicit) return explicit;
  return item.id ? `CI-${Number(item.id)}` : 'CI';
}

function trv2ServiceInvoiceFolio(item = {}) {
  const folio = trv2ServiceInvoiceFiscalFolio(item);
  const duplicates = trv2ReadServiceInvoices().filter(row =>
    trv2ServiceInvoiceFiscalFolio(row) === folio
    && !trv2ServiceInvoiceIsCancelled(row)
  );
  // El XML timbrado no se renombra; el registro distingue operativamente los
  // folios fiscales que quedaron repetidos por el error legacy.
  return duplicates.length > 1 && item.id ? `${folio} · Reg. ${Number(item.id)}` : folio;
}

function trv2ServiceInvoiceDriver(item = {}) {
  if (String(item.chofer_xml || '').trim()) return String(item.chofer_xml).trim();
  return [...new Set(trv2ServiceInvoiceTripData(item).map(service => service.chofer).filter(Boolean))].join(', ');
}

function trv2ServiceInvoiceCartaPorte(item = {}) {
  const fromTrips = [...new Set(trv2ServiceInvoiceTripData(item).map(service => service.no_carta_porte).filter(Boolean))];
  if (fromTrips.length) return fromTrips.join(', ');
  const meta = item.metadata || {};
  if (meta.no_carta_porte) return String(meta.no_carta_porte);
  return trv2ServiceCartaPorteNumber(
    meta.serie_carta_porte || meta.serie || '',
    meta.folio_carta_porte || meta.folio || '',
  );
}

function trv2ServiceInvoiceRouteValue(item = {}, key = 'origen') {
  const meta = item.metadata || {};
  const direct = item[key] || meta[key] || meta[`nombre_${key}`];
  if (direct) return direct;
  return [...new Set(trv2ServiceInvoiceTripData(item).map(service => service[key]).filter(Boolean))].join(', ');
}

function trv2ServiceInvoiceQuantity(item = {}, key = 'litros') {
  const meta = item.metadata || {};
  const direct = Number(item[key] ?? meta[key] ?? 0);
  if (direct) return direct;
  return trv2ServiceInvoiceTripData(item).reduce((sum, service) => sum + Number(service[key] || 0), 0);
}

function trv2ServicePaymentStatus(item = {}) {
  const meta = item.metadata || {};
  const status = trv2ServiceNorm(item.estatus || meta.payment_status || meta.estatus_pago || '');
  if (status.includes('PAGAD')) return 'pagada';
  return 'pendiente_pago';
}

function trv2ServicePaymentLabel(item = {}) {
  return trv2ServicePaymentStatus(item) === 'pagada' ? 'Pagada' : 'Pendiente de pago';
}

function trv2ServicePaymentIcon(item = {}) {
  const paid = trv2ServicePaymentStatus(item) === 'pagada';
  return `<span class="trv2-service-pay-icon ${paid ? 'paid' : 'pending'}" title="${trv2Esc(trv2ServicePaymentLabel(item))}" aria-label="${trv2Esc(trv2ServicePaymentLabel(item))}"><i class="fa-solid ${paid ? 'fa-check' : 'fa-clock'}"></i></span>`;
}

function trv2ServiceInvoiceIsCancelled(item = {}) {
  const meta = item.metadata || {};
  const cancelData = meta.cancelacion_resultado || item.cancelacion_resultado || {};
  return [
    item.status,
    item.estatus,
    item.cancelacion_status,
    meta.status,
    meta.estatus,
    meta.cancelacion_status,
    meta.canceled_at ? 'cancelada' : '',
    cancelData.status,
    cancelData.manual ? 'cancelada' : '',
  ].join(' ').toLowerCase().includes('cancel');
}

function trv2ServiceFilterInvoicesByMonth(invoices = []) {
  if (!TRV2_SERVICE_MONTH) return invoices;
  if (TRV2_SERVICE_MONTH_MODE === 'carta_porte') {
    return invoices.filter(item => trv2ServiceInvoiceCartaPorteDates(item)
      .some(value => trv2ServiceMxDate(value).slice(0, 7) === TRV2_SERVICE_MONTH));
  }
  return invoices.filter(item => trv2ServiceInvoiceMonth(item) === TRV2_SERVICE_MONTH);
}

function trv2RenderServiceProductFilterTarget(targetId, counts = {gas_lp: 0, petroliferos: 0}, label = 'Cartas Ingreso por producto') {
  const target = document.getElementById(targetId);
  if (!target) return;
  if (!TRV2_SERVICE_PRODUCT_FILTER || !['gas_lp', 'petroliferos'].includes(TRV2_SERVICE_PRODUCT_FILTER)) {
    TRV2_SERVICE_PRODUCT_FILTER = 'gas_lp';
  }
  target.innerHTML = `
    <div class="trv2-inline-tabs" role="tablist" aria-label="${trv2Esc(label)}">
      <button class="trv2-subtab ${TRV2_SERVICE_PRODUCT_FILTER === 'gas_lp' ? 'active' : ''}" type="button" onclick="trv2SetServiceProductFilter('gas_lp')">
        Gas LP <span>${Number(counts.gas_lp || 0)}</span>
      </button>
      <button class="trv2-subtab ${TRV2_SERVICE_PRODUCT_FILTER === 'petroliferos' ? 'active' : ''}" type="button" onclick="trv2SetServiceProductFilter('petroliferos')">
        Petrolíferos <span>${Number(counts.petroliferos || 0)}</span>
      </button>
    </div>
  `;
}

function trv2RenderServiceProductFilter(rows = []) {
  const pendingCounts = rows.reduce((acc, row) => {
    const family = trv2ServiceProductFamily(trv2ServiceTripData(row));
    if (family) acc[family] = (acc[family] || 0) + 1;
    return acc;
  }, {gas_lp: 0, petroliferos: 0});
  const invoices = trv2ServiceFilterInvoicesByMonth(trv2ReadServiceInvoices().filter(item => !trv2ServiceInvoiceIsCancelled(item)));
  const invoiceCounts = invoices.reduce((acc, item) => {
    const family = trv2ServiceInvoiceFamily(item);
    if (family) acc[family] = (acc[family] || 0) + 1;
    return acc;
  }, {gas_lp: 0, petroliferos: 0});
  const paymentCounts = invoices.filter(item => trv2ServicePaymentStatus(item) !== 'pagada').reduce((acc, item) => {
    const family = trv2ServiceInvoiceFamily(item);
    if (family) acc[family] = (acc[family] || 0) + 1;
    return acc;
  }, {gas_lp: 0, petroliferos: 0});
  trv2RenderServiceProductFilterTarget('trv2-service-product-filter', pendingCounts, 'Cartas Ingreso pendientes por producto');
  trv2RenderServiceProductFilterTarget('trv2-service-invoiced-product-filter', invoiceCounts, 'Cartas Ingreso generadas por producto');
  trv2RenderServiceProductFilterTarget('trv2-service-payment-product-filter', paymentCounts, 'Pendientes de pago por producto');
}

function trv2ServiceExcelScope(tab = TRV2_SERVICE_TAB) {
  const product = TRV2_SERVICE_PRODUCT_FILTER || 'gas_lp';
  const period = TRV2_SERVICE_MONTH || 'todos_los_meses';
  if (tab === 'facturadas') {
    const [year, month] = period.split('-');
    const monthNames = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre'];
    const monthName = monthNames[Number(month) - 1];
    return monthName && year
      ? `Cartas Ingreso ${monthName} ${year}.xls`
      : 'Cartas Ingreso.xls';
  }
  return `cartas_ingreso_${tab}_${product}_${period}.xls`;
}

function trv2ExportServiceExcel(tab = TRV2_SERVICE_TAB) {
  if (typeof trv2DownloadExcelTable !== 'function') {
    trv2Toast('Exportador Excel no disponible. Recarga la página e intenta de nuevo.', 'error');
    return;
  }
  const targetTab = tab || TRV2_SERVICE_TAB || 'pendientes';
  if (targetTab === 'pendientes') {
    const tariffs = trv2ReadServiceTariffs();
    const rows = trv2ServiceFilterPendingRowsForView().map(row => {
      const service = trv2ServiceTripData(row);
      const tariff = trv2ServiceTariffForRow(row, tariffs);
      const calc = trv2ServiceCalc(tariff?.tarifa || 0, service, tariff);
      return [
        trv2ServiceMxDate(service.fecha || ''),
        service.no_carta_porte,
        service.origen,
        service.destino,
        service.producto,
        Number(service.litros || 0),
        Number(service.kilos || 0),
        service.chofer,
        trv2ServiceVehicleShort(service.vehiculo),
        service.uuid_carta_porte,
        Number(tariff?.tarifa || 0),
        calc.base_calculo,
        Number(calc.subtotal || 0),
        Number(calc.iva || 0),
        Number(calc.retencion || 0),
        Number(calc.total || 0),
      ];
    });
    trv2DownloadExcelTable(trv2ServiceExcelScope('pendientes'), ['Fecha', 'No.', 'Origen', 'Destino', 'Producto', 'Litros', 'Kilos', 'Chofer', 'Vehiculo', 'UUID', 'Tarifa', 'Base', 'Subtotal', 'IVA', 'Retencion', 'Total'], rows);
    return;
  }
  const invoices = trv2ServiceFilterInvoicesForView(targetTab);
  if (targetTab === 'pago') {
    const rows = invoices.map(item => [
      item.nombre_receptor || item.cliente || item.rfc_receptor || '',
      trv2ServiceInvoiceFolio(item),
      trv2ServiceMxDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || ''),
      Number(item.total || 0),
      Number(item.saldo ?? item.total ?? 0),
      trv2ServicePaymentLabel(item),
      item.uuid_sat || item.uuid_cfdi || '',
    ]);
    trv2DownloadExcelTable(trv2ServiceExcelScope('pendientes_pago'), ['Cliente', 'Factura', 'Fecha', 'Total', 'Saldo', 'Estatus', 'UUID CFDI'], rows);
    return;
  }
  const rows = invoices.map(item => [
    trv2DisplayDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || ''),
    trv2ServiceInvoiceDownloadDate(item),
    trv2ServiceInvoiceRouteValue(item, 'origen'),
    trv2ServiceInvoiceTripValues(item, 'permiso_origen'),
    trv2ServiceInvoiceRouteValue(item, 'destino'),
    trv2ServiceInvoiceTripValues(item, 'permiso_destino'),
    trv2ServiceInvoiceProduct(item),
    trv2ExcelNumber(trv2ServiceInvoiceQuantity(item, 'litros'), 'decimal'),
    trv2ExcelNumber(trv2ServiceInvoiceQuantity(item, 'kilos'), 'decimal'),
    trv2ServiceInvoiceDriver(item),
    trv2ServiceInvoiceTripValues(item, 'id_cre'),
    trv2ServiceInvoiceCartaPorte(item),
    trv2ServiceInvoiceFolio(item),
    trv2ExcelNumber(trv2ServiceInvoiceFreightCost(item), 'currency'),
    trv2ExcelNumber(item.total, 'currency'),
    trv2ServicePaymentLabel(item),
  ]);
  trv2DownloadExcelTable(trv2ServiceExcelScope('facturadas'), ['Fecha ingreso', 'Fecha de descarga', 'Origen', 'Permiso origen', 'Destino', 'Permiso destino', 'Producto', 'Litros', 'Kilos', 'Chofer', 'ID CRE', 'Carta Porte', 'Carta Ingreso', 'Costo del flete', 'Total', 'Pago'], rows);
}

function trv2ServiceVehicleShort(value = '') {
  const text = String(value || '').trim();
  if (!text) return '';
  return text.split('·')[0].split(' - ')[0].replace(/\s*T\s*$/i, '').trim();
}

function trv2ServiceShortUuid(value = '') {
  const text = String(value || '').trim();
  if (!text) return '';
  return text.length > 18 ? `${text.slice(0, 8)}-${text.slice(9, 13)}...` : text;
}

function trv2ServiceTextMatch(a = '', b = '') {
  const left = trv2ServiceNorm(a);
  const right = trv2ServiceNorm(b);
  if (!left || !right) return false;
  return left === right || left.includes(right) || right.includes(left);
}

function trv2FindServiceTariffMatch(service, tariffs = trv2ReadServiceTariffs()) {
  const normProduct = trv2ServiceNorm(service.producto);
  const candidates = (tariffs || []).map(item => {
    const routeExact = Number(item.ruta_id || 0) && Number(item.ruta_id || 0) === Number(service.ruta_id || 0);
    const productExact = Number(item.producto_id || 0) && Number(item.producto_id || 0) === Number(service.producto_id || 0);
    const productName = trv2ServiceNorm(item.producto || item.producto_nombre);
    const productText = productName && (productName === normProduct || normProduct.includes(productName) || productName.includes(normProduct));
    const providerExact = Number(item.proveedor_id || 0) && Number(item.proveedor_id || 0) === Number(service.proveedor_id || 0);
    const providerText = trv2ServiceTextMatch(item.proveedor || item.origen, service.proveedor || service.origen);
    const clientExact = Number(item.cliente_id || 0) && Number(item.cliente_id || 0) === Number(service.cliente_id || 0);
    const clientText = trv2ServiceTextMatch(item.cliente, service.cliente);
    const originText = trv2ServiceTextMatch(item.origen, service.origen);
    const destinationText = trv2ServiceTextMatch(item.destino, service.destino);
    const hasRouteText = Boolean(trv2ServiceNorm(item.origen) || trv2ServiceNorm(item.destino));
    const routeText = hasRouteText
      && (originText || !trv2ServiceNorm(item.origen))
      && (destinationText || !trv2ServiceNorm(item.destino));
    // El ID guardado en un viaje puede quedar desfasado. Si el catálogo sí
    // identifica origen/destino, esos textos mandan y nunca se sustituyen por
    // el nombre general del cliente (un cliente puede tener varias plantas).
    if (hasRouteText && !routeText) return null;
    if (Number(item.ruta_id || 0) && !routeExact && !routeText) return null;
    // El flete se configura por ruta. En Petrolíferos el producto operativo
    // puede diferir del producto usado para clasificar la ruta sin cambiarla.
    const matchedRoute = routeExact || routeText;
    if (!matchedRoute && Number(item.producto_id || 0) && !productExact && !productText) return null;
    if (!matchedRoute && !Number(item.producto_id || 0) && productName && !productText) return null;
    if (Number(item.proveedor_id || 0) && !providerExact && !providerText && !originText) return null;
    if (!Number(item.proveedor_id || 0) && trv2ServiceNorm(item.proveedor || item.origen) && !providerText && !originText) return null;
    if (Number(item.cliente_id || 0) && !clientExact && !clientText && !destinationText) return null;
    if (!Number(item.cliente_id || 0) && trv2ServiceNorm(item.cliente || item.destino) && !clientText && !destinationText) return null;
    let score = 0;
    if (routeText) score += 220;
    else if (routeExact) score += 120;
    if (productExact) score += 80;
    else if (productText) score += 40;
    if (clientExact) score += 20;
    if (providerExact) score += 10;
    if (originText) score += 8;
    if (destinationText) score += 8;
    if (providerText) score += 5;
    if (clientText) score += 5;
    score -= Number(item.prioridad || 100) || 100;
    return {item, score, correctedRoute: Boolean(routeText && Number(item.ruta_id || 0) && !routeExact)};
  }).filter(Boolean).sort((a, b) => b.score - a.score);
  if (!candidates.length) return {tariff: null, status: 'missing', reason: 'No existe una tarifa que coincida con el origen y destino de este viaje.'};
  const top = candidates[0];
  const tied = candidates.filter(candidate => candidate.score === top.score);
  const distinctRates = new Set(tied.map(candidate => `${Number(candidate.item.tarifa || 0)}|${trv2ServiceBillingBase(service.producto, candidate.item)}`));
  if (distinctRates.size > 1) {
    return {tariff: null, status: 'ambiguous', reason: 'Hay más de una tarifa válida con importes distintos para esta ruta.'};
  }
  return {
    tariff: top.item,
    status: top.correctedRoute ? 'corrected' : 'ok',
    reason: top.correctedRoute ? 'El ID de ruta del viaje no coincidía; la tarifa se validó por origen y destino.' : '',
  };
}

function trv2FindServiceTariff(service, tariffs = trv2ReadServiceTariffs()) {
  return trv2FindServiceTariffMatch(service, tariffs).tariff;
}

function trv2ServiceBillingBase(productName = '', tariff = null) {
  const explicit = String(tariff?.base_calculo || tariff?.regla_calculo || '').toLowerCase();
  if (explicit === 'litro' || explicit === 'litros') return 'litros';
  if (explicit === 'kg' || explicit === 'kilo' || explicit === 'kilos') return 'kilos';
  if (['viaje', 'distancia', 'manual'].includes(explicit)) return explicit;
  const text = trv2ServiceNorm(productName);
  if (text.includes('MAGNA') || text.includes('PREMIUM') || text.includes('DIESEL') || text.includes('GASOLINA')) return 'litros';
  return 'kilos';
}

function trv2ServiceRfcType(rfc = '') {
  const clean = String(rfc || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  if (clean.length === 13) return 'fisica';
  if (clean.length === 12) return 'moral';
  return '';
}

function trv2ServiceRequiresRetention(service = {}) {
  return trv2ServiceRfcType(TRV2_PERFIL?.rfc) === 'fisica' && trv2ServiceRfcType(service.rfc) === 'moral';
}

function trv2ServiceCalc(tarifa, serviceOrKilos, maybeTariff = null) {
  const service = typeof serviceOrKilos === 'object'
    ? serviceOrKilos
    : {kilos: Number(serviceOrKilos || 0), litros: 0, producto: ''};
  const base = trv2ServiceBillingBase(service.producto, maybeTariff);
  let cantidad = base === 'litros' ? Number(service.litros || 0) : Number(service.kilos || 0);
  if (base === 'viaje' || base === 'manual') cantidad = 1;
  if (base === 'distancia') cantidad = Number(service.distancia_km || service.distancia || 0);
  const roundMoney = value => Math.round((Number(value || 0) + Number.EPSILON) * 100) / 100;
  const subtotal = roundMoney(Number(tarifa || 0) * cantidad);
  const ivaTasa = maybeTariff?.aplica_iva === false ? 0 : Number(maybeTariff?.iva_tasa ?? 0.16);
  const forceRetention = trv2ServiceRequiresRetention(service);
  const retencionTasa = forceRetention ? Number(maybeTariff?.retencion_tasa ?? 0.04) || 0.04 : (maybeTariff?.aplica_retencion === false ? 0 : Number(maybeTariff?.retencion_tasa ?? 0.04));
  const iva = roundMoney(subtotal * ivaTasa);
  const retencion = roundMoney(subtotal * retencionTasa);
  const total = roundMoney(subtotal + iva - retencion);
  return {subtotal, iva, retencion, total, base_calculo: base, cantidad_base: cantidad, iva_tasa: ivaTasa, retencion_tasa: retencionTasa};
}

function trv2ServiceSavedCalc(row = {}) {
  const meta = row.metadata || {};
  const sources = [
    row.factura_servicio_calculo,
    row.calculo_json,
    meta.factura_servicio_calculo,
    meta.calculo_servicio,
    meta.calculo_json,
  ].filter(Boolean);
  for (const source of sources) {
    let calc = source;
    if (typeof calc === 'string') {
      try { calc = JSON.parse(calc); } catch (_) { calc = {}; }
    }
    const item = Array.isArray(calc?.items) ? calc.items[0] : calc;
    const tarifa = Number(item?.tarifa || item?.override_tarifa || item?.tarifa_unitaria || 0);
    if (tarifa > 0) {
      const rule = item?.regla_calculo || item?.base_calculo || calc?.regla_calculo || calc?.base_calculo || '';
      return {
        tarifa,
        tarifa_id: item?.tarifa_id || calc?.tarifa_id || null,
        base_calculo: rule,
        regla_calculo: rule,
        iva_tasa: Number(item?.iva_tasa ?? calc?.iva_tasa ?? 0.16),
        retencion_tasa: Number(item?.retencion_tasa ?? calc?.retencion_tasa ?? 0.04),
        aplica_iva: item?.aplica_iva ?? calc?.aplica_iva,
        aplica_retencion: item?.aplica_retencion ?? calc?.aplica_retencion,
      };
    }
  }
  return null;
}

function trv2ServiceTariffForRow(row = {}, tariffs = trv2ReadServiceTariffs()) {
  const service = trv2ServiceTripData(row);
  return trv2FindServiceTariff(service, tariffs);
}

function trv2ServiceTariffMatchForRow(row = {}, tariffs = trv2ReadServiceTariffs()) {
  return trv2FindServiceTariffMatch(trv2ServiceTripData(row), tariffs);
}

function trv2ServicePendingRows() {
  const billedTrips = TRV2_SERVICE_BILLED_TRIP_IDS;
  return (TRV2_TRIPS || []).filter(row => (
    trv2ServiceIsStamped(row)
    && !trv2ServiceIsCancelled(row)
    && !trv2ServiceIsOmitted(row)
    && (!TRV2_SERVICE_MONTH || trv2ServiceRowMonth(row) === TRV2_SERVICE_MONTH)
    && !billedTrips.has(Number(row.id || 0))
    && (trv2ServiceTripData(row).cliente || '').trim()
  ));
}

function trv2ServiceFilterPendingRowsForView() {
  return trv2ServiceFilterRowsByProduct(trv2ServicePendingRows()).filter(row => {
    const service = trv2ServiceTripData(row);
    return trv2ServiceMatchSearch([
      service.fecha,
      service.cliente,
      service.rfc,
      service.origen,
      service.destino,
      service.producto,
      service.litros,
      service.kilos,
      service.chofer,
      service.vehiculo,
      service.uuid_carta_porte,
    ], 'pendientes');
  });
}

function trv2ServiceFilterInvoicesForView(tab = TRV2_SERVICE_TAB) {
  const activeInvoices = trv2ReadServiceInvoices().filter(item => !trv2ServiceInvoiceIsCancelled(item));
  const base = tab === 'pago'
    ? activeInvoices.filter(item => trv2ServicePaymentStatus(item) !== 'pagada')
    : activeInvoices;
  return trv2ServiceFilterInvoicesByProduct(trv2ServiceFilterInvoicesByMonth(base)).filter(item => {
    const meta = item.metadata || {};
    return trv2ServiceMatchSearch([
      item.created_at,
      item.fecha,
      item.nombre_receptor,
      item.cliente,
      item.rfc_receptor,
      item.uuid_sat,
      item.uuid_cfdi,
      item.total,
      item.saldo,
      trv2ServicePaymentLabel(item),
      item.status,
      meta.uuid_carta_porte_base,
      meta.uuid_carta_ingreso,
      trv2ServiceInvoiceDriver(item),
      trv2ServiceInvoiceCartaPorteDate(item),
      trv2ServiceInvoiceCartaPorte(item),
      trv2ServiceInvoiceFolio(item),
      trv2ServiceInvoiceRouteValue(item, 'origen'),
      trv2ServiceInvoiceRouteValue(item, 'destino'),
      trv2ServiceInvoiceQuantity(item, 'litros'),
      trv2ServiceInvoiceQuantity(item, 'kilos'),
    ], tab);
  });
}

function trv2AddServiceTariff() {
  const form = document.getElementById('trv2-service-tariff-form');
  if (!form) return;
  form.reset();
  trv2PopulateServiceTariffSelects();
  form.hidden = false;
  form.classList.add('is-open');
  form.scrollIntoView({behavior: 'smooth', block: 'start'});
  trv2UpdateServiceTariffHint();
  document.getElementById('trv2-tarifa-ruta')?.focus();
}

function trv2ClearServiceTariffForm() {
  const form = document.getElementById('trv2-service-tariff-form');
  if (!form) return;
  form.reset();
  form.classList.remove('is-open');
  form.hidden = true;
}

function trv2PopulateServiceTariffSelects() {
  const ruta = document.getElementById('trv2-tarifa-ruta');
  const producto = document.getElementById('trv2-tarifa-producto');
  if (ruta) {
    const rutas = (TRV2_CATALOGS?.rutas || []).filter(item => item.activo !== false);
    ruta.innerHTML = '<option value="">Seleccionar ruta</option>' + rutas.map(item => {
      const origen = item.origen || item.nombre_origen || 'Origen';
      const destino = item.destino || item.nombre_destino || 'Destino';
      return `<option value="${Number(item.id)}">${trv2Esc(`${item.nombre || `${origen} → ${destino}`} · ${origen} → ${destino}`)}</option>`;
    }).join('');
  }
  if (producto && typeof trv2CatalogOptions === 'function') producto.innerHTML = trv2CatalogOptions('productos', 'Seleccionar producto');
}

function trv2UpdateServiceTariffHint() {
  const hint = document.getElementById('trv2-tarifa-hint');
  const rutaId = Number(document.getElementById('trv2-tarifa-ruta')?.value || 0);
  const ruta = trv2FindCatalog?.('rutas', rutaId) || {};
  if (!hint) return;
  if (!ruta?.id) {
    hint.textContent = 'Selecciona una ruta para ver origen/proveedor y destino/cliente.';
    return;
  }
  hint.textContent = `${ruta.origen || ruta.nombre_origen || 'Origen'} → ${ruta.destino || ruta.nombre_destino || 'Destino'} · ${Number(ruta.distancia_km || 0)} km`;
}

async function trv2SaveServiceTariff(event) {
  event.preventDefault();
  const rutaId = Number(document.getElementById('trv2-tarifa-ruta')?.value || 0);
  const productoId = Number(document.getElementById('trv2-tarifa-producto')?.value || 0);
  const tarifa = Number(document.getElementById('trv2-tarifa-valor')?.value || 0);
  if (!rutaId || !productoId || tarifa <= 0) {
    trv2Toast('Completa ruta, producto y tarifa mayor a cero.', 'error');
    return;
  }
  const response = await trv2Api('POST', '/api/tr-v2/facturas-servicio/tarifas', {
    perfil_id: TRV2_PERFIL?.id || null,
    data: {ruta_id: rutaId, producto_id: productoId, tarifa},
  }, {allowError: true});
  if (response?.ok) {
    const savedProfileId = Number(response.item?.perfil_id || response.perfil_id || 0);
    const activeProfileId = Number(TRV2_PERFIL?.id || 0);
    if (!savedProfileId || savedProfileId !== activeProfileId) {
      trv2Toast('Supabase no confirmó la tarifa para la empresa activa. No se marcó como guardada.', 'error');
      return;
    }
    await trv2LoadServiceTariffs();
    trv2ClearServiceTariffForm();
    trv2Toast('Tarifa de flete guardada.', 'success');
    trv2RenderServiceInvoices();
    if (typeof trv2RenderCatalogTabs === 'function') trv2RenderCatalogTabs();
    if (TRV2_ACTIVE_CATALOG === 'tarifas' && typeof trv2RenderActiveCatalog === 'function') trv2RenderActiveCatalog();
  } else {
    trv2Toast(response?.detail || response?.message || 'No se pudo guardar la tarifa.', 'error');
  }
}

async function trv2DeleteServiceTariff(id) {
  const response = await trv2Api('DELETE', `/api/tr-v2/facturas-servicio/tarifas/${Number(id)}`, undefined, {allowError: true});
  if (response?.ok) {
    await trv2LoadServiceTariffs();
    trv2Toast('Tarifa eliminada.', 'success');
    trv2RenderServiceInvoices();
    if (typeof trv2RenderCatalogTabs === 'function') trv2RenderCatalogTabs();
    if (TRV2_ACTIVE_CATALOG === 'tarifas' && typeof trv2RenderActiveCatalog === 'function') trv2RenderActiveCatalog();
  } else {
    trv2Toast(response?.detail || response?.message || 'No se pudo eliminar la tarifa.', 'error');
  }
}

function trv2RenderServiceTariffs() {
  const target = document.getElementById('trv2-service-tariffs');
  if (!target) return;
  const items = trv2ReadServiceTariffs();
  if (!items.length) {
    target.innerHTML = '<div class="trv2-empty">Sin tarifas configuradas. Agrega una tarifa para habilitar facturación.</div>';
    return;
  }
  const proveedores = [...new Map(items.map(item => [Number(item.proveedor_id || 0) || trv2ServiceNorm(item.proveedor || item.origen), item])).values()];
  const clientes = [...new Map(items.map(item => [Number(item.cliente_id || 0) || trv2ServiceNorm(item.cliente || item.destino), item])).values()];
  const productos = [...new Set(items.map(item => item.producto_nombre || item.producto || 'Producto'))];
  target.innerHTML = productos.map(producto => `
    <h3>${trv2Esc(producto)}</h3>
    <table class="trv2-table trv2-catalog-table">
      <thead>
        <tr>
          <th>Destino / cliente</th>
          ${proveedores.map(item => `<th>${trv2Esc(item.proveedor || item.origen || 'Proveedor')}</th>`).join('')}
        </tr>
      </thead>
      <tbody>
        ${clientes.map(cliente => `
          <tr>
            <td><strong>${trv2Esc(cliente.cliente || cliente.destino || 'Cliente')}</strong></td>
            ${proveedores.map(proveedor => {
              const tariff = items.find(item => (
                trv2ServiceNorm(item.producto_nombre || item.producto) === trv2ServiceNorm(producto)
                && (Number(item.proveedor_id || 0) === Number(proveedor.proveedor_id || 0) || trv2ServiceNorm(item.proveedor || item.origen) === trv2ServiceNorm(proveedor.proveedor || proveedor.origen))
                && (Number(item.cliente_id || 0) === Number(cliente.cliente_id || 0) || trv2ServiceNorm(item.cliente || item.destino) === trv2ServiceNorm(cliente.cliente || cliente.destino))
              ));
              return `<td>${tariff ? `${trv2ServiceMoney(tariff.tarifa)} / ${trv2ServiceBillingBase(producto, tariff)} <button class="trv2-mini-btn trv2-mini-btn-danger" type="button" onclick="trv2DeleteServiceTariff(${Number(tariff.id)})">Eliminar</button>` : '<span class="trv2-muted">Sin tarifa</span>'}</td>`;
            }).join('')}
          </tr>
        `).join('')}
      </tbody>
    </table>
  `).join('');
}

async function trv2LoadServiceTariffs(options = {}) {
  const response = await trv2Api('GET', '/api/tr-v2/facturas-servicio/tarifas', undefined, {silent: true, allowError: true, force: Boolean(options.force)});
  if (response?.ok && Array.isArray(response.items)) {
    const activeProfileId = Number(TRV2_PERFIL?.id || 0);
    const invalid = response.items.find(item => Number(item.perfil_id || 0) !== activeProfileId);
    if (invalid) {
      TRV2_SERVICE_TARIFFS = [];
      console.error('[Transporte v2] Supabase devolvió tarifa de otro perfil', invalid);
      return [];
    }
    trv2WriteServiceTariffs(response.items);
    return response.items;
  }
  TRV2_SERVICE_TARIFFS = [];
  return [];
}

function trv2SetServiceInvoiceTab(tab, {save = true} = {}) {
  TRV2_SERVICE_TAB = tab;
  if (save) trv2SaveServiceView();
  document.querySelectorAll('[data-service-tab]').forEach(btn => btn.classList.toggle('active', btn.dataset.serviceTab === tab));
  document.querySelectorAll('[data-service-panel]').forEach(panel => { panel.hidden = panel.dataset.servicePanel !== tab; });
  if (TRV2_SERVICE_SEARCHED[tab]) {
    const table = document.getElementById(`trv2-service-table-${tab}`);
    if (table) table.hidden = false;
  }
}

async function trv2RefreshPendingServiceTariffs() {
  await trv2LoadServiceTariffs({force: true});
  trv2RenderServicePendingTable();
  trv2RenderServiceFamilyDashboard();
  trv2Toast('Tarifas actualizadas desde Catálogo.', 'success');
}

function trv2OpenServiceDetail(tripId, allowStamp = false, manualResolution = false) {
  const row = (TRV2_TRIPS || []).find(item => Number(item.id) === Number(tripId));
  if (!row) return;
  const service = trv2ServiceTripData(row);
  const tariffMatch = trv2ServiceTariffMatchForRow(row);
  const tariff = tariffMatch.tariff;
  const cliente = trv2FindCatalog?.('clientes', service.cliente_id) || {};
  const metodoPago = String(cliente.metodo_pago_default || 'PUE').toUpperCase();
  const formaPago = metodoPago === 'PPD' && (!cliente.forma_pago_default || cliente.forma_pago_default === '03')
    ? '99'
    : (cliente.forma_pago_default || '03');
  const calc = trv2ServiceCalc(tariff?.tarifa || 0, service, tariff);
  const receptorPreview = {
    cliente: service.cliente,
    rfc: service.rfc,
    metodo_pago: metodoPago,
    forma_pago: formaPago,
  };
  if (service.email) receptorPreview.email = service.email;
  let layer = document.getElementById('trv2-service-review-modal');
  if (!layer) {
    layer = document.createElement('div');
    layer.id = 'trv2-service-review-modal';
    layer.className = 'trv2-modal-layer';
    document.body.appendChild(layer);
  }
  layer.hidden = false;
    layer.innerHTML = `<section class="trv2-modal trv2-service-review-modal" role="dialog" aria-modal="true" aria-labelledby="trv2-service-review-title">
    <div class="trv2-modal-head"><div><h2 id="trv2-service-review-title">Revisar Carta Ingreso</h2><p>Este CFDI de ingreso cobrará el flete e incluirá Complemento Carta Porte 3.1.</p></div><button class="trv2-icon-btn" type="button" title="Cerrar" aria-label="Cerrar revisión de Carta Ingreso" onclick="trv2CloseServiceReview()"><i class="fa-solid fa-xmark"></i></button></div>
    <div class="trv2-preview-grid">
      ${trv2RenderPreviewBlock('Receptor', receptorPreview)}
      ${trv2RenderPreviewBlock('Carta Porte base', {ruta: `${service.origen} -> ${service.destino}`, producto: service.producto, uuid_carta_porte: service.uuid_carta_porte})}
    </div>
    ${tariffMatch.status !== 'ok' ? `<div class="trv2-alert ${tariff || manualResolution ? 'trv2-alert-warning' : 'trv2-alert-danger'}"><strong>${manualResolution ? 'Tarifa manual para viaje histórico.' : (tariff ? 'Ruta verificada por origen y destino.' : 'No se puede timbrar.')}</strong> ${trv2Esc(manualResolution ? 'La ruta o destino original ya no está disponible. Captura la tarifa acordada para este viaje; quedará registrada como ajuste manual en el CFDI.' : tariffMatch.reason)}</div>` : ''}
    <div class="trv2-form trv2-form-compact">
      <label>
        <span>${manualResolution ? 'Tarifa manual' : 'Tarifa de catálogo'} (${trv2Esc(calc.base_calculo)})</span>
        <input id="trv2-service-tarifa-override" type="number" min="0.000001" step="0.000001" value="${Number(tariff?.tarifa || 0)}" data-manual="${manualResolution ? 'true' : 'false'}" data-base-calculo="${trv2Esc(calc.base_calculo)}" ${manualResolution ? `oninput="trv2UpdateServiceReviewTotals(${Number(tripId)})"` : 'disabled'}>
      </label>
      <label>
        <span>Base de cálculo</span>
        <input id="trv2-service-cantidad-base" type="text" value="${trv2Esc(`${trv2ServiceNumber(calc.cantidad_base)} ${calc.base_calculo}`)}" disabled>
      </label>
    </div>
    ${manualResolution ? `<label class="trv2-form-wide"><span>Motivo del ajuste</span><input id="trv2-service-tarifa-motivo" type="text" value="Ruta o destino histórico ya no disponible" maxlength="180"></label>` : ''}
    ${service.email ? `<label class="trv2-form-wide">
      <span>Email fiscal/comercial del cliente</span>
      <input id="trv2-service-email" type="email" value="${trv2Esc(service.email)}" readonly>
    </label>` : ''}
    <div class="trv2-cp-summary" id="trv2-service-review-summary">
      ${trv2RenderServiceReviewTotals(calc)}
    </div>
    <div class="trv2-form-actions"><button class="trv2-btn trv2-btn-ghost" type="button" onclick="trv2CloseServiceReview()">Cancelar</button>${allowStamp && (tariff || manualResolution) ? `<button class="trv2-btn trv2-btn-primary" id="trv2-service-confirm-btn" type="button" onclick="trv2ConfirmServiceInvoice(${Number(tripId)})"><i class="fa-solid fa-file-invoice-dollar"></i> Timbrar Carta Ingreso</button>` : ''}</div>
  </section>`;
}

function trv2ResolveAmbiguousServiceTariff(tripId) {
  trv2OpenServiceDetail(tripId, true, true);
}

function trv2RenderServiceReviewTotals(calc) {
  return `
    <div><span>Subtotal</span><strong>${trv2ServiceMoney(calc.subtotal)}</strong></div>
    <div><span>IVA ${trv2ServiceNumber(calc.iva_tasa * 100)}%</span><strong>${trv2ServiceMoney(calc.iva)}</strong></div>
    <div><span>Retención ${trv2ServiceNumber(calc.retencion_tasa * 100)}%</span><strong>${trv2ServiceMoney(calc.retencion)}</strong></div>
    <div><span>Total</span><strong>${trv2ServiceMoney(calc.total)}</strong></div>
  `;
}

function trv2ServiceReviewCalculation(tripId) {
  const row = (TRV2_TRIPS || []).find(item => Number(item.id) === Number(tripId));
  const service = trv2ServiceTripData(row || {});
  const tariff = trv2ServiceTariffForRow(row);
  const input = document.getElementById('trv2-service-tarifa-override');
  const manual = input?.dataset.manual === 'true';
  const tarifa = manual ? Number(input?.value || 0) : Number(tariff?.tarifa || 0);
  const effectiveTariff = tariff || (manual ? {base_calculo: input?.dataset.baseCalculo || trv2ServiceBillingBase(service.producto)} : null);
  return {row, service, tariff, tarifa, manual, calc: trv2ServiceCalc(tarifa, service, effectiveTariff)};
}

function trv2UpdateServiceReviewTotals(tripId) {
  const {calc} = trv2ServiceReviewCalculation(tripId);
  const base = document.getElementById('trv2-service-cantidad-base');
  const summary = document.getElementById('trv2-service-review-summary');
  if (base) base.value = `${trv2ServiceNumber(calc.cantidad_base)} ${calc.base_calculo}`;
  if (summary) summary.innerHTML = trv2RenderServiceReviewTotals(calc);
}

function trv2CloseServiceReview() {
  const layer = document.getElementById('trv2-service-review-modal');
  if (layer) layer.hidden = true;
}

function trv2GenerateServiceInvoice(tripId) {
  const row = (TRV2_TRIPS || []).find(item => Number(item.id) === Number(tripId));
  if (!row) return;
  const service = trv2ServiceTripData(row);
  const tariff = trv2ServiceTariffForRow(row);
  if (!tariff) {
    trv2Toast('Falta configurar tarifa. No se puede generar Carta Ingreso.', 'error');
    return;
  }
  const invoices = trv2ReadServiceInvoices().filter(item => !trv2ServiceInvoiceIsCancelled(item));
  const visibleAsPending = trv2ServicePendingRows().some(item => Number(item.id || 0) === Number(tripId));
  if (!visibleAsPending && invoices.some(item => (item.viaje_ids || [item.viaje_id]).map(Number).includes(Number(tripId)))) {
    trv2Toast('Este viaje ya tiene Carta Ingreso.', 'error');
    return;
  }
  trv2OpenServiceDetail(tripId, true);
}

async function trv2ConfirmServiceInvoice(tripId) {
  if (TRV2_SERVICE_INVOICE_BUSY) return;
  const {row, service, tariff, tarifa, manual, calc} = trv2ServiceReviewCalculation(tripId);
  const cliente = trv2FindCatalog?.('clientes', service.cliente_id) || {};
  if (!row || (!tariff && !manual)) return;
  if (manual && tarifa <= 0) {
    trv2Toast('Captura una tarifa manual mayor a cero.', 'error');
    document.getElementById('trv2-service-tarifa-override')?.focus();
    return;
  }
  if (!service.rfc || !service.cliente) {
    trv2Toast('Revisa el cliente fiscal de la planta de destino antes de timbrar.', 'error');
    return;
  }
  const email = String(service.email || '').trim().toLowerCase();
  const metodoPago = String(cliente.metodo_pago_default || 'PUE').toUpperCase();
  const formaPago = metodoPago === 'PPD' && (!cliente.forma_pago_default || cliente.forma_pago_default === '03')
    ? '99'
    : (cliente.forma_pago_default || '03');
  const button = document.getElementById('trv2-service-confirm-btn');
  TRV2_SERVICE_INVOICE_BUSY = true;
  if (button) { button.disabled = true; button.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> Timbrando Carta Ingreso...'; }
  try {
    const data = await trv2Api('POST', '/api/tr-v2/facturas-servicio', {
      perfil_id: Number(TRV2_PERFIL?.id || 0) || null,
      cliente_id: service.cliente_id,
      viaje_ids: [Number(tripId)],
      rfc_receptor: cliente.rfc || service.rfc,
      nombre_receptor: cliente.nombre || service.cliente,
      cp_receptor: cliente.cp || '20000',
      regimen_fiscal: cliente.regimen_fiscal || '601',
      uso_cfdi: cliente.uso_cfdi || 'G03',
      email_receptor: email,
      concepto: 'Servicio de flete / servicio de transporte de carga por carretera',
      subtotal: calc.subtotal,
      iva: calc.iva,
      retencion: calc.retencion,
      total: calc.total,
      iva_tasa: calc.iva_tasa,
      retencion_tasa: calc.retencion_tasa,
      aplica_iva: calc.iva_tasa > 0,
      aplica_retencion: calc.retencion_tasa > 0,
      forma_pago: formaPago,
      metodo_pago: metodoPago,
      moneda: 'MXN',
      ...(manual ? {
        override_tarifa: tarifa,
        override_tarifa_motivo: document.getElementById('trv2-service-tarifa-motivo')?.value.trim() || 'Ruta o destino histórico ya no disponible',
      } : {}),
    }, {allowError: true});
    if (!data?.ok) {
      trv2Toast(trv2MessageText(data?.detail || data?.message || 'No se pudo timbrar Carta Ingreso.'), 'error');
      return;
    }
    trv2CloseServiceReview();
    // El PAC ya confirmó el timbrado. Reflejarlo inmediatamente y dejar la
    // reconciliación completa del servidor como una sincronización posterior.
    const optimisticInvoice = {
      id: Number(data.id || 0),
      viaje_ids: [Number(tripId)],
      cliente_id: service.cliente_id,
      rfc_receptor: cliente.rfc || service.rfc,
      nombre_receptor: cliente.nombre || service.cliente,
      subtotal: calc.subtotal,
      iva: calc.iva,
      retencion: calc.retencion,
      total: calc.total,
      uuid_sat: data.uuid_sat || '',
      status: 'timbrada',
      fecha_cfdi: data.fecha_cfdi || new Date().toISOString(),
      metadata: {
        folio_solicitado: data.folio || '',
        sync_pending: true,
      },
    };
    trv2WriteServiceInvoices([
      optimisticInvoice,
      ...trv2ReadServiceInvoices().filter(item => Number(item.id || 0) !== Number(data.id || 0)),
    ]);
    TRV2_SERVICE_BILLED_TRIP_IDS.add(Number(tripId));
    TRV2_SERVICE_SEARCHED.facturadas = true;
    trv2SetServiceInvoiceTab('facturadas');
    trv2RenderServiceInvoices();
    trv2Toast(`Carta Ingreso timbrada. Actualizando tablero… UUID ${data.uuid_sat || ''}`, 'success');
    // Ceder un frame para que el usuario vea el resultado antes del GET de
    // reconciliación. Este GET ya no recarga viajes, catálogos ni tarifas.
    await new Promise(resolve => requestAnimationFrame(() => resolve()));
    await trv2LoadServiceInvoices({force: true, invoiceOnly: true});
    trv2Toast(`Carta Ingreso lista y relacionada. UUID ${data.uuid_sat || ''}`, 'success');
  } finally {
    TRV2_SERVICE_INVOICE_BUSY = false;
    if (button) { button.disabled = false; button.innerHTML = '<i class="fa-solid fa-file-invoice-dollar"></i> Timbrar Carta Ingreso'; }
  }
}

async function trv2OmitServiceInvoice(tripId) {
  const row = (TRV2_TRIPS || []).find(item => Number(item.id) === Number(tripId));
  const service = trv2ServiceTripData(row || {});
  if (!row) return;
  const label = `viaje #${Number(tripId)}${service.cliente ? ` de ${service.cliente}` : ''}`;
  if (!confirm(`¿Marcar ${label} como no facturable en Cartas Ingreso? No se borra la Carta Porte.`)) return;
  const reason = prompt('Motivo (opcional)', 'Se facturará en otro programa') || '';
  const response = await trv2Api('POST', `/api/tr-v2/facturas-servicio/viajes/${Number(tripId)}/omitir`, {
    perfil_id: TRV2_PERFIL?.id || null,
    data: {motivo: reason},
  }, {allowError: true});
  if (!response?.ok) {
    trv2Toast(response?.detail || response?.message || 'No se pudo marcar como no facturable.', 'error');
    return;
  }
  await trv2LoadTrips?.();
  trv2RenderServiceInvoices();
  trv2Toast('Viaje marcado como no facturable para Carta Ingreso.', 'success');
}

function trv2RenderServicePendingTable() {
  const tbody = document.getElementById('trv2-service-pending-table');
  if (!tbody) return;
  const tariffs = trv2ReadServiceTariffs();
  const allRows = trv2ServicePendingRows();
  trv2RenderServiceProductFilter(allRows);
  const rows = trv2ServiceFilterPendingRowsForView();
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="16"><div class="trv2-empty">No hay Cartas Ingreso pendientes para este producto, periodo o búsqueda.</div></td></tr>';
    return;
  }
  tbody.innerHTML = rows.map(row => {
    const service = trv2ServiceTripData(row);
    const tariffMatch = trv2ServiceTariffMatchForRow(row, tariffs);
    const tariff = tariffMatch.tariff;
    const calc = trv2ServiceCalc(tariff?.tarifa || 0, service, tariff);
    const status = tariffMatch.status === 'ambiguous' ? 'Tarifa ambigua: revisar catálogo' : (tariff ? (tariffMatch.status === 'corrected' ? 'Ruta corregida por origen y destino' : 'Listo') : 'Falta configurar tarifa exacta');
    const tariffLabel = tariff
      ? `${trv2ServiceMoney(tariff.tarifa)} / ${trv2Esc(trv2ServiceBillingBase(service.producto, tariff))}${tariffMatch.status === 'corrected' ? '<br><small class="trv2-warning-text">Ruta verificada</small>' : ''}`
      : `<span class="trv2-warning-text" title="${trv2Esc(tariffMatch.reason)}">${tariffMatch.status === 'ambiguous' ? 'Tarifa ambigua' : 'Sin tarifa exacta'}</span>`;
    return `
      <tr>
        <td data-label="Fecha">${trv2Esc(trv2DisplayDate(service.fecha || ''))}</td>
        <td data-label="Carta Porte"><strong title="${trv2Esc(service.uuid_carta_porte)}">${trv2Esc(service.no_carta_porte || 'T')}</strong></td>
        <td data-label="Origen"><span class="trv2-service-main">${trv2Esc(service.origen)}</span></td>
        <td data-label="Destino"><span class="trv2-service-main">${trv2Esc(service.destino)}</span></td>
        <td data-label="Producto"><span class="trv2-service-main">${trv2Esc(service.producto)}</span></td>
        <td data-label="Litros" class="trv2-num">${trv2ServiceNumber(service.litros)}</td>
        <td data-label="Kilos" class="trv2-num">${trv2ServiceNumber(service.kilos)}</td>
        <td data-label="Chofer"><span class="trv2-service-main">${trv2Esc(service.chofer)}</span></td>
        <td data-label="Vehículo" title="${trv2Esc(service.vehiculo)}">${trv2Esc(trv2ServiceVehicleShort(service.vehiculo))}</td>
        <td data-label="UUID"><span class="trv2-service-uuid" title="${trv2Esc(service.uuid_carta_porte)}">${trv2Esc(trv2ServiceShortUuid(service.uuid_carta_porte))}</span></td>
        <td data-label="Tarifa de catálogo" class="trv2-num"><strong>${tariffLabel}</strong></td>
        <td data-label="Subtotal" class="trv2-num">${trv2ServiceMoney(calc.subtotal)}</td>
        <td data-label="IVA" class="trv2-num">${trv2ServiceMoney(calc.iva)}</td>
        <td data-label="Retención" class="trv2-num">${trv2ServiceMoney(calc.retencion)}</td>
        <td data-label="Total" class="trv2-num"><strong>${trv2ServiceMoney(calc.total)}</strong></td>
        <td data-label="Acciones" class="trv2-service-action-cell">
          <div class="trv2-service-actions">
            <button class="trv2-mini-icon-btn" type="button" title="Detalle" aria-label="Detalle" onclick="trv2OpenServiceDetail(${Number(row.id)})"><i class="fa-solid fa-circle-info"></i></button>
            ${!tariff ? `<button class="trv2-mini-btn" type="button" onclick="trv2ResolveAmbiguousServiceTariff(${Number(row.id)})"><i class="fa-solid fa-screwdriver-wrench"></i> Resolver tarifa</button>` : ''}
            <button class="trv2-mini-btn trv2-mini-btn-primary" type="button" title="${trv2Esc(status)}" ${tariff ? '' : 'disabled'} onclick="trv2GenerateServiceInvoice(${Number(row.id)})"><i class="fa-solid fa-file-invoice-dollar"></i> Timbrar Carta Ingreso</button>
            <button class="trv2-mini-icon-btn trv2-mini-icon-danger" type="button" title="No facturar" aria-label="No facturar" onclick="trv2OmitServiceInvoice(${Number(row.id)})"><i class="fa-solid fa-ban"></i></button>
          </div>
        </td>
      </tr>
    `;
  }).join('');
}

function trv2RenderServiceGeneratedTables() {
  const facturadas = document.getElementById('trv2-service-invoiced-table');
  const pago = document.getElementById('trv2-service-payment-table');
  const filteredInvoices = trv2ServiceFilterInvoicesForView('facturadas');
  const filteredPaymentInvoices = trv2ServiceFilterInvoicesForView('pago');
  if (facturadas) {
    facturadas.innerHTML = filteredInvoices.length ? filteredInvoices.map(item => `
      <tr>
        <td data-label="Fecha ingreso">${trv2Esc(trv2DisplayDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || ''))}</td>
        <td data-label="Origen"><span class="trv2-service-main">${trv2Esc(trv2ServiceInvoiceRouteValue(item, 'origen') || '—')}</span></td>
        <td data-label="Destino"><span class="trv2-service-main">${trv2Esc(trv2ServiceInvoiceRouteValue(item, 'destino') || '—')}</span></td>
        <td data-label="Litros" class="trv2-num">${trv2ServiceNumber(trv2ServiceInvoiceQuantity(item, 'litros'))}</td>
        <td data-label="Kilos" class="trv2-num">${trv2ServiceNumber(trv2ServiceInvoiceQuantity(item, 'kilos'))}</td>
        <td data-label="Chofer"><span class="trv2-service-main">${trv2Esc(trv2ServiceInvoiceDriver(item) || '—')}</span></td>
        <td data-label="Carta Porte"><strong title="${trv2Esc((item.metadata || {}).uuid_carta_porte_base || '')}">${trv2Esc(trv2ServiceInvoiceCartaPorte(item) || '—')}</strong></td>
        <td data-label="Carta Ingreso"><strong>${trv2Esc(trv2ServiceInvoiceFolio(item))}</strong>${(item.metadata || {}).sync_pending ? '<br><small><i class="fa-solid fa-spinner fa-spin"></i> Actualizando…</small>' : ''}</td>
        <td data-label="UUID ingreso"><span class="trv2-service-uuid" title="${trv2Esc(item.uuid_sat || item.uuid_cfdi || '')}">${trv2Esc(trv2ServiceShortUuid(item.uuid_sat || item.uuid_cfdi || 'Pendiente de timbrar'))}</span></td>
        <td data-label="Total" class="trv2-num"><strong>${trv2ServiceMoney(item.total)}</strong></td>
        <td data-label="Acciones" class="trv2-service-action-cell">
          <div class="trv2-service-actions">
            ${item.id ? `<button class="trv2-mini-btn" type="button" title="Abrir PDF en otra pestaña" onclick="trv2OpenServiceArtifact(${Number(item.id)}, 'pdf')">PDF</button><button class="trv2-mini-btn" type="button" onclick="trv2OpenServiceArtifact(${Number(item.id)}, 'xml', true)">XML</button><button class="trv2-mini-icon-btn trv2-mini-icon-danger" type="button" title="Cancelar Carta Ingreso" aria-label="Cancelar Carta Ingreso" onclick="trv2CancelServiceInvoice(${Number(item.id)})"><i class="fa-solid fa-ban"></i></button>` : 'Pendiente'}
          </div>
        </td>
      </tr>
    `).join('') : '<tr><td colspan="11"><div class="trv2-empty">No hay Cartas Ingreso facturadas para este producto, periodo o búsqueda.</div></td></tr>';
  }
  if (pago) {
    pago.innerHTML = filteredPaymentInvoices.length ? filteredPaymentInvoices.map(item => `
      <tr>
        <td><span class="trv2-service-main">${trv2Esc(item.nombre_receptor || item.cliente || item.rfc_receptor || '')}</span></td>
        <td><strong>${trv2Esc(trv2ServiceInvoiceFolio(item))}</strong></td>
        <td>${trv2Esc(trv2DisplayDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || ''))}</td>
        <td class="trv2-num"><strong>${trv2ServiceMoney(item.total)}</strong></td>
        <td class="trv2-num">${trv2ServiceMoney(item.saldo ?? item.total)}</td>
        <td><span class="trv2-chip">${trv2Esc(trv2ServicePaymentLabel(item))}</span></td>
        <td>${item.id ? `<button class="trv2-mini-btn trv2-mini-btn-primary" type="button" onclick="trv2SetServicePaymentStatus(${Number(item.id)}, 'pagada')">Pagada</button>` : 'Pendiente'}</td>
      </tr>
    `).join('') : '<tr><td colspan="7"><div class="trv2-empty">No hay pendientes de pago para este producto, periodo o búsqueda.</div></td></tr>';
  }
}

async function trv2CancelServiceInvoice(invoiceId) {
  const item = trv2ReadServiceInvoices().find(row => Number(row.id) === Number(invoiceId)) || {};
  const folio = trv2ServiceInvoiceFolio(item);
  if (!confirm(`¿Cancelar fiscalmente la Carta Ingreso ${folio}? Si SW/SAT acepta, la Carta Porte volverá a pendientes de facturar.`)) return;
  const motivo = (prompt('Motivo SAT de cancelación (01, 02, 03 o 04)', '02') || '02').trim();
  const uuidSustitucion = motivo === '01' ? (prompt('UUID de sustitución requerido para motivo 01', '') || '').trim() : '';
  const response = await trv2Api('POST', `/api/tr-v2/facturas-servicio/${Number(invoiceId)}/cancelar`, {
    viaje_id: 0,
    motivo,
    uuid_sustitucion: uuidSustitucion,
  }, {allowError: true});
  if (!response?.ok) {
    const message = trv2MessageText(response?.detail || response?.message || 'No se pudo cancelar la Carta Ingreso.');
    if (confirm(`${message}\n\n¿Ya está cancelada manualmente en SW Sapiens y solo quieres liberarla en GControl?`)) {
      await trv2ReleaseManualCancelledServiceInvoice(invoiceId);
      return;
    }
    trv2Toast(message, 'error');
    return;
  }
  await trv2LoadTrips?.();
  await trv2LoadServiceInvoices({force: true});
  trv2Toast('Carta Ingreso cancelada y viaje devuelto a pendientes de facturar.', 'success');
}

async function trv2ReleaseManualCancelledServiceInvoice(invoiceId) {
  const response = await trv2Api('POST', `/api/tr-v2/facturas-servicio/${Number(invoiceId)}/liberar-cancelada-manual`, {
    motivo: 'cancelada_manual_sw',
  }, {allowError: true});
  if (!response?.ok) {
    trv2Toast(trv2MessageText(response?.detail || response?.message || 'No se pudo liberar la Carta Ingreso cancelada manualmente.'), 'error');
    return;
  }
  await trv2LoadTrips?.();
  await trv2LoadServiceInvoices({force: true});
  trv2Toast('Carta Ingreso marcada como cancelada manualmente y viaje devuelto a pendientes.', 'success');
}

async function trv2SetServicePaymentStatus(invoiceId, status = 'pagada') {
  const normalized = status === 'pagada' ? 'pagada' : 'pendiente_pago';
  const buttons = Array.from(document.querySelectorAll(`button[onclick*="trv2SetServicePaymentStatus(${Number(invoiceId)},"]`));
  buttons.forEach(btn => {
    btn.disabled = true;
    btn.dataset.originalText = btn.textContent || '';
    btn.textContent = 'Guardando...';
  });
  try {
    const response = await trv2Api('PATCH', `/api/tr-v2/facturas-servicio/${Number(invoiceId)}/pago`, {
      perfil_id: Number(TRV2_PERFIL?.id || 0) || null,
      data: {estatus: normalized},
    }, {allowError: true});
    if (!response?.ok) {
      trv2Toast(trv2MessageText(response?.detail || response?.message || 'No se pudo actualizar el estatus de pago.'), 'error');
      return;
    }
    await trv2LoadServiceInvoices({force: true});
    trv2Toast(normalized === 'pagada' ? 'Carta Ingreso marcada como pagada.' : 'Carta Ingreso marcada como pendiente de pago.', 'success');
  } finally {
    buttons.forEach(btn => {
      btn.disabled = false;
      btn.textContent = btn.dataset.originalText || 'Pagada';
      delete btn.dataset.originalText;
    });
  }
}

async function trv2OpenServiceArtifact(invoiceId, kind, download = false) {
  const preview = kind === 'pdf' && !download;
  const tab = preview ? window.open('', '_blank') : null;
  if (preview && !tab) {
    trv2Toast('Permite las ventanas emergentes para abrir el PDF.', 'error');
    return;
  }
  if (tab) {
    tab.opener = null;
    tab.document.title = 'Carta Ingreso';
    tab.document.body.textContent = 'Cargando PDF de Carta Ingreso…';
  }
  try {
    const suffix = kind === 'xml' ? 'xml' : `pdf${download ? '?download=true' : ''}`;
    const response = await fetch(`/api/tr-v2/facturas-servicio/${Number(invoiceId)}/${suffix}`, {headers: trv2Headers()});
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(trv2MessageText(data.detail || `No se pudo abrir ${kind.toUpperCase()}.`));
    }
    if (tab?.closed) return;
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    if (tab) {
      tab.location.replace(url);
    } else {
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = trv2DownloadFilename(response.headers.get('Content-Disposition'), kind === 'xml' ? 'carta_ingreso.xml' : 'carta_ingreso.pdf');
      anchor.click();
    }
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  } catch (error) {
    tab?.close();
    trv2Toast(error.message || 'No se pudo abrir el documento.', 'error');
  }
}

function trv2DownloadFilename(disposition = '', fallback = 'archivo') {
  const header = String(disposition || '');
  const utf = header.match(/filename\*=UTF-8''([^;]+)/i);
  const plain = header.match(/filename="?([^";]+)"?/i);
  const raw = utf?.[1] || plain?.[1] || fallback;
  try {
    return decodeURIComponent(raw);
  } catch (_err) {
    return raw || fallback;
  }
}

function trv2RenderServiceKpis() {
  const target = document.getElementById('trv2-service-invoice-kpis');
  if (!target) return;
  const rows = trv2ServicePendingRows();
  const invoices = trv2ServiceFilterInvoicesByMonth(trv2ReadServiceInvoices().filter(item => !trv2ServiceInvoiceIsCancelled(item)));
  target.innerHTML = `
    <article><span>Pendientes de Facturar</span><strong>${rows.length}</strong></article>
    <article><span>Facturadas</span><strong>${invoices.length}</strong></article>
    <article><span>Pendientes de pago</span><strong>${invoices.filter(item => trv2ServicePaymentStatus(item) !== 'pagada').length}</strong></article>
  `;
}

async function trv2LoadServiceInvoices(options = {}) {
  const monthInput = document.getElementById('trv2-service-month');
  const monthMode = document.getElementById('trv2-service-month-mode');
  if (monthInput) {
    monthInput.hidden = !TRV2_SERVICE_MONTH;
    monthInput.value = TRV2_SERVICE_MONTH || trv2ServiceDefaultMonth();
  }
  if (monthMode) monthMode.value = TRV2_SERVICE_MONTH ? TRV2_SERVICE_MONTH_MODE : '';
  if (TRV2_SERVICE_LOADED && !options.force && !options.reuseCatalogs
      && trv2ServiceLoadedScope?.profile === TRV2_PERFIL?.id
      && trv2ServiceLoadedScope?.period === TRV2_SERVICE_MONTH
      && trv2ServiceLoadedScope?.mode === TRV2_SERVICE_MONTH_MODE) {
    trv2RenderServiceInvoices();
    return true;
  }
  const profile = TRV2_PERFIL?.id;
  const period = TRV2_SERVICE_MONTH;
  const mode = TRV2_SERVICE_MONTH_MODE;
  const loads = [];
  if (!options.invoiceOnly && typeof trv2LoadTrips === 'function' && (options.force || options.reuseCatalogs || !Array.isArray(TRV2_TRIPS) || !TRV2_TRIPS.length)) loads.push(trv2LoadTrips(period, {complete: true}));
  const catalogsReady = ['clientes', 'productos', 'rutas', 'vehiculos', 'origenes', 'destinos']
    .every(name => Array.isArray(TRV2_CATALOGS?.[name]) && TRV2_CATALOGS[name].length);
  const refreshCatalogs = options.force && !options.reuseCatalogs;
  if (!options.invoiceOnly && (refreshCatalogs || !catalogsReady) && typeof trv2LoadCatalogs === 'function') {
    // El cargador de catálogos ya solicita las tarifas.
    loads.push(trv2LoadCatalogs({silent: true, force: Boolean(refreshCatalogs)}));
  } else if (!options.invoiceOnly) {
    loads.push(trv2LoadServiceTariffs({force: Boolean(options.force)}));
  }
  const invoiceQuery = new URLSearchParams({resumen: 'true', periodo_tipo: mode});
  if (period) invoiceQuery.set('periodo', period);
  const invoiceRequest = trv2Api('GET', `/api/tr-v2/facturas-servicio?${invoiceQuery}`, undefined, {silent: true, allowError: true, force: Boolean(options.force)});
  const [invoices] = await Promise.all([invoiceRequest, ...loads]);
  if (profile !== TRV2_PERFIL?.id || period !== TRV2_SERVICE_MONTH || mode !== TRV2_SERVICE_MONTH_MODE) return false;
  if (!invoices?.ok) {
    if (options.reuseCatalogs) {
      trv2Toast(trv2MessageText(invoices?.detail || 'No se pudo consultar Cartas Ingreso. Intenta de nuevo.'), 'error');
    }
    return false;
  }
  trv2WriteServiceInvoices(invoices.facturas_servicio || []);
  trv2WriteServiceBilledTripIds(invoices.viaje_ids_facturados || []);
  TRV2_SERVICE_LOADED = true;
  trv2ServiceLoadedScope = {profile, period, mode};
  if (!options.reuseCatalogs) trv2RenderServiceInvoices();
  return true;
}

function trv2RenderServiceInvoices() {
  if (!Object.values(TRV2_SERVICE_SEARCHED).some(Boolean)) {
    trv2RenderServiceUnsearched();
    return;
  }
  trv2PopulateServiceTariffSelects();
  trv2RenderServiceTariffs();
  trv2RenderServicePendingTable();
  trv2RenderServiceGeneratedTables();
  trv2RenderServiceKpis();
  trv2RenderServiceFamilyDashboard();
  trv2SetServiceInvoiceTab(TRV2_SERVICE_TAB);
  if (document.getElementById('trv2-tab-conciliacion')?.classList.contains('active')) trv2RenderConciliacion();
}

let TRV2_CONC_TAB = 'facturas';
let TRV2_CONC_MONTH = trv2ServiceDefaultMonth();

function trv2SetConciliacionMonth(value = '') {
  TRV2_CONC_MONTH = String(value || '').slice(0, 7) || trv2ServiceDefaultMonth();
  TRV2_SERVICE_MONTH = TRV2_CONC_MONTH;
}

async function trv2PrepareConciliacionTab(options = {}) {
  const input = document.getElementById('trv2-conc-month');
  if (!TRV2_CONC_MONTH) TRV2_CONC_MONTH = trv2ServiceDefaultMonth();
  if (input) input.value = TRV2_CONC_MONTH;
  TRV2_SERVICE_MONTH = TRV2_CONC_MONTH;
  await trv2LoadServiceInvoices({force: Boolean(options.force)});
  trv2RenderConciliacion();
}

function trv2SetConciliacionTab(tab = 'facturas') {
  TRV2_CONC_TAB = tab === 'operadores' ? 'operadores' : 'facturas';
  document.querySelectorAll('[data-conc-tab]').forEach(btn => btn.classList.toggle('active', btn.dataset.concTab === TRV2_CONC_TAB));
  document.querySelectorAll('[data-conc-panel]').forEach(panel => { panel.hidden = panel.dataset.concPanel !== TRV2_CONC_TAB; });
}

function trv2ConcMonthTrips() {
  return (TRV2_TRIPS || []).filter(row => {
    const service = trv2ServiceTripData(row);
    return (!TRV2_CONC_MONTH || trv2ServiceRowMonth(row) === TRV2_CONC_MONTH)
      && trv2ServiceIsStamped(row)
      && !trv2ServiceIsCancelled(row)
      && (service.chofer || '').trim();
  });
}

function trv2ConcInvoices() {
  return trv2ServiceFilterInvoicesByMonth(trv2ReadServiceInvoices().filter(item => !trv2ServiceInvoiceIsCancelled(item)));
}

function trv2ConcOperatorRows() {
  const tariffs = trv2ReadServiceTariffs();
  const grouped = new Map();
  trv2ConcMonthTrips().forEach(row => {
    const service = trv2ServiceTripData(row);
    const key = trv2ServiceNorm(service.chofer) || 'SIN OPERADOR';
    if (!grouped.has(key)) {
      grouped.set(key, {chofer: service.chofer || 'Sin operador', viajes: 0, litros: 0, kilos: 0, total: 0, cartas: new Set(), clientes: new Set()});
    }
    const item = grouped.get(key);
    const tariff = trv2ServiceTariffForRow(row, tariffs);
    const calc = trv2ServiceCalc(tariff?.tarifa || 0, service, tariff);
    item.viajes += 1;
    item.litros += Number(service.litros || 0);
    item.kilos += Number(service.kilos || 0);
    item.total += Number(calc.total || 0);
    if (service.no_carta_porte) item.cartas.add(service.no_carta_porte);
    if (service.cliente) item.clientes.add(service.cliente);
  });
  return [...grouped.values()].sort((a, b) => b.viajes - a.viajes || a.chofer.localeCompare(b.chofer, 'es'));
}

function trv2RenderConciliacion() {
  const kpis = document.getElementById('trv2-conc-kpis');
  const invoiceBody = document.getElementById('trv2-conc-invoices-table');
  const operatorBody = document.getElementById('trv2-conc-operators-table');
  if (!kpis || !invoiceBody || !operatorBody) return;
  const invoices = trv2ConcInvoices();
  const operators = trv2ConcOperatorRows();
  kpis.innerHTML = `
    <article><span>Pendientes de pago</span><strong>${invoices.filter(item => trv2ServicePaymentStatus(item) !== 'pagada').length}</strong></article>
    <article><span>Pagadas</span><strong>${invoices.filter(item => trv2ServicePaymentStatus(item) === 'pagada').length}</strong></article>
    <article><span>Viajes del mes</span><strong>${trv2ConcMonthTrips().length}</strong></article>
    <article><span>Operadores</span><strong>${operators.length}</strong></article>
  `;
  invoiceBody.innerHTML = invoices.length ? invoices.map(item => `
    <tr>
      <td>${trv2Esc(trv2DisplayDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || ''))}</td>
      <td><span class="trv2-service-main">${trv2Esc(item.nombre_receptor || item.cliente || item.rfc_receptor || '')}</span></td>
      <td><strong>${trv2Esc(trv2ServiceInvoiceFolio(item))}</strong></td>
      <td>${trv2Esc(trv2ServiceInvoiceDriver(item) || '—')}</td>
      <td class="trv2-num"><strong>${trv2ServiceMoney(item.total)}</strong></td>
      <td class="trv2-num">${trv2ServiceMoney(item.saldo ?? item.total)}</td>
      <td><span class="trv2-chip">${trv2Esc(trv2ServicePaymentLabel(item))}</span></td>
      <td>${item.id ? `<button class="trv2-mini-btn ${trv2ServicePaymentStatus(item) === 'pagada' ? '' : 'trv2-mini-btn-primary'}" type="button" onclick="trv2SetServicePaymentStatus(${Number(item.id)}, '${trv2ServicePaymentStatus(item) === 'pagada' ? 'pendiente_pago' : 'pagada'}')">${trv2ServicePaymentStatus(item) === 'pagada' ? 'No pagada' : 'Pagada'}</button>` : 'Pendiente'}</td>
    </tr>
  `).join('') : '<tr><td colspan="8"><div class="trv2-empty">Sin Cartas Ingreso para el mes seleccionado.</div></td></tr>';
  operatorBody.innerHTML = operators.length ? operators.map(item => `
    <tr>
      <td><span class="trv2-service-main">${trv2Esc(item.chofer)}</span></td>
      <td class="trv2-num"><strong>${Number(item.viajes || 0)}</strong></td>
      <td class="trv2-num">${trv2ServiceNumber(item.litros)}</td>
      <td class="trv2-num">${trv2ServiceNumber(item.kilos)}</td>
      <td class="trv2-num"><strong>${trv2ServiceMoney(item.total)}</strong></td>
      <td>${trv2Esc([...item.cartas].slice(0, 4).join(', ') || '—')}</td>
      <td>${trv2Esc([...item.clientes].slice(0, 4).join(', ') || '—')}</td>
    </tr>
  `).join('') : '<tr><td colspan="7"><div class="trv2-empty">Sin viajes timbrados con operador en el mes seleccionado.</div></td></tr>';
  trv2SetConciliacionTab(TRV2_CONC_TAB);
}

function trv2ExportConciliacionExcel() {
  if (typeof trv2DownloadExcelTable !== 'function') {
    trv2Toast('Exportador Excel no disponible. Recarga la página e intenta de nuevo.', 'error');
    return;
  }
  if (TRV2_CONC_TAB === 'operadores') {
    const rows = trv2ConcOperatorRows().map(item => [item.chofer, item.viajes, item.litros, item.kilos, item.total, [...item.cartas].join(', '), [...item.clientes].join(', ')]);
    trv2DownloadExcelTable(`conciliacion_operadores_${TRV2_CONC_MONTH}.xls`, ['Operador', 'Viajes', 'Litros', 'Kilos', 'Total estimado', 'Cartas Porte', 'Clientes'], rows);
    return;
  }
  const rows = trv2ConcInvoices().map(item => [trv2ServiceMxDate(item.fecha_emision || item.fecha_cfdi || item.created_at || item.fecha || ''), item.nombre_receptor || item.cliente || item.rfc_receptor || '', trv2ServiceInvoiceFolio(item), trv2ServiceInvoiceDriver(item), Number(item.total || 0), Number(item.saldo ?? item.total ?? 0), trv2ServicePaymentLabel(item)]);
  trv2DownloadExcelTable(`conciliacion_facturas_${TRV2_CONC_MONTH}.xls`, ['Fecha', 'Cliente', 'Factura', 'Chofer', 'Total', 'Saldo', 'Estatus'], rows);
}
