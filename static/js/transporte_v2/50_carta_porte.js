let TRV2_CP_STAMPED_ITEMS = [];
let TRV2_CP_STAMPED_FAMILY_FILTER = 'gas_lp';
let TRV2_CP_STAMPED_SEARCH = '';
let TRV2_CP_STAMPED_SEARCH_APPLIED = '';
const TRV2_CP_STAMPED_CACHE = {};

async function trv2PrepareCartaPorteTab() {
  const catalogsEmpty = !TRV2_CATALOGS.rutas?.length || !TRV2_CATALOGS.operadores?.length || !TRV2_CATALOGS.vehiculos?.length || !TRV2_CATALOGS.productos?.length;
  const loads = [];
  if (catalogsEmpty && typeof trv2LoadCatalogs === 'function') loads.push(trv2LoadCatalogs({silent: true}));
  if (!TRV2_TRIPS.length) loads.push(trv2LoadTrips());
  if (loads.length) await Promise.all(loads);
  trv2PopulateCartaPorteTrips();
  trv2LoadStampedCartaPorte({silent: true});
  trv2RenderCartaPorteWorkflow();
}

function trv2SetCartaPorteWorkflow(workflow = 'timbrar') {
  const allowed = ['timbrar', 'pendientes', 'hoy', 'todas', 'preview'];
  TRV2_CP_WORKFLOW = allowed.includes(workflow) ? workflow : 'timbrar';
  if (TRV2_CP_WORKFLOW === 'hoy' || TRV2_CP_WORKFLOW === 'todas') {
    TRV2_CP_STAMPED_FILTER = TRV2_CP_WORKFLOW;
    if (TRV2_CP_WORKFLOW === 'hoy') trv2LoadStampedCartaPorte({silent: true});
    else trv2MarkCpSearchPending();
  }
  trv2RenderCartaPorteWorkflow();
}

function trv2RenderCartaPorteWorkflow() {
  const workflow = TRV2_CP_WORKFLOW || 'timbrar';
  document.querySelectorAll('[id^="trv2-cp-workflow-tab-"]').forEach(tab => tab.classList.remove('active'));
  const activeTab = ['preview', 'pendientes'].includes(workflow) ? 'timbrar' : workflow;
  document.getElementById(`trv2-cp-workflow-tab-${activeTab}`)?.classList.add('active');
  document.querySelectorAll('[data-cp-workflow-panel]').forEach(panel => {
    const target = panel.dataset.cpWorkflowPanel;
    let shouldShow = target === workflow
      || (target === 'timbrar' && workflow === 'timbrar')
      || (target === 'stamped' && (workflow === 'hoy' || workflow === 'todas'));
    if (panel.id === 'trv2-cp-doc-detected-panel') {
      const hasDetectedForm = Boolean(document.getElementById('trv2-cp-doc-detected-form')?.innerHTML.trim());
      shouldShow = shouldShow && hasDetectedForm;
    }
    panel.hidden = !shouldShow;
  });
}

function trv2SetCartaPorteStampedFilter(filter = 'hoy') {
  trv2SetCartaPorteWorkflow(filter === 'todas' ? 'todas' : 'hoy');
}

function trv2MarkCpSearchPending() {
  const list = document.getElementById('trv2-cp-stamped-list');
  if (list) list.innerHTML = '<div class="trv2-empty">Elige el mes y pulsa Buscar para consultar las Cartas Porte.</div>';
}

function trv2SetCartaPorteStampedMonth(value = '') {
  TRV2_CP_STAMPED_MONTH = value || new Date().toISOString().slice(0, 7);
  TRV2_CP_STAMPED_FILTER = 'todas';
  TRV2_CP_WORKFLOW = 'todas';
  trv2MarkCpSearchPending();
  trv2RenderCartaPorteWorkflow();
}

async function trv2SearchStampedCartaPorte() {
  TRV2_CP_STAMPED_SEARCH_APPLIED = TRV2_CP_STAMPED_SEARCH;
  await trv2LoadStampedCartaPorte({force: true});
}

function trv2StampedCartaPorteDate(value = '') {
  return trv2DisplayDate(value, {withTime: true, fallback: 'Sin fecha'});
}

function trv2SetStampedCounts(filter, count) {
  const hoy = document.getElementById('trv2-cp-stamped-count-hoy');
  const todas = document.getElementById('trv2-cp-stamped-count-todas');
  if (filter === 'hoy' && hoy) hoy.textContent = String(count || 0);
  if (filter === 'todas' && todas) todas.textContent = String(count || 0);
}

function trv2CpFamilyLabel(family = '') {
  return family === 'petroliferos' ? 'Petrolíferos' : 'Gas LP';
}

function trv2CpNorm(value = '') {
  return String(value || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
    .toUpperCase();
}

function trv2CpStampedFamily(item = {}) {
  const meta = item.metadata || item.defaults_json || {};
  const product = typeof trv2FindCatalog === 'function'
    ? (trv2FindCatalog('productos', item.producto_id || item.producto_operacion_id || meta.producto_id) || {})
    : {};
  const text = trv2CpNorm([
    item.producto,
    item.producto_nombre,
    item.producto_descripcion,
    product.nombre,
    product.descripcion,
    product.tipo_producto,
    product.clave_producto,
    meta.producto,
    meta.producto_nombre,
    meta.producto_descripcion,
  ].filter(Boolean).join(' '));
  if (text.includes('MAGNA') || text.includes('PREMIUM') || text.includes('DIESEL') || text.includes('GASOLINA') || text.includes('PETROL') || text.includes('151015')) return 'petroliferos';
  return 'gas_lp';
}

function trv2CpStampedCounts(items = []) {
  return items.reduce((acc, item) => {
    const family = trv2CpStampedFamily(item);
    if (family) acc[family] = (acc[family] || 0) + 1;
    return acc;
  }, {gas_lp: 0, petroliferos: 0});
}

function trv2CpStampedFilteredItems(items = TRV2_CP_STAMPED_ITEMS) {
  const query = trv2CpNorm(TRV2_CP_STAMPED_SEARCH_APPLIED);
  return (items || []).filter(item => {
    if (trv2CpStampedFamily(item) !== TRV2_CP_STAMPED_FAMILY_FILTER) return false;
    if (!query) return true;
    const ruta = typeof trv2FindCatalog === 'function' ? (trv2FindCatalog('rutas', item.ruta_id) || {}) : {};
    const producto = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'productos', 'producto_descripcion') : '') || item.producto || '';
    const vehiculo = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'vehiculos', 'vehiculo_alias') : '') || item.vehiculo_alias || '';
    const operador = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'operadores', 'operador_nombre') : '') || item.operador_nombre || '';
    return trv2CpNorm([
      item.fecha_timbrado,
      item.origen_nombre,
      item.destino_nombre,
      ruta.nombre_origen,
      ruta.origen,
      ruta.nombre_destino,
      ruta.destino,
      producto,
      vehiculo,
      operador,
      `${item.serie || 'T'}-${item.folio || ''}`,
      item.uuid_sat,
      item.status,
    ].filter(Boolean).join(' ')).includes(query);
  });
}

