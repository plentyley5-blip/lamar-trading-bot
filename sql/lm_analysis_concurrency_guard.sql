-- Atomic LM Analyzer analysis submission guard.
-- Preserves the existing 72-hour trial and paid daily quotas while preventing
-- concurrent duplicate submissions from exhausting provider credits.

create index if not exists idx_analysis_jobs_active_user
    on public.analysis_jobs (user_id, created_at)
    where status in ('queued', 'processing');

create index if not exists idx_analysis_jobs_active_created
    on public.analysis_jobs (created_at)
    where status in ('queued', 'processing');

create or replace function public.submit_lm_analysis_job(
    p_job jsonb,
    p_is_owner boolean default false,
    p_global_max_concurrent integer default 3
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_user_id uuid;
    v_job_id uuid;
    v_job_nonce text;
    v_instrument text;
    v_trade_focus text;
    v_entitlement jsonb;
    v_subscription jsonb;
    v_access_kind text;
    v_plan text;
    v_months integer := 0;
    v_days integer := 0;
    v_daily_limit integer := null;
    v_used integer := 0;
    v_user_inflight integer := 0;
    v_global_inflight integer := 0;
    v_global_limit integer := greatest(1, least(coalesce(p_global_max_concurrent, 3), 10));
    v_now timestamptz := clock_timestamp();
    v_day_start timestamptz;
    v_day_end timestamptz;
begin
    if p_job is null or jsonb_typeof(p_job) <> 'object' then
        raise exception 'A valid analysis job payload is required';
    end if;

    v_user_id := nullif(btrim(p_job->>'user_id'), '')::uuid;
    v_job_id := coalesce(nullif(btrim(p_job->>'id'), '')::uuid, gen_random_uuid());
    v_job_nonce := nullif(btrim(p_job->>'job_nonce'), '');
    v_instrument := nullif(btrim(p_job->>'instrument'), '');
    v_trade_focus := nullif(btrim(p_job->>'trade_focus'), '');

    if v_user_id is null or v_job_nonce is null or v_instrument is null or v_trade_focus is null then
        raise exception 'The analysis job is missing a required field';
    end if;

    -- Serialize enqueue decisions so simultaneous requests cannot all observe
    -- the same free global/user capacity or the same unused daily quota.
    perform pg_advisory_xact_lock(hashtextextended('lm_analyzer_analysis_enqueue_global', 0));

    -- Recover capacity from abandoned jobs. Normal analysis workers complete
    -- far sooner than this; these thresholds only release genuinely stuck rows.
    update public.analysis_jobs
       set status = 'failed',
           error_message = case
               when status = 'queued' then 'Analysis expired while waiting for a worker.'
               else 'Analysis worker exceeded the server-side processing window.'
           end
     where status in ('queued', 'processing')
       and created_at < v_now - interval '15 minutes';

    -- Preserve the existing policy: an active paid/trial entitlement is needed,
    -- except for the server-authenticated owner account.
    if coalesce(p_is_owner, false) is not true then
        v_entitlement := public.get_or_start_lm_analyzer_trial(v_user_id);
        v_access_kind := coalesce(v_entitlement->>'access_kind', 'blocked');

        if coalesce((v_entitlement->>'premium_access')::boolean, false) is not true then
            return jsonb_build_object(
                'accepted', false,
                'reason', case
                    when v_access_kind = 'expired_trial' then 'trial_expired'
                    else 'subscription_expired'
                end,
                'quota_type', 'blocked',
                'used', 0,
                'remaining', 0
            );
        end if;

        if v_access_kind = 'subscription' then
            v_subscription := v_entitlement->'subscription';
            v_plan := lower(btrim(coalesce(v_subscription->>'plan', '')));
            begin
                v_months := coalesce(nullif(v_subscription->>'duration_months', '')::integer, 0);
                v_days := coalesce(nullif(v_subscription->>'duration_days', '')::integer, 0);
            exception when others then
                v_months := 0;
                v_days := 0;
            end;

            if v_plan in ('weekly', 'week') and v_days = 7 and v_months = 0 then
                v_daily_limit := 5;
            elsif v_months = 1 then
                v_daily_limit := 10;
            elsif v_months = 3 then
                v_daily_limit := 30;
            elsif v_months = 6 then
                v_daily_limit := 50;
            else
                return jsonb_build_object(
                    'accepted', false,
                    'reason', 'unsupported_plan',
                    'quota_type', 'blocked',
                    'used', 0,
                    'remaining', 0
                );
            end if;
        elsif v_access_kind <> 'trial' then
            return jsonb_build_object(
                'accepted', false,
                'reason', 'subscription_expired',
                'quota_type', 'blocked',
                'used', 0,
                'remaining', 0
            );
        end if;
        -- A valid 72-hour trial intentionally remains unlimited, matching the
        -- current Android/backend trial entitlement. The concurrency guard
        -- still applies to trial accounts.
    end if;

    select count(*)::integer
      into v_user_inflight
      from public.analysis_jobs j
     where j.user_id = v_user_id
       and j.status in ('queued', 'processing');

    if v_user_inflight > 0 then
        return jsonb_build_object(
            'accepted', false,
            'reason', 'analysis_already_running',
            'quota_type', case
                when coalesce(p_is_owner, false) then 'owner_unlimited'
                when v_access_kind = 'trial' then 'trial'
                else 'paid_daily'
            end,
            'active_for_user', v_user_inflight
        );
    end if;

    select count(*)::integer
      into v_global_inflight
      from public.analysis_jobs j
     where j.status in ('queued', 'processing');

    if v_global_inflight >= v_global_limit then
        return jsonb_build_object(
            'accepted', false,
            'reason', 'service_at_capacity',
            'quota_type', case
                when coalesce(p_is_owner, false) then 'owner_unlimited'
                when v_access_kind = 'trial' then 'trial'
                else 'paid_daily'
            end,
            'active_globally', v_global_inflight,
            'global_limit', v_global_limit
        );
    end if;

    if v_daily_limit is not null then
        v_day_start := ((v_now at time zone 'Africa/Kampala')::date)::timestamp
                       at time zone 'Africa/Kampala';
        v_day_end := v_day_start + interval '1 day';

        select count(*)::integer
          into v_used
          from public.analysis_jobs j
         where j.user_id = v_user_id
           and j.status in ('queued', 'processing', 'completed')
           and j.created_at >= v_day_start
           and j.created_at < v_day_end;

        if v_used >= v_daily_limit then
            return jsonb_build_object(
                'accepted', false,
                'reason', 'daily_limit',
                'quota_type', 'paid_daily',
                'limit', v_daily_limit,
                'used', v_used,
                'remaining', 0
            );
        end if;
    end if;

    insert into public.analysis_jobs (
        id, job_nonce, user_id, instrument, trade_focus,
        higher_timeframe_image, lower_timeframe_image,
        additional_timeframe_images, additional_timeframe_upload_ids,
        status, openai_response_id, error_message, created_at
    ) values (
        v_job_id,
        v_job_nonce,
        v_user_id,
        v_instrument,
        v_trade_focus,
        p_job->>'higher_timeframe_image',
        p_job->>'lower_timeframe_image',
        coalesce(p_job->'additional_timeframe_images', '{}'::jsonb),
        coalesce(p_job->'additional_timeframe_upload_ids', '{}'::jsonb),
        'queued',
        'pending',
        null,
        coalesce(nullif(p_job->>'created_at', '')::timestamptz, v_now)
    );

    return jsonb_build_object(
        'accepted', true,
        'job_nonce', v_job_nonce,
        'quota_type', case
            when coalesce(p_is_owner, false) then 'owner_unlimited'
            when v_access_kind = 'trial' then 'trial'
            else 'paid_daily'
        end,
        'daily_limit', v_daily_limit,
        'used', case
            when coalesce(p_is_owner, false) then null
            when v_daily_limit is null then 1
            else v_used + 1
        end,
        'remaining', case
            when v_daily_limit is null then null
            else greatest(0, v_daily_limit - (v_used + 1))
        end,
        'active_globally', v_global_inflight + 1,
        'global_limit', v_global_limit
    );
end;
$$;

revoke all on function public.submit_lm_analysis_job(jsonb, boolean, integer)
    from public, anon, authenticated;
grant execute on function public.submit_lm_analysis_job(jsonb, boolean, integer)
    to service_role;
