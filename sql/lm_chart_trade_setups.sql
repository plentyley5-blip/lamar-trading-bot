-- Persistent chart-analysis setup lifecycle.
-- This records the app's proposed chart plan, NOT broker orders or MT5 fills.
create table if not exists public.lm_chart_trade_setups (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    instrument text not null,
    trade_focus text not null check (trade_focus in ('SCALP','DAY TRADE','SWING')),
    legacy_reconciled boolean not null default false,
    status text not null default 'NONE' check (status in (
        'NONE','CLEAR','RECOMMENDED','PENDING','ENTRY_ZONE_REACHED_UNVERIFIED',
        'STOP_ZONE_TRADED_UNVERIFIED','TARGET_ZONE_REACHED_UNVERIFIED',
        'EXPIRED','CANCEL_REQUIRED'
    )),
    signal text,
    order_type text,
    entry text,
    stop_loss text,
    take_profit_1 text,
    take_profit_2 text,
    entry_price numeric(24,10),
    stop_price numeric(24,10),
    take_profit_1_price numeric(24,10),
    take_profit_2_price numeric(24,10),
    observed_current_price numeric(24,10),
    last_stop_entry_price numeric(24,10),
    last_stop_price numeric(24,10),
    result_payload jsonb not null default '{}'::jsonb,
    analysis_job_nonce text,
    last_analysis_created_at timestamptz,
    expires_at timestamptz,
    cooldown_until timestamptz,
    entry_zone_reached_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    constraint lm_chart_trade_setups_scope_unique unique (user_id, instrument)
);

create index if not exists lm_chart_trade_setups_user_updated_idx
    on public.lm_chart_trade_setups (user_id, updated_at desc);

alter table public.lm_chart_trade_setups
    add column if not exists legacy_reconciled boolean not null default false;
alter table public.lm_chart_trade_setups
    add column if not exists last_stop_entry_price numeric(24,10);
alter table public.lm_chart_trade_setups
    add column if not exists last_stop_price numeric(24,10);

alter table public.lm_chart_trade_setups
    drop constraint if exists lm_chart_trade_setups_status_check;
alter table public.lm_chart_trade_setups
    add constraint lm_chart_trade_setups_status_check check (status in (
        'NONE','CLEAR','RECOMMENDED','PENDING','ENTRY_ZONE_REACHED_UNVERIFIED',
        'STOP_ZONE_TRADED_UNVERIFIED','TARGET_ZONE_REACHED_UNVERIFIED',
        'EXPIRED','CANCEL_REQUIRED'
    ));
alter table public.lm_chart_trade_setups
    drop constraint if exists lm_chart_trade_setups_scope_unique;
alter table public.lm_chart_trade_setups
    add constraint lm_chart_trade_setups_scope_unique unique (user_id, instrument);

alter table public.lm_chart_trade_setups enable row level security;
revoke all on table public.lm_chart_trade_setups from anon, authenticated, public;
grant select, insert, update, delete on table public.lm_chart_trade_setups to service_role;

create or replace function public.lm_reconcile_chart_trade_setup(
    p_user_id uuid,
    p_instrument text,
    p_trade_focus text,
    p_analysis jsonb,
    p_job_nonce text,
    p_job_created_at timestamptz
) returns jsonb
language plpgsql
security definer
set search_path = public
as $$
declare
    v_row public.lm_chart_trade_setups%rowtype;
    v_analysis jsonb := coalesce(p_analysis, '{}'::jsonb);
    v_result jsonb;
    v_message text := '';
    v_decision text := 'NO_ACTIVE_PLAN';
    v_price numeric;
    v_entry numeric;
    v_stop numeric;
    v_tp1 numeric;
    v_tp2 numeric;
    v_new_entry numeric;
    v_old_risk numeric;
    v_new_signal text;
    v_new_order text;
    v_new_setup text;
    v_entry_touched boolean := false;
    v_stop_touched boolean := false;
    v_target_touched boolean := false;
    v_previous_status text := 'NONE';
    v_is_new_valid boolean := false;
    v_expires_at timestamptz;
    v_cooldown interval;
