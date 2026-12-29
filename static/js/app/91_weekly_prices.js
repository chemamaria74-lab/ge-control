(() => {
  const node = id => document.getElementById(id);
  const form = node('weeklyPriceForm');
  if (!form) return;

  const status = node('weeklyPriceStatus');
  const result = node('weeklyPriceResult');
  const rows = node('weeklyPriceRows');
  const share = node('weeklyPriceShare');
  const download = node('weeklyPriceDownload');
  const filename = 'precios-semanales-gas-lp.png';

  let ready = null;
  let revision = 0;
  let zonesProfile=null,zonesRevision=0;
  const zonesList=node('weeklyZonesList'),zonesStatus=node('weeklyZonesStatus'),zonesSave=node('weeklyZonesSave');
  async function loadZones(){
    const profile=perfilId(),version=++zonesRevision;
    zonesProfile=null;zonesSave.disabled=true;zonesList.replaceChildren();zonesStatus.textContent='Cargando municipios…';
    try{
      const response=await fetch('/api/settings/precios-gas-lp/zonas',{headers:authHeader()});
      const data=await response.json();
      if(version!==zonesRevision||profile!==perfilId())return;
      if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'No se pudieron cargar los municipios.');
      for(const zone of data.catalogo){
        const label=document.createElement('label'),input=document.createElement('input');
        input.type='checkbox';input.value=zone.municipio;input.checked=data.municipios.includes(zone.municipio);
        label.style.cssText='display:flex;align-items:center;gap:6px;cursor:pointer';
        input.style.cssText='width:auto;margin:0';label.append(input,document.createTextNode(zone.nombre+' · '+zone.estado));zonesList.append(label);
      }
      zonesProfile=profile;zonesSave.disabled=false;zonesStatus.textContent='';
    }catch(e){if(version===zonesRevision)zonesStatus.textContent=e.message;}
  }
  node('weeklyZones').addEventListener('toggle',()=>{if(node('weeklyZones').open)loadZones()});
  node('weeklyZonesLoad').onclick=loadZones;
  zonesSave.onclick=async()=>{
    if(zonesProfile!==perfilId()){await loadZones();return;}
    const profile=perfilId();zonesSave.disabled=true;
    try{
      const response=await fetch('/api/settings/precios-gas-lp/zonas',{method:'PUT',headers:{...authHeader(),'Content-Type':'application/json'},body:JSON.stringify({municipios:[...zonesList.querySelectorAll('input:checked')].map(x=>x.value)})});
      const data=await response.json();if(profile!==perfilId())return;
      if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'No se pudieron guardar los municipios.');
      zonesStatus.textContent='Municipios guardados para esta empresa.';
    }catch(e){if(profile===perfilId())zonesStatus.textContent=e.message;}finally{if(profile===perfilId())zonesSave.disabled=false;}
  };
  node('weeklyPricePublish').onclick=()=>{
    const preview=currentPreview();if(!preview)return;
    if(!confirm('¿Publicar estos precios para las ventas de la empresa seleccionada?'))return;
    generate(preview.fromCne,true);
  };

  function clearResult() {
    revision++;
    ready = null;
    share.hidden = true;
    result.hidden = true;
    rows.replaceChildren();
    status.textContent = '';
  }

  form.addEventListener('change', clearResult);
  node('weeklyPriceClear').addEventListener('click', () => {
    const input = node('weeklyPricePdf');
    input.value = '';
    clearResult();
    status.textContent = 'Carga borrada. Puedes seleccionar otro PDF.';
    input.focus();
  });
  const dateInput = node('weeklyPriceDate');
  const search = node('weeklyPriceSearch');
  const upload = form.querySelector('[type="submit"]');
  const source = node('weeklyPriceSource');
  const range = node('weeklyPriceRange');
  const displayDate = new Intl.DateTimeFormat('es-MX', {
    weekday: 'long', day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC',
  });

  function selectWeek(value, upcoming = false) {
    if (!value) {
      range.textContent = 'Elige una fecha para ver la vigencia de domingo a sábado.';
      return;
    }
    const start = new Date(`${value}T00:00:00Z`);
    start.setUTCDate(start.getUTCDate() - start.getUTCDay() + (upcoming ? 7 : 0));
    const end = new Date(start);
    end.setUTCDate(start.getUTCDate() + 6);
    dateInput.value = start.toISOString().slice(0, 10);
    range.textContent = `Del ${displayDate.format(start)} al ${displayDate.format(end)}`;
  }

  const today = new Intl.DateTimeFormat('sv-SE', {timeZone: 'America/Mexico_City'}).format(new Date());
  selectWeek(today, true);
  dateInput.addEventListener('change', () => {
    selectWeek(dateInput.value);
    clearResult();
  });
  search.addEventListener('click', () => {
    if (!dateInput.value) {
      status.textContent = 'Selecciona la semana que quieres consultar.';
      dateInput.focus();
      return;
    }
    generate(true);
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    generate(false);
  });

  async function generate(fromCne, publish=false) {
    if (search.disabled) return;
    const profile = perfilId();
    const selectedDate = dateInput.value;
    const file = node('weeklyPricePdf').files[0];
    const data = fromCne ? new FormData() : new FormData(form);
    if (fromCne) data.set('fecha', selectedDate);
    if(publish)data.set('publicar','true');
    clearResult();
    const started = revision;
    const current = () => revision === started && profile === perfilId() && dateInput.value === selectedDate
      && node('weeklyPricePdf').files[0] === file;
    search.disabled = upload.disabled = node('weeklyPricePublish').disabled = true;
    const progress = fromCne ? 'Buscando el PDF oficial de esa semana…' : 'Leyendo precios del PDF…';
    status.textContent = progress;
    try {
      const endpoint = '/api/settings/precios-gas-lp' + (fromCne ? '/cne' : '');
      const response = await fetch(endpoint, {method: 'POST', headers: authHeader(), body: data});
      const output = await response.json();
      if (!current()) return;
      if (!response.ok) throw new Error(typeof output.detail === 'string' ? output.detail : 'No se pudo generar la tabla.');
      node('weeklyPriceCaption').textContent = `Vigencia ${output.vigencia}`;
      source.hidden = !output.fuente_url;
      if (output.fuente_url) source.href = output.fuente_url;
      for (const price of output.filas) {
        const row = rows.insertRow();
        row.insertCell().textContent = price.municipio;
        for (const [key, limit] of [['kilo', 'tope_kilo'], ['litro', 'tope_litro'], ['cilindro_30', null]]) {
          const cell = row.insertCell();
          cell.textContent = price[key] ? `$${price[key]}` : '—';
          if (limit && price[key] !== price[limit]) {
            const note = document.createElement('small');
            note.textContent = `Tope $${price[limit]} · referencia ${price.referencia}`;
            cell.append(note);
          }
        }
      }
      const preview = {profile, fromCne, image: renderPriceImage(output), shareData: null};
      ready = preview;
      if (typeof navigator.share === 'function' && typeof navigator.canShare === 'function') {
        preview.image.then(blob => {
          if (!blob || ready !== preview) return;
          const data = {files: [new File([blob], filename, {type: 'image/png'})]};
          if (navigator.canShare(data)) {
            preview.shareData = data;
            share.hidden = false;
          }
        });
      }
      result.hidden = false;
      status.textContent = output.publicado ? `Precios publicados: ${output.publicado.inicio} al ${output.publicado.fin}.` : `Tabla lista con ${output.filas.length} municipios.`;
    } catch (error) {
      if (current()) status.textContent = error.message;
    } finally {
      search.disabled = upload.disabled = node('weeklyPricePublish').disabled = false;
      if (status.textContent === progress) status.textContent = '';
    }
  }
  function renderPriceImage(output) {
    const canvas = document.createElement('canvas');
    canvas.width = 900;
    const adjustedRows = output.filas.map(price => ({
      kilo: price.kilo !== price.tope_kilo,
      litro: price.litro !== price.tope_litro,
    }));
    canvas.height = 148 + adjustedRows.reduce((height, {kilo, litro}) =>
      height + (kilo || litro ? 66 : 43), 0);
    const context = canvas.getContext('2d');
    const fill = (color, x, y, width, height) => {
      context.fillStyle = color;
      context.fillRect(x, y, width, height);
    };
    const label = (value, x, y, size, color = '#142438', align = 'left', maxWidth = 820) => {
      context.font = `bold ${size}px Arial, sans-serif`;
      context.fillStyle = color;
      context.textAlign = align;
      context.textBaseline = 'middle';
      context.fillText(value, x, y, maxWidth);
    };
    const dates = output.vigencia
      .replace(/^(?:del|de)\s+/i, '')
      .replace(/\b0([1-9])\b/g, '$1')
      .replace(/ de (\d{4}) al (.+) de \1$/i, ' al $2 de $1');
    fill('#ffffff', 0, 0, canvas.width, canvas.height);
    fill('#ffec68', 24, 20, 852, 62);
    label(`Precios del ${dates}`, 450, 51, 34, '#123759', 'center');
    fill('#e1edf7', 24, 82, 852, 38);
    label('Municipio', 36, 101, 23);
    ['Kilo', 'Litro', '30 kg'].forEach((title, i) =>
      label(title, [545, 700, 859][i], 101, 23, '#123759', 'right'));
    let y = 120;
    output.filas.forEach((price, i) => {
      const {kilo, litro} = adjustedRows[i];
      const adjusted = kilo || litro;
      const height = adjusted ? 66 : 43;
      const color = i < 4 ? '#f0f2f4' : i < 9 ? '#fff4cf' : i < 12 ? '#e5f2e0' : '#deebf7';
      fill(color, 24, y, 852, height);
      fill('#9bacbb', 24, y + height - 1, 852, 1);
      label(price.municipio, 36, y + 21, 25);
      if (adjusted) {
        const unit = kilo && litro ? '' : kilo ? ' (kilo)' : ' (litro)';
        label(`Ref. ${price.referencia}${unit}`, 36, y + 48, 18, '#445d73', 'left', 351);
      }
      [price.kilo, price.litro, price.cilindro_30].forEach((value, column) => {
        if (value) label(`$${value}`, [545, 700, 859][column], y + 21, 25, '#145083', 'right');
      });
      y += height;
    });
    [24, 403, 561, 716, 875].forEach(x => fill('#9bacbb', x, 82, 1, y - 82));
    label('MXN con IVA · Fuente: CNE', 24, canvas.height - 13, 15, '#485568');
    return new Promise(resolve => canvas.toBlob(resolve, 'image/png'));
  }

  function currentPreview() {
    if (ready && ready.profile === perfilId()) return ready;
    clearResult();
    status.textContent = 'Genera la tabla para la empresa seleccionada.';
    return null;
  }

  share.addEventListener('click', async () => {
    const preview = currentPreview();
    if (!preview?.shareData) return;
    share.disabled = true;
    try {
      await navigator.share(preview.shareData);
    } catch (error) {
      if (error.name !== 'AbortError' && ready === preview) {
        status.textContent = 'No se pudo compartir la imagen. Puedes usar Descargar PNG.';
      }
    } finally {
      share.disabled = false;
    }
  });

  download.addEventListener('click', async () => {
    const preview = currentPreview();
    if (!preview) return;
    const blob = await preview.image;
    if (ready !== preview || preview.profile !== perfilId()) return;
    if (!blob) {
      status.textContent = 'No se pudo preparar el PNG. Intenta generar la tabla de nuevo.';
      return;
    }
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
})();
