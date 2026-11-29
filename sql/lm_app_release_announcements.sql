create table if not exists public.lm_app_release_announcements (
  id uuid primary key default gen_random_uuid(),
  version text not null unique,
  title text not null,
  body text not null,
  release_url text,
  created_by uuid not null references auth.users(id) on delete restrict,
  status text not null default 'sending' check (status in ('sending','sent','partial','failed')),
  devices_sent integer not null default 0 check (devices_sent >= 0),
  devices_failed integer not null default 0 check (devices_failed >= 0),
  created_at timestamptz not null default now(),
  completed_at timestamptz
);
create index if not exists lm_app_release_announcements_created_at_idx
  on public.lm_app_release_announcements (created_at desc);
alter table public.lm_app_release_announcements enable row level security;
revoke all on public.lm_app_release_announcements from anon, authenticated;
grant all on public.lm_app_release_announcements to service_role;