begin
    if p_user_id is null or coalesce(trim(p_instrument), '') = ''
       or p_trade_focus not in ('SCALP','DAY TRADE','SWING') then
        raise exception 'Invalid chart plan scope';
    end if;

    insert into public.lm_chart_trade_setups (
        user_id, instrument, trade_focus, status, result_payload
    ) values (
        p_user_id, upper(trim(p_instrument)), p_trade_focus, 'NONE', '{}'::jsonb
    ) on conflict (user_id, instrument) do nothing;

    select * into v_row
      from public.lm_chart_trade_setups
     where user_id = p_user_id
       and instrument = upper(trim(p_instrument))
     for update;

    if p_job_created_at is not null
       and v_row.last_analysis_created_at is not null
       and p_job_created_at < v_row.last_analysis_created_at then
        return jsonb_build_object(
            'decision', 'STALE_ANALYSIS_IGNORED',
            'status', v_row.status,
            'setup_id', v_row.id,
            'analysis', v_row.result_payload,
            'message', 'A newer analysis has already updated this instrument plan.'
        );
    end if;

    v_previous_status := v_row.status;
    if not coalesce(v_row.legacy_reconciled, false) then
        v_result := jsonb_set(v_analysis, '{signal}', to_jsonb('NO TRADE'::text), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('NO_SETUP'::text), true);
        v_result := jsonb_set(v_result, '{order_type}', to_jsonb('NONE'::text), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{risk_reward}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(0), true);
        v_message := 'TRADE TRACKING NOT INITIALISED. Check MT5 and confirm that no older LM Analyzer pending order or open position remains before using a new recommendation.';
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb('UNINITIALIZED'), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        return jsonb_build_object('decision','LEGACY_RECONCILIATION_REQUIRED','status','UNINITIALIZED','setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;
    if v_row.cooldown_until is not null and v_row.cooldown_until > now() and v_row.status = 'CLEAR' then
        v_result := jsonb_set(v_analysis, '{signal}', to_jsonb('NO TRADE'::text), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('NO_SETUP'::text), true);
        v_result := jsonb_set(v_result, '{order_type}', to_jsonb('NONE'::text), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{risk_reward}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(0), true);
        v_message := 'COOLDOWN ACTIVE AFTER A STOP-LEVEL EVENT. The previous MT5 position was confirmed inactive, but wait until the displayed cooldown expires before taking a replacement setup.';
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb('COOLDOWN'), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        return jsonb_build_object('decision','COOLDOWN_BLOCKED','status','CLEAR','setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;
    v_price := nullif(v_analysis->>'observed_current_price','')::numeric;
    if v_price <= 0 then
        v_price := null;
    end if;
    v_entry := v_row.entry_price;
    v_stop := v_row.stop_price;
    v_tp1 := v_row.take_profit_1_price;

    -- Expired manual orders require explicit user reconciliation in MT5.
    if v_row.status in ('PENDING','RECOMMENDED')
       and v_row.expires_at is not null and v_row.expires_at <= now() then
        v_row.status := 'CANCEL_REQUIRED';
        update public.lm_chart_trade_setups
           set status = 'CANCEL_REQUIRED', updated_at = now()
         where id = v_row.id;
        v_message := 'SETUP VALIDITY EXPIRED. LM Analyzer did not verify that price reached the saved entry before the validity window ended. If you manually placed this pending order in MT5, check its status and cancel it if it is still pending. Do not assume a fill or use a replacement until MT5 is checked.';
        v_result := jsonb_set(v_analysis, '{signal}', to_jsonb('NO TRADE'::text), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('NO_SETUP'::text), true);
        v_result := jsonb_set(v_result, '{order_type}', to_jsonb('NONE'::text), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{risk_reward}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb('CANCEL_REQUIRED'), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        update public.lm_chart_trade_setups
           set result_payload = v_result, updated_at = now()
         where id = v_row.id;
        return jsonb_build_object('decision','EXPIRED_RECONCILIATION_REQUIRED','status','CANCEL_REQUIRED','setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;

    -- Advance the saved plan using the newest visible chart price. These are
    -- price-level observations only; they do not confirm a broker fill/close.
    if v_row.status = 'PENDING' and v_price is not null and v_row.entry_price is not null then
        v_entry_touched :=
            (v_row.signal = 'BUY' and v_row.order_type = 'LIMIT' and v_price <= v_row.entry_price)
            or (v_row.signal = 'SELL' and v_row.order_type = 'LIMIT' and v_price >= v_row.entry_price)
            or (v_row.signal = 'BUY' and v_row.order_type = 'STOP' and v_price >= v_row.entry_price)
            or (v_row.signal = 'SELL' and v_row.order_type = 'STOP' and v_price <= v_row.entry_price)
            or v_row.order_type = 'MARKET';
        if v_entry_touched then
            v_row.status := 'ENTRY_ZONE_REACHED_UNVERIFIED';
            v_row.entry_zone_reached_at := now();
            v_message := 'The latest chart price reached the saved entry area. This does NOT confirm an MT5 fill. Check your broker, and do not place a second order.';
        end if;
    end if;

    if v_row.status = 'ENTRY_ZONE_REACHED_UNVERIFIED' and v_price is not null then
        v_stop_touched :=
            (v_row.signal = 'BUY' and v_row.stop_price is not null and v_price <= v_row.stop_price)
            or (v_row.signal = 'SELL' and v_row.stop_price is not null and v_price >= v_row.stop_price);
        -- We intentionally do not infer TP1 completion from a single latest
        -- price. Price may have touched TP1 earlier and then reversed; the
        -- chart upload does not provide broker fill/close sequencing.
        v_target_touched := false;
        if v_stop_touched then
            v_row.status := 'STOP_ZONE_TRADED_UNVERIFIED';
            v_cooldown := case v_row.trade_focus
                when 'SCALP' then interval '30 minutes'
                when 'DAY TRADE' then interval '60 minutes'
                else interval '4 hours'
            end;
            v_row.cooldown_until := now() + v_cooldown;
            v_message := 'The latest chart price is through the saved stop level. This is NOT confirmation that your broker stopped out the position. Verify MT5; no replacement or opposite setup is issued during the cooldown.';
        end if;
    end if;

    if v_row.status = 'RECOMMENDED' then
        v_result := coalesce(v_row.result_payload, v_analysis);
        v_result := jsonb_set(v_result, '{signal}', to_jsonb(v_row.signal), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('WAITING'::text), true);
        v_result := jsonb_set(v_result, '{order_type}', to_jsonb('WAIT'::text), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(coalesce(v_row.entry,'')), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(coalesce(v_row.stop_loss,'')), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(coalesce(v_row.take_profit_1,'')), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(coalesce(v_row.take_profit_2,'')), true);
        v_message := 'EXISTING MARKET RECOMMENDATION PRESERVED. Confirm whether you placed it in MT5 or did not take it. Re-uploading cannot create a second recommendation or reverse its direction.';
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb('RECOMMENDED'), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        update public.lm_chart_trade_setups
           set result_payload = v_result,
               last_analysis_created_at = coalesce(p_job_created_at, last_analysis_created_at),
               updated_at = now()
         where id = v_row.id;
        return jsonb_build_object('decision','PRESERVED_EXISTING_RECOMMENDATION','status','RECOMMENDED','setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;

    if v_row.status = 'CANCEL_REQUIRED' then
        v_message := 'TRADE TRACKING BLOCKED. Check MT5 and confirm that no old pending order or open position remains before another setup can be created.';
        v_result := jsonb_set(v_analysis, '{signal}', to_jsonb('NO TRADE'::text), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('NO_SETUP'::text), true);
        v_result := jsonb_set(v_result, '{order_type}', to_jsonb('NONE'::text), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{risk_reward}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb('CANCEL_REQUIRED'), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        return jsonb_build_object('decision','USER_RECONCILIATION_REQUIRED','status','CANCEL_REQUIRED','setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;

    if v_row.status in ('PENDING','ENTRY_ZONE_REACHED_UNVERIFIED') then
        v_row.observed_current_price := coalesce(v_price, v_row.observed_current_price);
        v_row.last_analysis_created_at := coalesce(p_job_created_at, v_row.last_analysis_created_at);
        v_row.analysis_job_nonce := coalesce(p_job_nonce, v_row.analysis_job_nonce);
        v_row.updated_at := now();
        update public.lm_chart_trade_setups
           set status = v_row.status,
               observed_current_price = v_row.observed_current_price,
               entry_zone_reached_at = v_row.entry_zone_reached_at,
               last_analysis_created_at = v_row.last_analysis_created_at,
               analysis_job_nonce = v_row.analysis_job_nonce,
               updated_at = now()
         where id = v_row.id;

        v_result := coalesce(v_row.result_payload, v_analysis);
        v_result := jsonb_set(v_result, '{signal}', to_jsonb(v_row.signal), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('WAITING'::text), true);
        v_result := jsonb_set(v_result, '{order_type}',
            to_jsonb(case when v_row.status = 'PENDING' then v_row.order_type else 'WAIT' end), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(coalesce(v_row.entry,'')), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(coalesce(v_row.stop_loss,'')), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(coalesce(v_row.take_profit_1,'')), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(coalesce(v_row.take_profit_2,'')), true);
        v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(coalesce(v_row.entry_price,0)), true);
        v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(coalesce(v_row.stop_price,0)), true);
        v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(coalesce(v_row.take_profit_1_price,0)), true);
        v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(coalesce(v_row.take_profit_2_price,0)), true);
        v_result := jsonb_set(v_result, '{observed_current_price}', to_jsonb(coalesce(v_price,v_row.observed_current_price,0)), true);
        v_message := case
            when v_row.status = 'PENDING'
                 and upper(coalesce(v_analysis->>'signal','')) in ('BUY','SELL')
                 and upper(coalesce(v_analysis->>'signal','')) <> v_row.signal
                then 'DIRECTION CHANGE WITHHELD. The latest re-upload suggested the opposite direction, but the original pending plan is still valid and remains unchanged. Do not open an opposite trade or duplicate order.'
            when v_row.status = 'PENDING'
                then 'EXISTING PLAN PRESERVED. Re-uploading a chart does not create another pending order or change its direction/levels.'
            else coalesce(nullif(v_message,''), 'ENTRY AREA REACHED — BROKER FILL UNVERIFIED. Check MT5 and do not place a duplicate order.')
        end;
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb(v_row.status), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        update public.lm_chart_trade_setups
           set result_payload = v_result, updated_at = now()
         where id = v_row.id;
        return jsonb_build_object('decision','PRESERVED_EXISTING_PLAN','status',v_row.status,'setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;

    if v_row.status in ('STOP_ZONE_TRADED_UNVERIFIED','TARGET_ZONE_REACHED_UNVERIFIED') then
        v_message := coalesce(nullif(v_message,''), case
            when v_row.status = 'STOP_ZONE_TRADED_UNVERIFIED'
                then 'PREVIOUS STOP ZONE TRADED. Verify the actual MT5 position/close. The system will not immediately issue a new BUY/SELL or another entry near the old stop.'
            else 'PREVIOUS TARGET ZONE REACHED. Verify the actual MT5 position/close before a new setup.'
        end);
        v_result := jsonb_set(v_analysis, '{signal}', to_jsonb('NO TRADE'::text), true);
        v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('NO_SETUP'::text), true);
        v_result := jsonb_set(v_result, '{order_type}', to_jsonb('NONE'::text), true);
        v_result := jsonb_set(v_result, '{entry}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{risk_reward}', to_jsonb(''::text), true);
        v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(0), true);
        v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb(v_row.status), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        v_row.last_analysis_created_at := coalesce(p_job_created_at, v_row.last_analysis_created_at);
        update public.lm_chart_trade_setups
           set last_analysis_created_at = v_row.last_analysis_created_at,
               observed_current_price = coalesce(v_price, observed_current_price),
               last_stop_entry_price = coalesce(last_stop_entry_price, v_row.entry_price),
               last_stop_price = coalesce(last_stop_price, v_row.stop_price),
               updated_at = now()
         where id = v_row.id;
        update public.lm_chart_trade_setups
           set result_payload = v_result,
               last_analysis_created_at = v_row.last_analysis_created_at,
               updated_at = now()
         where id = v_row.id;
        return jsonb_build_object('decision','COOLDOWN_BLOCKED','status',v_row.status,'setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;

    -- After cooldown, a replacement must be materially away from the previous
    -- stop. This prevents the AI from putting a new limit beside the old SL.
    v_new_signal := upper(coalesce(v_analysis->>'signal',''));
    v_new_order := upper(coalesce(v_analysis->>'order_type',''));
    v_new_setup := upper(coalesce(v_analysis->>'setup_status',''));
    v_new_entry := nullif(v_analysis->>'entry_price','')::numeric;

    if v_row.last_stop_price is not null
       and v_row.last_stop_entry_price is not null
       and v_new_entry is not null then
        v_old_risk := abs(v_row.last_stop_entry_price - v_row.last_stop_price);
        if v_old_risk > 0 and abs(v_new_entry - v_row.last_stop_price) < v_old_risk * 0.75 then
            v_message := 'NEW SETUP REJECTED: its proposed entry is too close to the previous stop zone. Wait for a materially new market structure; do not re-enter beside the old stop.';
            v_result := jsonb_set(v_analysis, '{signal}', to_jsonb('NO TRADE'::text), true);
            v_result := jsonb_set(v_result, '{setup_status}', to_jsonb('NO_SETUP'::text), true);
            v_result := jsonb_set(v_result, '{order_type}', to_jsonb('NONE'::text), true);
            v_result := jsonb_set(v_result, '{entry}', to_jsonb(''::text), true);
            v_result := jsonb_set(v_result, '{stop_loss}', to_jsonb(''::text), true);
            v_result := jsonb_set(v_result, '{take_profit_1}', to_jsonb(''::text), true);
            v_result := jsonb_set(v_result, '{take_profit_2}', to_jsonb(''::text), true);
            v_result := jsonb_set(v_result, '{risk_reward}', to_jsonb(''::text), true);
            v_result := jsonb_set(v_result, '{entry_price}', to_jsonb(0), true);
            v_result := jsonb_set(v_result, '{stop_price}', to_jsonb(0), true);
            v_result := jsonb_set(v_result, '{take_profit_1_price}', to_jsonb(0), true);
            v_result := jsonb_set(v_result, '{take_profit_2_price}', to_jsonb(0), true);
            v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb('COOLDOWN_BLOCKED'), true);
            v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
            v_result := jsonb_set(v_result, '{warnings}',
                coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
            return jsonb_build_object('decision','REENTRY_TOO_CLOSE_TO_OLD_STOP','status',v_row.status,'setup_id',v_row.id,'analysis',v_result,'message',v_message);
        end if;
    end if;

    v_is_new_valid := v_new_signal in ('BUY','SELL')
        and v_new_setup in ('READY','WAITING','LATE ENTRY')
        and v_new_order in ('LIMIT','STOP','MARKET')
        and coalesce(v_price,0) > 0
        and coalesce(v_new_entry,0) > 0
        and coalesce(nullif(v_analysis->>'stop_price','')::numeric,0) > 0
        and coalesce(nullif(v_analysis->>'take_profit_1_price','')::numeric,0) > 0;

    if v_is_new_valid then
        -- Recheck trigger side at the persistence boundary as a defence-in-depth gate.
        if (v_new_signal = 'BUY' and v_new_order = 'LIMIT' and v_price <= v_new_entry)
           or (v_new_signal = 'SELL' and v_new_order = 'LIMIT' and v_price >= v_new_entry)
           or (v_new_signal = 'BUY' and v_new_order = 'STOP' and v_price >= v_new_entry)
           or (v_new_signal = 'SELL' and v_new_order = 'STOP' and v_price <= v_new_entry) then
            v_is_new_valid := false;
            v_message := 'ENTRY ALREADY CROSSED — no pending order was saved. Wait for a new confirmed setup.';
        end if;
    end if;

    if v_is_new_valid then
        v_expires_at := case p_trade_focus
            when 'SCALP' then now() + interval '2 hours'
            when 'DAY TRADE' then now() + interval '8 hours'
            else now() + interval '5 days'
        end;
        update public.lm_chart_trade_setups set
            status = case when v_new_order = 'MARKET' then 'RECOMMENDED' else 'PENDING' end,
            signal = v_new_signal,
            order_type = v_new_order,
            entry = coalesce(v_analysis->>'entry',''),
            stop_loss = coalesce(v_analysis->>'stop_loss',''),
            take_profit_1 = coalesce(v_analysis->>'take_profit_1',''),
            take_profit_2 = coalesce(v_analysis->>'take_profit_2',''),
            entry_price = v_new_entry,
            stop_price = nullif(v_analysis->>'stop_price','')::numeric,
            take_profit_1_price = nullif(v_analysis->>'take_profit_1_price','')::numeric,
            take_profit_2_price = nullif(v_analysis->>'take_profit_2_price','')::numeric,
            observed_current_price = v_price,
            result_payload = v_analysis,
            analysis_job_nonce = p_job_nonce,
            last_analysis_created_at = coalesce(p_job_created_at, now()),
            expires_at = v_expires_at,
            cooldown_until = null,
            entry_zone_reached_at = null,
            last_stop_entry_price = null,
            last_stop_price = null,
            updated_at = now()
        where id = v_row.id
        returning * into v_row;
        v_message := case
            when v_new_order = 'MARKET' then
                'MARKET RECOMMENDATION SAVED — NOT EXECUTED. Confirm whether you placed it in MT5 or did not take it; no broker fill is assumed.'
            when v_previous_status = 'STOP_ZONE_TRADED_UNVERIFIED' then
                'A fresh plan was saved after the stop-zone cooldown. FIRST verify in MT5 that the previous position is closed and any old pending order is cancelled. ' ||
                case when v_new_order = 'MARKET'
                    then 'This is a market recommendation, not a broker execution.'
                    else 'This is a new suggested pending level, not a broker order.'
                end
            when v_previous_status in ('PENDING','ENTRY_ZONE_REACHED_UNVERIFIED') then
                'The previous setup expired. Cancel any old pending order and verify no position remains in MT5 before using this new recommendation. ' ||
                case when v_new_order = 'MARKET'
                    then 'This is a market recommendation, not a broker execution.'
                    else 'This is a new suggested pending level, not a broker order.'
                end
            when v_new_order = 'MARKET' then
                'MARKET SETUP SAVED FOR THIS ANALYSIS. Broker execution/fill is not connected; verify MT5. Re-uploading will not create a duplicate position.'
            else
                'NEW PENDING PLAN SAVED. This is a suggested level, not a broker order. Re-uploading the chart will preserve this plan until it expires or price-level evidence changes its state.'
        end;
        v_result := jsonb_set(v_analysis, '{plan_lifecycle_status}', to_jsonb(v_row.status), true);
        v_result := jsonb_set(v_result, '{plan_message}', to_jsonb(v_message), true);
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_analysis->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
        update public.lm_chart_trade_setups set result_payload = v_result where id = v_row.id;
        return jsonb_build_object('decision','NEW_PLAN_SAVED','status',v_row.status,'setup_id',v_row.id,'analysis',v_result,'message',v_message);
    end if;

    v_result := v_analysis;
    if v_message <> '' then
        v_result := jsonb_set(v_result, '{warnings}',
            coalesce(v_result->'warnings','[]'::jsonb) || jsonb_build_array(v_message), true);
    end if;
    v_result := jsonb_set(v_result, '{plan_lifecycle_status}', to_jsonb(coalesce(v_row.status,'NONE')), true);
    return jsonb_build_object('decision','NO_PLAN_SAVED','status',coalesce(v_row.status,'NONE'),'setup_id',v_row.id,'analysis',v_result,'message',v_message);
end;
$$;

create or replace function public.lm_chart_trade_setup_action(
    p_user_id uuid,
    p_instrument text,
    p_action text
) returns jsonb
language plpgsql
security definer
set search_path = public
as $action$
declare
    v_row public.lm_chart_trade_setups%rowtype;
    v_action text := upper(coalesce(trim(p_action), ''));
    v_message text := '';
begin
    if p_user_id is null or coalesce(trim(p_instrument), '') = '' then
        raise exception 'A valid user and instrument are required';
    end if;

    select * into v_row
      from public.lm_chart_trade_setups
     where user_id = p_user_id
       and instrument = upper(trim(p_instrument))
     for update;

    if v_action = 'INITIALIZE_CLEAN' then
        if not found then
            insert into public.lm_chart_trade_setups (
                user_id, instrument, trade_focus, legacy_reconciled, status
            ) values (
                p_user_id, upper(trim(p_instrument)), 'DAY TRADE', true, 'CLEAR'
            )
            returning * into v_row;
        elsif v_row.status = 'CLEAR' and v_row.legacy_reconciled then
            v_message := 'Trade tracking is already initialised. No active LM Analyzer recommendation is recorded.';
        elsif v_row.status = 'NONE' or not coalesce(v_row.legacy_reconciled, false) then
            update public.lm_chart_trade_setups
               set legacy_reconciled = true,
                   status = 'CLEAR',
                   updated_at = now()
             where id = v_row.id
            returning * into v_row;
        else
            raise exception 'An existing setup is active. Reconcile it first; do not reset active trade tracking.';
        end if;
        if v_message = '' then
            v_message := 'MT5 reconciliation saved. LM Analyzer will now track new recommendations for this instrument. This confirmation does not cancel or close broker orders.';
        end if;
        return jsonb_build_object('confirmed', true, 'setup_status', 'CLEAR', 'message', v_message);
    end if;

    if not found then
        raise exception 'Initialise trade tracking and check MT5 before using chart recommendations.';
    end if;
    if not coalesce(v_row.legacy_reconciled, false) then
        raise exception 'Check MT5 for old pending orders and open positions, then initialise trade tracking first.';
    end if;

    if v_action = 'CONFIRM_TAKEN' then
        if v_row.status <> 'RECOMMENDED' then
            raise exception 'Only an active market recommendation can be confirmed as taken.';
        end if;
        update public.lm_chart_trade_setups
           set status = 'ENTRY_ZONE_REACHED_UNVERIFIED',
               entry_zone_reached_at = now(),
               updated_at = now()
         where id = v_row.id;
        v_message := 'You confirmed that you placed this recommendation in MT5. LM Analyzer will not issue a replacement while this setup is active. Broker fill and position state remain unverified.';
        return jsonb_build_object('confirmed', true, 'setup_status', 'TRIGGERED', 'message', v_message);
    elsif v_action = 'DISMISS_RECOMMENDATION' then
        if v_row.status <> 'RECOMMENDED' then
            raise exception 'There is no unaccepted market recommendation to dismiss.';
        end if;
        update public.lm_chart_trade_setups
           set status = 'CLEAR', signal = null, order_type = null,
               entry = null, stop_loss = null, take_profit_1 = null, take_profit_2 = null,
               entry_price = null, stop_price = null, take_profit_1_price = null, take_profit_2_price = null,
               observed_current_price = null, result_payload = '{}'::jsonb,
               expires_at = null, entry_zone_reached_at = null,
               last_analysis_created_at = null, analysis_job_nonce = null,
               updated_at = now()
         where id = v_row.id;
        v_message := 'Recommendation dismissed. No broker order was placed by LM Analyzer. You can request a fresh analysis.';
        return jsonb_build_object('confirmed', true, 'setup_status', 'CLEAR', 'message', v_message);
    elsif v_action = 'CANCEL_PENDING' then
        if v_row.status not in ('PENDING', 'CANCEL_REQUIRED', 'EXPIRED') then
            raise exception 'There is no pending or expired recommendation awaiting cancellation confirmation.';
        end if;
        update public.lm_chart_trade_setups
           set status = 'CLEAR', signal = null, order_type = null,
               entry = null, stop_loss = null, take_profit_1 = null, take_profit_2 = null,
               entry_price = null, stop_price = null, take_profit_1_price = null, take_profit_2_price = null,
               observed_current_price = null, result_payload = '{}'::jsonb,
               expires_at = null, entry_zone_reached_at = null,
               last_analysis_created_at = null, analysis_job_nonce = null,
               updated_at = now()
         where id = v_row.id;
        v_message := 'You confirmed in MT5 that no old pending order or open position remains. Tracking is clear; this action did not cancel anything at the broker.';
        return jsonb_build_object('confirmed', true, 'setup_status', 'CLEAR', 'message', v_message);
    elsif v_action = 'CONFIRM_NO_ACTIVE' then
        if v_row.status not in (
            'ENTRY_ZONE_REACHED_UNVERIFIED',
            'STOP_ZONE_TRADED_UNVERIFIED',
            'TARGET_ZONE_REACHED_UNVERIFIED'
        ) then
            raise exception 'Check MT5 and confirm no pending order or open position only for a triggered or exit-review setup.';
        end if;
        update public.lm_chart_trade_setups
           set status = 'CLEAR', signal = null, order_type = null,
               entry = null, stop_loss = null, take_profit_1 = null, take_profit_2 = null,
               entry_price = null, stop_price = null, take_profit_1_price = null, take_profit_2_price = null,
               observed_current_price = null, result_payload = '{}'::jsonb,
               expires_at = null, entry_zone_reached_at = null,
               last_analysis_created_at = null, analysis_job_nonce = null,
               cooldown_until = case
                   when v_row.status = 'STOP_ZONE_TRADED_UNVERIFIED' then v_row.cooldown_until
                   else null
               end,
               updated_at = now()
         where id = v_row.id;
        v_message := case
            when v_row.status = 'STOP_ZONE_TRADED_UNVERIFIED'
                then 'You confirmed in MT5 that no position or pending order remains. A short cooldown still applies before a replacement setup can be issued.'
            else 'You confirmed in MT5 that no position or pending order remains. Tracking is clear; a new analysis can be requested.'
        end;
        return jsonb_build_object('confirmed', true, 'setup_status', 'CLEAR', 'message', v_message);
    else
        raise exception 'Unsupported chart setup action';
    end if;
end;
$action$;

revoke all on function public.lm_chart_trade_setup_action(uuid,text,text) from public, anon, authenticated;
grant execute on function public.lm_chart_trade_setup_action(uuid,text,text) to service_role;

revoke all on function public.lm_reconcile_chart_trade_setup(uuid,text,text,jsonb,text,timestamptz) from public, anon, authenticated;
grant execute on function public.lm_reconcile_chart_trade_setup(uuid,text,text,jsonb,text,timestamptz) to service_role;
