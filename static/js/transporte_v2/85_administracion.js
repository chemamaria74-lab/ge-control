let TRV2_PERMISO_PRODUCT_FILTER = '';
let TRV2_OPERATOR_DASHBOARD_TIMER = null;
let TRV2_PRODUCT_SCOPE_PROFILE = null;
const TRV2_PRODUCT_SCOPE_OPTIONS = [['gas_lp', 'Gas LP'], ['magna', 'Magna'], ['premium', 'Premium'], ['diesel', 'Diésel']];

function trv2EnabledProductOptions() {
  const flags = Number(TRV2_PERFIL?.id || 0) === TRV2_PRODUCT_SCOPE_PROFILE
    ? window.TRV2_TRANSPORTE_SETTINGS?.productos_habilitados : null;
  // Si no se pudo leer configuración, no ocultar datos existentes.
  return TRV2_PRODUCT_SCOPE_OPTIONS.filter(([key]) => !flags || flags[key] === true);
}

function trv2EnabledFamilyOptions() {
  const keys = trv2EnabledProductOptions().map(([key]) => key);
  return [['gas_lp', 'Gas LP'], ['petroliferos', 'Petrolíferos']].filter(([key]) =>
    key === 'gas_lp' ? keys.includes('gas_lp') : keys.some(value => value !== 'gas_lp'));
}

function trv2RenderProductScope() {
  const form = document.getElementById('trv2-product-scope-fields');
  if (!form) return;
  const loaded = Number(TRV2_PERFIL?.id || 0) === TRV2_PRODUCT_SCOPE_PROFILE;
  form.querySelectorAll('input[type="checkbox"]').forEach(input => {
    input.disabled = !loaded;
    input.checked = loaded && window.TRV2_TRANSPORTE_SETTINGS?.productos_habilitados?.[input.value] === true;
  });
  const summary = document.getElementById('trv2-product-scope-summary');
  if (summary) {
    summary.textContent = loaded ? 'Productos: ' + (trv2EnabledProductOptions().map(([, label]) => label).join(', ') || 'Sin productos') : '';
    summary.hidden = !loaded;
  }
}

function trv2ApplyProductScope(data, profileId) {
  if (Number(TRV2_PERFIL?.id || 0) !== profileId) return;
  window.TRV2_TRANSPORTE_SETTINGS = data || {};
  TRV2_PRODUCT_SCOPE_PROFILE = profileId;
  trv2RenderProductScope();
  trv2PopulatePermisoSelects();
  if (typeof trv2RenderPermisosRfc === 'function') trv2RenderPermisosRfc(window.TRV2_PERMISOS_RFC || []);
  if (typeof trv2RenderActiveCatalog === 'function') trv2RenderActiveCatalog();
  if (typeof trv2SyncOperatorTariffFamily === 'function') trv2SyncOperatorTariffFamily();
}

async function trv2EnsureProductScope() {
  const profileId = Number(TRV2_PERFIL?.id || 0);
  if (!profileId || profileId === TRV2_PRODUCT_SCOPE_PROFILE) return;
  TRV2_PRODUCT_SCOPE_PROFILE = null;
  window.TRV2_TRANSPORTE_SETTINGS = null;
  trv2RenderProductScope();
  const response = await trv2Api('GET', '/api/tr-v2/admin/settings', undefined, {silent: true, allowError: true});
  if (response?.ok && Number(TRV2_PERFIL?.id || 0) === profileId) {
    window.TRV2_TRANSPORTE_SETTINGS = response.data || {};
    TRV2_PRODUCT_SCOPE_PROFILE = profileId;
    trv2RenderProductScope();
    if (typeof trv2SyncOperatorTariffFamily === 'function') trv2SyncOperatorTariffFamily();
  }
}

function trv2PopulateOperatorAdminSelects() {
  const choferSelect = document.getElementById('trv2-admin-operator-chofer');
  if (choferSelect) {
    const current = choferSelect.value;
    const operadores = (TRV2_CATALOGS.operadores || []).filter(item => item.activo !== false);
    choferSelect.innerHTML = '<option value="">Seleccionar operador</option>' + operadores.map(item => (
      `<option value="${Number(item.id)}">${trv2Esc(item.nombre || `Operador #${item.id}`)}</option>`
    )).join('');
    if (current) choferSelect.value = current;
  }
}

function trv2SetAdminSubtab(name = 'configuracion') {
  if (!document.querySelector(`[data-admin-tab="${name}"]`)) name = 'configuracion';
  document.querySelectorAll('[data-admin-tab]').forEach(button => {
    button.classList.toggle('active', button.dataset.adminTab === name);
  });
  document.querySelectorAll('[data-admin-panel]').forEach(panel => {
    panel.classList.toggle('active', panel.dataset.adminPanel === name);
  });
  if (name === 'configuracion') {
    trv2LoadSettings();
    trv2LoadPermisosRfc();
  }
  if (name === 'usuarios-operador') trv2LoadOperatorAccesses();
  if (name === 'suscripcion') trv2LoadTransportSubscription();
}

async function trv2LoadTransportSubscription() {
  const kpis = document.getElementById('trv2-subscription-kpis');
  const checklist = document.getElementById('trv2-onboarding-checklist');
  const policy = document.getElementById('trv2-subscription-policy');
  const status = document.getElementById('trv2-subscription-status');
  const sync = document.getElementById('trv2-subscription-sync');
  if (kpis) kpis.innerHTML = '<article><span>Estado</span><strong>Cargando…</strong></article>';
  const data = await trv2Api('GET', '/api/tr-v2/admin/subscription-summary', undefined, {allowError: true, silent: true, force: true});
  if (!data?.ok) {
    if (kpis) kpis.innerHTML = `<article><span>Estado</span><strong>${trv2Esc(trv2MessageText(data?.detail || data?.message || 'No disponible'))}</strong></article>`;
    return;
  }
  const usage = data.usage || {};
  const limits = data.limits || {};
  const included = limits.timbres_included_monthly;
  const remaining = included == null ? 'Ilimitados / por contrato' : Number(usage.timbres_remaining || 0);
  const statusLabels = {active: 'Activa', trialing: 'Prueba', pending_activation: 'Pendiente de activar', suspended: 'Suspendida', pending: 'Pendiente'};
  if (status) {
    status.textContent = statusLabels[data.subscription_status] || data.subscription_status || 'Sin estado';
    status.classList.toggle('active', ['active', 'trialing'].includes(data.subscription_status));
    status.classList.toggle('warning', !['active', 'trialing'].includes(data.subscription_status));
  }
  if (kpis) kpis.innerHTML = `
    <article><span>Plan</span><strong>${trv2Esc(data.plan_name || 'Sin plan')}</strong></article>
    <article><span>Viajes fiscales incluidos</span><strong>${included == null ? 'Por contrato' : Number(included)}</strong></article>
    <article><span>Usados este mes</span><strong>${Number(usage.timbres_used || 0)}</strong></article>
    <article><span>Disponibles</span><strong>${trv2Esc(remaining)}</strong></article>
    <article><span>Renovación</span><strong>${trv2Esc(data.renews_on || data.expires_at || 'Según contrato')}</strong></article>`;
  if (sync) {
    sync.hidden = data.sync_status !== 'pending_reconciliation';
    sync.innerHTML = data.sync_status === 'pending_reconciliation'
      ? '<i class="fa-solid fa-triangle-exclamation"></i><div><strong>Pendiente de sincronizar con Super Admin</strong><span>GE Control debe relacionar el RFC de esta empresa con su suscripción comercial.</span></div>'
      : '';
  }
  if (policy) policy.textContent = data.enforcement === 'hard_limit'
    ? 'El plan bloquea nuevos timbrados al alcanzar el límite mensual.'
    : 'Medición informativa: los excedentes no se bloquean automáticamente y deben regirse por el contrato comercial.';
  if (checklist) checklist.innerHTML = (data.onboarding || []).map(item => `
    <article class="${item.complete ? 'complete' : 'pending'}">
      <i class="fa-solid ${item.complete ? 'fa-circle-check' : 'fa-circle-exclamation'}"></i>
      <div><strong>${trv2Esc(item.label)}</strong><span>${trv2Esc(item.detail || '')}</span></div>
    </article>`).join('');
}

