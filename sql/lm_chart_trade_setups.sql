-- Persistent per-user/per-instrument chart trade lifecycle.
-- The app's screenshot AI does not know whether a broker order was placed or filled.
-- This table prevents duplicate/reversed LM recommendations across repeat uploads.
create table if not exists public.lm_chart_trade_setups (
    id uuid primary key default gen_random_uuid(),
    setup_id uuid not null unique,
    user_id uuid not null references auth.users(id) on delete cascade,
    instrument text not null check (instrument ~ '^[A-Z0-9._-]{3,24}$'),
    trade_focus text not null check (trade_focus in ('SCALP','DAY TRADE','SWING')),
    status text not null check (status in (
        'PENDING','RECOMMENDED','TRIGGERED','TARGET1_REACHED','TARGET2_REACHED',
        'CANCEL_REQUIRED','STOP_CONFIRM_REQUIRED','STOPPED','INVALIDATED','CANCELLED','CLOSED'
    )),
    direction text not null check (direction in ('BUY','SELL')),
    order_type text not null check (order_type in ('MARKET','LIMIT','STOP')),
    entry numeric(24,10) not null,
    stop_loss numeric(24,10) not null,
    take_profit_1 numeric(24,10) not null,
    take_profit_2 numeric(24,10),
    expires_at timestamptz,
    last_chart_bar_time text,
    last_observed_current_price numeric(24,10),
    last_observed_15m_high numeric(24,10),
    last_observed_15m_low numeric(24,10),
    last_job_nonce text not null,
    revision integer not null default 1 check (revision > 0),
    metadata jsonb not null default '{}'::jsonb
        check (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint lm_chart_trade_setup_levels_valid check (
        (direction = 'BUY' and stop_loss < entry and entry < take_profit_1
            and (take_profit_2 is null or take_profit_2 > take_profit_1))
        or
        (direction = 'SELL' and stop_loss > entry and entry > take_profit_1
            and (take_profit_2 is null or take_profit_2 < take_profit_1))
    ),
    constraint lm_chart_trade_setups_one_per_user_instrument unique (user_id, instrument)
);

alter table public.lm_chart_trade_setups
    add column if not exists expires_at timestamptz;

create index if not exists lm_chart_trade_setups_user_status_idx
    on public.lm_chart_trade_setups (user_id, status, updated_at desc);

alter table public.lm_chart_trade_setups enable row level security;

revoke all on table public.lm_chart_trade_setups from anon, authenticated, public;
grant select, insert, update, delete on table public.lm_chart_trade_setups to service_role;

comment on table public.lm_chart_trade_setups is
  'Current per-user/instrument LM chart recommendation lifecycle. Status does not prove an MT5 fill; manual/broker verification is required.';
