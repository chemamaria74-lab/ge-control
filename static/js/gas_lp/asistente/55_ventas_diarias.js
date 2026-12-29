/* Isolated daily sales pilot using the existing company catalogs. */
const dailyField=id=>document.getElementById(id);
const dailySectors={residencial:'Residencial',comercial:'Comercio y servicios',industrial:'Industrial',agricola:'Agrícola',electricidad:'Electricidad',estacion:'Estación de servicio'};
const dailyMethods={efectivo:'Efectivo',transferencia:'Transferencia',tarjeta:'Tarjeta',cheque:'Cheque',voucher:'Voucher',credito:'Crédito'};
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
  for(const [id,rows] of [['dailySeller',CATALOGOS.choferes],['dailyHelper',CATALOGOS.ayudantes]]){
    const field=dailyField(id),old=field.value;field.innerHTML=dailyOptions(rows,r=>r.nombre);field.value=old;
  }
}
function dailyQuantity(){
  if(dailyEmpty('dailyStart')||dailyEmpty('dailyEnd'))return 0;
  const a=dailyNum('dailyStart'),b=dailyNum('dailyEnd');
  return dailyRound(dailyField('dailyProduct').value==='litros'?b-a:a+dailyNum('dailyEntries')-b);
}
function dailyBreakdown(group,keys){
  return Object.fromEntries(Object.keys(keys).map(k=>[k,dailyNum(group+k)]));
}
function dailyRenderTotals(){
  const qty=dailyQuantity(),total=dailyCents(qty*dailyPrice)/100;
  const sectors=Object.keys(dailySectors).filter(k=>dailyField('dailySector_'+k).checked);
  for(const k of Object.keys(dailySectors)){
    const field=dailyField('dailyRub_'+k);
    field.disabled=!sectors.includes(k);
    field.classList.toggle('hide',!sectors.includes(k));
    if(!sectors.includes(k))field.value='';
  }
  if(sectors.length===1)dailyField('dailyRub_'+sectors[0]).value=qty>0?String(qty):'';
  const classified=dailyRound(Object.values(dailyBreakdown('dailyRub_',dailySectors)).reduce((a,b)=>a+b,0));
  const paid=dailyCents(Object.values(dailyBreakdown('dailyPay_',dailyMethods)).reduce((a,b)=>a+b,0));
  const difference=dailyCents(total)-paid;
  const nonCash=Object.keys(dailyMethods).filter(k=>k!=='efectivo').reduce((sum,key)=>sum+dailyCents(dailyNum('dailyPay_'+key)),0);
  dailyField('dailyExpectedCash').textContent=money(Math.max(0,dailyCents(total)-nonCash)/100);
  dailyField('dailyCreditTotal').textContent=money(dailyNum('dailyPay_credito'));
  dailyField('dailyQuantity').textContent=qty>0?qty.toLocaleString('es-MX')+(dailyField('dailyProduct').value==='litros'?' L':' pzas'):'—';
  dailyField('dailyTotal').textContent=qty>0&&dailyPrice>0?money(total):'—';
  dailyField('dailyCaptured').textContent=money(paid/100);
  dailyField('dailyDifference').textContent=money(difference/100);
  dailyField('dailyDifference').style.color=difference===0?'':'#a51d2d';
  dailyField('dailySectorCheck').textContent=qty>0?`Clasificado: ${classified.toLocaleString('es-MX')} de ${qty.toLocaleString('es-MX')}`:'';
  dailyField('dailySave').disabled=dailySaving||!dailyReady||dailyPrice<=0||qty<=0||classified!==qty||difference!==0||!dailyField('dailyConfirmed').checked;
}
async function dailyLoadOrigin(){
  const version=++dailyOriginVersion,kind=dailyField('dailySourceType').value,id=dailyField('dailySource').value,product=dailyField('dailyProduct').value,isLitres=product==='litros';
  dailyReady=false;dailyPrice=0;dailyField('dailyPrice').value='';dailyField('dailyStart').value='';dailyField('dailyEnd').value='';
  dailyField('dailyPercentStart').value='';dailyField('dailyPercentEnd').value='';dailyField('dailyEntries').value='0';dailyField('dailyConfirmed').checked=false;
  for(const k of Object.keys(dailyMethods))dailyField('dailyPay_'+k).value='';
  for(const k of Object.keys(dailySectors)){dailyField('dailySector_'+k).checked=false;dailyField('dailyRub_'+k).value='';}
  dailyField('dailyStartLabel').textContent=isLitres?'Lectura inicial':'Piezas iniciales';
  dailyField('dailyEndLabel').textContent=isLitres?'Lectura final':'Piezas finales';
  dailyField('dailyStart').step=dailyField('dailyEnd').step=isLitres?'.0001':'1';
  for(const id of ['dailyPercentStartWrap','dailyPercentEndWrap'])dailyField(id).classList.toggle('hide',!isLitres);
  dailyField('dailyEntriesWrap').classList.toggle('hide',isLitres);
  setStatus('dailyOpeningHint','');dailyRenderTotals();
  if(!id)return;
  try{
    const data=await api('/api/internal-auth/gas-lp/ventas-diarias-piloto/origen?'+new URLSearchParams({origen_tipo:kind,origen_id:id,producto:product}));
    if(version!==dailyOriginVersion)return;
    dailyPrice=Number(data.precio||0);dailyField('dailyPrice').value=dailyPrice>0?money(dailyPrice):'Sin precio configurado';
    dailyField('dailyStart').readOnly=data.lectura_inicial!=null;
    dailyField('dailyStart').value=data.lectura_inicial??'';
    dailyField('dailyPercentStart').readOnly=data.porcentaje_inicial!=null;
    dailyField('dailyPercentStart').value=data.porcentaje_inicial??'';
    dailyField('dailySeller').value=data.chofer_id||'';dailyField('dailyHelper').value=data.ayudante_id||'';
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
    container.innerHTML=(data.ventas||[]).map(v=>`<div class="daily-sale-row"><div><b>${esc(v.origen_nombre)}</b><small>${esc(v.capturado_nombre)} · ${Number(v.cantidad).toLocaleString('es-MX')} ${v.producto==='litros'?'L':'pzas '+esc(v.producto.toUpperCase())}</small></div><strong>${money(v.total)}</strong></div>`).join('')||'<div class="empty">Sin ventas de prueba hoy.</div>';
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
    dailyField('dailySaleForm').addEventListener('input',event=>{if(event.target.id!=='dailyConfirmed')dailyField('dailyConfirmed').checked=false;dailyRenderTotals()});
    dailyField('dailySaleForm').onsubmit=async e=>{
      e.preventDefault();if(dailySaving||dailyField('dailySave').disabled)return;
      dailySaving=true;dailyRenderTotals();setStatus('dailySaleMsg','Guardando…');
      const liters=dailyField('dailyProduct').value==='litros';
      const payload={origen_tipo:dailyField('dailySourceType').value,origen_id:Number(dailyField('dailySource').value),producto:dailyField('dailyProduct').value,chofer_id:Number(dailyField('dailySeller').value)||null,ayudante_id:Number(dailyField('dailyHelper').value)||null,lectura_inicial:dailyField('dailyStart').value,lectura_final:dailyField('dailyEnd').value,porcentaje_inicial:liters&&!dailyEmpty('dailyPercentStart')?dailyField('dailyPercentStart').value:null,porcentaje_final:liters&&!dailyEmpty('dailyPercentEnd')?dailyField('dailyPercentEnd').value:null,entradas:liters?0:dailyNum('dailyEntries'),rubros:dailyBreakdown('dailyRub_',dailySectors),pagos:dailyBreakdown('dailyPay_',dailyMethods),confirmado:dailyField('dailyConfirmed').checked};
      try{await api('/api/internal-auth/gas-lp/ventas-diarias-piloto',{method:'POST',body:JSON.stringify(payload)});setStatus('dailySaleMsg','Cierre de prueba guardado.');await loadDailySales();dailyField('dailySource').value='';await dailyLoadOrigin();}
      catch(err){setStatus('dailySaleMsg',err.message,false);}
      finally{dailySaving=false;dailyRenderTotals();}
    };
  }
  dailyRefreshCatalogs();dailyRenderTotals();loadDailySales();
}
