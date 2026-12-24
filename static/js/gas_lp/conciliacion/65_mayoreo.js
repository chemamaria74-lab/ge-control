CONCILIACION_WORKSPACE_BY_TAB['mayoreo-facturas'] = 'mayoreo';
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
    status.textContent = '';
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
    if (luxPurchase?.profile === activePerfilId && luxPurchase) {
      luxPurchase.permit = payload.permiso_lux;
      updateLuxPurchaseQuote();
    }
    status.textContent = 'Datos guardados para las próximas facturas de Gas Lux.';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function resetLuxWholesaleSale() {
  luxPurchase = luxReviewedSale = null;
  luxField('luxSaleReviewStatus').textContent = '';
  luxField('luxWholesaleSale').classList.add('hidden');
  luxField('luxPurchaseDetails').classList.add('hidden');
  luxField('luxBuyDetails').replaceChildren();
  luxField('luxSellDetails').replaceChildren();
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
  luxField('luxSaleReviewStatus').textContent = '';
  luxField('luxSaleVerification').close();
  const markup = luxField('luxWholesaleMarkup').valueAsNumber;
  const {document: purchase, liters, cost} = luxPurchase;
  const net = Number((cost * (1 + markup / 100)).toFixed(6));
  luxPurchase.net = Number.isFinite(net) && markup >= 0 && net > 0 ? net : null;
  const number = value => Number(value).toLocaleString('es-MX', {maximumFractionDigits: 4});
  const customer = luxField('luxSaleClient');
  const sale = luxPurchase.net ? luxSaleTotals(liters, net) : null;
  renderLuxQuote('luxBuyDetails', [
    ['Total de la factura con IVA', Number(purchase.total_compra) > 0 ? money(purchase.total_compra) : 'No detectado'],
    ['Costo por litro sin IVA', `$${cost} / L`],
    ['Proveedor', purchase.proveedor || 'Petróleos Mexicanos'],
    ['RFC proveedor', purchase.rfc_proveedor || 'PME380607P35'],
    ['Litros comprados', number(liters)],
    ['Kilos declarados', purchase.kilos ? number(purchase.kilos) : 'No detectados'],
    ['Factura de compra', purchase.folio],
    ['Permiso del proveedor', purchase.permiso_proveedor],
  ]);
  renderLuxQuote('luxSellDetails', [
    ['Total estimado de la factura con IVA', sale ? money(sale.total) : '—'],
    ['Precio por litro sin IVA', sale ? `$${net.toFixed(6)} / L` : '—'],
    ['Aumento sobre costo', sale ? `${markup}%` : 'Revisa el porcentaje'],
    ['Cliente', customer.value ? customer.selectedOptions[0].text : 'Por seleccionar', true],
    ['Litros a facturar', number(liters)],
    ['Permiso de Gas Lux', luxPurchase.permit || 'Consulta Datos del comercializador'],
    ['Subtotal', sale ? money(sale.subtotal) : '—'],
    ['IVA', sale ? money(sale.tax) : '—'],
  ]);
  luxField('luxPurchaseDetails').classList.remove('hidden');
  luxField('luxWholesaleSale').classList.toggle('hidden', !luxPurchase.net);
}

function renderLuxQuote(id, rows) {
  luxField(id).replaceChildren(...rows.map(([label, value, wide]) => {
    const item = document.createElement('div');
    if (wide) item.classList.add('lux-quote-wide');
    const title = document.createElement('dt');
    const data = document.createElement('dd');
    title.textContent = label;
    data.textContent = value || 'No detectado';
    item.append(title, data);
    return item;
  }));
}

function luxSaleTotals(liters, net) {
  const grossPrice = invoiceRound(net * 1.16, 6);
  const gross = invoiceRound(invoiceRound(liters, 4) * grossPrice, 2);
  const subtotal = invoiceRound(gross / 1.16, 2);
  const tax = invoiceRound(subtotal * 0.16, 2);
  return {grossPrice, subtotal, tax, total: invoiceRound(subtotal + tax, 2)};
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
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'btn ghost';
    edit.textContent = 'Editar';
    edit.addEventListener('click', () => editLuxWholesaleClient(client));
    row.insertCell().append(edit);
    return row;
  }));
  if (!data.clientes.length) {
    const cell = catalog.insertRow().insertCell();
    cell.colSpan = 7;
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

function editLuxWholesaleClient(client) {
  const rfc = luxField('luxCatalogRfc');
  const form = rfc.form;
  for (const name of ['rfc', 'nombre', 'cp', 'regimen_fiscal', 'uso_cfdi']) {
    form.elements.namedItem(name).value = client[name] || '';
  }
  form.elements.namedItem('email_adicional_1').value = client.email_adicional || '';
  form.elements.namedItem('email').value = client.email_facturacion || '';
  rfc.readOnly = true;
  luxField('luxCancelClientEdit').hidden = false;
  luxField('luxCatalogStatus').textContent = 'Editando ' + client.nombre;
  form.elements.namedItem('nombre').focus();
}

function resetLuxClientEdit() {
  const rfc = luxField('luxCatalogRfc');
  rfc.form.reset();
  rfc.readOnly = false;
  luxField('luxCancelClientEdit').hidden = true;
  luxField('luxCatalogStatus').textContent = '';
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
    resetLuxClientEdit();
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
    total_compra: xml.documentElement.getAttribute('Total'),
    folio: [xml.documentElement.getAttribute('Serie'), xml.documentElement.getAttribute('Folio')].filter(Boolean).join(' ')};
}