function trv2SetCpStampedFamilyFilter(family = 'gas_lp') {
  TRV2_CP_STAMPED_FAMILY_FILTER = family === 'petroliferos' ? 'petroliferos' : 'gas_lp';
  trv2RenderCpStampedFamilyFilter();
  trv2RenderStampedCartaPorteList(TRV2_CP_STAMPED_FILTER || 'hoy', TRV2_CP_STAMPED_ITEMS);
}

function trv2SetCpStampedSearch(value = '') {
  TRV2_CP_STAMPED_SEARCH = String(value || '');
  trv2MarkCpSearchPending();
}

function trv2RenderCpStampedFamilyFilter(items = TRV2_CP_STAMPED_ITEMS) {
  const target = document.getElementById('trv2-cp-stamped-family-filter');
  if (!target) return;
  const counts = trv2CpStampedCounts(items);
  target.innerHTML = `
    <div class="trv2-inline-tabs" role="tablist" aria-label="Cartas Porte por producto">
      <button class="trv2-subtab ${TRV2_CP_STAMPED_FAMILY_FILTER === 'gas_lp' ? 'active' : ''}" type="button" onclick="trv2SetCpStampedFamilyFilter('gas_lp')">
        Gas LP <span>${Number(counts.gas_lp || 0)}</span>
      </button>
      <button class="trv2-subtab ${TRV2_CP_STAMPED_FAMILY_FILTER === 'petroliferos' ? 'active' : ''}" type="button" onclick="trv2SetCpStampedFamilyFilter('petroliferos')">
        Petrolíferos <span>${Number(counts.petroliferos || 0)}</span>
      </button>
    </div>
  `;
}

function trv2ExcelCell(value = '') {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function trv2ExcelNumber(value, format = 'decimal') {
  return {value: Number(value || 0), excelFormat: format};
}

function trv2ExcelCellHtml(cell = '') {
  const descriptor = cell && typeof cell === 'object' && !Array.isArray(cell) ? cell : {value: cell};
  const formats = {
    currency: '&quot;$&quot;#,##0.00',
    decimal: '#,##0.00',
    integer: '#,##0',
  };
  const style = formats[descriptor.excelFormat]
    ? ` style="mso-number-format:'${formats[descriptor.excelFormat]}'"`
    : '';
  return `<td${style}>${trv2ExcelCell(descriptor.value)}</td>`;
}

function trv2DownloadExcelTable(filename, headers = [], rows = []) {
  if (!rows.length) {
    trv2Toast('No hay datos para exportar en esta vista.', 'warn');
    return;
  }
  const table = `
    <table>
      <thead><tr>${headers.map(header => `<th>${trv2ExcelCell(header)}</th>`).join('')}</tr></thead>
      <tbody>${rows.map(row => `<tr>${row.map(cell => trv2ExcelCellHtml(cell)).join('')}</tr>`).join('')}</tbody>
    </table>
  `;
  const html = `<!doctype html><html><head><meta charset="utf-8"></head><body>${table}</body></html>`;
  const blob = new Blob([html], {type: 'application/vnd.ms-excel;charset=utf-8'});
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename.endsWith('.xls') ? filename : `${filename}.xls`;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

function trv2ExportStampedCartaPorteExcel() {
  const rows = trv2CpStampedFilteredItems().map(item => {
    const ruta = typeof trv2FindCatalog === 'function' ? (trv2FindCatalog('rutas', item.ruta_id) || {}) : {};
    const producto = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'productos', 'producto_descripcion') : '') || item.producto || '';
    return [
      trv2StampedCartaPorteDate(item.fecha_timbrado),
      item.origen_nombre || ruta.nombre_origen || ruta.origen || '',
      item.destino_nombre || ruta.nombre_destino || ruta.destino || '',
      producto,
      Number(item.volumen_litros || 0),
      Number(item.peso_kg || 0),
      (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'vehiculos', 'vehiculo_alias') : '') || item.vehiculo_alias || '',
      (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'operadores', 'operador_nombre') : '') || item.operador_nombre || '',
      [item.serie || 'T', item.folio].filter(Boolean).join('-'),
      item.uuid_sat || '',
      item.status || '',
    ];
  });
  const scope = (TRV2_CP_STAMPED_FILTER || 'hoy') === 'todas' ? (TRV2_CP_STAMPED_MONTH || 'mes') : new Date().toISOString().slice(0, 10);
  trv2DownloadExcelTable(`cartas_porte_${scope}_${TRV2_CP_STAMPED_FAMILY_FILTER}.xls`, ['Fecha', 'Origen', 'Destino', 'Producto', 'Litros', 'Peso kg', 'Vehiculo', 'Operador', 'No.', 'UUID', 'Estatus'], rows);
}

