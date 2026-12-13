-- LM Analyzer 72-hour introductory trial and unified premium entitlement.
-- Run this migration BEFORE deploying the matching API changes.
-- LM AUTO TRADER billing and entitlement tables are intentionally untouched.

create table if not exists public.lm_analyzer_trials (
    user_id uuid primary key references auth.users(id) on delete cascade,
    starts_at timestamptz not null,
    expires_at timestamptz not null,
    created_at timestamptz not null default now(),
    constraint lm_analyzer_trials_valid_window check (expires_at > starts_at)
);

alter table public.lm_analyzer_trials enable row level security;
revoke all on table public.lm_analyzer_trials from anon, authenticated;
grant all on table public.lm_analyzer_trials to service_role;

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
    v_has_subscription_history boolean := false;
begin
    if p_user_id is null then raise exception 'p_user_id is required'; end if;

    select to_jsonb(s) into v_subscription
      from public.subscriptions s
     where s.user_id = p_user_id
       and lower(coalesce(s.status, '')) = 'active'
       and s.starts_at <= v_now
       and s.expires_at > v_now
     order by s.expires_at desc, s.updated_at desc nulls last
     limit 1;

    if v_subscription is not null then
        return jsonb_build_object(
            'access_kind', 'subscription', 'premium_access', true, 'trial_active', false,
            'trial_starts_at', null, 'trial_expires_at', null, 'subscription', v_subscription
        );
    end if;

    select * into v_trial from public.lm_analyzer_trials t where t.user_id = p_user_id;
    if found then
        return jsonb_build_object(
            'access_kind', case when v_trial.expires_at > v_now then 'trial' else 'expired_trial' end,
            'premium_access', v_trial.expires_at > v_now,
            'trial_active', v_trial.expires_at > v_now,
            'trial_starts_at', v_trial.starts_at,
            'trial_expires_at', v_trial.expires_at,
            'subscription', null
        );
    end if;

    select exists (select 1 from public.subscriptions s where s.user_id = p_user_id)
      into v_has_subscription_history;
    if v_has_subscription_history then
        return jsonb_build_object(
            'access_kind', 'expired_subscription', 'premium_access', false, 'trial_active', false,
            'trial_starts_at', null, 'trial_expires_at', null, 'subscription', null
        );
    end if;

    insert into public.lm_analyzer_trials (user_id, starts_at, expires_at)
    values (p_user_id, v_now, v_now + interval '72 hours')
    on conflict (user_id) do nothing;

    select * into v_trial from public.lm_analyzer_trials t where t.user_id = p_user_id;
    return jsonb_build_object(
        'access_kind', case when v_trial.expires_at > v_now then 'trial' else 'expired_trial' end,
        'premium_access', v_trial.expires_at > v_now,
        'trial_active', v_trial.expires_at > v_now,
        'trial_starts_at', v_trial.starts_at,
        'trial_expires_at', v_trial.expires_at,
        'subscription', null
    );
end;
$$;

revoke all on function public.get_or_start_lm_analyzer_trial(uuid) from public, anon, authenticated;
grant execute on function public.get_or_start_lm_analyzer_trial(uuid) to service_role;
