CONCILIACION_WORKSPACE_BY_TAB.mayoreo = 'mayoreo';
CONCILIACION_WORKSPACE_BY_TAB['mayoreo-clientes'] = 'mayoreo';
let luxPurchase = null;
let luxReviewedSale = null;
let luxStamping = false;
const luxField = id => document.getElementById(id);

function resetLuxWholesaleSale() {
  luxPurchase = luxReviewedSale = null;
  luxField('luxWholesaleSale').classList.add('hidden');
  luxField('luxSaleVerification').close();
}

async function loadLuxWholesaleOptions() {
  const profile = activePerfilId;
  const data = await api('/api/internal-auth/gas-lp/conciliacion/mayoreo/opciones');
  if (activePerfilId !== profile || activePerfil()?.rfc !== 'GLU760309457') return;
  const previous = luxField('luxSaleClient').value;
  luxField('luxSaleClient').replaceChildren(new Option('Selecciona', ''), ...data.clientes.map(row =>
    new Option(`${row.nombre} · ${row.rfc}`, row.id)));
  if (data.clientes.some(row => String(row.id) === previous)) luxField('luxSaleClient').value = previous;
  const catalog = luxField('luxCatalogRows');
  catalog.replaceChildren(...data.clientes.map(client => {
    const row = document.createElement('tr');
    for (const key of ['nombre', 'rfc', 'cp', 'regimen_fiscal', 'uso_cfdi', 'email_facturacion']) {
      row.insertCell().textContent = client[key] || '—';
    }
    return row;
  }));
  if (!data.clientes.length) {
    const cell = catalog.insertRow().insertCell();
    cell.colSpan = 6;
    cell.textContent = 'Todavía no hay clientes de Mayoreo.';
  }
}

async function refreshLuxWholesaleCatalog() {
  if (activePerfil()?.rfc !== 'GLU760309457') return;
  try {
    await loadLuxWholesaleOptions();
  } catch (error) {
    luxField('luxCatalogStatus').textContent = error.message;
  }
}