function trv2RenderStampedCartaPorteList(filter = 'hoy', items = []) {
  const list = document.getElementById('trv2-cp-stamped-list');
  if (!list) return;
  trv2RenderCpStampedFamilyFilter(items);
  if (!items.length) {
    list.innerHTML = `<div class="trv2-empty">${filter === 'hoy' ? 'Hoy todavía no hay Cartas Porte timbradas.' : 'Aún no hay Cartas Porte timbradas.'}</div>`;
    return;
  }
  const filteredItems = trv2CpStampedFilteredItems(items);
  if (!filteredItems.length) {
    list.innerHTML = `<div class="trv2-empty">No hay Cartas Porte ${trv2Esc(trv2CpFamilyLabel(TRV2_CP_STAMPED_FAMILY_FILTER))} para esta búsqueda.</div>`;
    return;
  }
  const firstColumn = filter === 'todas' ? 'Fecha' : 'Hora';
  const rows = filteredItems.map(item => {
    const uuid = item.uuid_sat || 'UUID pendiente';
    const status = String(item.status || '').toLowerCase();
    const cancelStatus = String(item.cancelacion_status || '').toLowerCase();
    const cancelResult = item.cancelacion_resultado || {};
    const cancelConfirmed = item.cancelacion_confirmada === true || cancelResult.ok === true || ['cancelled', 'cancelado', 'cancelada', 'ok'].includes(cancelStatus);
    const cancelError = !cancelConfirmed && (cancelStatus.includes('error') || cancelResult.error || cancelResult.diagnostic);
    const cancelled = status.includes('cancel') && cancelConfirmed;
    const fecha = trv2StampedCartaPorteDate(item.fecha_timbrado);
    const ruta = typeof trv2FindCatalog === 'function' ? (trv2FindCatalog('rutas', item.ruta_id) || {}) : {};
    const origen = item.origen_nombre || ruta.nombre_origen || ruta.origen || 'Origen';
    const destino = item.destino_nombre || ruta.nombre_destino || ruta.destino || 'Destino';
    const producto = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'productos', 'producto_descripcion') : '') || item.producto || '';
    const vehiculo = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'vehiculos', 'vehiculo_alias') : '') || item.vehiculo_alias || '';
    const operador = (typeof trv2TripRelatedLabel === 'function' ? trv2TripRelatedLabel(item, 'operadores', 'operador_nombre') : '') || item.operador_nombre || '';
    const litros = Number(item.volumen_litros || 0).toLocaleString('es-MX');
    const peso = Number(item.peso_kg || 0).toLocaleString('es-MX');
    const cartaPorte = [item.serie || 'T', item.folio].filter(Boolean).join('-');
    return `
      <tr class="${cancelled ? 'trv2-cp-cancelled-row' : ''}">
        <td data-label="${firstColumn}">${trv2Esc(fecha)}</td>
        <td data-label="Folio"><strong>${trv2Esc(cartaPorte || 'Sin folio')}</strong></td>
        <td data-label="Origen">${trv2Esc(origen)}</td>
        <td data-label="Destino">${trv2Esc(destino)}</td>
        <td data-label="Producto">${trv2Esc(producto)}</td>
        <td data-label="Litros">${trv2Esc(litros)} L</td>
        <td data-label="Peso">${trv2Esc(peso)} kg</td>
        <td data-label="Vehículo">${trv2Esc(vehiculo)}</td>
        <td data-label="Operador">${trv2Esc(operador)}</td>
        <td data-label="UUID"><code title="${trv2Esc(uuid)}">${trv2Esc(uuid)}</code>${cancelled ? '<span class="trv2-cp-status trv2-cp-status-cancelled">Cancelada</span>' : ''}${cancelError ? '<span class="trv2-cp-status trv2-cp-status-warning">Error cancelación</span>' : ''}</td>
        <td class="trv2-doc-actions">
          <button class="trv2-mini-btn trv2-mini-btn-primary" type="button" onclick="trv2DownloadCartaPorteFile(${Number(item.viaje_id || 0)}, 'pdf')"><i class="fa-solid fa-file-pdf"></i> PDF</button>
          <button class="trv2-mini-btn trv2-cp-share" type="button" onclick="trv2ShareCartaPorte(this, ${Number(item.viaje_id || 0)})"><i class="fa-solid fa-share-nodes"></i> Compartir PDF</button>
          <button class="trv2-mini-btn" type="button" onclick="trv2DownloadCartaPorteFile(${Number(item.viaje_id || 0)}, 'xml')"><i class="fa-solid fa-file-code"></i> XML</button>
          ${cancelled ? '' : `<button class="trv2-mini-btn trv2-mini-btn-danger" type="button" onclick="trv2CancelCartaPorte(${Number(item.viaje_id || 0)})"><i class="fa-solid fa-ban"></i> Cancelar</button>`}
        </td>
      </tr>
    `;
  }).join('');
  list.innerHTML = `
    <div class="trv2-table-wrap trv2-cp-history-wrap">
      <table class="trv2-cp-history-table">
        <thead>
          <tr>
            <th>${firstColumn}</th><th>No.</th><th>Origen</th><th>Destino</th><th>Producto</th><th>Litros</th><th>Peso</th><th>Vehículo</th><th>Operador</th><th>UUID</th><th>Docs</th>
          </tr>
        </thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
  `;
}

async function trv2LoadStampedCartaPorte(options = {}) {
  const filter = TRV2_CP_STAMPED_FILTER || 'hoy';
  const monthInput = document.getElementById('trv2-cp-stamped-month');
  const monthWrap = document.getElementById('trv2-cp-stamped-month-wrap');
  const actions = document.getElementById('trv2-cp-stamped-actions');
  if (monthInput && !monthInput.value) monthInput.value = TRV2_CP_STAMPED_MONTH;
  if (monthWrap) monthWrap.hidden = filter !== 'todas';
  if (actions) actions.hidden = filter !== 'todas';
  document.getElementById('trv2-cp-workflow-tab-hoy')?.classList.toggle('active', TRV2_CP_WORKFLOW === 'hoy');
  document.getElementById('trv2-cp-workflow-tab-todas')?.classList.toggle('active', TRV2_CP_WORKFLOW === 'todas');
  const list = document.getElementById('trv2-cp-stamped-list');
  if (!list) return;
  const cacheKey = filter === 'todas' ? `${filter}:${TRV2_CP_STAMPED_MONTH || ''}` : filter;
  if (!options.force && Array.isArray(TRV2_CP_STAMPED_CACHE[cacheKey])) {
    TRV2_CP_STAMPED_ITEMS = TRV2_CP_STAMPED_CACHE[cacheKey];
    trv2SetStampedCounts(filter, TRV2_CP_STAMPED_ITEMS.length);
    trv2RenderStampedCartaPorteList(filter, TRV2_CP_STAMPED_ITEMS);
    return;
  }
  list.innerHTML = '<div class="trv2-empty">Cargando Cartas Porte timbradas...</div>';
  const query = new URLSearchParams({filtro: filter});
  if (filter === 'todas' && TRV2_CP_STAMPED_MONTH) query.set('periodo', TRV2_CP_STAMPED_MONTH);
  const data = await trv2Api('GET', `/api/tr-v2/carta-porte/timbradas?${query.toString()}`, undefined, {
    silent: Boolean(options.silent),
    allowError: true,
    force: Boolean(options.force),
  });
  if (!data?.ok) {
    list.innerHTML = `<div class="trv2-empty">${trv2Esc(data?.detail || data?.message || 'No se pudieron cargar Cartas Porte timbradas.')}</div>`;
    return;
  }
  const items = data.items || [];
  TRV2_CP_STAMPED_ITEMS = items;
  TRV2_CP_STAMPED_CACHE[cacheKey] = items;
  trv2SetStampedCounts(filter, items.length);
  trv2RenderStampedCartaPorteList(filter, items);
}

