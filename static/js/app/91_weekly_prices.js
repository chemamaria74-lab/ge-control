(() => {
  const node = id => document.getElementById(id);
  const form = node('weeklyPriceForm');
  if (!form) return;

  const settingsTab = node('weeklyPriceSettingsTab');
  const pricesTab = node('weeklyPriceTab');
  const status = node('weeklyPriceStatus');
  const result = node('weeklyPriceResult');
  const rows = node('weeklyPriceRows');

  function selectTab(showPrices) {
    node('weeklyPricePanel').hidden = !showPrices;
    node('weeklyPriceSettings').hidden = showPrices;
    pricesTab.setAttribute('aria-pressed', String(showPrices));
    settingsTab.setAttribute('aria-pressed', String(!showPrices));
  }

  function clearResult() {
    result.hidden = true;
    rows.replaceChildren();
    status.textContent = '';
  }

  settingsTab.addEventListener('click', () => selectTab(false));
  pricesTab.addEventListener('click', () => selectTab(true));
  form.addEventListener('change', clearResult);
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
      result.hidden = false;
      status.textContent = `Tabla lista con ${output.filas.length} municipios.`;
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
      if (status.textContent === 'Leyendo precios del PDF…') status.textContent = '';
    }
  });
})();
