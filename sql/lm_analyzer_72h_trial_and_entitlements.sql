-- LM Analyzer 72-hour introductory trial and unified premium entitlement.
-- Apply this migration before deploying the matching API branch.
-- Eligibility excludes legacy accounts that used the four-analysis trial or had paid plans.
-- LM AUTO TRADER remains a separate subscription product.
-- A non-cascading email fingerprint prevents deletion/re-registration from resetting a trial.

create table if not exists public.lm_analyzer_trials (
    user_id uuid primary key,
    email_hash text not null unique,
    starts_at timestamptz not null,
    expires_at timestamptz not null,
    created_at timestamptz not null default now(),
    constraint lm_analyzer_trials_valid_window check (expires_at > starts_at)
);

alter table public.lm_analyzer_trials enable row level security;
revoke all on table public.lm_analyzer_trials from anon, authenticated;
grant all on table public.lm_analyzer_trials to service_role;

create table if not exists public.lm_analyzer_trial_config (
    id integer primary key check (id = 1),
    rollout_at timestamptz not null default now()
);
alter table public.lm_analyzer_trial_config enable row level security;
revoke all on table public.lm_analyzer_trial_config from anon, authenticated;
grant all on table public.lm_analyzer_trial_config to service_role;
insert into public.lm_analyzer_trial_config (id, rollout_at)
values (1, now())
on conflict (id) do nothing;

-- Snapshot all pre-rollout accounts as already ineligible. This preserves the
-- old four-analysis offer history and prevents deleting/recreating an account
-- with the same email from turning a legacy user into a new trial user.
insert into public.lm_analyzer_trials (user_id, email_hash, starts_at, expires_at)
select
    u.id,
    md5(lower(btrim(u.email))),
    c.rollout_at - interval '72 hours',
    c.rollout_at - interval '1 second'
from auth.users u
cross join public.lm_analyzer_trial_config c
where c.id = 1
  and u.email is not null
  and btrim(u.email) <> ''
on conflict do nothing;

-- The existing shared-cache migration seeded most candle intervals but omitted
-- 30-minute candles. Seed those rows so LM Chart can use the agreed 30m selector.
insert into public.lm_service_cache (cache_key)
select 'market_candles_' || symbol || '_30min'
from unnest(array[
    'EURUSD','GBPUSD','USDJPY','USDCHF','USDCAD','AUDUSD','NZDUSD',
    'EURGBP','EURJPY','EURCHF','EURAUD','EURCAD','EURNZD',
    'GBPJPY','GBPCHF','GBPAUD','GBPCAD','GBPNZD',
    'AUDJPY','AUDCAD','AUDCHF','AUDNZD','CADJPY','CADCHF','CHFJPY','NZDJPY','NZDCAD','NZDCHF',
    'XAUUSD','XAGUSD','XPTUSD','WTI','BRENT','COPPER',
    'BTCUSD','ETHUSD','SOLUSD','XRPUSD','LTCUSD','ADAUSD',
    'AAPL','MSFT','NVDA','TSLA','AMZN','GOOGL','META',
    'US500','NAS100','US30','GER40','UK100'
]::text[]) as symbols(symbol)
on conflict (cache_key) do nothing;

create or replace function public.get_or_start_lm_analyzer_trial(p_user_id uuid)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_now timestamptz := clock_timestamp();
    v_subscription jsonb;
    v_trial public.lm_analyzer_trials%rowtype;
    v_email text;
    v_email_hash text;
    v_user_created_at timestamptz;
    v_trial_rollout_at timestamptz;
    v_has_subscription_history boolean := false;
    v_has_legacy_analysis_history boolean := false;
begin
    if p_user_id is null then raise exception 'p_user_id is required'; end if;
    select lower(btrim(u.email)), u.created_at
      into v_email, v_user_created_at
      from auth.users u
     where u.id = p_user_id;
    if v_email is null or v_email = '' then raise exception 'The authenticated user email could not be resolved'; end if;
    v_email_hash := md5(v_email);
    select c.rollout_at into v_trial_rollout_at
      from public.lm_analyzer_trial_config c where c.id = 1;

    -- Accounts created before the trial launch are not silently granted a second
    -- introductory offer during rollout. Existing paid plans are handled above.
    if v_trial_rollout_at is null or v_user_created_at < v_trial_rollout_at then
        return jsonb_build_object(
            'access_kind', 'legacy_account', 'premium_access', false, 'trial_active', false,
            'trial_starts_at', null, 'trial_expires_at', null, 'subscription', null);
    end if;

    select jsonb_build_object(
        'plan', s.plan, 'amount_ugx', s.amount_ugx,
        'duration_months', s.duration_months, 'duration_days', s.duration_days,
        'starts_at', s.starts_at, 'expires_at', s.expires_at, 'status', s.status
    )
      into v_subscription
      from public.subscriptions s
     where s.user_id = p_user_id
       and lower(coalesce(s.status, '')) = 'active'
       and s.starts_at <= v_now and s.expires_at > v_now
     order by s.expires_at desc limit 1;

    if v_subscription is not null then
        return jsonb_build_object('access_kind', 'subscription', 'premium_access', true,
            'trial_active', false, 'trial_starts_at', null, 'trial_expires_at', null,
            'subscription', v_subscription);
    end if;

    select * into v_trial from public.lm_analyzer_trials t
     where t.user_id = p_user_id or t.email_hash = v_email_hash
     order by t.expires_at desc limit 1;
    if found then
        return jsonb_build_object(
            'access_kind', case when v_trial.expires_at > v_now then 'trial' else 'expired_trial' end,
            'premium_access', v_trial.expires_at > v_now, 'trial_active', v_trial.expires_at > v_now,
            'trial_starts_at', v_trial.starts_at, 'trial_expires_at', v_trial.expires_at,
            'subscription', null);
    end if;

    select exists (
        select 1
          from public.subscriptions s
          join auth.users prior_user on prior_user.id = s.user_id
         where lower(btrim(prior_user.email)) = v_email
    ) into v_has_subscription_history;
    select exists (
        select 1
          from public.analysis_jobs j
          join auth.users prior_user on prior_user.id = j.user_id
         where lower(btrim(prior_user.email)) = v_email
    ) into v_has_legacy_analysis_history;

    if v_has_subscription_history or v_has_legacy_analysis_history then
        return jsonb_build_object(
            'access_kind', case when v_has_subscription_history then 'expired_subscription' else 'legacy_free_used' end,
            'premium_access', false, 'trial_active', false,
            'trial_starts_at', null, 'trial_expires_at', null, 'subscription', null);
    end if;

    insert into public.lm_analyzer_trials (user_id, email_hash, starts_at, expires_at)
    values (p_user_id, v_email_hash, v_now, v_now + interval '72 hours')
    on conflict do nothing;

    select * into v_trial from public.lm_analyzer_trials t
     where t.user_id = p_user_id or t.email_hash = v_email_hash
     order by t.expires_at desc limit 1;
    if not found then raise exception 'LM Analyzer trial could not be initialized'; end if;

    return jsonb_build_object(
        'access_kind', case when v_trial.expires_at > v_now then 'trial' else 'expired_trial' end,
        'premium_access', v_trial.expires_at > v_now, 'trial_active', v_trial.expires_at > v_now,
        'trial_starts_at', v_trial.starts_at, 'trial_expires_at', v_trial.expires_at,
        'subscription', null);
end;
$$;

revoke all on function public.get_or_start_lm_analyzer_trial(uuid) from public, anon, authenticated;
grant execute on function public.get_or_start_lm_analyzer_trial(uuid) to service_role;
