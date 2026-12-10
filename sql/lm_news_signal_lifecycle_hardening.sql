-- Extend the High Impact News lifecycle with explicit trigger and data-ambiguity states.
-- Existing rows and trade levels are preserved; no automatic broker execution is enabled.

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
    'Lifecycle state: ENTRY_TRIGGERED means price touched entry but broker fill is unverified; DATA_UNAVAILABLE means candle order/freshness cannot safely be established.';