async function applyLuxWholesalePrice(){
  if (luxStamping) return;
  resetLuxWholesaleSale();
  const message = document.getElementById('luxWholesaleMessage');
  try {
    if (activePerfil()?.rfc !== 'GLU760309457') return;
    const profile = activePerfilId;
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
    const net = Number((cost * (1 + markup / 100)).toFixed(6));
    if (!Number.isFinite(net) || net <= 0) throw new Error('El precio calculado debe ser mayor a cero.');
    const [, commercializer] = await Promise.all([
      loadLuxWholesaleOptions(),
      api(luxCommercializerPath).catch(() => null),
    ]);
    if (activePerfilId !== profile || luxField('luxWholesaleXml').files[0] !== file) return;
    luxPurchase = {document: purchase, liters: Number(purchase.litros), cost, profile, permit: commercializer?.permiso_lux};
    luxField('luxSaleLiters').textContent = luxPurchase.liters.toLocaleString('es-MX', {maximumFractionDigits: 4});
    message.textContent = '';
    updateLuxPurchaseQuote();
  } catch (error) {
    message.textContent = error.message;
  }
}

async function reviewLuxWholesaleSale(button) {
  const status = luxField('luxSaleReviewStatus');
  const purchase = luxPurchase;
  if (!purchase?.net || activePerfilId !== purchase.profile || luxStamping) {
    status.textContent = 'Analiza la factura de compra antes de continuar.';
    return;
  }
  if (!purchase.document.uuid) {
    status.textContent = 'Falta el UUID de compra. Analiza el XML para continuar.';
    return;
  }
  const liters = purchase.liters;
  const customer = luxField('luxSaleClient');
  if (!customer.value) {
    status.textContent = customer.options.length > 1
      ? 'Selecciona un cliente de Mayoreo.'
      : 'Agrega un cliente en Clientes de Mayoreo.';
    customer.focus();
    return;
  }
  if (!(liters > 0)) {
    status.textContent = 'No se detectaron litros válidos. Vuelve a analizar la factura.';
    return;
  }
  button.disabled = true;
  status.textContent = 'Verificando el permiso de Gas Lux…';
  try {
    const {permiso_lux: permit} = await api(luxCommercializerPath);
    if (luxPurchase !== purchase || activePerfilId !== purchase.profile) return;
    if (!/^(?:H|LP)\/\d+\/COM\/\d{4}$/.test(permit)) {
      status.textContent = 'Guarda el permiso de Gas Lux en Datos del comercializador antes de continuar.';
      return;
    }
    if (!purchase.net || !customer.value) {
      status.textContent = 'Revisa el porcentaje y selecciona un cliente de Mayoreo.';
      return;
    }
    openLuxSaleVerification(purchase, customer, permit);
    status.textContent = '';
  } catch (error) {
    if (luxPurchase === purchase) status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function openLuxSaleVerification(purchase, customer, permit) {
  const liters = purchase.liters;
  const method = luxField('luxSaleMethod').value;
  if (!method) throw new Error('Selecciona PUE o PPD antes de abrir la revisión.');
  const {grossPrice, subtotal, tax, total} = luxSaleTotals(liters, purchase.net);
  luxReviewedSale = {
    compra_uuid: purchase.document.uuid, cliente_id: Number(customer.value), litros: liters,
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
    `Precio de venta antes de IVA: $${purchase.net.toFixed(6)} / L`,
    `Pago: ${method} · ${luxReviewedSale.forma_pago}`,
    `Subtotal: ${money(subtotal)}`, `IVA: ${money(tax)}`, `Total: ${money(total)}`,
  ].join('\n');
  luxField('luxConfirmStamp').textContent = `Confirmar y timbrar ${method}`;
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
    luxField('luxWholesaleXml').value = '';
    const invoice = result.factura;
    const delivery = result.email?.ok ? 'Correo enviado.' : 'Revisa el estado del correo en Facturas.';
    luxField('luxIssuedInvoice').classList.remove('hidden');
    luxField('luxIssuedComplement').classList.toggle('hidden', invoice.metodo_pago !== 'PPD');
    luxField('luxWholesaleMessage').textContent = `Factura ${invoice.serie || 'F'}-${invoice.folio || invoice.record_uuid} timbrada como ${invoice.metodo_pago} · ${invoice.forma_pago}. UUID ${invoice.uuid_sat}. ${delivery}`;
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
luxField('luxSaleClient').addEventListener('change', updateLuxPurchaseQuote);

async function openLuxIssuedInvoice(complement) {
  if (!complement) return openLuxInvoices(true);
  switchTab('complementos');
  try {
    await buscarComplementos();
  } catch (error) {
    switchTab('mayoreo');
    luxField('luxWholesaleMessage').textContent = error.message;
  }
}

let luxInvoices = [];
let luxInvoicesRequest = 0;

async function openLuxInvoices(currentMonth = false) {
  switchTab('mayoreo-facturas');
  const monthField = luxField('luxInvoiceMonth');
  if (currentMonth || !monthField.value) monthField.value = today().slice(0, 7);
  if (currentMonth) luxField('luxInvoiceSearch').value = '';
  await loadLuxInvoices();
}

async function loadLuxInvoices() {
  const request = ++luxInvoicesRequest;
  const profile = activePerfilId;
  const period = luxField('luxInvoiceMonth').value;
  const status = luxField('luxInvoiceStatus');
  luxInvoices = [];
  luxField('luxInvoiceRows').replaceChildren();
  status.textContent = 'Cargando facturas de Mayoreo…';
  try {
    const data = await api('/api/internal-auth/gas-lp/conciliacion/mayoreo/facturas?periodo=' + encodeURIComponent(period));
    if (request !== luxInvoicesRequest || profile !== activePerfilId) return;
    luxInvoices = data.facturas;
    renderLuxInvoices();
  } catch (error) {
    if (request === luxInvoicesRequest && profile === activePerfilId) status.textContent = error.message;
  }
}

function renderLuxInvoices() {
  const search = luxField('luxInvoiceSearch').value.trim().toLocaleLowerCase('es-MX');
  const rows = luxInvoices.filter(invoice =>
    [invoice.cliente_nombre, invoice.rfc_receptor, invoice.folio, invoice.record_uuid, invoice.uuid_sat]
      .some(value => String(value || '').toLocaleLowerCase('es-MX').includes(search))
  );
  luxField('luxInvoiceStatus').textContent = rows.length
    ? `${rows.length} ${rows.length === 1 ? 'factura' : 'facturas'}`
    : 'No hay facturas de Mayoreo que coincidan.';
  const body = luxField('luxInvoiceRows');
  body.replaceChildren();
  for (const invoice of rows) {
    const row = body.insertRow();
    const values = [
      dateDMY(invoice.fecha_timbrado), [invoice.cliente_nombre, invoice.rfc_receptor].filter(Boolean).join(' · '),
      invoice.folio, invoice.uuid_sat,
      Number(invoice.volumen_litros || 0).toLocaleString('es-MX', {maximumFractionDigits: 4}),
      money(invoice.total), [invoice.metodo_pago, invoice.forma_pago].filter(Boolean).join(' · '), invoice.status,
    ];
    for (const value of values) row.insertCell().textContent = value || '—';
    const documents = row.insertCell();
    for (const type of ['pdf', 'xml']) {
      const link = document.createElement('a');
      link.className = 'btn ghost sm';
      link.textContent = type.toUpperCase();
      link.target = '_blank';
      link.rel = 'noopener';
      const params = new URLSearchParams({token, perfil_id: activePerfilId});
      link.href = `/api/internal-auth/gas-lp/facturas/${encodeURIComponent(invoice.id)}/${type}?${params}`;
      documents.append(link);
    }
  }
}

luxField('luxInvoiceSearchForm').addEventListener('submit', event => {
  event.preventDefault();
  loadLuxInvoices();
});
luxField('luxInvoiceSearch').addEventListener('input', renderLuxInvoices);
luxField('luxInvoiceMonth').addEventListener('change', () => {
  if (luxField('luxInvoiceMonth').value) loadLuxInvoices();
});
