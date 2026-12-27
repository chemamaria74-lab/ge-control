(() => {
  const node = id => document.getElementById(id);
  const form = node('weeklyPriceForm');
  if (!form) return;

  const status = node('weeklyPriceStatus');
  const result = node('weeklyPriceResult');
  const rows = node('weeklyPriceRows');

  let ready = null;
  let revision = 0;

  function clearResult() {
    revision++;
    ready = null;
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

  async function generate(fromCne) {
    if (search.disabled) return;
    const profile = perfilId();
    const selectedDate = dateInput.value;
    const file = node('weeklyPricePdf').files[0];
    const data = fromCne ? new FormData() : new FormData(form);
    if (fromCne) data.set('fecha', selectedDate);
    clearResult();
    const started = revision;
    const current = () => revision === started && profile === perfilId() && dateInput.value === selectedDate
      && node('weeklyPricePdf').files[0] === file;
    search.disabled = upload.disabled = true;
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
      ready = {output, profile};
      result.hidden = false;
      status.textContent = `Tabla lista con ${output.filas.length} municipios.`;
    } catch (error) {
      if (current()) status.textContent = error.message;
    } finally {
      search.disabled = upload.disabled = false;
      if (status.textContent === progress) status.textContent = '';
    }
  }
  node('weeklyPriceDownload').addEventListener('click', () => {
    if (!ready || ready.profile !== perfilId()) {
      clearResult();
      status.textContent = 'Genera la tabla para la empresa seleccionada.';
      return;
    }
    const {output} = ready;
    const canvas = document.createElement('canvas');
    canvas.width = 900;
    canvas.height = 148 + output.filas.length * 43;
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
    output.filas.forEach((price, i) => {
      const y = 120 + i * 43;
      const color = i < 4 ? '#f0f2f4' : i < 9 ? '#fff4cf' : i < 12 ? '#e5f2e0' : '#deebf7';
      fill(color, 24, y, 852, 43);
      fill('#9bacbb', 24, y + 42, 852, 1);
      label(price.municipio, 36, y + 21, 25);
      [price.kilo, price.litro, price.cilindro_30].forEach((value, column) => {
        if (value) label(`$${value}`, [545, 700, 859][column], y + 21, 25, '#145083', 'right');
      });
    });
    [24, 403, 561, 716, 875].forEach(x => fill('#9bacbb', x, 82, 1, 38 + output.filas.length * 43));
    label('MXN con IVA · Fuente: CNE', 24, canvas.height - 13, 15, '#485568');
    canvas.toBlob(blob => {
      if (!blob) {
        status.textContent = 'No se pudo preparar el PNG. Intenta de nuevo.';
        return;
      }
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'precios-semanales-gas-lp.png';
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }, 'image/png');
  });
})();
