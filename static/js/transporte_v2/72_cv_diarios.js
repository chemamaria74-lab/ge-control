let trv2DailyRequest = 0;

function trv2DailyDownloadDocumentary(data, day) {
  const payload = {
    tipo: 'REVISION_DOCUMENTAL_NO_FISCAL', valido_sat: false,
    permiso: data.permiso, modalidad: data.modalidad, clave_instalacion: data.clave_instalacion,
    fecha: day.fecha, datos_documentales: day, bloqueos: data.bloqueos, incidencias_periodo: data.incidencias,
    composicion_gas_lp_configurada: data.composicion_gas_lp || null,
    nota: 'No contiene mediciones verificadas ni sustituye el reporte oficial SAT.'
  };
  const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], {type:'application/json;charset=utf-8'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'REVISION_NO_FISCAL_' + data.clave_instalacion + '_' + day.fecha + '.json';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function trv2DailyInvalidate() {
  trv2DailyRequest++;
  const results = document.getElementById('trv2-daily-results');
  if (results) results.hidden = true;
  const status = document.getElementById('trv2-daily-status');
  if (status) status.textContent = 'Selecciona una fecha y busca sus movimientos.';
  const button = document.getElementById('trv2-daily-review');
  if (button) button.disabled = false;
  const download = document.getElementById('trv2-daily-download');
  if (download) { download.disabled = true; download.onclick = null; }
}

function trv2DailyInit() {
  const period = document.getElementById('trv2-daily-period');
  if (!period) return;
  if (!period.value) {
    const now = new Date();
    period.value = now.getFullYear() + '-' + String(now.getMonth()+1).padStart(2,'0') + '-' + String(now.getDate()).padStart(2,'0');
  }
  const permit = document.getElementById('trv2-cv-permiso');
  if (permit && !permit.dataset.dailyListener) {
    permit.addEventListener('change', trv2DailyInvalidate);
    permit.dataset.dailyListener = '1';
  }
  trv2DailyInvalidate();
}

function trv2DailyShift(offset) {
  const input = document.getElementById('trv2-daily-period');
  if (!input?.value) return;
  const date = new Date(input.value + 'T12:00:00Z');
  if (Number.isNaN(date.getTime())) return;
  date.setUTCDate(date.getUTCDate() + offset);
  const next = date.toISOString().slice(0,10);
  if (next < input.min || next > input.max) return;
  input.value = next;
  trv2DailyInvalidate();
  trv2ReviewDaily();
}

function trv2DailyAddRow(tbody, values, empty = false) {
  const row = document.createElement('tr');
  for (const value of values) {
    const cell = document.createElement('td');
    cell.textContent = String(value ?? '—');
    if (empty) cell.colSpan = Number(tbody.dataset.columns || 1);
    row.appendChild(cell);
  }
  tbody.appendChild(row);
}

async function trv2ReviewDaily() {
  const permit = trv2CvSelectedPermitValue();
  const date = document.getElementById('trv2-daily-period')?.value || '';
  const status = document.getElementById('trv2-daily-status');
  const results = document.getElementById('trv2-daily-results');
  const button = document.getElementById('trv2-daily-review');
  if (!permit || !/^\d{4}-\d{2}-\d{2}$/.test(date)) {
    status.textContent = 'Selecciona permiso y fecha.';
    return;
  }
  const request = ++trv2DailyRequest;
  const oldProfile = TRV2_PERFIL?.id;
  const current = () => request === trv2DailyRequest && oldProfile === TRV2_PERFIL?.id && permit === trv2CvSelectedPermitValue() && date === document.getElementById('trv2-daily-period')?.value;
  results.hidden = true;
  button.disabled = true;
  status.textContent = 'Consultando entradas y salidas…';
  const [anio, mes, dia] = date.split('-');
  const query = new URLSearchParams({anio, mes, dia, num_permiso_cne: permit});
  try {
    const data = await trv2Api('GET', '/api/tr-v2/control-volumetrico/diarios/revisar?' + query.toString(), undefined, {force:true, silent:true, allowError:true});
    if (!current()) return;
    if (!data?.ok) throw new Error(trv2MessageText(data?.detail || data?.message || 'No se pudo consultar la fecha.'));
    const day = (data.dias || []).find(row => row.fecha === date);
    if (!day) throw new Error('No se recibió la información de la fecha seleccionada.');
    const fmt = v => Number(v || 0).toLocaleString('es-MX',{maximumFractionDigits:5});
    const set = (id, value) => { document.getElementById(id).textContent = String(value); };
    const label = new Date(date + 'T12:00:00Z').toLocaleDateString('es-MX',{day:'numeric',month:'long',year:'numeric',timeZone:'UTC'});
    set('trv2-daily-date-label',label);
    set('trv2-daily-equipment','Instalación ' + data.clave_instalacion + ' · ' + (data.equipo?.numero_autotanques || 0) + ' equipos clasificados');
    set('trv2-daily-in-liters',fmt(day.litros_recepcion_documental) + ' L');
    set('trv2-daily-out-liters',fmt(day.litros_entrega_documental) + ' L');
    set('trv2-daily-in-count',day.recepciones_documentales + ' cargas documentadas');
    set('trv2-daily-out-count',day.entregas_documentales + ' entregas documentadas');
    set('trv2-daily-opening',day.transito_inicial_documentado == null ? '—' : fmt(day.transito_inicial_documentado)+' L');
    set('trv2-daily-closing',day.transito_final_documentado == null ? '—' : fmt(day.transito_final_documentado)+' L');
    const pending = (day.viajes_pendientes_conciliacion || []).length;
    const balanceLabel = day.balance_documental_cuadra ? 'Balance de los movimientos documentados cuadrado.' : 'Balance documental pendiente de conciliación.';
    set('trv2-daily-balance',balanceLabel + (pending ? ' ' + pending + ' viajes sin conciliación completa; los saldos son parciales.' : '') + ' Los saldos teóricos solo incluyen viajes emparejados; no son mediciones.');
    const transit = document.getElementById('trv2-daily-transit');
    transit.replaceChildren();
    transit.dataset.columns = '5';
    for (const [label,trips] of [['Al inicio',day.viajes_transito_inicial],['Al cierre',day.viajes_transito_final]]) {
      for (const t of trips || []) trv2DailyAddRow(transit,[label,fmt(t.litros),t.fecha_carga,t.fecha_descarga,t.uuid]);
    }
    if (!transit.children.length) trv2DailyAddRow(transit,['Sin viajes emparejados cruzando el corte diario'],true);
    const month = data.conciliacion_mes || {};
    set('trv2-daily-month', 'Mes: ' + fmt(month.entradas) + ' L de entradas · ' + fmt(month.salidas) + ' L de salidas · ' + (month.pendientes_facturacion || []).length + ' viajes pendientes de Carta Ingreso · ' + (month.cuadra ? 'Balance documental cuadrado' : 'Requiere conciliación'));
    set('trv2-daily-blocks',(data.bloqueos || []).join(' '));
    set('trv2-daily-name',data.patron_nombre_sat || '');
    const equipment = document.getElementById('trv2-daily-equipment-list');
    equipment.replaceChildren();
    for (const item of data.equipo?.pendientes || []) {
      const li = document.createElement('li');
      li.textContent = (item.unidad || item.placas || item.id) + ': ' + item.motivo;
      equipment.appendChild(li);
    }
    const issues = document.getElementById('trv2-daily-issues');
    issues.textContent = (data.incidencias || []).join(' · ');
    issues.hidden = !(data.incidencias || []).length;
    set('trv2-daily-validation-label','Pendientes fiscales · ' + (data.equipo?.pendientes || []).length + ' equipos por confirmar');
    const products = document.getElementById('trv2-daily-products');
    products.replaceChildren();
    products.dataset.columns = '3';
    for (const p of day.productos || []) trv2DailyAddRow(products,[p.clave_producto+' · '+(p.descripciones || []).join(' / '),fmt(p.litros_recepcion_documental),fmt(p.litros_entrega_documental)]);
    if (!products.children.length) trv2DailyAddRow(products,['Sin productos documentados'],true);
    const tbody = document.getElementById('trv2-daily-rows');
    tbody.replaceChildren();
    tbody.dataset.columns = '6';
    const movements = [...(day.movimientos || [])].sort((a,b)=>String(a.fecha_hora).localeCompare(String(b.fecha_hora)));
    for (const m of movements) {
      const time = String(m.fecha_hora || '').split('T')[1] || String(m.fecha_hora || '');
      trv2DailyAddRow(tbody,[time,m.clave_producto+' · '+m.producto,m.tipo==='carga'?fmt(m.litros):'—',m.tipo==='descarga'?fmt(m.litros):'—',m.uuid_fiscal || m.uuid,m.fuente + (m.facturacion_pendiente ? ' · Pendiente Carta Ingreso' : '')]);
    }
    if (!movements.length) trv2DailyAddRow(tbody,['Sin movimientos documentados para esta fecha'],true);
    const download = document.getElementById('trv2-daily-download');
    download.disabled = false;
    download.onclick = () => { if (current()) trv2DailyDownloadDocumentary(data,day); };
    results.hidden = false;
    status.textContent = 'Revisión documental · Saldo teórico de los viajes en tránsito.';
  } catch (error) {
    if (current()) status.textContent = error.message;
  } finally {
    if (request === trv2DailyRequest) button.disabled = false;
  }
}