async function trv2CancelCartaPorte(viajeId) {
  const id = Number(viajeId || 0);
  if (!id) return trv2Toast('No se encontró la Carta Porte.', 'error');
  const typed = prompt('Vas a cancelar esta Carta Porte en Transporte v2. Escribe CANCELAR para confirmar.');
  if (typed !== 'CANCELAR') return;
  const motivo = prompt('Motivo SAT de cancelación (02 por defecto). Usa 01, 02, 03 o 04.', '02') || '02';
  const data = await trv2Api('POST', `/api/tr-v2/carta-porte/${id}/cancelar`, {
    perfil_id: TRV2_PERFIL?.id || null,
    motivo,
    solo_operativo: false,
  }, {allowError: true});
  if (data?.ok) {
    trv2Toast('Carta Porte cancelada en SW Sapiens.', 'success');
    if (typeof trv2LoadTrips === 'function') await trv2LoadTrips();
    await trv2LoadStampedCartaPorte({silent: true, force: true});
    if (typeof trv2RenderServiceInvoices === 'function') trv2RenderServiceInvoices();
  } else {
    const detail = data?.detail || data?.message || 'No se pudo cancelar Carta Porte.';
    trv2Toast(typeof detail === 'string' ? detail : (detail.message || JSON.stringify(detail)), 'error');
  }
}

async function trv2FetchCartaPorteFile(id, type) {
  const isPdf = type === 'pdf';
  const path = `/api/tr-v2/carta-porte/${id}/${isPdf ? 'pdf?download=1' : 'xml'}`;
  const response = await fetch(TRV2_API_BASE + trv2WithPerfil(path), {headers: trv2Headers()});
  if (!response.ok) {
    const text = await response.text();
    let message = text || response.statusText;
    try {
      const data = JSON.parse(text);
      message = data.detail || data.message || message;
    } catch (_err) {}
    throw new Error(message);
  }
  const blob = await response.blob();
  const disposition = response.headers.get('Content-Disposition') || '';
  const match = disposition.match(/filename="?([^";]+)"?/i);
  const filename = match?.[1] || `carta_porte_${id}.${isPdf ? 'pdf' : 'xml'}`;
  return {blob, filename};
}

const trv2PreparedCartaPorteShares = new WeakMap();

async function trv2PrepareCartaPorteShare(button, id) {
  const profile = TRV2_PERFIL?.id;
  button.disabled = true;
  button.textContent = 'Preparando PDF…';
  try {
    const {blob, filename} = await trv2FetchCartaPorteFile(id, 'pdf');
    if (!button.isConnected || profile !== TRV2_PERFIL?.id) return false;
    const data = {files: [new File([blob], filename, {type: 'application/pdf'})]};
    if (!navigator.canShare(data)) {
      button.hidden = true;
      trv2Toast('Este navegador no permite compartir el PDF. Puedes usar el botón PDF.', 'error');
      return false;
    }
    trv2PreparedCartaPorteShares.set(button, {profile, data});
    return true;
  } catch (error) {
    if (button.isConnected) trv2Toast(error.message || 'No se pudo preparar el PDF.', 'error');
    return false;
  } finally {
    button.textContent = 'Compartir PDF';
    button.disabled = false;
  }
}

async function trv2ShareCartaPorte(button, id) {
  if (typeof navigator.share !== 'function' || typeof navigator.canShare !== 'function') {
    trv2Toast('Este navegador no permite compartir el PDF. Puedes usar el botón PDF.', 'error');
    return;
  }
  const prepared = trv2PreparedCartaPorteShares.get(button);
  if (!prepared || prepared.profile !== TRV2_PERFIL?.id) {
    if (await trv2PrepareCartaPorteShare(button, id)) {
      trv2Toast('PDF listo. Toca Compartir PDF y elige WhatsApp.', 'success');
    }
    return;
  }
  try {
    await navigator.share(prepared.data);
  } catch (error) {
    if (error.name !== 'AbortError') trv2Toast('No se pudo compartir. Puedes volver a intentar o usar el botón PDF.', 'error');
  }
}

async function trv2DownloadCartaPorteFile(viajeId, type = 'pdf') {
  const id = Number(viajeId || 0);
  if (!id) {
    trv2Toast('No se encontró el viaje de la Carta Porte.', 'error');
    return;
  }
  try {
    const {blob, filename} = await trv2FetchCartaPorteFile(id, type);
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
    trv2Toast(`${type === 'pdf' ? 'PDF' : 'XML'} Carta Porte descargado.`, 'success');
  } catch (err) {
    trv2Toast(err.message || 'No se pudo descargar Carta Porte.', 'error');
  }
}

