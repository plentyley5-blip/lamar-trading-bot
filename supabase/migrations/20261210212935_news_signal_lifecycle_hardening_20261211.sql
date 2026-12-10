-- Extend the High Impact News setup lifecycle with explicit triggered and unavailable states.
alter table public.lm_news_trade_setups
    drop constraint if exists lm_news_trade_setups_setup_status_check;

alter table public.lm_news_trade_setups
    add constraint lm_news_trade_setups_setup_status_check
    check (setup_status in (
        'GENERATING',
        'STAGED',
        'DIRECTIONAL_BIAS_ONLY',
        'GENERATION_FAILED',
        'CONFIRMED',
        'ENTRY_TRIGGERED',
        'DATA_UNAVAILABLE',
        'INVALIDATED',
        'EXPIRED'
    ));

comment on column public.lm_news_trade_setups.setup_status is
    'ENTRY_TRIGGERED means price touched entry but broker fill is unverified; DATA_UNAVAILABLE means candle order/freshness cannot safely be established.';
