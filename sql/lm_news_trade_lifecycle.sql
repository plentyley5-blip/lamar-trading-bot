-- LM Analyzer High Impact News: single pre-news setup with post-news-only confirmation.
-- Service-role only: all lifecycle reads/writes are performed by handlers/news_signal.py.
-- No end-user Data API grants and no broker credentials are stored here.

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

create table if not exists public.lm_news_trade_commands (
    id uuid primary key default gen_random_uuid(),
    setup_id uuid not null references public.lm_news_trade_setups(id) on delete cascade,
    device_id uuid not null references public.lm_mt5_devices(id) on delete cascade,
    user_id uuid not null references auth.users(id) on delete cascade,
    action text not null check (action in ('PLACE_PENDING','CANCEL_PENDING')),
    symbol text not null,
    direction text not null check (direction in ('BUY','SELL')),
    order_type text not null check (order_type in ('BUY_STOP','BUY_LIMIT','SELL_STOP','SELL_LIMIT')),
    entry numeric(24,10) not null,
    stop_loss numeric(24,10) not null,
    take_profit_1 numeric(24,10) not null,
    take_profit_2 numeric(24,10) not null,
    risk_percent numeric(8,4) not null check (risk_percent > 0 and risk_percent <= 2),
    max_lot numeric(12,5) not null check (max_lot > 0),
    expires_at timestamptz not null,
    status text not null default 'pending'
        check (status in ('pending','claimed','placed','rejected','cancelled','expired')),
    claimed_at timestamptz,
    completed_at timestamptz,
    order_tickets jsonb not null default '[]'::jsonb check (jsonb_typeof(order_tickets) = 'array'),
    execution_result jsonb not null default '{}'::jsonb check (jsonb_typeof(execution_result) = 'object'),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint lm_news_trade_commands_setup_device_action_unique unique (setup_id, device_id, action)
);

create index if not exists lm_news_trade_commands_device_status_idx
    on public.lm_news_trade_commands (device_id, status, expires_at);
create index if not exists lm_news_trade_commands_user_created_idx
    on public.lm_news_trade_commands (user_id, created_at desc);

alter table public.lm_news_trade_setups enable row level security;
alter table public.lm_news_trade_commands enable row level security;

revoke all on table public.lm_news_trade_setups from anon, authenticated, public;
revoke all on table public.lm_news_trade_commands from anon, authenticated, public;
grant select, insert, update, delete on table public.lm_news_trade_setups to service_role;
grant select, insert, update, delete on table public.lm_news_trade_commands to service_role;

comment on table public.lm_news_trade_setups is
  'One immutable-direction pre-news setup per user/event/instrument; post-news only confirms or invalidates it.';
comment on table public.lm_news_trade_commands is
  'Per-MT5-account pending/cancel command queue created only after post-news confirmation.';