function trv2PopulateCartaPorteTrips() {
  const panel = document.getElementById('trv2-cp-pending-panel');
  const list = document.getElementById('trv2-cp-pending-list');
  const message = document.getElementById('trv2-cp-trip-message');
  if (!list) return;
  const pending = (TRV2_TRIPS || []).filter(row => {
    const meta = row.metadata || {};
    const uuid = row.uuid_cfdi || row.uuid_sat || row.cfdi_uuid || meta.uuid_carta_porte || meta.cfdi_uuid || '';
    const status = String(row.estatus || row.status || row.carta_porte_status || meta.status || '').toLowerCase();
    return !uuid && !status.includes('timbr') && status !== 'eliminado' && !meta.eliminado_transporte_v2;
  });
  if (!pending.length) {
    document.getElementById('trv2-cp-pending-count')?.replaceChildren(document.createTextNode('0'));
    list.innerHTML = '<div class="trv2-empty">No hay movimientos pendientes por timbrar.</div>';
    if (message) message.textContent = 'No hay movimientos pendientes por timbrar.';
    return;
  }
  document.getElementById('trv2-cp-pending-count')?.replaceChildren(document.createTextNode(String(pending.length)));
  if (message) message.textContent = 'Cada movimiento pendiente tiene sus propias acciones para evitar selecciones accidentales.';
  list.innerHTML = pending.map((row, index) => {
    const operador = trv2TripRelatedLabel(row, 'operadores', 'operador_nombre') || 'Operador pendiente';
    const vehiculo = trv2TripRelatedLabel(row, 'vehiculos', 'vehiculo_alias') || 'Unidad pendiente';
    const ruta = `${row.nombre_origen || row.origen || 'Origen'} → ${row.nombre_destino || row.destino || 'Destino'}`;
    const fecha = row.fecha_salida || row.fecha_hora_salida || 'Sin fecha';
    const litros = Number(row.volumen_litros || row.volumen_total_litros || 0).toLocaleString('es-MX');
    return `
      <article class="trv2-cp-pending-card">
        <div>
          <strong>Viaje ${trv2Esc(index + 1)} · ${trv2Esc(ruta)}</strong>
          <span>${trv2Esc(operador)} · ${trv2Esc(vehiculo)} · ${trv2Esc(fecha)} · ${trv2Esc(litros)} L</span>
        </div>
        <button class="trv2-mini-btn" type="button" onclick="trv2PreviewCartaPorte(${Number(row.id || 0)})">Ver / corregir</button>
        <button class="trv2-mini-btn trv2-mini-btn-primary" type="button" onclick="trv2StartCartaPorteStamp(${Number(row.id || 0)}, {autoStamp: true})">Timbrar</button>
        <button class="trv2-mini-btn trv2-mini-btn-danger" type="button" onclick="trv2DeleteDraftTrip(${Number(row.id || 0)})">Eliminar</button>
      </article>
    `;
  }).join('');
}

function trv2ValidationIcon(level) {
  if (level === 'error') return '<i class="fa-solid fa-circle-xmark"></i>';
  if (level === 'warning') return '<i class="fa-solid fa-triangle-exclamation"></i>';
  return '<i class="fa-solid fa-circle-check"></i>';
}

function trv2RenderPreviewBlock(title, data) {
  const rows = Object.entries(data || {}).map(([key, value]) => `
    <div class="trv2-preview-row">
      <span>${trv2Esc(key.replaceAll('_', ' '))}</span>
      <strong>${trv2Esc(typeof value === 'boolean' ? (value ? 'Sí' : 'No') : value || 'Pendiente')}</strong>
    </div>
  `).join('');
  return `<section class="trv2-preview-block"><h3>${trv2Esc(title)}</h3>${rows}</section>`;
}

function trv2DocValue(value) {
  return trv2Esc(value || 'Pendiente');
}

function trv2RenderCartaPorteDocument(preview = {}, data = {}) {
  const mercancia = preview.mercancia || {};
  const auto = preview.autotransporte || {};
  const operador = preview.figura_transporte || {};
  const origen = preview.origen || {};
  const destino = preview.destino || {};
  const receptor = preview.receptor || {};
  const emisor = preview.emisor || {};
  const fechas = preview.fechas || {};
  const ruta = preview.ruta || {};
  return `
    <article class="trv2-cp-document-preview" aria-label="Resumen visual Carta Porte">
      <header class="trv2-cp-doc-header">
        <div>
          <span>Resumen para timbrar</span>
          <h2>CFDI ${trv2DocValue(data.tipo_cfdi_sugerido || 'T')} · Complemento Carta Porte</h2>
        </div>
        <strong>Validación previa</strong>
      </header>
      <section class="trv2-cp-doc-band">
        <div><span>Emisor transportista</span><strong>${trv2DocValue(emisor.nombre)}</strong><small>${trv2DocValue(emisor.rfc)}</small></div>
        <div><span>Cliente / receptor</span><strong>${trv2DocValue(receptor.nombre)}</strong><small>${trv2DocValue(receptor.rfc)}</small></div>
      </section>
      <section class="trv2-cp-doc-route">
        <div><span>Origen</span><strong>${trv2DocValue(origen.nombre)}</strong><small>CP ${trv2DocValue(origen.cp)} · ${trv2DocValue(fechas.salida)}</small></div>
        <i class="fa-solid fa-arrow-right-long"></i>
        <div><span>Destino</span><strong>${trv2DocValue(destino.nombre)}</strong><small>CP ${trv2DocValue(destino.cp)} · ${trv2DocValue(fechas.llegada_estimada)}</small></div>
      </section>
      <section class="trv2-cp-doc-table">
        <h3>Mercancía</h3>
        <div class="trv2-cp-doc-row trv2-cp-doc-row-head"><span>Clave SAT</span><span>Descripción</span><span>Cantidad</span><span>Peso kg</span><span>Mat. peligroso</span></div>
        <div class="trv2-cp-doc-row">
          <span>${trv2DocValue(mercancia.clave_producto_sat)}</span>
          <span>${trv2DocValue(mercancia.descripcion)}</span>
          <span>${Number(mercancia.cantidad || 0).toLocaleString('es-MX')} ${trv2DocValue(mercancia.unidad)}</span>
          <span>${Number(mercancia.peso_kg || 0).toLocaleString('es-MX')}</span>
          <span>${mercancia.material_peligroso ? 'Sí' : 'No'} ${trv2DocValue(mercancia.clave_material_peligroso)}</span>
        </div>
      </section>
      <section class="trv2-cp-doc-band trv2-cp-doc-band-3">
        <div><span>Autotransporte</span><strong>${trv2DocValue(auto.vehiculo || auto.placas)}</strong><small>${trv2DocValue(auto.config_vehicular)} · ${trv2DocValue(auto.permiso_sct)}</small></div>
        <div><span>Operador</span><strong>${trv2DocValue(operador.nombre)}</strong><small>RFC ${trv2DocValue(operador.rfc)} · Lic. ${trv2DocValue(operador.licencia)}</small></div>
        <div><span>Ruta</span><strong>${Number(ruta.distancia_km || 0).toLocaleString('es-MX')} km</strong><small>${Number(ruta.duracion_estimada_min || 0).toLocaleString('es-MX')} min estimados</small></div>
      </section>
      <footer class="trv2-cp-doc-footer">
        <span>UUID fiscal disponible después del timbrado.</span>
        <span>Este preview no timbra ni llama PAC.</span>
      </footer>
    </article>
  `;
}

