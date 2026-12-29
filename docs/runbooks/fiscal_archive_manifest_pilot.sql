-- Staging review only. Do not execute in production.
-- Bucket must be provisioned through the Storage API, not direct SQL.
create schema if not exists fiscal_archive_private;
revoke all on schema fiscal_archive_private from public, anon, authenticated;
create table if not exists fiscal_archive_private.manifest (
    tenant_id uuid not null,
    request_id bigint not null references public.pac_requests(id),
    response_id bigint not null references public.pac_responses(id),
    kind text not null check (kind in ('xml_original','xml_timbrado','acuse_cancelacion','response_payload')),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    object_path text not null,
    original_bytes bigint not null check (original_bytes > 0),
    verified_at timestamptz not null default now(),
    primary key (tenant_id, request_id, response_id, kind, sha256),
    unique (object_path),
    check (object_path = tenant_id::text || '/' || request_id::text || '/' || response_id::text || '/' || kind || '/' || sha256 || '.gz')
);
alter table fiscal_archive_private.manifest enable row level security;
revoke all on fiscal_archive_private.manifest from public, anon, authenticated;
-- No client policies or grants. Backend access requires a separately reviewed
-- server-only interface verifying request tenant and response/request linkage.
-- Do not remove PostgreSQL payloads; test restore and tenant isolation first.
