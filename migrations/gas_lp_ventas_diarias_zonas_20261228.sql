begin;
-- Pilot data only. Existing fiscal inventory and invoices remain unchanged.
alter table public.gas_lp_ventas_diarias_piloto
  add column if not exists municipio text,
  add column if not exists estado text,
  add column if not exists precio_vigencia_inicio date,
  add column if not exists precio_vigencia_fin date,
  add column if not exists ajustes jsonb not null default '{}'::jsonb,
  add column if not exists descuentos jsonb not null default '{}'::jsonb,
  add column if not exists depositos jsonb not null default '{}'::jsonb,
  add column if not exists venta_bruta numeric(16,2),
  add column if not exists vendedor_nombre text,
  add column if not exists ayudante_nombre text;
create table if not exists public.gas_lp_zonas_venta (
  user_id uuid not null,
  perfil_id bigint not null,
  municipios jsonb not null default '[]'::jsonb,
  primary key(user_id, perfil_id)
);
create table if not exists public.gas_lp_precios_venta_semana (
  user_id uuid not null,
  perfil_id bigint not null,
  inicio date not null,
  fin date not null check (fin = inicio + 6),
  filas jsonb not null,
  fuente_url text,
  published_at timestamptz not null default now(),
  primary key(user_id, perfil_id, inicio)
);
alter table public.gas_lp_zonas_venta enable row level security;
alter table public.gas_lp_precios_venta_semana enable row level security;
revoke all on public.gas_lp_zonas_venta, public.gas_lp_precios_venta_semana from anon, authenticated;
grant select, insert, update on public.gas_lp_zonas_venta, public.gas_lp_precios_venta_semana to service_role;
commit;