function trv2RenderCartaPortePreview(data) {
  const panel = document.getElementById('trv2-cp-preview-panel');
  if (!panel) return;
  if (!data?.ok) {
    panel.innerHTML = '<div class="trv2-empty">No fue posible generar el preview.</div>';
    return;
  }
  const preview = data.preview || {};
  const validations = data.validaciones || [];
  const errors = validations.filter(item => item.nivel === 'error').length;
  const warnings = validations.filter(item => item.nivel === 'warning').length;
  const canStamp = Boolean(data.ready_to_stamp && data.timbrado_habilitado);
  const pacLabel = data.pac_configurado ? 'Habilitado' : 'Deshabilitado';
  const pacClass = data.pac_configurado ? 'trv2-alert-ok' : 'trv2-alert-warn';
  const vehiclePermit = data.permiso_vehiculo || {};
  const permitHtml = vehiclePermit.ok ? trv2RenderPreviewBlock('Permiso SCT/SICT del vehículo', {
    tipo_permiso: vehiclePermit.tipo_permiso,
    numero_permiso: vehiclePermit.numero_permiso,
  }) : '';
  const validationHtml = validations.length
    ? validations.map(item => `
      <div class="trv2-validation ${trv2Esc(item.nivel)}">
        ${trv2ValidationIcon(item.nivel)}
        <span><strong>${trv2Esc(item.campo)}</strong>${trv2Esc(item.mensaje)}</span>
      </div>
    `).join('')
    : '<div class="trv2-validation ok"><i class="fa-solid fa-circle-check"></i><span><strong>listo</strong>Datos mínimos completos para la siguiente etapa.</span></div>';

  panel.innerHTML = `
    <div class="trv2-cp-summary">
      <div>
        <span>Tipo CFDI</span>
        <strong>Traslado + Carta Porte</strong>
      </div>
      <div>
        <span>Total</span>
        <strong>$0.00</strong>
      </div>
      <div>
        <span>Errores</span>
        <strong>${errors}</strong>
      </div>
      <div>
        <span>Advertencias</span>
        <strong>${warnings}</strong>
      </div>
      <div>
        <span>PAC</span>
        <strong>${trv2Esc(pacLabel)}</strong>
      </div>
    </div>
    <div class="trv2-alert ${pacClass}">${trv2Esc(data.pac_mensaje || 'Validación previa: no timbra, no genera XML final y no llama PAC hasta confirmar.')}</div>
    <div class="trv2-alert trv2-alert-ok">Resumen generado. Revisa datos y errores antes de confirmar timbrado.</div>
    ${permitHtml}
    <div class="trv2-form-actions trv2-form-actions-inline">
      <button class="trv2-btn trv2-btn-primary" type="button" id="trv2-cp-confirm-stamp-btn" ${canStamp ? '' : 'disabled'} onclick="trv2ConfirmStampCartaPorte()">
        <i class="fa-solid fa-stamp"></i> Timbrar Carta Porte
      </button>
      <span class="trv2-muted">${trv2Esc(data.ready_to_stamp ? 'Se timbrará CFDI Traslado con Complemento Carta Porte 3.1, total $0 y moneda XXX.' : 'Corrige los errores antes de timbrar.')}</span>
    </div>
    ${trv2RenderCartaPorteDocument(preview, data)}
    <div class="trv2-preview-grid">
      ${trv2RenderPreviewBlock('Emisor / transportista', preview.emisor)}
      ${trv2RenderPreviewBlock('Cliente / receptor', preview.receptor)}
      ${trv2RenderPreviewBlock('Destino', preview.destino)}
      ${trv2RenderPreviewBlock('Mercancía', preview.mercancia)}
      ${trv2RenderPreviewBlock('Autotransporte', preview.autotransporte)}
      ${trv2RenderPreviewBlock('Operador', preview.figura_transporte)}
      ${trv2RenderPreviewBlock('Fechas', preview.fechas)}
      ${trv2RenderPreviewBlock('Ruta', preview.ruta)}
      ${trv2RenderPreviewBlock('Datos futuros para Control Volumétrico', preview.control_volumetrico_futuro)}
    </div>
    <section class="trv2-preview-validations">
      <h3>Validaciones</h3>
      ${validationHtml}
    </section>
  `;
}

function trv2SetCartaPorteStampBusy(busy) {
  const button = document.getElementById('trv2-cp-confirm-stamp-btn');
  if (!button) return;
  button.disabled = Boolean(busy);
  button.innerHTML = busy
    ? '<i class="fa-solid fa-spinner fa-spin"></i> Timbrando con SW...'
    : '<i class="fa-solid fa-stamp"></i> Timbrar Carta Porte';
}

function trv2PacErrorText(data = {}) {
  const detail = data.detail && typeof data.detail === 'object' ? data.detail : {};
  const detailText = typeof data.detail === 'string' ? data.detail : '';
  const response = data.pac_response || detail.pac_response || data.raw?.pac_response || detail.raw?.pac_response || {};
  const raw = data.raw?.raw || detail.raw?.raw || data.raw || detail.raw || {};
  const parsed = response.parsed_response_sw || raw.parsed_response_sw || raw.pac_response?.parsed_response_sw || {};
  const nestedResponse = raw.pac_response || {};
  const rawText = typeof response.raw_response_sw === 'string' ? response.raw_response_sw : '';
  const cleanRawText = rawText && !/[<][a-z!?/]/i.test(rawText) ? rawText.slice(0, 500) : '';
  return [
    detailText,
    detail.pac_detail,
    data.pac_detail,
    parsed.messageDetail,
    parsed.message,
    parsed.error,
    response.messageDetail,
    response.message,
    response.error,
    nestedResponse.messageDetail,
    nestedResponse.message,
    nestedResponse.error,
    raw.messageDetail,
    raw.message,
    raw.error,
    cleanRawText,
    detail.raw?.error,
    detail.error,
    detail.message,
    data.error,
    data.message,
  ].filter(Boolean).join(' · ') || 'SW Sapiens rechazó la Carta Porte sin detalle legible.';
}

