CONCILIACION_WORKSPACE_BY_TAB.mayoreo = 'mayoreo';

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
  } catch (error) {
    message.textContent = error.message;
  }
}
