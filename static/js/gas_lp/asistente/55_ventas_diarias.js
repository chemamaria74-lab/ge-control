/* Isolated daily sales pilot using the existing company catalogs. */
const dailyField=id=>document.getElementById(id);
const dailySectors={residencial:'Residencial',comercial:'Comercio y servicios',industrial:'Industrial',agricola:'Agrícola',electricidad:'Electricidad',estacion:'Estación de servicio'};
const dailyMethods={efectivo:'Efectivo',transferencia:'Transferencia',tarjeta:'Tarjeta',cheque:'Cheque',voucher:'Voucher',credito:'Crédito'};
const dailyAdjustments={otras_salidas:'Otras salidas',pruebas:'Pruebas',autoconsumo:'Autoconsumo',traspasos:'Traspasos'};
const dailyDiscounts={contado_cantidad:'Contado · cantidad con descuento',contado_monto:'Contado · descuento $',credito_cantidad:'Crédito · cantidad con descuento',credito_monto:'Crédito · descuento $'};
const dailyDeposits={efectivo_depositado:'Efectivo depositado',gastos:'Gastos de efectivo',vale_retiro:'Vale de retiro'};
let dailyZones=[],dailyWeek=null,dailyZonesVersion=0,dailyPending=null,dailyCatalogState='Cargando catálogos…',dailyFacilityState='Cargando instalaciones…';
let dailySuggestedPeople={};
let dailyPrice=0,dailyReady=false,dailyOriginVersion=0,dailySaving=false,dailyMounted=false;
const dailyNum=id=>Number(dailyField(id)?.value||0);
const dailyEmpty=id=>dailyField(id)?.value==='';
const dailyCents=n=>Math.round((Number(n)+Number.EPSILON)*100);
const dailyRound=n=>Math.round((Number(n)+Number.EPSILON)*10000)/10000;
const dailyOptions=(rows,label)=>'<option value="">Selecciona</option>'+rows.filter(r=>r.activo!==false&&r.is_active!==false).map(r=>`<option value="${esc(r.id)}">${esc(label(r))}</option>`).join('');
function dailyVehicleName(r){return r.metadata?.numero_economico||r.numero_economico||r.metadata?.alias||r.nombre||r.placas||r.id;}
function dailyRefreshCatalogs(){
  const source=dailyField('dailySource'),current=source.value,kind=dailyField('dailySourceType').value;
  source.innerHTML=dailyOptions(kind==='vehiculo'?CATALOGOS.vehiculos:FACILITIES,r=>kind==='vehiculo'?dailyVehicleName(r):r.nombre);
  source.value=current;
  const available=source.options.length>1;
  dailyField('dailyCatalogStatus').textContent=available?'':(kind==='vehiculo'?dailyCatalogState:dailyFacilityState);
  for(const [id,rows] of [['dailySeller',CATALOGOS.choferes],['dailyHelper',CATALOGOS.ayudantes]]){
    const field=dailyField(id),old=field.value;field.innerHTML=dailyOptions(rows,r=>r.nombre);field.value=old||dailySuggestedPeople[id]||'';
  }
}
function dailyGrossQuantity(){
  if(dailyEmpty('dailyStart')||dailyEmpty('dailyEnd'))return 0;
  const a=dailyNum('dailyStart'),b=dailyNum('dailyEnd');
  return dailyRound(dailyField('dailyProduct').value==='litros'?b-a:a+dailyNum('dailyEntries')-b);
}
function dailyQuantity(){return dailyRound(dailyGrossQuantity()-Object.values(dailyBreakdown('dailyAdj_',dailyAdjustments)).reduce((a,b)=>a+b,0));}
function dailyDiscountAmount(){return dailyCents(dailyNum('dailyDis_contado_monto'))+dailyCents(dailyNum('dailyDis_credito_monto'));}
function dailyUpdatePrice(){
  const zone=dailyZones.find(z=>z.municipio===dailyField('dailyZone').value);
  dailyPrice=Number(zone?.precios?.[dailyField('dailyProduct').value]||0);
  dailyField('dailyPrice').value=dailyPrice>0?money(dailyPrice):zone?'Sin precio publicado para esta semana':dailyField('dailyZone').disabled?'Cargando…':'Selecciona municipio';
  dailyField('dailyPriceValidity').textContent=dailyPrice>0&&dailyWeek?.inicio?dailyWeek.inicio+' al '+dailyWeek.fin:'';
  dailyRenderTotals();
}
async function dailyLoadZones(){
  const version=++dailyZonesVersion;
  const field=dailyField('dailyZone'),old=field.value;
  field.disabled=true;dailyZones=[];dailyWeek=null;dailyField('dailyZoneHint').textContent='Cargando municipios…';
  field.innerHTML='<option value="">Cargando municipios…</option>';
  dailyUpdatePrice();
  try{
    const data=await api('/api/internal-auth/gas-lp/ventas-diarias-piloto/zonas',{timeoutMs:20000});
    if(version!==dailyZonesVersion)return;
    dailyZones=data.zonas||[];dailyWeek=data;field.disabled=false;
    field.innerHTML='<option value="">'+(dailyZones.length?'Selecciona municipio':'Sin municipios · Administración')+'</option>'+dailyZones.map(z=>`<option value="${esc(z.municipio)}">${esc(z.nombre)} · ${esc(z.estado)}</option>`).join('');
    field.value=old;
    if(!field.value&&dailyZones.length===1)field.value=dailyZones[0].municipio;
    dailyField('dailyZoneHint').textContent=dailyZones.length?'': 'Configura municipios en Administración → Precios semanales.';
    dailyUpdatePrice();
  }catch(e){if(version===dailyZonesVersion){dailyZones=[];field.disabled=false;field.innerHTML='<option value="">No se pudieron cargar municipios</option>';dailyUpdatePrice();dailyField('dailyZoneHint').textContent='No se pudieron cargar. Pulsa Actualizar precio para reintentar.';}}
}
function dailyBreakdown(group,keys){
  return Object.fromEntries(Object.keys(keys).map(k=>[k,dailyNum(group+k)]));
}
function dailyRenderTotals(){
  const qty=dailyQuantity(),gross=dailyCents(qty*dailyPrice),discount=dailyDiscountAmount(),total=(gross-discount)/100;
  const hasReadings=!dailyEmpty('dailyStart')&&!dailyEmpty('dailyEnd'),grossQty=dailyGrossQuantity();
  const units=dailyField('dailyProduct').value==='litros'?' L':' pzas';
  dailyField('dailyGrossQuantity').textContent=hasReadings&&grossQty>=0?'Despachado: '+grossQty.toLocaleString('es-MX')+units:'';
  dailyField('dailyReadingError').textContent=hasReadings&&grossQty<0?(units===' L'?'La lectura final del medidor debe ser mayor o igual a la inicial. Usa lecturas acumuladas, no el nivel del tanque.':'Las existencias finales superan las disponibles.'):'';
  dailyField('dailyGross').textContent=dailyPrice>0&&qty>0?money(gross/100):'—';
  dailyField('dailyDiscountTotal').textContent=money(discount/100);
  dailyField('dailyAdjustSummary').textContent=hasReadings?(grossQty-qty).toLocaleString('es-MX')+units:'';
  const depositTotal=Object.values(dailyBreakdown('dailyDep_',dailyDeposits)).reduce((sum,v)=>sum+dailyCents(v),0);
  const cash=dailyCents(dailyNum('dailyPay_efectivo'));
  dailyField('dailyCashRemaining').textContent=money((cash-depositTotal)/100);
  const sectors=Object.keys(dailySectors).filter(k=>dailyField('dailySector_'+k).checked);
  for(const k of Object.keys(dailySectors)){
    const field=dailyField('dailyRub_'+k);
    field.disabled=!sectors.includes(k);
    field.classList.toggle('hide',!sectors.includes(k)||sectors.length===1);
    if(!sectors.includes(k))field.value='';
  }
  if(sectors.length===1)dailyField('dailyRub_'+sectors[0]).value=qty>0?String(qty):'';
  const classified=dailyRound(Object.values(dailyBreakdown('dailyRub_',dailySectors)).reduce((a,b)=>a+b,0));
  const paid=dailyCents(Object.values(dailyBreakdown('dailyPay_',dailyMethods)).reduce((a,b)=>a+b,0));
  const difference=dailyCents(total)-paid;
  const nonCash=Object.keys(dailyMethods).filter(k=>k!=='efectivo').reduce((sum,key)=>sum+dailyCents(dailyNum('dailyPay_'+key)),0);
  dailyField('dailyExpectedCash').textContent=money(Math.max(0,dailyCents(total)-nonCash)/100);
  dailyField('dailyCreditTotal').textContent=money(dailyNum('dailyPay_credito'));
  dailyField('dailyQuantity').textContent=hasReadings&&qty>0?qty.toLocaleString('es-MX')+(dailyField('dailyProduct').value==='litros'?' L':' pzas'):'—';
  dailyField('dailyTotal').textContent=qty>0&&dailyPrice>0?money(total):'—';
  dailyField('dailyCaptured').textContent=money(paid/100);
  dailyField('dailyDifference').textContent=money(difference/100);
  dailyField('dailyDifference').style.color=difference===0?'':'#a51d2d';
  dailyField('dailySectorCheck').textContent=qty>0?`Clasificado: ${classified.toLocaleString('es-MX')} de ${qty.toLocaleString('es-MX')}`:'';
  const discountInvalid=['contado','credito'].some(k=>dailyCents(dailyNum('dailyDis_'+k+'_monto'))>dailyCents(dailyNum('dailyDis_'+k+'_cantidad')*dailyPrice))||dailyNum('dailyDis_contado_cantidad')+dailyNum('dailyDis_credito_cantidad')>qty;
  const form=dailyField('dailySaleForm');
  const message=!dailyReady?'Selecciona una unidad y espera sus datos.':!hasReadings?'Captura las lecturas.':qty<=0?'Revisa lecturas y ajustes.':dailyPrice<=0?'Falta precio vigente: Administración → Precios.':discountInvalid||total<=0?'Revisa cantidades e importes de descuentos.':classified!==qty?'Clasifica toda la cantidad vendida.':difference!==0?'La liquidación debe coincidir con la venta neta.':depositTotal>cash?'Los depósitos y retiros superan el efectivo.':dailyField('dailySourceType').value==='vehiculo'&&!dailyField('dailySeller').value?'Selecciona al vendedor.':!form.checkValidity()?'Revisa los datos capturados.':'';
  dailyField('dailyValidation').textContent=message;
  dailyField('dailySave').disabled=dailySaving||!!message;
}
async function dailyLoadOrigin(){
  const version=++dailyOriginVersion,kind=dailyField('dailySourceType').value,id=dailyField('dailySource').value,product=dailyField('dailyProduct').value,isLitres=product==='litros';
  dailyReady=false;dailyField('dailyStart').readOnly=false;dailyField('dailyPercentStart').readOnly=false;dailyField('dailyStart').value='';dailyField('dailyEnd').value='';
  dailyField('dailyPercentStart').value='';dailyField('dailyPercentEnd').value='';dailyField('dailyEntries').value='0';
  for(const [prefix,keys] of [['dailyPay_',dailyMethods],['dailyAdj_',dailyAdjustments],['dailyDis_',dailyDiscounts],['dailyDep_',dailyDeposits]])for(const k of Object.keys(keys))dailyField(prefix+k).value='';
  dailySuggestedPeople={};dailyField('dailySeller').value='';dailyField('dailyHelper').value='';
  for(const k of Object.keys(dailyAdjustments))dailyField('dailyAdj_'+k).step=isLitres?'.0001':'1';
  for(const k of ['contado','credito'])dailyField('dailyDis_'+k+'_cantidad').step=isLitres?'.0001':'1';
  for(const k of Object.keys(dailySectors))dailyField('dailyRub_'+k).step=isLitres?'.0001':'1';
  for(const k of Object.keys(dailySectors)){dailyField('dailySector_'+k).checked=false;dailyField('dailyRub_'+k).value='';}
  dailyField('dailyStartLabel').textContent=isLitres?'Lectura inicial':'Piezas iniciales';
  dailyField('dailyEndLabel').textContent=isLitres?'Lectura final':'Piezas finales';
  dailyField('dailyStart').step=dailyField('dailyEnd').step=isLitres?'.0001':'1';
  for(const id of ['dailyPercentStartWrap','dailyPercentEndWrap'])dailyField(id).classList.toggle('hide',!isLitres);
  dailyField('dailyEntriesWrap').classList.toggle('hide',isLitres);
  setStatus('dailyOpeningHint','');dailyUpdatePrice();
  if(!id)return;
  try{
    const data=await api('/api/internal-auth/gas-lp/ventas-diarias-piloto/origen?'+new URLSearchParams({origen_tipo:kind,origen_id:id,producto:product}));
    if(version!==dailyOriginVersion)return;

    dailyField('dailyStart').readOnly=data.lectura_inicial!=null;
    dailyField('dailyStart').value=data.lectura_inicial??'';
    dailyField('dailyPercentStart').readOnly=data.porcentaje_inicial!=null;
    dailyField('dailyPercentStart').value=data.porcentaje_inicial??'';
    dailySuggestedPeople={dailySeller:data.chofer_id,dailyHelper:data.ayudante_id};dailyField('dailySeller').value=data.chofer_id||'';dailyField('dailyHelper').value=data.ayudante_id||'';
    setStatus('dailyOpeningHint',data.fecha_anterior?'Inicio tomado del último cierre: '+data.fecha_anterior:'Primer cierre de prueba: captura la lectura inicial verificada.',true);
    dailyReady=true;dailyRenderTotals();
  }catch(e){if(version===dailyOriginVersion)setStatus('dailySaleMsg',e.message,false);}
}
async function loadDailySales(){
  const container=dailyField('dailySalesRows');
  if(!container)return;
  container.innerHTML='<div class="empty">Cargando ventas…</div>';
  try{
    const data=await api('/api/internal-auth/gas-lp/ventas-diarias-piloto');
    container.innerHTML=(data.ventas||[]).map(v=>`<div class="daily-sale-row"><div><b>${esc(v.origen_nombre)}</b><small>${esc(v.vendedor_nombre||v.capturado_nombre)} · ${Number(v.cantidad).toLocaleString('es-MX')} ${v.producto==='litros'?'L':'pzas '+esc(v.producto.toUpperCase())}</small></div><strong>${money(v.total)}</strong></div>`).join('')||'<div class="empty">Sin ventas de prueba hoy.</div>';
  }catch(e){container.textContent=e.message;}
}
function openDailySales(){
  dailyField('dailySaleDate').textContent=todayKey();
  if(!dailyMounted){
    dailyMounted=true;
    dailyField('dailySectors').innerHTML=Object.entries(dailySectors).map(([key,label])=>`<div class="daily-sector"><label class="checkline"><input type="checkbox" id="dailySector_${key}"> ${label}</label><input id="dailyRub_${key}" type="number" min="0" step=".0001" placeholder="Cantidad" class="hide" disabled></div>`).join('');
    dailyField('dailyMethods').innerHTML=Object.entries(dailyMethods).map(([key,label])=>`<div><label>${label}</label><input id="dailyPay_${key}" type="number" min="0" step=".01" placeholder="0.00"></div>`).join('');
    dailyField('dailySourceType').onchange=()=>{dailyField('dailySource').value='';dailyRefreshCatalogs();dailyLoadOrigin()};
    dailyField('dailySource').onchange=dailyField('dailyProduct').onchange=dailyLoadOrigin;
    for(const [id,prefix,keys] of [['dailyAdjustments','dailyAdj_',dailyAdjustments],['dailyDiscounts','dailyDis_',dailyDiscounts],['dailyDeposits','dailyDep_',dailyDeposits]])dailyField(id).innerHTML=Object.entries(keys).map(([k,label])=>`<div><label>${label}</label><input id="${prefix+k}" type="number" min="0" step="${prefix==='dailyAdj_'||k.endsWith('_cantidad')?'.0001':'.01'}" placeholder="0"></div>`).join('');
    dailyField('dailySeller').onchange=()=>{delete dailySuggestedPeople.dailySeller;dailyRenderTotals()};
    dailyField('dailyHelper').onchange=()=>{delete dailySuggestedPeople.dailyHelper;dailyRenderTotals()};
    dailyField('dailyZone').onchange=dailyUpdatePrice;
    dailyField('dailyPriceReload').onclick=dailyLoadZones;
    dailyField('dailySaleForm').addEventListener('input',dailyRenderTotals);
    dailyField('dailySaleForm').addEventListener('change',dailyRenderTotals);
    dailyField('dailyClear').onclick=()=>{
      if(dailySaving||!confirm('¿Limpiar toda la captura? No se eliminarán ventas guardadas.'))return;
      dailyField('dailySaleForm').reset();dailyField('dailySource').value='';dailyField('dailyZone').value=dailyZones.length===1?dailyZones[0].municipio:'';dailyRefreshCatalogs();dailyLoadOrigin();setStatus('dailySaleMsg','Captura limpia.');
    };
    dailyField('dailyConfirmDialog').addEventListener('cancel',()=>{dailyPending=null});
    dailyField('dailyConfirmCancel').onclick=()=>{dailyPending=null;dailyField('dailyConfirmDialog').close()};
    dailyField('dailySaleForm').onsubmit=e=>{
      e.preventDefault();if(dailySaving||dailyField('dailySave').disabled)return;
      const liters=dailyField('dailyProduct').value==='litros';
      dailyPending={origen_tipo:dailyField('dailySourceType').value,origen_id:Number(dailyField('dailySource').value),producto:dailyField('dailyProduct').value,municipio:dailyField('dailyZone').value,precio_confirmado:dailyPrice,chofer_id:Number(dailyField('dailySeller').value)||null,ayudante_id:Number(dailyField('dailyHelper').value)||null,lectura_inicial:dailyField('dailyStart').value,lectura_final:dailyField('dailyEnd').value,porcentaje_inicial:liters&&!dailyEmpty('dailyPercentStart')?dailyField('dailyPercentStart').value:null,porcentaje_final:liters&&!dailyEmpty('dailyPercentEnd')?dailyField('dailyPercentEnd').value:null,entradas:liters?0:dailyNum('dailyEntries'),rubros:dailyBreakdown('dailyRub_',dailySectors),pagos:dailyBreakdown('dailyPay_',dailyMethods),ajustes:dailyBreakdown('dailyAdj_',dailyAdjustments),descuentos:dailyBreakdown('dailyDis_',dailyDiscounts),depositos:dailyBreakdown('dailyDep_',dailyDeposits),confirmado:true};
      const label=id=>dailyField(id).selectedOptions[0]?.textContent||'—';
      const rows=[['Unidad',label('dailySource')],['Vendedor / chofer',dailyPending.chofer_id?label('dailySeller'):'Sin asignar'],['Ayudante',dailyPending.ayudante_id?label('dailyHelper'):'Sin asignar'],['Municipio',label('dailyZone')],['Lecturas',dailyPending.lectura_inicial+' → '+dailyPending.lectura_final],['Cantidad vendida',dailyField('dailyQuantity').textContent],['Precio',money(dailyPrice)],['Descuentos',dailyField('dailyDiscountTotal').textContent],['Venta neta',dailyField('dailyTotal').textContent],['Efectivo recibido',money(dailyPending.pagos.efectivo)],['Crédito',money(dailyPending.pagos.credito)],['Efectivo por depositar',dailyField('dailyCashRemaining').textContent]];
      dailyField('dailyConfirmContent').innerHTML=rows.map(([k,v])=>`<div class="daily-confirm-row"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
      dailyField('dailyConfirmDialog').showModal();
    };
    dailyField('dailyConfirmSave').onclick=async()=>{
      if(dailySaving||!dailyPending)return;
      const payload=dailyPending;dailyPending=null;dailyField('dailyConfirmDialog').close();
      dailySaving=true;dailyRenderTotals();setStatus('dailySaleMsg','Guardando…');
      try{await api('/api/internal-auth/gas-lp/ventas-diarias-piloto',{method:'POST',body:JSON.stringify(payload)});setStatus('dailySaleMsg','Cierre de prueba guardado.');dailyField('dailySource').value='';await dailyLoadOrigin();await loadDailySales();}
      catch(err){setStatus('dailySaleMsg',err.message,false);}
      finally{dailySaving=false;dailyRenderTotals();}
    };
  }
  dailyRefreshCatalogs();dailyRenderTotals();dailyLoadZones();loadDailySales();
}
