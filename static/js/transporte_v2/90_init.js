window.addEventListener('DOMContentLoaded', async () => {
  const params = new URLSearchParams(location.search);
  const urlToken = String(params.get('token') || '').trim();
  if (urlToken.split('.').length === 3 && trv2TokenSubject(urlToken) &&
      (!sessionStorage.getItem(TRV2_TAB_USER_KEY) || trv2TokenSubject(urlToken) === sessionStorage.getItem(TRV2_TAB_USER_KEY))) {
    TRV2_TOKEN = urlToken;
    sessionStorage.setItem(TRV2_TAB_TOKEN_KEY, urlToken);
    sessionStorage.setItem(TRV2_TAB_USER_KEY, trv2TokenSubject(urlToken));
    // El token no debe permanecer en historial, capturas o enlaces copiados.
    params.delete('token');
    const cleanQuery = params.toString();
    history.replaceState(null, '', `${location.pathname}${cleanQuery ? `?${cleanQuery}` : ''}${location.hash}`);
  } else if (urlToken) {
    // Nunca reemplazar una sesión válida con un token opaco/mal formado.
    params.delete('token');
    const cleanQuery = params.toString();
    history.replaceState(null, '', `${location.pathname}${cleanQuery ? `?${cleanQuery}` : ''}${location.hash}`);
  }
  // No cargar catálogos ni permitir acciones hasta validar identidad y empresa.
  const ok = await trv2BootstrapAuth();
  if (ok) await trv2RefreshAll();
});
