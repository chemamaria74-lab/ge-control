function activePerfil(){return PERFILES.find(p=>Number(p.id)===Number(activePerfilId))||null}
function updateHeaderCompany(){
  const p=activePerfil();
  if(topRfcLabel)topRfcLabel.textContent=p?.rfc?'RFC '+p.rfc:'RFC -';
  const allowed = p?.rfc === 'GLU760309457';
  const tab = document.getElementById('luxWholesaleTab');
  tab?.classList.toggle('hidden', !allowed);
  if (!allowed && tab?.classList.contains('active')) switchTab('facturas');
  const file = document.getElementById('luxWholesaleXml');
  if (file) file.value = '';
  const message = document.getElementById('luxWholesaleMessage');
  if (message) message.textContent = '';
}
const CONCILIACION_PROFILES_CACHE_KEY='ge_gaslp_conciliacion_profiles';
function renderPerfilesOptions(){empresaSelect.innerHTML=PERFILES.length?PERFILES.map(p=>`<option value="${Number(p.id)}">${esc(p.nombre||'Empresa')}${p.rfc?' · RFC '+esc(p.rfc):''}</option>`).join(''):'<option value="">Sin empresas Gas LP</option>';if(activePerfilId)empresaSelect.value=String(activePerfilId);updateHeaderCompany()}
function restoreCachedPerfiles(){try{const cached=JSON.parse(localStorage.getItem(CONCILIACION_PROFILES_CACHE_KEY)||'[]');if(!Array.isArray(cached)||!cached.length)return false;PERFILES=cached;const saved=PERFILES.find(p=>Number(p.id)===Number(activePerfilId))||PERFILES[0];activePerfilId=saved?Number(saved.id):null;renderPerfilesOptions();return true}catch(_e){return false}}
async function loadPerfiles(){if(!token){location.href='/gas-lp/conciliacion';return}const d=await api('/api/internal-auth/gas-lp/conciliacion/perfiles',{},false);PERFILES=d.perfiles||[];const saved=PERFILES.find(p=>Number(p.id)===Number(activePerfilId));const resolved=saved||PERFILES.find(p=>Number(p.id)===Number(d.perfil_id))||PERFILES[0];activePerfilId=resolved?Number(resolved.id):null;if(activePerfilId)localStorage.setItem(PROFILE_KEY,String(activePerfilId));if(PERFILES.length)try{localStorage.setItem(CONCILIACION_PROFILES_CACHE_KEY,JSON.stringify(PERFILES))}catch(_e){}renderPerfilesOptions()}
async function loadFacilities(){const profile=activePerfilId;const d=await api('/api/internal-auth/gas-lp/conciliacion/facilities');if(profile!==activePerfilId)return;FACILITIES=d.facilities||[];renderDashboardFacilityOptions();PUBLICO_COMPANY_PRICE=d.precio_venta_litro_configurado?numericFrom(d.precio_venta_litro):0;pubFacility.innerHTML=FACILITIES.length?'<option value="">Selecciona instalación</option>'+FACILITIES.map(f=>`<option value="${Number(f.id)}">${esc(f.nombre||f.clave_instalacion||'Instalación')}</option>`).join(''):'<option value="">Sin instalaciones</option>';clearPublicoTransient({keepStatus:true});btnPubTimbrar.disabled=!FACILITIES.length;if(!FACILITIES.length)setMsg('pubMsg','La empresa seleccionada no tiene instalaciones.',false);else setMsg('pubMsg','')}
function showSetupState(msg){FACILITIES=[];resetDashboard();PERFILES=[];FACTURAS=[];PPD_PENDIENTES=[];COMPLEMENTOS=[];SEL={};activePerfilId=null;localStorage.removeItem(PROFILE_KEY);empresaSelect.innerHTML='<option value="">Sin empresas disponibles</option>';companyLabel.textContent='Sin empresa configurada para Conciliación';topRfcLabel.textContent='RFC -';kFacturas.textContent='0';kTotal.textContent=money(0);kCredito.textContent=money(0);kCompPend.textContent='0';pubFacility.innerHTML='<option value="">Sin instalaciones</option>';btnPubTimbrar.disabled=true;facturasRows.innerHTML=`<tr><td colspan="15">${esc(msg||'Configura una empresa Gas LP en administración para usar Conciliación.')}</td></tr>`;complementosRows.innerHTML='<tr><td colspan="8">Sin empresa configurada.</td></tr>';if(window.compEmitidosRows)compEmitidosRows.innerHTML='<tr><td colspan="8">Sin empresa configurada.</td></tr>';if(window.compEmitidosCount)compEmitidosCount.textContent='0 complementos';if(window.credRows)credRows.innerHTML='<tr><td colspan="7">Sin empresa configurada.</td></tr>';if(window.credDetalle)credDetalle.innerHTML='<div class="notice">Sin empresa configurada.</div>';satRows.innerHTML='<tr><td colspan="6">Sin empresa configurada.</td></tr>';publicoTodayRows.innerHTML='<tr><td colspan="9">Sin empresa configurada.</td></tr>';selCount.textContent='0 seleccionadas';selTotal.textContent=money(0);selCliente.textContent='Sin cliente seleccionado';setMsg('pubMsg','Selecciona o configura una empresa de Conciliación antes de timbrar.',false)}
function syncSelectedMonth(value){if(typeof DASHBOARD_DATA!=='undefined'&&((DASHBOARD_DATA&&DASHBOARD_DATA.periodo!==value)||document.getElementById('dashboardSearchButton')?.disabled))resetDashboard();const selected=String(value||'').slice(0,7);if(!/^\d{4}-\d{2}$/.test(selected))return;if(window.expMes)expMes.value=selected;if(window.satMesFiltro)satMesFiltro.value=selected;if(window.pubMes)pubMes.value=selected}
function showMonthPromptState(){resetDashboard();FACTURAS=[];PPD_PENDIENTES=[];COMPLEMENTOS=[];CLIENTES=[];SEL={};CRED_CLIENT_KEY='';DESC_CLIENT_KEY='';DASHBOARD_SEARCHED=false;COMPLEMENTOS_SEARCHED=false;CREDITO_SEARCHED=false;DESCUENTOS_SEARCHED=false;kFacturas.textContent='0';kTotal.textContent=money(0);kCredito.textContent=money(0);kCompPend.textContent='0';if(window.kDescuentos)kDescuentos.textContent=money(0);if(window.kCreditoEstado)kCreditoEstado.textContent='0 / 0';renderAll();facturasRows.innerHTML='<tr><td colspan="17">Selecciona un mes y presiona Cargar mes.</td></tr>';complementosRows.innerHTML='<tr><td colspan="8">Presiona Buscar PPD pendientes.</td></tr>';credRows.innerHTML='<tr><td colspan="10">Presiona Buscar cartera.</td></tr>';if(window.descRows)descRows.innerHTML='<tr><td colspan="7">Presiona Buscar descuentos.</td></tr>';if(window.dashboardPrompt){dashboardPrompt.textContent='Selecciona un mes y presiona Buscar dashboard.';dashboardPrompt.classList.remove('hidden')}satRows.innerHTML='<tr><td colspan="6">Selecciona un mes y presiona Cargar mes.</td></tr>';if(window.satCount)satCount.textContent='0 documentos'}
let CONCILIACION_INIT_RETRIES=0;
async function init(){try{const initialMonth=today().slice(0,7);periodoFiltro.value=initialMonth;expMes.value=initialMonth;if(window.satMesFiltro)satMesFiltro.value=initialMonth;if(window.descuentosMes)descuentosMes.value=initialMonth;fechaPago.value=localDateTimeValue();pubFecha.value=localDateTimeValue();pubMes.value=initialMonth;updatePublicoDiscountMode();restoreCachedPerfiles();await loadPerfiles();if(!activePerfilId){showSetupState('Configura un usuario o empresa Gas LP antes de usar Conciliación.');return}await loadFacilities();if(!await restoreLastConciliacionMonth())showMonthPromptState();CONCILIACION_INIT_RETRIES=0}catch(e){console.warn(e);const keptProfiles=restoreCachedPerfiles();if(e.status===401&&CONCILIACION_INIT_RETRIES<1){CONCILIACION_INIT_RETRIES+=1;setTimeout(init,1200);return}if(keptProfiles){companyLabel.textContent='No se pudo actualizar la sesión. Conservamos la empresa seleccionada; intenta de nuevo.';return}showSetupState(e.message)}}
async function changeEmpresa(){const selectedId=Number(empresaSelect.value||'0')||null,profile=PERFILES.find(item=>Number(item.id)===selectedId);const change=async()=>{activePerfilId=selectedId;FACILITIES=[];resetDashboard({keepSelection:false});if(activePerfilId)localStorage.setItem(PROFILE_KEY,String(activePerfilId));updateHeaderCompany();if(typeof CONCILIACION_CLIENTES_LOADED_FOR!=='undefined')CONCILIACION_CLIENTES_LOADED_FOR='';await loadFacilities();if(!await restoreLastConciliacionMonth())showMonthPromptState();if(document.querySelector('[data-section="clientes"]')?.classList.contains('active'))await loadConciliacionClientes(true)};try{if(window.GECompanySwitch)await window.GECompanySwitch.run(profile,empresaSelect,change);else await change()}catch(error){console.error(error);alert(error.message||'No se pudo cambiar de empresa.')}}
const CONC_SESSION_CACHE_TTL=12*60*60*1000;
function concSessionCacheKey(key){return `ge_gaslp_conc_cache:${activePerfilId||0}:${key}`}
function concSessionCacheGet(key){try{const storageKey=concSessionCacheKey(key);const raw=localStorage.getItem(storageKey);if(!raw)return null;const item=JSON.parse(raw);if(!item||Date.now()-Number(item.t||0)>CONC_SESSION_CACHE_TTL){localStorage.removeItem(storageKey);return null}return item.data||null}catch(_e){return null}}
function concSessionCacheSet(key,data){try{localStorage.setItem(concSessionCacheKey(key),JSON.stringify({t:Date.now(),data}))}catch(_e){}}
function concLastMonthKey(){return `ge_gaslp_conc_cache:${activePerfilId||0}:last-month`}
function concRememberLastMonth(value){if(!/^\d{4}-\d{2}$/.test(String(value||'')))return;try{localStorage.setItem(concLastMonthKey(),JSON.stringify({t:Date.now(),month:value}))}catch(_e){}}
async function restoreLastConciliacionMonth(){try{const item=JSON.parse(localStorage.getItem(concLastMonthKey())||'null');if(!item||Date.now()-Number(item.t||0)>CONC_SESSION_CACHE_TTL||!/^\d{4}-\d{2}$/.test(String(item.month||'')))return false;const cacheKey='loadAll:'+item.month;if(!concSessionCacheGet(cacheKey))return false;MONTH_OVERRIDE=item.month;periodoFiltro.value=item.month;try{await loadAll({force:false,cacheOnly:true})}finally{MONTH_OVERRIDE='';syncSelectedMonth(item.month)}return true}catch(_e){MONTH_OVERRIDE='';return false}}
async function loadAll(opts={}) {
  if(opts.force && DASHBOARD_DATA)resetDashboard();
  periodoFiltro.value = month();
  expMes.value = periodoFiltro.value;
  const mes = month(), profile = activePerfilId, cacheKey = 'loadAll:' + mes;
  const cached = opts.force ? null : concSessionCacheGet(cacheKey);
  if (!cached && opts.cacheOnly) return false;
  const loadResult = url => api(url).then(
    value => ({status: 'fulfilled', value}),
    reason => ({status: 'rejected', reason}),
  );
  const complements = cached ? cached.compsResult
    : loadResult('/api/internal-auth/gas-lp/complementos-pago?mes=' + encodeURIComponent(mes));
  const summaryResult = cached ? cached.summaryResult
    : await loadResult('/api/internal-auth/gas-lp/conciliacion/summary?periodo=' + encodeURIComponent(mes));
  if (profile !== activePerfilId || mes !== month()) return false;
  if (summaryResult.status === 'rejected') throw summaryResult.reason;
  concRememberLastMonth(mes);const d=summaryResult.value;companyLabel.textContent=(d.company?.name||'Empresa')+' · RFC '+(d.company?.rfc||'-')+' · '+mes;topRfcLabel.textContent='RFC '+(d.company?.rfc||'-');FACTURAS=d.facturas||[];PPD_PENDIENTES=d.ppd_pendientes||[];CLIENTES=d.clientes||[];const diag=d.ppd_diagnostics||{};setMsg('compMsg',[`${PPD_PENDIENTES.length} PPD pendiente${PPD_PENDIENTES.length===1?'':'s'}`,diag.complementada?`${diag.complementada} ya complementada${diag.complementada===1?'':'s'}`:'',diag.cancelada?`${diag.cancelada} cancelada${diag.cancelada===1?'':'s'}`:''].filter(Boolean).join(' · '));
  if (!cached) {
    COMPLEMENTOS = [];
    renderAll();
  }
  const compsResult = await complements;
  if (profile !== activePerfilId || mes !== month()) return false;
  if (!cached) concSessionCacheSet(cacheKey, {summaryResult, compsResult});
  if(compsResult.status==='fulfilled'){COMPLEMENTOS=compsResult.value.complementos||[];setMsg('compEmitidosMsg','')}else{console.warn('[Conciliacion complementos] no fue posible cargar historial',compsResult.reason);COMPLEMENTOS=[];setMsg('compEmitidosMsg',compsResult.reason?.message||'No fue posible cargar complementos emitidos.',false)}renderAll();return true}
