(() => {
  const node = id => document.getElementById(id);
  const form = node('weeklyPriceForm');
  if (!form) return;

  const status = node('weeklyPriceStatus');
  const result = node('weeklyPriceResult');
  const rows = node('weeklyPriceRows');

  let ready = null;

  function clearResult() {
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
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = event.submitter || form.querySelector('[type="submit"]');
    if (button.disabled) return;
    const profile = perfilId();
    const file = node('weeklyPricePdf').files[0];
    const photoRules = node('weeklyPricePhotoRules').checked;
    const data = new FormData(form);
    data.set('aplicar_reglas_foto', String(photoRules));
    clearResult();
    button.disabled = true;
    status.textContent = 'Leyendo precios del PDF…';
    try {
      const response = await fetch('/api/settings/precios-gas-lp', {
        method: 'POST', headers: authHeader(), body: data,
      });
      const output = await response.json();
      if (profile !== perfilId() || node('weeklyPricePdf').files[0] !== file
          || node('weeklyPricePhotoRules').checked !== photoRules) return;
      if (!response.ok) throw new Error(typeof output.detail === 'string' ? output.detail : 'No se pudo leer el PDF.');
      node('weeklyPriceCaption').textContent = `Vigencia ${output.vigencia}`;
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
      if (profile === perfilId() && node('weeklyPricePdf').files[0] === file
          && node('weeklyPricePhotoRules').checked === photoRules) status.textContent = error.message;
    } finally {
      button.disabled = false;
      if (status.textContent === 'Leyendo precios del PDF…') status.textContent = '';
    }
  });
  node('weeklyPriceDownload').addEventListener('click', () => {
    if (!ready || ready.profile !== perfilId()) {
      clearResult();
      status.textContent = 'Genera la tabla para la empresa seleccionada.';
      return;
    }
    const {output} = ready;
    const canvas = document.createElement('canvas');
    canvas.width = 1100;
    canvas.height = 224 + output.filas.length * 46;
    const context = canvas.getContext('2d');
    const rectangle = (color, x, y, w, h) => {
      context.fillStyle = color;
      context.fillRect(x, y, w, h);
    };
    const label = (value, x, y, font, color = '#172334', align = 'left') => {
      context.font = font + ' Arial, sans-serif';
      context.fillStyle = color;
      context.textAlign = align;
      context.textBaseline = 'middle';
      context.fillText(value, x, y);
    };
    rectangle('#ffffff', 0, 0, canvas.width, canvas.height);
    rectangle('#781d2e', 30, 26, 1040, 102);
    label('Precios semanales de Gas LP', 54, 58, 'bold 32px', '#fff');
    label(`Vigencia ${output.vigencia}`, 54, 99, '21px', '#fff');
    rectangle('#252e3d', 30, 146, 1040, 42);
    label('Municipio', 48, 167, 'bold 22px', '#fff');
    ['Kilo', 'Litro', '30 kg'].forEach((title, i) =>
      label(title, [650, 850, 1050][i], 167, 'bold 22px', '#fff', 'right'));
    output.filas.forEach((price, i) => {
      const y = 188 + i * 46;
      const color = i < 4 ? '#f2f3f5' : i < 9 ? '#fff2cb' : i < 12 ? '#e4f1df' : '#deebf7';
      rectangle(color, 30, y, 1040, 45);
      label(price.municipio, 48, y + 23, 'bold 23px');
      [price.kilo, price.litro, price.cilindro_30].forEach((value, j) => {
        if (value) label(`$${value}`, [650, 850, 1050][j], y + 23, 'bold 23px', '#172334', 'right');
      });
    });
    label('MXN con IVA · Fuente: PDF semanal de la CNE', 30, canvas.height - 16, '17px');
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
