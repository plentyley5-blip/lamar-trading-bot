-- Add current broker symbol economics reported by the linked MT5 terminal.
-- Values are stored per linked account and refreshed with the EA account snapshot.
alter table public.lm_mt5_devices
    add column if not exists account_symbol_specs jsonb not null default '{}'::jsonb;

do $$
begin
    if not exists (
        select 1 from pg_constraint
        where conrelid = 'public.lm_mt5_devices'::regclass
          and conname = 'lm_mt5_devices_account_symbol_specs_object'
    ) then
        alter table public.lm_mt5_devices
            add constraint lm_mt5_devices_account_symbol_specs_object
            check (jsonb_typeof(account_symbol_specs) = 'object');
    end if;
end $$;

comment on column public.lm_mt5_devices.account_symbol_specs is
    'Latest broker-specific MT5 tick and volume properties, keyed by canonical LM Analyzer instrument; refreshed by the linked EA.';