function trv2RenderCartaPortePacError(data = {}) {
  const panel = document.getElementById('trv2-cp-preview-panel');
  if (!panel) return;
  const detail = data.detail && typeof data.detail === 'object' ? data.detail : {};
  const response = data.pac_response || detail.pac_response || data.raw?.pac_response || detail.raw?.pac_response || {};
  const ubicacionesXml = data.ubicaciones_xml || detail.ubicaciones_xml || data.raw?.ubicaciones_xml || detail.raw?.ubicaciones_xml || [];
  const status = response.status_code_sw ? `HTTP ${response.status_code_sw}` : 'Respuesta PAC';
  const endpoint = response.endpoint_sw || '';
  const ubicacionesHtml = Array.isArray(ubicacionesXml) && ubicacionesXml.length
    ? `<section class="trv2-preview-block">
        <h3>Ubicaciones enviadas</h3>
        ${ubicacionesXml.map(ubicacion => `
          <div class="trv2-preview-row">
            <span>${trv2Esc(ubicacion.tipo || 'Ubicación')}</span>
            <strong>${trv2Esc([
              ubicacion.id_ubicacion,
              ubicacion.nombre,
              ubicacion.codigo_postal ? `CP ${ubicacion.codigo_postal}` : '',
              ubicacion.estado ? `Estado ${ubicacion.estado}` : '',
            ].filter(Boolean).join(' · '))}</strong>
          </div>
        `).join('')}
      </section>`
    : '';
  panel.querySelector('#trv2-cp-confirm-stamp-btn')?.closest('.trv2-form-actions')?.remove();
  panel.querySelectorAll('.trv2-alert-ok').forEach(node => {
    if (/SW Sapiens listo|Resumen generado/i.test(node.textContent || '')) node.remove();
  });
  panel.querySelectorAll('[onclick="trv2ConfirmStampCartaPorte()"]').forEach(node => node.closest('.trv2-form-actions')?.remove());
  panel.querySelectorAll('.trv2-pac-error-card').forEach(node => node.remove());
  panel.insertAdjacentHTML('afterbegin', `
    <section class="trv2-pac-error-card">
      <div class="trv2-alert trv2-alert-warn">
        <strong>SW Sapiens rechazó la Carta Porte</strong><br>
        ${trv2Esc(trv2PacErrorText(data))}
      </div>
      <div class="trv2-alert trv2-alert-warn">
        Este intento ya quedó cerrado. Corrige catálogo/ruta y vuelve a crear el viaje para timbrar una Carta Porte limpia.
      </div>
      <div class="trv2-preview-grid">
        <section class="trv2-preview-block">
          <h3>Detalle PAC</h3>
          <div class="trv2-preview-row"><span>Estatus</span><strong>${trv2Esc(status)}</strong></div>
          ${endpoint ? `<div class="trv2-preview-row"><span>Endpoint</span><strong>${trv2Esc(endpoint)}</strong></div>` : ''}
        </section>
        ${ubicacionesHtml}
      </div>
    </section>
  `);
}