let DASHBOARD_DATA=null, DASHBOARD_REQUEST=0;
function renderDashboardFacilityOptions({keepSelection=true}={}){
  const scope=document.getElementById('dashboardScope');
  const selected=keepSelection?scope.value:'todas';
  const facilities=new Map();
  // Use the authorized installation catalog immediately; dashboard results only supplement it.
  for(const f of FACILITIES){
    if(f.id==null)continue;
    facilities.set(String(f.id),f.nombre||f.clave_instalacion||'Instalación #'+f.id);
  }
  for(const f of DASHBOARD_DATA?.facilities||[]){
    if(f.id!=null&&!facilities.has(String(f.id)))facilities.set(String(f.id),f.nombre||'Sin instalación registrada');
  }
  scope.innerHTML='<option value="todas">Todas las instalaciones</option>';
  for(const [id,name] of [...facilities.entries()].sort((a,b)=>a[1].localeCompare(b[1],'es'))){
    const option=document.createElement('option');
    option.value='facility:'+id;option.textContent=name;option.dataset.facility='1';scope.append(option);
  }
  scope.value=Array.from(scope.options).some(o=>o.value===selected)?selected:'todas';
}
function resetDashboard({keepSelection=true}={}){
  DASHBOARD_DATA=null;DASHBOARD_REQUEST++;DASHBOARD_SEARCHED=false;
  for(const id of ['kFacturas','kCompPend'])document.getElementById(id).textContent='0';
  for(const id of ['kTotal','kCredito','kDescuentos','kPPDFacturado','kPPDPendientePeriodo'])document.getElementById(id).textContent=money(0);
  document.getElementById('kCreditoEstado').textContent='0 / 0';
  document.getElementById('kLitrosFacturados').textContent='0.00 L';
  document.getElementById('kPPDDetalle').textContent='0 facturas · 0.00 L';
  renderDashboardFacilityOptions({keepSelection});
  dashboardExcluded.classList.add('hidden');dashboardBreakdown.classList.add('hidden');
  dashboardPrompt.textContent='Selecciona un mes y presiona Buscar dashboard.';
  dashboardSearchButton.disabled=false;
}
function dashboardLiters(value){return Number(value||0).toLocaleString('es-MX',{minimumFractionDigits:2,maximumFractionDigits:2})+' L'}
function renderDashboardScope(){
  if(!DASHBOARD_DATA)return;
  const selected=dashboardScope.value;
  const individual=DASHBOARD_DATA.facilities.find(f=>'facility:'+f.id===selected);
  // A configured installation can have zero invoices in the selected period.
  // Never show company-wide totals when that individual facility has no results.
  const k=selected.startsWith('facility:')?(individual?.kpis||{}):(DASHBOARD_DATA.scopes[selected]||DASHBOARD_DATA.scopes.todas);
  kFacturas.textContent=k.facturas||0;kTotal.textContent=money(k.total_facturado);
  kLitrosFacturados.textContent=dashboardLiters(k.litros_facturados);
  kPPDFacturado.textContent=money(k.ppd_facturado_periodo);kPPDPendientePeriodo.textContent=money(k.ppd_pendiente_periodo_actual);
  kPPDDetalle.textContent=`${k.ppd_facturas_periodo||0} facturas · ${dashboardLiters(k.ppd_litros_periodo)}`;
  kCredito.textContent=money(k.credito_estimado);kCompPend.textContent=k.complementos_pendientes||0;
  kDescuentos.textContent=money(k.descuentos_periodo);kCreditoEstado.textContent=`${k.facturas_vencidas||0} / ${k.facturas_vigentes||0}`;
  dashboardExcluded.textContent=`Fuera de ventas: ${k.traspasos||0} traspasos (${dashboardLiters(k.litros_traspasos)} · ${money(k.total_traspasos)}) · ${k.canceladas||0} canceladas · ${k.otros_documentos||0} otros documentos.`;
  dashboardExcluded.classList.remove('hidden');
  const facilities=DASHBOARD_DATA.facilities.filter(f=>selected==='todas'||f.grupo===selected||'facility:'+f.id===selected);
  if(selected.startsWith('facility:')&&!facilities.length){
    const facility=FACILITIES.find(f=>'facility:'+String(f.id)===selected);
    if(facility)facilities.push({nombre:facility.nombre||facility.clave_instalacion||'Instalación',kpis:{facturas:0}});
  }
  dashboardBreakdown.innerHTML='<table><thead><tr><th>Instalación</th><th>Facturas</th><th>Litros vendidos</th><th>Facturado</th><th>Descuentos</th><th>PPD del periodo</th><th>PPD del periodo pendiente</th><th>PPD actual</th></tr></thead><tbody>'+facilities.map(f=>`<tr><td>${esc(f.nombre)}</td><td>${f.kpis.facturas}</td><td>${dashboardLiters(f.kpis.litros_facturados)}</td><td>${money(f.kpis.total_facturado)}</td><td>${money(f.kpis.descuentos_periodo)}</td><td>${money(f.kpis.ppd_facturado_periodo)}</td><td>${money(f.kpis.ppd_pendiente_periodo_actual)}</td><td>${money(f.kpis.credito_estimado)}</td></tr>`).join('')+'</tbody></table>';
  dashboardBreakdown.classList.remove('hidden');
}
async function buscarDashboard(){
  const mes=month(), profile=activePerfilId, basis=dashboardDateBasis.value, request=++DASHBOARD_REQUEST;
  dashboardSearchButton.disabled=true;dashboardPrompt.textContent='Calculando dashboard…';
  dashboardExcluded.classList.add('hidden');dashboardBreakdown.classList.add('hidden');
  try{
    const d=await api('/api/internal-auth/gas-lp/conciliacion/dashboard?periodo='+encodeURIComponent(mes)+'&fecha_base='+encodeURIComponent(basis));
    if(request!==DASHBOARD_REQUEST||profile!==activePerfilId||mes!==month()||basis!==dashboardDateBasis.value)return;
    DASHBOARD_DATA=d;DASHBOARD_SEARCHED=true;
    renderDashboardFacilityOptions();
    renderDashboardScope();dashboardPrompt.textContent=`Dashboard actualizado para ${mes} por fecha de ${basis==='emision'?'emisión':'timbrado'}. Facturado no equivale a depósitos bancarios.`;
  }catch(e){
    if(request===DASHBOARD_REQUEST){resetDashboard();dashboardPrompt.textContent=e.message||'No fue posible cargar el dashboard.'}
  }finally{if(request===DASHBOARD_REQUEST)dashboardSearchButton.disabled=false}
}
async function buscarComplementos(){COMPLEMENTOS_SEARCHED=true;await loadAll({force:true});switchTab('complementos')}
async function buscarCredito(){CREDITO_SEARCHED=true;await loadAll({force:true});switchTab('credito')}
async function buscarDescuentos(){const selected=String(descuentosMes?.value||periodoFiltro.value||'').slice(0,7);if(!/^\d{4}-\d{2}$/.test(selected))return alert('Selecciona un mes.');DESCUENTOS_SEARCHED=true;MONTH_OVERRIDE=selected;periodoFiltro.value=selected;try{await loadAll({force:true})}finally{MONTH_OVERRIDE='';descuentosMes.value=selected;syncSelectedMonth(selected)}switchTab('descuentos')}
function clearFilters(){clienteFiltro.value='';diaFiltro.value='';folioFiltro.value='';estadoFiltro.value='';formaFiltro.value='';tipoFiltro.value='';renderAll()}
function filteredRows(){const client=String(clienteFiltro.value||'').trim().toUpperCase();const day=diaFiltro.value;const query=String(folioFiltro.value||'').trim().toLowerCase();const st=estadoFiltro.value;const fp=formaFiltro.value;return FACTURAS.filter(f=>{const canceled=isCancel(f);const pending=!canceled&&metodo(f)==='PPD'&&!paid(f);if(client&&facturaClienteKey(f)!==client)return false;if(day&&facturaDateKey(f)!==day)return false;if(query&&!`${folio(f)} ${f.uuid_sat||''}`.toLowerCase().includes(query))return false;if(fp&&forma(f)!==fp)return false;if(st==='pendiente'&&!pending)return false;if(st==='vigente'&&(canceled||pending))return false;if(st==='cancelada'&&!canceled)return false;return true})}
function fiscalDocumentRows(){
  const facturas=FACTURAS.map(f=>({...f,__kind:'factura'}));
  const complementos=(COMPLEMENTOS||[]).map(c=>({...c,__kind:'complemento'}));
  return [...facturas,...complementos].sort((a,b)=>{
    const av=a.__kind==='complemento'?(a.fecha_timbrado||a.fecha_pago||''):(facturaDateValue(a)||a.created_at||'');
    const bv=b.__kind==='complemento'?(b.fecha_timbrado||b.fecha_pago||''):(facturaDateValue(b)||b.created_at||'');
    return String(bv).localeCompare(String(av));
  });
}
function filteredFiscalDocuments(){const client=String(clienteFiltro.value||'').trim().toUpperCase();const day=diaFiltro.value;const query=String(folioFiltro.value||'').trim().toLowerCase();const st=estadoFiltro.value;const fp=formaFiltro.value;const tipo=tipoFiltro.value;return fiscalDocumentRows().filter(d=>{const isComp=d.__kind==='complemento';const key=isComp?mexicoDateKey(d.fecha_timbrado||d.fecha_pago):facturaDateKey(d);const canceled=isComp?String(d.status||'').toLowerCase().includes('cancel'):isCancel(d);const pending=!isComp&&!canceled&&metodo(d)==='PPD'&&!paid(d);const docFolio=isComp?complementoFolio(d):folio(d);const docForm=String(isComp?(d.forma_pago||''):forma(d)).toUpperCase();if(client&&facturaClienteKey(d)!==client)return false;if(day&&key!==day)return false;if(query&&!`${docFolio} ${d.uuid_sat||''}`.toLowerCase().includes(query))return false;if(tipo==='complemento'&&!isComp)return false;if(tipo==='traspaso'&&(isComp||!isTransfer(d)))return false;if(tipo==='factura'&&(isComp||isTransfer(d)))return false;if(fp&&docForm!==fp)return false;if(st==='pendiente'&&!pending)return false;if(st==='vigente'&&(canceled||pending))return false;if(st==='cancelada'&&!canceled)return false;return true})}
function renderAll(){renderFacturaClientOptions();const r=filteredRows();renderFacturas(filteredFiscalDocuments());renderComplementClientOptions(PPD_PENDIENTES);renderComplementos(PPD_PENDIENTES);renderComplementosEmitidos();renderCredito();if(typeof renderDescuentos==='function')renderDescuentos();renderSat(satFilteredRows());renderPublicoToday()}
