-- LM Analyzer in-app APK update manifest.
-- Apply this migration in the linked Supabase project's SQL editor before enabling /api/app_update.
create table if not exists public.lm_app_updates (
  id uuid primary key default gen_random_uuid(),
  package_name text not null default 'com.lamanalyzer.app'
    check (package_name = 'com.lamanalyzer.app'),
  version_code bigint not null unique
    check (version_code > 0 and version_code <= 2147483647),
  version_name text not null check (char_length(version_name) between 1 and 40),
  min_supported_version_code bigint not null default 1
    check (min_supported_version_code > 0 and min_supported_version_code <= version_code),
  force_update boolean not null default false,
  release_notes text not null check (char_length(release_notes) between 1 and 3000),
  apk_url text not null check (apk_url like 'https://%'),
  apk_sha256 text not null check (apk_sha256 ~ '^[a-fA-F0-9]{64}$'),
  apk_size_bytes bigint not null check (apk_size_bytes between 1 and 262144000),
  status text not null default 'published'
    check (status in ('published', 'retired')),
  is_active boolean not null default true,
  created_by uuid not null references auth.users(id) on delete restrict,
  created_at timestamptz not null default now(),
  published_at timestamptz not null default now()
);

create index if not exists lm_app_updates_active_version_idx
  on public.lm_app_updates (is_active, status, version_code desc);

alter table public.lm_app_updates enable row level security;
revoke all on public.lm_app_updates from anon, authenticated;
grant all on public.lm_app_updates to service_role;
