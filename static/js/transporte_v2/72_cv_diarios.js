let trv2DailyRequest = 0;

function trv2DailyInvalidate() {
  trv2DailyRequest++;
  const results = document.getElementById('trv2-daily-results');
  if (results) results.hidden = true;
  const status = document.getElementById('trv2-daily-status');
  if (status) status.textContent = 'Selecciona el periodo y revisa sus documentos.';
  const button = document.getElementById('trv2-daily-review');
  if (button) button.disabled = false;
}

function trv2DailyInit() {
  const period = document.getElementById('trv2-daily-period');
  if (!period) return;
  if (!period.value) {
    const now = new Date();
    period.value = now.getFullYear() + '-' + String(now.getMonth()+1).padStart(2,'0');
  }
  const permit = document.getElementById('trv2-cv-permiso');
  if (permit && !permit.dataset.dailyListener) {
    permit.addEventListener('change', trv2DailyInvalidate);
    permit.dataset.dailyListener = '1';
  }
  trv2DailyInvalidate();
}

async function trv2ReviewDaily() {
  const permit = trv2CvSelectedPermitValue();
  const period = document.getElementById('trv2-daily-period')?.value || '';
  const status = document.getElementById('trv2-daily-status');
  const results = document.getElementById('trv2-daily-results');
  const button = document.getElementById('trv2-daily-review');
  if (!permit || !/^\d{4}-\d{2}$/.test(period)) {
    status.textContent = 'Selecciona permiso y periodo.';
    return;
  }
  const request = ++trv2DailyRequest;
  const oldProfile = TRV2_PERFIL?.id;
  results.hidden = true;
  button.disabled = true;
  status.textContent = 'Consultando Cartas Ingreso y movimientos externos…';
  const [anio, mes] = period.split('-');
  const query = new URLSearchParams({anio, mes, num_permiso_cne: permit});
  try {
    const data = await trv2Api('GET', '/api/tr-v2/control-volumetrico/diarios/revisar?' + query.toString(), undefined, {force:true, silent:true, allowError:true});
    if (request !== trv2DailyRequest || oldProfile !== TRV2_PERFIL?.id || permit !== trv2CvSelectedPermitValue()) return;
    if (!data?.ok) throw new Error(trv2MessageText(data?.detail || data?.message || 'No se pudo consultar el periodo.'));
    const fmt = v => Number(v || 0).toLocaleString('es-MX',{maximumFractionDigits:5});
    document.getElementById('trv2-daily-equipment').textContent = 'Instalación ' + data.clave_instalacion + ' · ' + (data.equipo?.numero_autotanques || 0) + ' equipos clasificados.';
    document.getElementById('trv2-daily-blocks').textContent = (data.bloqueos || []).join(' ');
    const issues = document.getElementById('trv2-daily-issues');
    issues.textContent = (data.incidencias || []).join(' · ');
    issues.hidden = !(data.incidencias || []).length;
    const tbody = document.getElementById('trv2-daily-rows');
    tbody.replaceChildren();
    for (const day of data.dias || []) {
      const row = document.createElement('tr');
      for (const value of [day.fecha, day.recepciones_documentales, fmt(day.litros_recepcion_documental), day.entregas_documentales, fmt(day.litros_entrega_documental), day.estado === 'sin_documentos' ? 'Sin documentos localizados' : 'Pendiente de medición']) {
        const td = document.createElement('td');
        td.textContent = String(value);
        row.appendChild(td);
      }
      tbody.appendChild(row);
    }
    results.hidden = false;
    status.textContent = 'Revisión documental completada. Los litros no constituyen lecturas de los medidores.';
  } catch (error) {
    if (request === trv2DailyRequest) status.textContent = error.message;
  } finally {
    if (request === trv2DailyRequest) button.disabled = false;
  }
}
