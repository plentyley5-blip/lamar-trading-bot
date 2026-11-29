-- LM Analyzer High Impact News: single pre-news setup with post-news-only confirmation.
-- Service-role only: all lifecycle reads/writes are performed by handlers/news_signal.py.
-- Manual MT5 execution only. No broker command queue is created or populated.

create table if not exists public.lm_news_trade_setups (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    event_key text not null check (event_key ~ '^[0-9a-f]{64}$'),
    instrument text not null check (instrument ~ '^[A-Z0-9._-]{3,24}$'),
    event_currency text not null check (event_currency ~ '^[A-Z]{3}$'),
    event_title text not null,
    event_at timestamptz not null,
    signal text not null default 'WAIT' check (signal in ('BUY','SELL','WAIT')),
    confidence integer not null default 0 check (confidence between 0 and 100),
    setup_status text not null default 'GENERATING'
        check (setup_status in ('GENERATING','STAGED','DIRECTIONAL_BIAS_ONLY','GENERATION_FAILED','CONFIRMED','INVALIDATED','EXPIRED')),
    order_type text not null default 'NONE'
        check (order_type in ('NONE','BUY_STOP','BUY_LIMIT','SELL_STOP','SELL_LIMIT')),
    entry numeric(24,10),
    stop_loss numeric(24,10),
    take_profit_1 numeric(24,10),
    take_profit_2 numeric(24,10),
    setup_payload jsonb not null default '{}'::jsonb check (jsonb_typeof(setup_payload) = 'object'),
    confirmation_payload jsonb not null default '{}'::jsonb check (jsonb_typeof(confirmation_payload) = 'object'),
    confirmation_status text,
    execution_status text not null default 'NOT_QUEUED',
    generation_token text not null,
    pre_news_generated_at timestamptz,
    confirmed_at timestamptz,
    expires_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint lm_news_trade_setups_unique_event unique (user_id, event_key, instrument),
    constraint lm_news_trade_setups_levels_consistent check (
        (setup_status not in ('STAGED','CONFIRMED') or
         (signal in ('BUY','SELL') and order_type <> 'NONE'
          and entry is not null and stop_loss is not null
          and take_profit_1 is not null and take_profit_2 is not null))
    )
);

create index if not exists lm_news_trade_setups_user_event_idx
    on public.lm_news_trade_setups (user_id, event_at desc);
create index if not exists lm_news_trade_setups_status_expiry_idx
    on public.lm_news_trade_setups (setup_status, expires_at);

alter table public.lm_news_trade_setups enable row level security;

revoke all on table public.lm_news_trade_setups from anon, authenticated, public;
grant select, insert, update, delete on table public.lm_news_trade_setups to service_role;

comment on table public.lm_news_trade_setups is
  'One immutable-direction pre-news setup per user/event/instrument; post-news only confirms or invalidates it.';
