begin;
alter table public.gas_lp_zonas_venta
  add column if not exists auto_publicar boolean not null default false,
  add column if not exists auto_ultima_consulta timestamptz,
  add column if not exists auto_semana date,
  add column if not exists auto_estado text,
  add column if not exists auto_detalle text;
alter table public.gas_lp_precios_venta_semana
  add column if not exists modo_publicacion text not null default 'manual';

-- Claim only outstanding weeks; repeated workers cannot claim the same company
-- within the retry interval. No browser role can invoke these functions.
create or replace function public.gas_lp_auto_precios_claim(p_inicio date)
returns table(user_id uuid, perfil_id bigint)
language sql security invoker set search_path = '' as $$
  update public.gas_lp_zonas_venta z
  set auto_ultima_consulta = now(), auto_semana = p_inicio,
      auto_estado = 'consultando', auto_detalle = null
  where z.auto_publicar and jsonb_array_length(z.municipios) > 0
    and extract(dow from p_inicio) = 0
    and exists(select 1 from public.perfiles_empresa p where p.id=z.perfil_id and p.user_id=z.user_id and p.activo)
    and (z.auto_semana is distinct from p_inicio or z.auto_ultima_consulta is null
         or z.auto_ultima_consulta <= now() - interval '1 hour')
    and not exists(select 1 from public.gas_lp_precios_venta_semana w
      where w.user_id=z.user_id and w.perfil_id=z.perfil_id and w.inicio=p_inicio)
  returning z.user_id,z.perfil_id;
$$;

-- Recheck opt-in while holding the configuration lock. Never overwrite a row
-- already published manually (or by a parallel worker).
create or replace function public.gas_lp_auto_precios_publicar(
  p_user_id uuid,p_perfil_id bigint,p_inicio date,p_filas jsonb,p_fuente text)
returns boolean language plpgsql security invoker set search_path = '' as $$
declare inserted_count integer;
begin
  perform 1 from public.gas_lp_zonas_venta z
    where z.user_id=p_user_id and z.perfil_id=p_perfil_id and z.auto_publicar
      and jsonb_array_length(z.municipios)>0 and z.auto_semana=p_inicio
      and exists(select 1 from public.perfiles_empresa p where p.id=z.perfil_id and p.user_id=z.user_id and p.activo)
    for update;
  if not found then return false; end if;
  if extract(dow from p_inicio)<>0 or jsonb_array_length(p_filas)=0 or p_fuente is null then
    raise exception 'Invalid weekly price source';
  end if;
  insert into public.gas_lp_precios_venta_semana(user_id,perfil_id,inicio,fin,filas,fuente_url,modo_publicacion)
  values(p_user_id,p_perfil_id,p_inicio,p_inicio+6,p_filas,p_fuente,'automatico')
  on conflict(user_id,perfil_id,inicio) do nothing;
  get diagnostics inserted_count = row_count;
  update public.gas_lp_zonas_venta set auto_estado='publicado',
    auto_detalle=case when inserted_count=1 then 'Precios CNE publicados automáticamente.' else 'Se conservó la publicación existente.' end
    where user_id=p_user_id and perfil_id=p_perfil_id;
  return inserted_count=1;
end;
$$;
revoke all on function public.gas_lp_auto_precios_claim(date) from public,anon,authenticated;
revoke all on function public.gas_lp_auto_precios_publicar(uuid,bigint,date,jsonb,text) from public,anon,authenticated;
grant execute on function public.gas_lp_auto_precios_claim(date) to service_role;
grant execute on function public.gas_lp_auto_precios_publicar(uuid,bigint,date,jsonb,text) to service_role;
commit;

-- Run every hour independently of the web server; wake only if an opted-in
-- active company is missing the applicable verified price week.
select cron.schedule('ge-cne-precios-semanales','0 * * * *',$job$
  with local_time as (select now() at time zone 'America/Mexico_City' as mx),
  target as (
    select mx::date - extract(dow from mx)::int
      + case when extract(dow from mx)=6 and extract(hour from mx)>=10 then 7 else 0 end as inicio
    from local_time
  )
  select net.http_get(url:='https://gecontrol.mx/health',timeout_milliseconds:=90000)
  where exists (
    select 1 from public.gas_lp_zonas_venta z
    join public.perfiles_empresa p on p.id=z.perfil_id and p.user_id=z.user_id and p.activo
    cross join target t
    where z.auto_publicar and jsonb_array_length(z.municipios)>0
      and (z.auto_semana is distinct from t.inicio or z.auto_ultima_consulta is null or z.auto_ultima_consulta<=now()-interval '1 hour')
      and not exists(select 1 from public.gas_lp_precios_venta_semana w where w.user_id=z.user_id and w.perfil_id=z.perfil_id and w.inicio=t.inicio)
  );
$job$);