async function addLuxWholesaleClient(button) {
  const input = luxField('luxCatalogRfc');
  const form = input.form;
  const status = luxField('luxCatalogStatus');
  button.disabled = true;
  try {
    const payload = Object.fromEntries(Array.from(new FormData(form), ([name, value]) => [name, value.trim()]));
    payload.rfc = payload.rfc.toUpperCase();
    payload.uso_cfdi = payload.uso_cfdi.toUpperCase();
    await api('/api/internal-auth/gas-lp/conciliacion/mayoreo/clientes', {
      method: 'POST', body: JSON.stringify(payload),
    });
    await loadLuxWholesaleOptions();
    form.reset();
    status.textContent = 'Cliente guardado en el catálogo de Mayoreo.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function readLuxWholesaleXml(file) {
  const xml = new DOMParser().parseFromString(await file.text(), 'application/xml');
  const elements = tag => Array.from(xml.getElementsByTagNameNS('*', tag));
  const supplier = elements('Emisor')[0]?.getAttribute('Rfc');
  const buyer = elements('Receptor')[0]?.getAttribute('Rfc');
  const uuid = elements('TimbreFiscalDigital')[0]?.getAttribute('UUID');
  const lines = elements('Concepto');
  const product = lines[0];
  if (xml.querySelector('parsererror') || supplier !== 'PME380607P35' || buyer !== 'GLU760309457' || !uuid
    || xml.documentElement.getAttribute('TipoDeComprobante') !== 'I'
    || xml.documentElement.getAttribute('Moneda') !== 'MXN'
    || lines.length !== 1 || product.getAttribute('ClaveProdServ') !== '15111510'
    || product.getAttribute('ClaveUnidad') !== 'LTR') {
    throw new Error('Se requiere una factura MXN de Pemex a Gas Lux con un solo concepto de Gas LP en litros.');
  }
  return {litros: product.getAttribute('Cantidad'), costo: product.getAttribute('ValorUnitario')};
}

async function applyLuxWholesalePrice(){
  if (luxStamping) return;
  resetLuxWholesaleSale();
  const message = document.getElementById('luxWholesaleMessage');
  try {
    if (activePerfil()?.rfc !== 'GLU760309457') return;
    const file = document.getElementById('luxWholesaleXml').files[0];
    if (!file || file.size > 2_000_000) throw new Error('Selecciona un PDF o XML de hasta 2 MB.');
    message.textContent = 'Leyendo factura de compra…';
    const purchase = /\.pdf$/i.test(file.name)
      ? await api('/api/internal-auth/gas-lp/conciliacion/mayoreo/leer-pdf', {
          method: 'POST', body: file, headers: {'Content-Type': 'application/pdf'}
        })
      : await readLuxWholesaleXml(file);
    if (activePerfil()?.rfc !== 'GLU760309457' || document.getElementById('luxWholesaleXml').files[0] !== file) return;
    const markup = document.getElementById('luxWholesaleMarkup').valueAsNumber;
    const cost = Number(purchase.costo);
    if (!Number.isFinite(cost) || cost <= 0 || !Number.isFinite(markup) || markup < 0) {
      throw new Error('Revisa el costo unitario y el porcentaje.');
    }
    const net = Number((cost * (1 + markup / 100)).toFixed(3));
    if (!Number.isFinite(net) || net <= 0) throw new Error('El precio calculado debe ser mayor a cero.');
    message.textContent = `Compra de ${purchase.litros} L. Precio de venta antes de IVA: $${net.toFixed(3)} por litro. Verifica los litros vendidos antes de emitir la factura.`;
    await loadLuxWholesaleOptions();
    if (activePerfil()?.rfc !== 'GLU760309457' || luxField('luxWholesaleXml').files[0] !== file ||
        luxField('luxWholesaleMarkup').valueAsNumber !== markup) return;
    luxPurchase = {liters: Number(purchase.litros), net, profile: activePerfilId};
    luxField('luxSaleLiters').value = luxPurchase.liters;
    luxField('luxWholesaleSale').classList.remove('hidden');
  } catch (error) {
    message.textContent = error.message;
  }
}

function reviewLuxWholesaleSale() {
  if (!luxPurchase || activePerfilId !== luxPurchase.profile || luxStamping) return;
  const liters = luxPurchase.liters;
  const customer = luxField('luxSaleClient');
  if (!customer.value || !(liters > 0)) {
    luxField('luxWholesaleMessage').textContent = 'Selecciona un cliente de Mayoreo y verifica los litros detectados.';
    return;
  }
  const method = luxField('luxSaleMethod').value;
  const grossPrice = invoiceRound(luxPurchase.net * 1.16, 6);
  const gross = invoiceRound(invoiceRound(liters, 4) * grossPrice, 2);
  const subtotal = invoiceRound(gross / 1.16, 2);
  const tax = invoiceRound(subtotal * 0.16, 2);
  const total = invoiceRound(subtotal + tax, 2);
  luxReviewedSale = {
    cliente_id: Number(customer.value), litros: liters,
    precio_con_iva: grossPrice, metodo_pago: method, forma_pago: method === 'PPD' ? '99' : luxField('luxSaleForm').value,
    total_preview: total,
  };
  luxField('luxSaleSummary').textContent = [
    'Emisor: Gas Lux', `Cliente: ${customer.selectedOptions[0].text}`,
    'Operación: reventa directa',
    `Litros vendidos: ${liters}`, `Precio por litro antes de IVA: $${luxPurchase.net.toFixed(3)}`,
    `Pago: ${method} · ${luxReviewedSale.forma_pago}`,
    `Subtotal: ${money(subtotal)}`, `IVA: ${money(tax)}`, `Total: ${money(total)}`,
  ].join('\n');
  luxField('luxSaleStampStatus').textContent = '';
  luxField('luxSaleVerification').showModal();
}

async function stampLuxWholesaleSale(button) {
  if (luxStamping || !luxReviewedSale || !luxPurchase || activePerfilId !== luxPurchase.profile) return;
  luxStamping = button.disabled = true;
  const status = luxField('luxSaleStampStatus');
  status.textContent = 'Timbrando…';
  try {
    const result = await api('/api/internal-auth/gas-lp/conciliacion/mayoreo/refacturar', {
      method: 'POST', body: JSON.stringify(luxReviewedSale)
    });
    resetLuxWholesaleSale();
    const invoice = result.factura;
    const delivery = result.email?.ok ? 'Correo enviado.' : 'Revisa el estado del correo en Facturas.';
    luxField('luxWholesaleMessage').textContent = `Factura ${invoice.serie}-${invoice.folio} timbrada. UUID ${invoice.uuid_sat}. ${delivery}`;
  } catch (error) {
    status.textContent = `${error.message} Revisa Facturas antes de volver a intentar.`;
    luxReviewedSale = null;
  } finally {
    luxStamping = button.disabled = false;
  }
}

for (const id of ['luxWholesaleXml', 'luxWholesaleMarkup', 'empresaSelect']) {
  luxField(id).addEventListener('change', resetLuxWholesaleSale);
}
