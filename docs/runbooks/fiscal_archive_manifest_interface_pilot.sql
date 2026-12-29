-- Staging only; requires fiscal_archive_manifest_pilot.sql.
create or replace function public.fiscal_archive_pilot_register(
    p_tenant uuid, p_request bigint, p_response bigint,
    p_kind text, p_sha256 text, p_path text, p_bytes bigint
) returns void
language plpgsql security invoker set search_path = ''
as $$
begin
    if not exists (
        select 1 from public.pac_requests q
        join public.pac_responses r on r.request_id = q.id
        where q.id = p_request and r.id = p_response
          and q.tenant_id = p_tenant and q.environment = 'sandbox'
    ) then
        raise exception 'Invalid sandbox fiscal archive ownership';
    end if;
    insert into fiscal_archive_private.manifest
        (tenant_id,request_id,response_id,kind,sha256,object_path,original_bytes)
    values (p_tenant,p_request,p_response,p_kind,p_sha256,p_path,p_bytes)
    on conflict (tenant_id,request_id,response_id,kind,sha256) do nothing;
end;
$$;
revoke all on function public.fiscal_archive_pilot_register(uuid,bigint,bigint,text,text,text,bigint) from public,anon,authenticated;
grant execute on function public.fiscal_archive_pilot_register(uuid,bigint,bigint,text,text,text,bigint) to service_role;
grant usage on schema fiscal_archive_private to service_role;
grant insert,select on fiscal_archive_private.manifest to service_role;
-- No delete or update grant; no client-facing access.