async function trv2ConfirmStampCartaPorte() {
  if (TRV2_CP_STAMP_IN_PROGRESS) {
    trv2Toast('Ya se está timbrando este movimiento. Espera la respuesta de SW.', 'info');
    return 'busy';
  }
  if (!TRV2_CP_PREVIEW?.ready_to_stamp) {
    trv2Toast('Corrige los errores del preview antes de timbrar.', 'error');
    return 'blocked';
  }
  if (!TRV2_CP_PREVIEW?.timbrado_habilitado) {
    trv2Toast('Timbrado no habilitado por validaciones pendientes.', 'error');
    return 'blocked';
  }
  const viajeId = Number(TRV2_CP_PREVIEW?.viaje_id || TRV2_CP_PREVIEW?.resumen?.viaje_id || TRV2_SELECTED_CP_TRIP_ID || 0);
  if (!viajeId) {
    trv2Toast('Selecciona el movimiento a timbrar.', 'error');
    return 'blocked';
  }
  TRV2_CP_STAMP_IN_PROGRESS = true;
  trv2SetCartaPorteStampBusy(true);
  trv2Toast('Timbrando Carta Porte con SW Sapiens...');
  let data = null;
  try {
    data = await trv2Api('POST', '/api/tr-v2/carta-porte/timbrar', {
      perfil_id: TRV2_PERFIL?.id || null,
      viaje_id: viajeId,
      confirmar: true,
    }, {allowError: true, timeoutMs: 90000});
  } finally {
    TRV2_CP_STAMP_IN_PROGRESS = false;
    trv2SetCartaPorteStampBusy(false);
  }
  if (!data?.ok) {
    const detail = data?.detail || data?.message || data?.error || 'No se pudo timbrar Carta Porte.';
    const detailErrors = Array.isArray(detail?.errors) ? detail.errors : [];
    const errors = (Array.isArray(data?.errors) ? data.errors : detailErrors)
      .map(item => item.mensaje || item.message || item.campo)
      .filter(Boolean)
      .join(' · ');
    const message = typeof detail === 'string' ? detail : (detail?.message || data?.message || 'No se pudo timbrar Carta Porte.');
    trv2Toast(errors || message, 'error');
    trv2RenderCartaPortePacError(data);
    trv2SetCartaPorteWorkflow('preview');
    return 'failed';
  }
  const cpValidation = data.validacion_carta_porte || {};
  const cpInvalid = data.status === 'ErrorValidacion' || cpValidation.ok === false || Boolean(data.warning);
  if (cpInvalid) {
    const errors = Array.isArray(cpValidation.errors) ? cpValidation.errors.filter(Boolean) : [];
    const warnings = Array.isArray(cpValidation.warnings) ? cpValidation.warnings.filter(Boolean) : [];
    const detailHtml = [...errors, ...warnings].length
      ? `<ul>${[...errors, ...warnings].map(item => `<li>${trv2Esc(item)}</li>`).join('')}</ul>`
      : '<p>SW devolvió un CFDI timbrado, pero el XML no trae un Complemento Carta Porte válido.</p>';
    trv2Toast(data.warning || 'CFDI timbrado, pero no validó como Carta Porte.', 'error');
    const panel = document.getElementById('trv2-cp-preview-panel');
    if (panel) {
      panel.querySelectorAll('.trv2-pac-error-card').forEach(node => node.remove());
      panel.insertAdjacentHTML('afterbegin', `
        <section class="trv2-pac-error-card">
          <div class="trv2-alert trv2-alert-warn">
            <strong>SW timbró un CFDI, pero no quedó como Carta Porte válida.</strong><br>
            ${trv2Esc(data.warning || 'SW devolvió un CFDI de ingreso/factura de flete, no una Carta Porte Traslado. No se guardó como Carta Porte.')}
          </div>
          <div class="trv2-preview-block">
            <h3>UUID recibido</h3>
            <div class="trv2-preview-row"><span>UUID CFDI</span><strong>${trv2Esc(data.uuid_sat || data.uuid_cfdi || '')}</strong></div>
            <div class="trv2-preview-row"><span>Estatus</span><strong>${trv2Esc(data.status || 'ErrorValidacion')}</strong></div>
          </div>
          <div class="trv2-alert trv2-alert-warn">${detailHtml}</div>
        </section>
      `);
    }
    await trv2LoadTrips();
    trv2PopulateCartaPorteTrips();
    await trv2LoadStampedCartaPorte({silent: true, force: true});
    trv2SetCartaPorteWorkflow('preview');
    return 'invalid';
  }
  trv2Toast(`Carta Porte timbrada. UUID: ${data.uuid_sat || data.uuid_cfdi || 'recibido'}`, 'success');
  if (typeof trv2ClearCartaPorteLoad === 'function') {
    trv2ClearCartaPorteLoad({silent: true, message: 'Carta Porte timbrada. Selecciona otra factura para analizar.'});
  }
  const panel = document.getElementById('trv2-cp-share-latest');
  if (panel) {
    const stampedViajeId = Number(data.viaje_id || viajeId || 0);
    const pdf = stampedViajeId ? `<button class="trv2-btn trv2-btn-secondary" type="button" onclick="trv2DownloadCartaPorteFile(${stampedViajeId}, 'pdf')"><i class="fa-solid fa-file-pdf"></i> PDF</button>` : '';
    const xml = stampedViajeId ? `<button class="trv2-btn trv2-btn-secondary" type="button" onclick="trv2DownloadCartaPorteFile(${stampedViajeId}, 'xml')"><i class="fa-solid fa-file-code"></i> XML</button>` : '';
    const canShare = stampedViajeId && matchMedia('(max-width: 720px)').matches
      && typeof navigator.share === 'function' && typeof navigator.canShare === 'function';
    const share = canShare ? `<button class="trv2-btn trv2-btn-primary" type="button" data-share-stamped onclick="trv2ShareCartaPorte(this, ${stampedViajeId})">Compartir PDF</button>` : '';
    panel.innerHTML = `
      <div class="trv2-alert trv2-alert-ok">
        Carta Porte timbrada correctamente. UUID: <b>${trv2Esc(data.uuid_sat || data.uuid_cfdi || '')}</b>
      </div>
      <div class="trv2-form-actions trv2-form-actions-inline">${share}${pdf}${xml}</div>
    `;
    panel.hidden = false;
    if (canShare) void trv2PrepareCartaPorteShare(panel.querySelector('[data-share-stamped]'), stampedViajeId);
  }
  await trv2LoadTrips();
  trv2PopulateCartaPorteTrips();
  await trv2LoadStampedCartaPorte({silent: true, force: true});
  trv2SetCartaPorteWorkflow('hoy');
  return 'stamped';
}

async function trv2PreviewCartaPorte(viajeId, permisoId = 0, options = {}) {
  const id = Number(viajeId || 0);
  if (!id) {
    trv2Toast('Elige un movimiento pendiente para timbrar Carta Porte.', 'error');
    return false;
  }
  TRV2_CP_PREVIEW = null;
  const data = await trv2Api('POST', '/api/tr-v2/carta-porte/preview', {
    perfil_id: TRV2_PERFIL?.id || null,
    viaje_id: id,
    tipo_cfdi: 'T',
  }, {allowError: true});
  if (!data?.ok) {
    trv2Toast(data?.detail || data?.message || 'No se pudo generar resumen Carta Porte.', 'error');
    return false;
  }
  TRV2_CP_PREVIEW = data;
  TRV2_CP_PREVIEW.viaje_id = id;
  TRV2_SELECTED_CP_TRIP_ID = id;
  if (!options.internal) {
    trv2SwitchTab('carta-porte');
    trv2RenderCartaPortePreview(data);
    trv2SetCartaPorteWorkflow('preview');
  }
  return true;
}

async function trv2StartCartaPorteStamp(viajeId = 0, options = {}) {
  const previewOk = await trv2PreviewCartaPorte(viajeId || 0, 0, {internal: Boolean(options.autoStamp)});
  if (!previewOk) return 'blocked';
  if (TRV2_CP_PREVIEW?.ready_to_stamp) {
    if (options.autoStamp) {
      trv2Toast('Datos validados. Timbrando Carta Porte...', 'success');
      return await trv2ConfirmStampCartaPorte();
    } else {
      trv2Toast('Datos validados. Presiona Timbrar Carta Porte para enviar a SW.', 'success');
    }
    return 'ready';
  }
  if (options.autoStamp) {
    trv2SwitchTab('carta-porte');
    trv2RenderCartaPortePreview(TRV2_CP_PREVIEW);
    trv2SetCartaPorteWorkflow('preview');
    trv2Toast('Faltan datos para timbrar. Revisa las validaciones.', 'error');
  }
  return 'blocked';
}

function trv2PreviewSelectedTrip() {
  trv2Toast('Usa el botón Timbrar de cada movimiento pendiente.', 'info');
}
