CONCILIACION_WORKSPACE_BY_TAB.mayoreo = 'mayoreo';
CONCILIACION_WORKSPACE_BY_TAB['mayoreo-clientes'] = 'mayoreo';
CONCILIACION_WORKSPACE_BY_TAB['mayoreo-comercializador'] = 'mayoreo';
let luxPurchase = null;
let luxReviewedSale = null;
let luxStamping = false;
const luxField = id => document.getElementById(id);
const luxCommercializerPath = '/api/internal-auth/gas-lp/conciliacion/mayoreo/comercializador';

async function loadLuxCommercializer() {
  const profile = activePerfilId;
  const input = luxField('luxCommercializerPermit');
  const status = luxField('luxCommercializerStatus');
  input.form.reset();
  status.textContent = 'Cargando…';
  try {
    const data = await api(luxCommercializerPath);
    if (activePerfilId !== profile) return;
    for (const [key, value] of Object.entries(data)) {
      const field = input.form.elements.namedItem(key);
      if (field) field.value = value || '';
    }
    status.textContent = input.value ? '' : 'Captura el número del título de Gas Lux.';
  } catch (error) {
    if (activePerfilId === profile) status.textContent = error.message;
  }
}

async function saveLuxCommercializer(button) {
  const status = luxField('luxCommercializerStatus');
  button.disabled = true;
  try {
    const payload = Object.fromEntries(Array.from(new FormData(button.form), ([key, value]) => [key, value.trim()]));
    payload.permiso_lux = payload.permiso_lux.toUpperCase();
    await api(luxCommercializerPath, {
      method: 'PUT',
      body: JSON.stringify(payload),
    });
    status.textContent = 'Datos guardados para las próximas facturas de Gas Lux.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function resetLuxWholesaleSale() {
  luxPurchase = luxReviewedSale = null;
  luxField('luxWholesaleSale').classList.add('hidden');
  luxField('luxPurchaseDetails').classList.add('hidden');
  luxField('luxPurchaseDetails').replaceChildren();
  luxField('luxSaleVerification').close();
}

function clearLuxWholesaleUpload() {
  if (luxStamping) return;
  luxField('luxWholesaleXml').value = '';
  luxField('luxWholesaleMessage').textContent = '';
  resetLuxWholesaleSale();
}

function updateLuxPurchaseQuote() {
  if (!luxPurchase || luxStamping) return;
  luxReviewedSale = null;
  luxField('luxSaleVerification').close();
  const markup = luxField('luxWholesaleMarkup').valueAsNumber;
  const {document: purchase, liters, cost} = luxPurchase;
  const net = Number((cost * (1 + markup / 100)).toFixed(3));
  luxPurchase.net = Number.isFinite(net) && markup >= 0 && net > 0 ? net : null;
  const details = luxField('luxPurchaseDetails');
  const number = value => Number(value).toLocaleString('es-MX', {maximumFractionDigits: 3});
  const rows = [
    ['Proveedor', purchase.proveedor || 'Petróleos Mexicanos'],
    ['RFC proveedor', purchase.rfc_proveedor || 'PME380607P35'],
    ['Receptor de la compra', 'Gas Lux · GLU760309457'],
    ['UUID de compra', purchase.uuid], ['Factura de compra', purchase.folio],
    ['Litros', number(liters)], ['Kilos declarados', purchase.kilos ? number(purchase.kilos) : 'No detectados'],
    ['Permiso del proveedor', purchase.permiso_proveedor],
    ['Costo antes de IVA', `$${cost.toFixed(5)} / L`],
    ['Aumento sobre costo', luxPurchase.net ? `${markup}% · $${(net - cost).toFixed(5)} / L` : 'Revisa el porcentaje'],
    ['Venta antes de IVA', luxPurchase.net ? `$${net.toFixed(3)} / L` : '—'],
    ['Diferencia antes de IVA', luxPurchase.net ? money((net - cost) * liters) : '—'],
  ];
  details.replaceChildren(...rows.map(([label, value]) => {
    const item = document.createElement('div');
    const title = document.createElement('dt');
    const data = document.createElement('dd');
    title.textContent = label;
    data.textContent = value || 'No detectado';
    data.style.margin = '0';
    item.append(title, data);
    return item;
  }));
  details.classList.remove('hidden');
  luxField('luxWholesaleSale').classList.toggle('hidden', !luxPurchase.net);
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
  return {litros: product.getAttribute('Cantidad'), costo: product.getAttribute('ValorUnitario'), uuid,
    folio: [xml.documentElement.getAttribute('Serie'), xml.documentElement.getAttribute('Folio')].filter(Boolean).join(' ')};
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
    luxPurchase = {document: purchase, liters: Number(purchase.litros), cost, profile: activePerfilId};
    luxField('luxSaleLiters').value = luxPurchase.liters;
    message.textContent = '';
    updateLuxPurchaseQuote();
  } catch (error) {
    message.textContent = error.message;
  }
}

async function reviewLuxWholesaleSale() {
  if (!luxPurchase?.net || activePerfilId !== luxPurchase.profile || luxStamping) return;
  const liters = luxPurchase.liters;
  const customer = luxField('luxSaleClient');
  const purchase = luxPurchase;
  let permit;
  try {
    permit = (await api(luxCommercializerPath)).permiso_lux;
  } catch (error) {
    luxField('luxWholesaleMessage').textContent = error.message;
    return;
  }
  if (luxPurchase !== purchase || activePerfilId !== purchase.profile || luxField('luxSaleVerification').open) return;
  if (!/^H\/\d+\/COM\/\d{4}$/.test(permit)) {
    luxField('luxWholesaleMessage').textContent = 'Guarda el permiso de Gas Lux en Datos del comercializador antes de continuar.';
    return;
  }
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
    total_preview: total, permiso_lux: permit,
  };
  luxField('luxSaleSummary').textContent = [
    'Emisor: Gas Lux', `Cliente: ${customer.selectedOptions[0].text}`,
    'Operación: reventa directa',
    `Permiso de Gas Lux: ${permit}`,
    `Litros vendidos: ${liters.toLocaleString('es-MX')}`,
    `Kilos declarados en la compra: ${purchase.document.kilos?.toLocaleString('es-MX') || 'No detectados'}`,
    `Costo de compra antes de IVA: $${purchase.cost.toFixed(5)} / L`,
    `Precio de venta antes de IVA: $${purchase.net.toFixed(3)} / L`,
    `Diferencia: $${(purchase.net - purchase.cost).toFixed(5)} / L`,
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

for (const id of ['luxWholesaleXml', 'empresaSelect']) {
  luxField(id).addEventListener('change', resetLuxWholesaleSale);
}
luxField('luxWholesaleMarkup').addEventListener('input', updateLuxPurchaseQuote);