function trv2AdminStatusLabel(status = '') {
  const value = String(status || '').toUpperCase();
  return {
    EN_CURSO: 'En ruta',
    EN_RUTA_ESTIMADA: 'En ruta (estimado)',
    DESCANSO: 'Descanso',
    FINALIZADO: 'Finalizado',
    SIN_INICIAR: 'Sin iniciar',
  }[value] || value || 'Sin estado';
}

function trv2RenderOperatorDashboard(data = {}) {
  const list = document.getElementById('trv2-operator-dashboard-main-list') || document.getElementById('trv2-operator-dashboard-list');
  const kpis = document.getElementById('trv2-operator-dashboard-main-kpis') || document.getElementById('trv2-operator-dashboard-kpis');
  const items = data.items || [];
  const summary = data.summary || {};
  if (kpis) {
    kpis.innerHTML = `
      <article><span>En ruta</span><strong>${Number(summary.en_ruta || 0)}</strong></article>
      <article><span>En descanso</span><strong>${Number(summary.en_descanso || 0)}</strong></article>
      <article><span>Incidencias</span><strong>${Number(summary.incidencias || 0)}</strong></article>
    `;
  }
  if (!list) return;
  if (!items.length) {
    list.innerHTML = '<div class="trv2-empty">Sin operadores en ruta en este momento.</div>';
    return;
  }
  list.innerHTML = items.map(item => {
    const events = item.eventos || [];
    const isPretrip = String(item.etapa || '').toUpperCase() === 'TRASLADO_VACIO' || !Number(item.viaje_id);
    const timeline = events.length
      ? `<ol>${events.map(ev => `
          <li>
            <span>${trv2Esc(ev.fecha || '')}</span>
            <strong>${trv2Esc(ev.accion || '')}</strong>
            <em>${trv2Esc(ev.descripcion || '')}${ev.etapa ? ` · ${trv2Esc(String(ev.etapa).replaceAll('_', ' ').toLowerCase())}` : ''}</em>
            ${ev.ubicacion?.lat != null && ev.ubicacion?.lng != null ? `<a href="https://www.google.com/maps?q=${encodeURIComponent(`${ev.ubicacion.lat},${ev.ubicacion.lng}`)}" target="_blank" rel="noopener">Ver mapa</a>` : ''}
          </li>
        `).join('')}</ol>`
      : '<div class="trv2-empty trv2-empty-compact">Sin eventos registrados.</div>';
    return `
      <article class="trv2-route-card">
        <div class="trv2-route-card-head">
          <div>
            <strong>${trv2Esc(item.operador_nombre || 'Operador')}</strong>
            <span>${isPretrip ? 'Recorrido vacío' : `Viaje #${trv2Esc(item.viaje_id || '')}`} · ${trv2Esc(item.origen || 'Origen')} → ${trv2Esc(item.destino || 'Destino')}</span>
          </div>
          <div class="trv2-route-card-actions">
            <em class="${String(item.estado || '').toUpperCase() === 'DESCANSO' ? 'warning' : 'active'}">${trv2Esc(trv2AdminStatusLabel(item.estado))}</em>
            ${isPretrip ? `<span class="trv2-status warning">Previo a carga</span>
              ${Number(item.access_id) > 0 ? `<button class="trv2-mini-btn trv2-mini-btn-danger" type="button"
                data-recorrido-iniciado-at="${trv2Esc(item.recorrido_iniciado_at || '')}"
                onclick="trv2AdminStopPretrip(this, ${Number(item.access_id)})">Detener recorrido</button>` : ''}` : `<button class="trv2-mini-btn trv2-mini-btn-danger" type="button" onclick="trv2AdminFinalizeTrip(${Number(item.viaje_id)})">
              <i class="fa-solid fa-flag-checkered"></i> Finalizar viaje
            </button>`}
          </div>
        </div>
        <div class="trv2-route-metrics">
          <div><span>Tiempo ruta</span><strong>${trv2Esc(item.tiempo_ruta || '—')}</strong></div>
          <div><span>Tiempo estado</span><strong>${trv2Esc(item.tiempo_estado || '—')}</strong></div>
          <div><span>Descansos</span><strong>${Number(item.descansos || 0)}</strong></div>
          <div><span>Incidencias</span><strong>${Number(item.incidencias || 0)}</strong></div>
        </div>
        <div class="trv2-route-context">
          <span><b>Producto</b> ${trv2Esc(item.producto || 'No capturado')}</span>
          <span><b>Vehículo</b> ${trv2Esc(item.vehiculo || 'No capturado')}</span>
          <span><b>Último evento</b> ${trv2Esc(item.ultimo_evento || '—')}</span>
        </div>
        <div class="trv2-route-timeline">${timeline}</div>
      </article>
    `;
  }).join('');
}

function trv2ResetOperatorDashboard() {
  if (TRV2_OPERATOR_DASHBOARD_TIMER) {
    clearTimeout(TRV2_OPERATOR_DASHBOARD_TIMER);
    TRV2_OPERATOR_DASHBOARD_TIMER = null;
  }
  const list = document.getElementById('trv2-operator-dashboard-main-list') || document.getElementById('trv2-operator-dashboard-list');
  const kpis = document.getElementById('trv2-operator-dashboard-main-kpis') || document.getElementById('trv2-operator-dashboard-kpis');
  if (kpis) kpis.innerHTML = '<article><span>En ruta</span><strong>0</strong></article><article><span>En descanso</span><strong>0</strong></article><article><span>Incidencias</span><strong>0</strong></article>';
  if (list) list.innerHTML = '<div class="trv2-empty">Presiona Buscar para consultar los operadores en ruta.</div>';
}

async function trv2LoadOperatorDashboard(options = {}) {
  if (!TRV2_ADMIN_READY) return;
  if (!options.search && !options.force) {
    trv2ResetOperatorDashboard();
    return;
  }
  const list = document.getElementById('trv2-operator-dashboard-main-list') || document.getElementById('trv2-operator-dashboard-list');
  if (list) list.innerHTML = '<div class="trv2-empty">Cargando operadores en ruta...</div>';
  const data = await trv2Api('GET', '/api/tr-v2/operator/dashboard', undefined, {allowError: true, silent: true});
  if (!data?.ok) {
    if (list) list.innerHTML = `<div class="trv2-empty">${trv2Esc(data?.detail || data?.message || 'No se pudo cargar el dashboard operador.')}</div>`;
    return;
  }
  trv2RenderOperatorDashboard(data);
}

async function trv2AdminStopPretrip(button, accessId) {
  if (button.disabled) return;
  button.disabled = true;
  const label = button.textContent;
  button.textContent = 'Deteniendo…';
  try {
    const data = await trv2Api('POST', `/api/tr-v2/operator/dashboard/pretrip/${accessId}/stop`, {
      nota: 'Detenido manualmente por administración.',
      recorrido_iniciado_at: button.dataset.recorridoIniciadoAt,
    });
    if (!data?.ok) return;
    trv2Toast('Recorrido detenido por administración.', 'success');
    await trv2LoadOperatorDashboard({search: true, force: true});
  } finally {
    button.textContent = label;
    button.disabled = false;
  }
}

async function trv2AdminFinalizeTrip(viajeId) {
  if (!viajeId) return;
  if (!confirm('¿Finalizar este viaje desde administración? Se cerrará la bitácora activa y dejará de acumular tiempo.')) return;
  const data = await trv2Api('POST', `/api/tr-v2/operator/dashboard/${Number(viajeId)}/finalize`, {
    nota: 'Finalizado manualmente por administración.',
  });
  if (!data?.ok) return;
  trv2Toast('Viaje finalizado por administración.', 'success');
  await trv2LoadOperatorDashboard({search: true, force: true});
}

function trv2RenderOperatorAccesses(items = []) {
  const list = document.getElementById('trv2-operator-access-list');
  if (!list) return;
  if (!items.length) {
    list.innerHTML = '<div class="trv2-empty">Sin accesos operador para esta empresa.</div>';
    return;
  }
  list.innerHTML = items.map(item => {
    const isActive = String(item.status || '').toLowerCase() === 'activo';
    const lastUsed = trv2DisplayDate(item.last_used_at, {withTime: true, fallback: 'Sin ingreso'});
    const expires = item.expires_at
      ? ` · Vigencia: ${trv2Esc(trv2DisplayDate(item.expires_at, {withTime: true, fallback: item.expires_at}))}`
      : '';
    const locked = Boolean(item.locked_until);
    return `
    <article class="trv2-operator-access-row">
      <div class="trv2-operator-access-identity">
        <strong>${trv2Esc(item.chofer_nombre || `Operador #${item.chofer_id || ''}`)}</strong>
        <span><b>${trv2Esc(item.usuario || 'Usuario pendiente')}</b> · Último ingreso: ${trv2Esc(lastUsed)}${expires}</span>
        ${locked ? `<span class="trv2-access-lock"><i class="fa-solid fa-lock"></i> Bloqueado hasta ${trv2Esc(trv2DisplayDate(item.locked_until, {withTime: true, fallback: item.locked_until}))}</span>` : ''}
      </div>
      <em class="${isActive ? 'active' : ''}">${trv2Esc(item.status || 'Sin estado')}</em>
      <div class="trv2-operator-access-actions">
        <button class="trv2-mini-btn" type="button" onclick="trv2ResetOperatorPassword(${Number(item.id)})"><i class="fa-solid fa-key"></i> Contraseña</button>
        ${locked ? `<button class="trv2-mini-btn" type="button" onclick="trv2UnlockOperatorAccess(${Number(item.id)})"><i class="fa-solid fa-lock-open"></i> Desbloquear</button>` : ''}
        ${isActive ? `<button class="trv2-mini-btn" type="button" onclick="trv2DeactivateOperatorAccess(${Number(item.id)})">Desactivar</button>` : ''}
        <button class="trv2-mini-btn trv2-mini-btn-danger" type="button" onclick="trv2DeleteOperatorAccess(${Number(item.id)})">Revocar</button>
      </div>
    </article>
  `;
  }).join('');
}

async function trv2ResetOperatorPassword(accessId) {
  const password = prompt('Escribe la nueva contraseña del operador (mínimo 8 caracteres):') || '';
  if (!password) return;
  if (password.length < 8) {
    trv2Toast('La contraseña debe tener al menos 8 caracteres.', 'error');
    return;
  }
  const data = await trv2Api('POST', `/api/tr-v2/operator/accesses/${Number(accessId)}/reset-password`, {
    perfil_id: TRV2_PERFIL?.id || null,
    password,
  }, {allowError: true});
  if (!data?.ok) {
    trv2Toast(data?.detail || data?.message || 'No se pudo restablecer la contraseña.', 'error');
    return;
  }
  alert(`Contraseña nueva: ${data.password || password}\n\nEntrégala al operador. La sesión anterior fue cerrada.`);
  trv2Toast('Contraseña restablecida y sesión anterior cerrada.', 'success');
}

async function trv2UnlockOperatorAccess(accessId) {
  const data = await trv2Api('POST', `/api/tr-v2/operator/accesses/${Number(accessId)}/unlock`, {
    perfil_id: TRV2_PERFIL?.id || null,
  }, {allowError: true});
  if (!data?.ok) {
    trv2Toast(data?.detail || data?.message || 'No se pudo desbloquear el acceso.', 'error');
    return;
  }
  trv2Toast('Acceso desbloqueado.', 'success');
}

async function trv2LoadOperatorAccesses() {
  if (!TRV2_ADMIN_READY) return;
  const data = await trv2Api('GET', '/api/tr-v2/operator/accesses', undefined, {silent: true});
  trv2RenderOperatorAccesses(data?.items || []);
}

function trv2SuggestOperatorUsername() {
  const select = document.getElementById('trv2-admin-operator-chofer');
  const input = document.getElementById('trv2-admin-operator-user');
  if (!select || !input || input.value.trim()) return;
  const option = select.options[select.selectedIndex];
  const name = String(option?.textContent || 'operador')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .toLowerCase().replace(/[^a-z0-9]+/g, '.').replace(/^\.+|\.+$/g, '');
  const firstTwo = name.split('.').filter(Boolean).slice(0, 2).join('.') || 'operador';
  if (select.value) input.value = `${firstTwo}.${Number(select.value)}`;
}

async function trv2CreateOperatorAccess(event) {
  event.preventDefault();
  const result = document.getElementById('trv2-operator-access-result');
  const choferId = Number(document.getElementById('trv2-admin-operator-chofer')?.value || 0);
  const usuario = document.getElementById('trv2-admin-operator-user')?.value.trim() || '';
  const token = document.getElementById('trv2-admin-operator-pin')?.value || '';
  const active = document.getElementById('trv2-admin-operator-active')?.value !== 'false';
  if (!choferId) {
    trv2Toast('Selecciona un operador/chofer.', 'error');
    return;
  }
  if (token.length < 8) {
    trv2Toast('La contraseña debe tener al menos 8 caracteres.', 'error');
    return;
  }
  const data = await trv2Api('POST', '/api/tr-v2/operator/accesses', {
    perfil_id: TRV2_PERFIL?.id || null,
    chofer_id: choferId,
    usuario,
    token,
    activo: active,
  });
  if (!data?.ok) return;
  if (result) {
    result.hidden = false;
    result.innerHTML = `
      <strong>Acceso creado</strong>
      <span>Entrega estas credenciales al operador. La contraseña sólo se muestra en este momento.</span>
      <code>Usuario: ${trv2Esc(data.item?.usuario || usuario)}</code>
      <code>Contraseña: ${trv2Esc(data.password || '')}</code>
      <a class="trv2-btn trv2-btn-ghost" href="${trv2Esc(data.operator_url || '/transporte-v2/login-operador')}" target="_blank" rel="noopener">Abrir login operador</a>
    `;
  }
  trv2Toast('Acceso operador creado.', 'success');
  await trv2LoadOperatorAccesses();
}

async function trv2DeactivateOperatorAccess(accessId) {
  if (!accessId) return;
  const data = await trv2Api('POST', `/api/tr-v2/operator/accesses/${Number(accessId)}/deactivate`, {});
  if (data?.ok) {
    trv2Toast('Acceso operador desactivado.', 'success');
    await trv2LoadOperatorAccesses();
  }
}

async function trv2DeleteOperatorAccess(accessId) {
  if (!accessId) return;
  const typed = prompt('Se revocará inmediatamente el acceso y se conservará el historial. Escribe REVOCAR para confirmar.');
  if (typed !== 'REVOCAR') return;
  const data = await trv2Api('POST', `/api/tr-v2/operator/accesses/${Number(accessId)}/eliminar`, {
    perfil_id: TRV2_PERFIL?.id || null,
    chofer_id: null,
    token: '',
  }, {allowError: true});
  if (data?.ok) {
    trv2Toast('Acceso revocado; el historial se conserva.', 'success');
    await trv2LoadOperatorAccesses();
  } else {
    trv2Toast(data?.detail || data?.message || 'No se pudo revocar el acceso operador.', 'error');
  }
}

function trv2SettingsPayloadFromForm() {
  return {
    perfil_fiscal: {
      rfc_contribuyente: document.getElementById('trv2-set-rfc')?.value.trim().toUpperCase() || '',
      nombre_fiscal: document.getElementById('trv2-set-nombre')?.value.trim() || '',
      cp_fiscal: document.getElementById('trv2-set-cp')?.value.trim() || '',
      regimen_fiscal: document.getElementById('trv2-set-regimen')?.value.trim() || '',
      rfc_representante_legal: document.getElementById('trv2-set-rfc-rep')?.value.trim().toUpperCase() || '',
      logo_url: document.getElementById('trv2-set-logo')?.value.trim() || '',
      logo_data_url: document.getElementById('trv2-set-logo')?.value.trim() || '',
      pdf_header_color: document.getElementById('trv2-set-pdf-header-color')?.value.trim() || '#6B7280',
      pdf_header_text_color: document.getElementById('trv2-set-pdf-header-text-color')?.value.trim() || '#FFFFFF',
      pdf_title_color: document.getElementById('trv2-set-pdf-title-color')?.value.trim() || '#4B5563',
      pdf_declaration_contact_phones: document.getElementById('trv2-set-pdf-declaration-phones')?.value.trim() || '',
    },
    facturacion: {
      ...(window.TRV2_TRANSPORTE_SETTINGS?.facturacion || {}),
      clave_prodserv_carta_ingreso: document.getElementById('trv2-set-ci-clave-prodserv')?.value.trim() || '78101802',
      iva_flete_pct: Number(document.getElementById('trv2-set-flete-iva')?.value ?? 16),
      retencion_flete_pct: Number(document.getElementById('trv2-set-flete-retencion')?.value ?? 4),
    },
    pago_operadores: {
      ...(window.TRV2_TRANSPORTE_SETTINGS?.pago_operadores || {}),
      periodo_predeterminado: document.getElementById('trv2-set-operator-payment-period')?.value || 'quincenal',
    },
  };
}

function trv2SetSettingsEditing(editing) {
  const form = document.getElementById('trv2-admin-settings-form');
  const fields = document.getElementById('trv2-settings-fields');
  const edit = document.getElementById('trv2-settings-edit');
  if (form) form.hidden = !editing;
  if (fields) fields.disabled = !editing;
  if (edit) {
    edit.setAttribute('aria-expanded', String(editing));
    edit.textContent = editing ? 'Cerrar configuración' : 'Editar configuración';
  }
}

function trv2ToggleSettingsEditor() {
  const form = document.getElementById('trv2-admin-settings-form');
  if (!form) return;
  if (form.hidden) trv2SetSettingsEditing(true);
  else trv2FillSettingsForm(window.TRV2_TRANSPORTE_SETTINGS);
}

function trv2FillSettingsForm(data = {}) {
  trv2SetSettingsEditing(false);
  trv2ApplyProductScope(data, Number(TRV2_PERFIL?.id || 0));
  const perfil = data.perfil_fiscal || {};
  const facturacion = data.facturacion || {};
  const summary = document.getElementById('trv2-settings-summary');
  if (summary) {
    const iva = facturacion.iva_flete_pct ?? 16;
    const retencion = facturacion.retencion_flete_pct ?? 4;
    summary.textContent = [perfil.nombre_fiscal, perfil.rfc_contribuyente, `IVA ${iva}%`, `Retención ${retencion}%`].filter(Boolean).join(' · ');
    summary.hidden = false;
  }
  const pagoOperadores = data.pago_operadores || {};
  const pairs = [
    ['trv2-set-rfc', perfil.rfc_contribuyente],
    ['trv2-set-nombre', perfil.nombre_fiscal],
    ['trv2-set-cp', perfil.cp_fiscal],
    ['trv2-set-regimen', perfil.regimen_fiscal],
    ['trv2-set-rfc-rep', perfil.rfc_representante_legal],
    ['trv2-set-ci-clave-prodserv', facturacion.clave_prodserv_carta_ingreso || '78101802'],
    ['trv2-set-flete-iva', facturacion.iva_flete_pct ?? 16],
    ['trv2-set-flete-retencion', facturacion.retencion_flete_pct ?? 4],
    ['trv2-set-operator-payment-period', pagoOperadores.periodo_predeterminado || 'quincenal'],
    ['trv2-set-logo', perfil.logo_data_url || perfil.logo_url],
    ['trv2-set-pdf-header-color', perfil.pdf_header_color || perfil.color_encabezado_pdf || '#6B7280'],
    ['trv2-set-pdf-header-text-color', perfil.pdf_header_text_color || perfil.color_texto_encabezado_pdf || '#FFFFFF'],
    ['trv2-set-pdf-title-color', perfil.pdf_title_color || perfil.color_titulos_pdf || '#4B5563'],
    ['trv2-set-pdf-declaration-phones', perfil.pdf_declaration_contact_phones || perfil.declaration_contact_phones || perfil.telefono_contacto_carta_porte || ''],
  ];
  pairs.forEach(([id, value]) => {
    const el = document.getElementById(id);
    if (el) el.value = value ?? '';
  });
  trv2RenderLogoPreview(perfil.logo_data_url || perfil.logo_url || '');
}

function trv2CurrentFiscalSettings() {
  const saved = window.TRV2_TRANSPORTE_SETTINGS?.perfil_fiscal || {};
  return {
    rfc: document.getElementById('trv2-set-rfc')?.value.trim().toUpperCase() || saved.rfc_contribuyente || '',
    nombre: document.getElementById('trv2-set-nombre')?.value.trim() || saved.nombre_fiscal || '',
  };
}

function trv2ApplyFiscalIdentityToPermisoForm() {
  const fiscal = trv2CurrentFiscalSettings();
  const rfc = document.getElementById('trv2-permiso-rfc');
  const nombre = document.getElementById('trv2-permiso-nombre');
  if (rfc && !rfc.value) rfc.value = fiscal.rfc || '';
  if (nombre && !nombre.value) nombre.value = fiscal.nombre || '';
}

function trv2RenderLogoPreview(value) {
  const img = document.getElementById('trv2-logo-preview');
  const empty = document.getElementById('trv2-logo-empty');
  if (!img || !empty) return;
  if (value) {
    img.src = value;
    img.hidden = false;
    empty.hidden = true;
  } else {
    img.removeAttribute('src');
    img.hidden = true;
    empty.hidden = false;
  }
}

function trv2PreviewLogoFile(event) {
  const file = event.target?.files?.[0];
  if (!file) return;
  if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) {
    trv2Toast('El logo debe ser PNG, JPG o WebP.', 'error');
    event.target.value = '';
    return;
  }
  if (file.size > 500 * 1024) {
    trv2Toast('El logo debe pesar menos de 500 KB.', 'error');
    event.target.value = '';
    return;
  }
  const reader = new FileReader();
  reader.onload = () => {
    const value = String(reader.result || '');
    const hidden = document.getElementById('trv2-set-logo');
    if (hidden) hidden.value = value;
    trv2RenderLogoPreview(value);
  };
  reader.readAsDataURL(file);
}

function trv2RemoveLogo() {
  const hidden = document.getElementById('trv2-set-logo');
  const file = document.getElementById('trv2-set-logo-file');
  if (hidden) hidden.value = '';
  if (file) file.value = '';
  trv2RenderLogoPreview('');
}

async function trv2LoadSettings() {
  const status = document.getElementById('trv2-settings-status');
  const profileId = Number(TRV2_PERFIL?.id || 0);
  const data = await trv2Api('GET', '/api/tr-v2/admin/settings', undefined, {allowError: true, silent: true});
  if (Number(TRV2_PERFIL?.id || 0) !== profileId) return;
  if (data?.ok) {
    trv2FillSettingsForm(data.data || {});
    if (status) status.textContent = '';
  } else if (status) {
    status.textContent = data?.detail || data?.message || 'No se pudo cargar configuración.';
  }
}

async function trv2SaveSettings(event) {
  event.preventDefault();
  if (document.getElementById('trv2-settings-fields')?.disabled) return;
  const profileId = Number(TRV2_PERFIL?.id || 0);
  if (!profileId || TRV2_PRODUCT_SCOPE_PROFILE !== profileId) return trv2Toast('Espera a que se cargue la configuración.', 'error');
  const scope = document.getElementById('trv2-product-scope-fields');
  const flags = Object.fromEntries(TRV2_PRODUCT_SCOPE_OPTIONS.map(([key]) => [key, Boolean(scope?.querySelector('input[value="' + key + '"]')?.checked)]));
  if (!Object.values(flags).some(Boolean)) return trv2Toast('Selecciona al menos un producto.', 'error');
  const invalidRfc = [...event.target.querySelectorAll('[data-rfc-field]')].find(input => input.value.trim() && !trv2ValidRfc(input.value));
  if (invalidRfc) {
    invalidRfc.focus();
    trv2Toast('RFC inválido en configuración.', 'error');
    return;
  }
  const data = await trv2Api('POST', '/api/tr-v2/admin/settings', {
    perfil_id: profileId,
    data: {...trv2SettingsPayloadFromForm(), productos_habilitados: flags},
  }, {allowError: true});
  if (Number(TRV2_PERFIL?.id || 0) !== profileId) return;
  if (data?.ok) {
    trv2Toast('Configuración Transporte guardada.', 'success');
    trv2FillSettingsForm(data.data || {});
  } else {
    trv2Toast(data?.detail || data?.message || 'No se pudo guardar configuración.', 'error');
  }
}

function trv2PopulatePermisoSelects() {
  const origen = document.getElementById('trv2-permiso-origen');
  const producto = document.getElementById('trv2-permiso-producto-default');
  const alcance = document.getElementById('trv2-permiso-producto');
  if (origen) origen.innerHTML = trv2CatalogOptions('origenes', 'Opcional');
  if (producto) producto.innerHTML = trv2CatalogOptions('productos', 'Opcional');
  if (alcance) {
    const current = alcance.value;
    alcance.innerHTML = '<option value="">Seleccionar producto</option>' + trv2PermisoProductOptions().map(option => (
      `<option value="${trv2Esc(option.value)}">${trv2Esc(option.label)}</option>`
    )).join('');
    if (current && [...alcance.options].some(option => option.value === current)) alcance.value = current;
    else if (trv2PermisoProductOptions().length === 1) alcance.value = trv2PermisoProductOptions()[0].value;
  }
}

function trv2ClearPermisoForm(options = {}) {
  const form = document.getElementById('trv2-permiso-form');
  if (form) {
    form.reset();
    form.classList.remove('is-open');
    const title = form.querySelector('.trv2-form-title strong');
    if (title) title.textContent = 'Nuevo permiso CRE transportista';
  }
  const id = document.getElementById('trv2-permiso-id');
  if (id) id.value = '';
  const tipo = document.getElementById('trv2-permiso-tipo');
  if (tipo) tipo.value = 'Transportista';
  if (form && options.hide !== false) form.hidden = true;
}

function trv2NewPermisoRfc() {
  trv2ClearPermisoForm({hide: false});
  trv2ApplyFiscalIdentityToPermisoForm();
  const alcance = document.getElementById('trv2-permiso-producto');
  if (alcance && TRV2_PERMISO_PRODUCT_FILTER) {
    const option = trv2PermisoProductOptions().find(item => item.key === TRV2_PERMISO_PRODUCT_FILTER);
    if (option) alcance.value = option.value;
  }
  const form = document.getElementById('trv2-permiso-form');
  if (form) {
    form.hidden = false;
    form.classList.add('is-open');
    form.scrollIntoView({behavior: 'smooth', block: 'start'});
  }
  document.getElementById('trv2-permiso-producto')?.focus();
}

function trv2PermisoPayloadFromForm() {
  trv2ApplyFiscalIdentityToPermisoForm();
  return {
    tipo: document.getElementById('trv2-permiso-tipo')?.value || 'Transportista',
    rfc: document.getElementById('trv2-permiso-rfc')?.value.trim().toUpperCase() || '',
    nombre: document.getElementById('trv2-permiso-nombre')?.value.trim() || '',
    producto: document.getElementById('trv2-permiso-producto')?.value || '',
    permiso_cre: document.getElementById('trv2-permiso-cre')?.value.trim() || '',
    permiso_almacenamiento_terminal: document.getElementById('trv2-permiso-alm')?.value.trim() || '',
    origen_default_id: Number(document.getElementById('trv2-permiso-origen')?.value || 0) || null,
    producto_default_id: Number(document.getElementById('trv2-permiso-producto-default')?.value || 0) || null,
    activo: document.getElementById('trv2-permiso-activo')?.value !== 'false',
  };
}

function trv2FillPermisoForm(item = {}) {
  const form = document.getElementById('trv2-permiso-form');
  if (form) {
    form.hidden = false;
    form.classList.add('is-open');
    const title = form.querySelector('.trv2-form-title strong');
    if (title) title.textContent = 'Editar permiso CRE transportista';
  }
  const set = (id, value) => {
    const el = document.getElementById(id);
    if (el) el.value = value ?? '';
  };
  set('trv2-permiso-id', item.id || '');
  set('trv2-permiso-tipo', item.tipo || 'Transportista');
  set('trv2-permiso-rfc', item.rfc || '');
  set('trv2-permiso-nombre', item.nombre || '');
  set('trv2-permiso-producto', item.producto || '');
  set('trv2-permiso-cre', item.permiso_cre || item.permiso || '');
  set('trv2-permiso-alm', item.permiso_almacenamiento_terminal || '');
  set('trv2-permiso-origen', item.origen_default_id || '');
  set('trv2-permiso-producto-default', item.producto_default_id || '');
  set('trv2-permiso-activo', item.activo === false ? 'false' : 'true');
  document.getElementById('trv2-permiso-producto')?.focus();
}

function trv2AdminNormalizeText(value) {
  return String(value || '')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .trim().toLowerCase();
}

function trv2AdminNormalizeProduct(value) {
  const text = trv2AdminNormalizeText(value).replace(/[._-]/g, ' ');
  const compact = text.replace(/\s+/g, '');
  if (compact.includes('gaslp') || compact.includes('gaslicuado')) return 'gas_lp';
  if (compact.includes('magna')) return 'magna';
  if (compact.includes('premium')) return 'premium';
  if (compact.includes('diesel')) return 'diesel';
  if (compact.includes('petrolif') || compact.includes('gasolina')) return 'petroliferos';
  return compact;
}

function trv2PermisoProductOptions() {
  return trv2EnabledFamilyOptions().map(([key, label]) => ({value: label, label, key}));
}

function trv2PermisoAllowedProductKeys(item = {}) {
  const meta = item.metadata && typeof item.metadata === 'object' ? item.metadata : {};
  const primaryProduct = item.producto || meta.producto || item.tipo_producto || meta.tipo_producto || '';
  const primaryKey = trv2AdminNormalizeProduct(primaryProduct);
  if (primaryKey) {
    const keys = new Set([primaryKey]);
    if (primaryKey === 'petroliferos') {
      keys.add('magna');
      keys.add('premium');
      keys.add('diesel');
    }
    return keys;
  }
  const values = [
    item.alcance,
    item.familia_producto,
    ...(Array.isArray(item.familias_producto) ? item.familias_producto : []),
    ...(Array.isArray(item.productos_permitidos) ? item.productos_permitidos : []),
    meta.producto,
    meta.tipo_producto,
    meta.alcance,
    meta.familia_producto,
    ...(Array.isArray(meta.familias_producto) ? meta.familias_producto : []),
    ...(Array.isArray(meta.productos_permitidos) ? meta.productos_permitidos : []),
  ].filter(Boolean);
  const keys = new Set(values.map(trv2AdminNormalizeProduct).filter(Boolean));
  if (keys.has('petroliferos')) {
    keys.add('magna');
    keys.add('premium');
    keys.add('diesel');
  }
  return keys;
}

function trv2PermisoMatchesProductFilter(item = {}) {
  if (!TRV2_PERMISO_PRODUCT_FILTER) return true;
  const keys = trv2PermisoAllowedProductKeys(item);
  if (TRV2_PERMISO_PRODUCT_FILTER === 'gas_lp') return keys.has('gas_lp');
  if (TRV2_PERMISO_PRODUCT_FILTER === 'petroliferos') {
    return ['petroliferos', 'magna', 'premium', 'diesel'].some(key => keys.has(key));
  }
  return keys.has(TRV2_PERMISO_PRODUCT_FILTER);
}

function trv2SetPermisoProductFilter(value) {
  TRV2_PERMISO_PRODUCT_FILTER = value || '';
  trv2RenderPermisosRfc(window.TRV2_PERMISOS_RFC || []);
}

function trv2RenderPermisoProductTabs(items = []) {
  const options = trv2PermisoProductOptions();
  if (!options.some(option => option.key === TRV2_PERMISO_PRODUCT_FILTER)) TRV2_PERMISO_PRODUCT_FILTER = options[0]?.key || '';
  return `
    <div class="trv2-inline-tabs" role="tablist" aria-label="Permisos por producto">
      ${options.map(option => {
        const count = items.filter(item => {
          const keys = trv2PermisoAllowedProductKeys(item);
          if (option.key === 'gas_lp') return keys.has('gas_lp');
          return ['petroliferos', 'magna', 'premium', 'diesel'].some(key => keys.has(key));
        }).length;
        return `
          <button class="trv2-subtab ${TRV2_PERMISO_PRODUCT_FILTER === option.key ? 'active' : ''}" type="button" onclick="trv2SetPermisoProductFilter('${trv2Esc(option.key)}')">
            ${trv2Esc(option.label)} <span>${Number(count).toLocaleString('es-MX')}</span>
          </button>
        `;
      }).join('')}
    </div>
  `;
}

function trv2IsTransportistaPermiso(item = {}) {
  const tipo = trv2AdminNormalizeText(item.tipo);
  return ['cliente', 'transportista', 'permisionario', 'razon social', 'razon_social'].includes(tipo);
}

function trv2PermisoUniqueItems(items = []) {
  const seen = new Set();
  return items.filter(item => {
    const families = [...trv2PermisoAllowedProductKeys(item)].sort().join(',');
    const key = [
      trv2AdminNormalizeText(item.tipo),
      String(item.rfc || '').replace(/\s+/g, '').toUpperCase(),
      String(item.permiso_cre || item.permiso || '').replace(/\s+/g, '').toUpperCase(),
      families || trv2AdminNormalizeText(item.producto),
    ].join('|');
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function trv2OpenLpgComposition(itemId) {
  const item = (window.TRV2_PERMISOS_RFC || []).find(row => Number(row.id) === Number(itemId));
  if (!item || item.activo === false || trv2AdminNormalizeProduct(item.producto) !== 'gas_lp') return;
  const form = document.getElementById('trv2-lpg-composition-form');
  form.reset();
  form.dataset.profile = String(TRV2_PERFIL?.id || '');
  document.getElementById('trv2-lpg-permit-id').value = item.id;
  document.getElementById('trv2-lpg-permit-label').textContent = item.permiso_cre;
  const now = new Date();
  const period = now.getFullYear() + '-' + String(now.getMonth()+1).padStart(2,'0');
  const months = Object.keys(item.metadata?.covol_composiciones_gas_lp || {}).sort();
  const month = months.includes(period) ? period : (months[months.length-1] || period);
  const select = document.getElementById('trv2-lpg-saved-month');
  select.replaceChildren(new Option('Elegir otro periodo', ''));
  for (const saved of months) {
    const verified = item.metadata.covol_composiciones_gas_lp[saved]?.confirmado === true;
    select.add(new Option(saved + (verified ? ' · respaldada' : ' · pendiente'), saved));
  }
  select.value = months.includes(month) ? month : '';
  document.getElementById('trv2-lpg-desde').value = month;
  document.getElementById('trv2-lpg-hasta').value = month;
  trv2FillLpgComposition(month);
  form.hidden = false;
  form.scrollIntoView({behavior:'smooth', block:'start'});
}

function trv2UpdateLpgTotal() {
  const p = Number(document.getElementById('trv2-lpg-propano')?.value || 0);
  const b = Number(document.getElementById('trv2-lpg-butano')?.value || 0);
  const total = document.getElementById('trv2-lpg-total');
  if (!total) return;
  const value = Math.round((p+b)*100)/100;
  total.textContent = value.toLocaleString('es-MX',{maximumFractionDigits:2}) + '%';
  total.closest('.trv2-lpg-total')?.classList.toggle('is-valid', value === 100 && p > 0 && b > 0);
}

function trv2FillLpgComposition(month) {
  const itemId = document.getElementById('trv2-lpg-permit-id').value;
  const item = (window.TRV2_PERMISOS_RFC || []).find(row => Number(row.id) === Number(itemId));
  const entry = item?.metadata?.covol_composiciones_gas_lp?.[month] || {};
  for (const key of ['propano','butano','dictamen','rfc_dictamen','fecha_emision']) {
    document.getElementById('trv2-lpg-' + key).value = entry[key] ?? '';
  }
  document.getElementById('trv2-lpg-confirmado').checked = false;
  trv2UpdateLpgTotal();
}

function trv2ChooseLpgSavedMonth(month) {
  if (!month) return;
  document.getElementById('trv2-lpg-desde').value = month;
  document.getElementById('trv2-lpg-hasta').value = month;
  trv2FillLpgComposition(month);
}

async function trv2SaveLpgComposition(event) {
  event.preventDefault();
  const form = document.getElementById('trv2-lpg-composition-form');
  const activeProfile = String(TRV2_PERFIL?.id || '');
  const itemId = Number(document.getElementById('trv2-lpg-permit-id').value);
  if (!itemId || !activeProfile || form.dataset.profile !== activeProfile) return;
  const data = {};
  for (const key of ['desde','hasta','propano','butano','dictamen','rfc_dictamen','fecha_emision']) {
    data[key] = document.getElementById('trv2-lpg-' + key).value.trim();
  }
  data.confirmado = document.getElementById('trv2-lpg-confirmado').checked;
  const button = form.querySelector('button[type="submit"]');
  if (button.disabled) return;
  button.disabled = true;
  try {
    const response = await trv2Api('PUT', '/api/tr-v2/admin/permisos-rfc/' + itemId + '/composicion-gas-lp',
      {perfil_id: Number(activeProfile), data}, {allowError:true});
    if (String(TRV2_PERFIL?.id || '') !== activeProfile) return;
    if (!response?.ok) {
      trv2Toast(trv2MessageText(response?.detail || response?.message || 'No se pudo guardar composición.'), 'error');
      return;
    }
    form.hidden = true;
    trv2Toast(data.confirmado ? 'Composición respaldada guardada.' : 'Composición guardada: pendiente de respaldo.', 'success');
    await trv2LoadPermisosRfc({force:true});
  } finally { button.disabled = false; }
}

function trv2RenderPermisoCards(items = [], emptyText = '') {
  if (!items.length) {
    return `
      <div class="trv2-empty">${trv2Esc(emptyText)}</div>
    `;
  }
  return items.map(item => {
    const isTransportista = trv2IsTransportistaPermiso(item);
    const permisoLabel = isTransportista ? 'Permiso CRE transportista' : 'Permiso proveedor';
    const canComposition = isTransportista && item.activo !== false && trv2AdminNormalizeProduct(item.producto) === 'gas_lp';
    const compositions = Object.values(item.metadata?.covol_composiciones_gas_lp || {});
    const verifiedMonths = compositions.filter(entry => entry?.confirmado === true).length;
    const pendingMonths = compositions.length - verifiedMonths;
    return `
      <article class="trv2-access-card">
        <div>
          <strong>${trv2Esc(item.nombre || 'Sin nombre')}</strong>
          <span>${trv2Esc(item.rfc || 'RFC pendiente')} · ${trv2Esc(item.tipo || 'Proveedor')}</span>
          <span>${trv2Esc(item.producto || 'Producto pendiente')} · ${permisoLabel}: ${trv2Esc(item.permiso_cre || item.permiso || 'Pendiente')}</span>
          ${canComposition ? `<span>Composición Gas LP: ${compositions.length ? `${verifiedMonths} mes(es) respaldados · ${pendingMonths} pendiente(s) de respaldo` : 'pendiente de dictamen'}</span>` : ''}
          ${item.permiso_almacenamiento_terminal ? `<span>Terminal/almacenamiento: ${trv2Esc(item.permiso_almacenamiento_terminal)}</span>` : ''}
        </div>
        <em class="${item.activo === false ? '' : 'active'}">${item.activo === false ? 'Inactivo' : 'Activo'}</em>
        <button class="trv2-mini-btn" type="button" onclick="trv2EditPermisoRfc(${Number(item.id || 0)})">Editar</button>
        ${canComposition ? `<button class="trv2-mini-btn" type="button" onclick="trv2OpenLpgComposition(${Number(item.id || 0)})">Composición Gas LP</button>` : ''}
        ${item.activo === false
          ? '<button class="trv2-mini-btn" type="button" disabled>Ya desactivado</button>'
          : `<button class="trv2-mini-btn" type="button" onclick="trv2DeactivatePermisoRfc(${Number(item.id || 0)})">Desactivar</button>`}
        <button class="trv2-mini-btn trv2-mini-btn-danger" type="button" onclick="trv2DeletePermisoRfc(${Number(item.id || 0)})">Eliminar permiso</button>
      </article>
    `;
  }).join('');
}

function trv2RenderPermisosRfc(items = []) {
  const list = document.getElementById('trv2-permisos-list');
  if (!list) return;
  const unique = trv2PermisoUniqueItems(items);
  const transportistas = unique.filter(trv2IsTransportistaPermiso);
  // Establecer la pestaña antes de filtrar evita que la primera pintura muestre
  // permisos de todas las familias mientras se inicializa la interfaz.
  const options = trv2PermisoProductOptions();
  if (!options.some(option => option.key === TRV2_PERMISO_PRODUCT_FILTER)) TRV2_PERMISO_PRODUCT_FILTER = options[0]?.key || '';
  const filtered = transportistas.filter(trv2PermisoMatchesProductFilter);
  list.innerHTML = `
    ${trv2RenderPermisoProductTabs(transportistas)}
    <div class="trv2-permission-group">
      ${trv2RenderPermisoCards(filtered, 'Sin permisos CRE transportista para este producto.')}
    </div>
  `;
}

async function trv2LoadPermisosRfc(options = {}) {
  trv2PopulatePermisoSelects();
  if (!options.keepFormOpen) {
    trv2ClearPermisoForm();
    const compositionForm = document.getElementById("trv2-lpg-composition-form");
    if (compositionForm) compositionForm.hidden = true;
  }
  const data = await trv2Api('GET', '/api/tr-v2/admin/permisos-rfc', undefined, {allowError: true, silent: true, force: Boolean(options.force)});
  window.TRV2_PERMISOS_RFC = data?.items || [];
  if (options.renderAdmin !== false) trv2RenderPermisosRfc(window.TRV2_PERMISOS_RFC);
  if (typeof trv2BuildProveedoresCatalog === 'function') trv2BuildProveedoresCatalog();
  if (typeof trv2PopulateCvPermisos === 'function') trv2PopulateCvPermisos();
}

async function trv2SavePermisoRfc(event) {
  event.preventDefault();
  const payload = trv2PermisoPayloadFromForm();
  if (!payload.producto) {
    trv2Toast('Selecciona el alcance del permiso transportista.', 'error');
    return;
  }
  if (!payload.permiso_cre) {
    trv2Toast('Captura el permiso CRE transportista.', 'error');
    return;
  }
  const itemId = Number(document.getElementById('trv2-permiso-id')?.value || 0);
  const path = itemId ? `/api/tr-v2/admin/permisos-rfc/${itemId}` : '/api/tr-v2/admin/permisos-rfc';
  const method = itemId ? 'PATCH' : 'POST';
  const data = await trv2Api(method, path, {
    perfil_id: TRV2_PERFIL?.id || null,
    data: payload,
  }, {allowError: true});
  if (data?.ok) {
    trv2Toast('Permiso/RFC guardado.', 'success');
    trv2ClearPermisoForm();
    await trv2LoadPermisosRfc();
  } else {
    trv2Toast(data?.detail || data?.message || 'No se pudo guardar permiso/RFC.', 'error');
  }
}

function trv2EditPermisoRfc(itemId) {
  const item = (window.TRV2_PERMISOS_RFC || []).find(row => Number(row.id) === Number(itemId));
  if (item) trv2FillPermisoForm(item);
}

async function trv2DeactivatePermisoRfc(itemId) {
  if (!itemId || !confirm('Se desactivará el permiso/RFC. No se borrará físicamente.')) return;
  const data = await trv2Api('POST', `/api/tr-v2/admin/permisos-rfc/${Number(itemId)}/desactivar`, {
    perfil_id: TRV2_PERFIL?.id || null,
    data: {},
  }, {allowError: true});
  if (data?.ok) {
    trv2Toast('Permiso/RFC desactivado.', 'success');
    await trv2LoadPermisosRfc();
    if (typeof trv2RenderActiveCatalog === 'function') trv2RenderActiveCatalog();
  } else {
    trv2Toast(data?.detail || data?.message || 'No se pudo desactivar permiso/RFC.', 'error');
  }
}

async function trv2DeletePermisoRfc(itemId) {
  const item = (window.TRV2_PERMISOS_RFC || []).find(row => Number(row.id) === Number(itemId));
  if (!item) {
    trv2Toast('No se encontró el permiso/RFC seleccionado.', 'error');
    return;
  }
  const label = item.nombre || item.rfc || `#${itemId}`;
  const typed = prompt(`Vas a eliminar el permiso/RFC "${label}". Escribe ELIMINAR para confirmar.`);
  if (typed !== 'ELIMINAR') return;
  const data = await trv2Api('POST', `/api/tr-v2/admin/permisos-rfc/${Number(itemId)}/eliminar`, {
    perfil_id: TRV2_PERFIL?.id || null,
    data: {},
  }, {allowError: true});
  if (data?.ok) {
    trv2Toast(`Permiso/RFC eliminado: ${label}.`, 'success');
    await trv2LoadPermisosRfc();
    if (typeof trv2RenderActiveCatalog === 'function') trv2RenderActiveCatalog();
  } else {
    trv2Toast(data?.detail || data?.message || 'No se pudo eliminar permiso/RFC.', 'error');
  }
}
