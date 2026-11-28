-- Website-only Relworx mobile-money payments.
-- Android subscriptions continue to be verified by Google Play endpoints.

ALTER TABLE public.payment_orders
  ADD COLUMN IF NOT EXISTS payment_provider text;

UPDATE public.payment_orders
   SET payment_provider = 'Pesapal'
 WHERE payment_provider IS NULL;

ALTER TABLE public.payment_orders
  ALTER COLUMN payment_provider SET DEFAULT 'Pesapal',
  ALTER COLUMN payment_provider SET NOT NULL;

ALTER TABLE public.payment_orders
  ADD COLUMN IF NOT EXISTS relworx_internal_reference text;

CREATE UNIQUE INDEX IF NOT EXISTS payment_orders_relworx_internal_reference_key
  ON public.payment_orders (relworx_internal_reference)
  WHERE relworx_internal_reference IS NOT NULL;

ALTER TABLE public.payment_orders
  DROP CONSTRAINT IF EXISTS payment_orders_duration_months_check;

ALTER TABLE public.payment_orders
  ADD CONSTRAINT payment_orders_duration_months_check
  CHECK (duration_months > 0 OR COALESCE(duration_days, 0) > 0);

CREATE OR REPLACE FUNCTION public.complete_relworx_payment(
    p_merchant_reference text,
    p_internal_reference text,
    p_amount numeric,
    p_currency text,
    p_confirmation_code text DEFAULT NULL
)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $function$
DECLARE
    v_order public.payment_orders%ROWTYPE;
    v_existing_expiry timestamptz;
    v_start timestamptz;
    v_expires timestamptz;
BEGIN
    IF COALESCE(TRIM(p_merchant_reference), '') = ''
       OR COALESCE(TRIM(p_internal_reference), '') = ''
       OR p_amount IS NULL
       OR p_amount <= 0
       OR UPPER(COALESCE(p_currency, '')) <> 'UGX' THEN
        RETURN jsonb_build_object('status', 'invalid_payment_data');
    END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended(p_merchant_reference, 0));

    SELECT *
      INTO v_order
      FROM public.payment_orders
     WHERE merchant_reference = p_merchant_reference
     FOR UPDATE;

    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'not_found');
    END IF;

    IF v_order.payment_provider IS DISTINCT FROM 'Relworx' THEN
        RETURN jsonb_build_object('status', 'wrong_payment_provider');
    END IF;

    IF v_order.relworx_internal_reference IS DISTINCT FROM p_internal_reference THEN
        RETURN jsonb_build_object('status', 'internal_reference_mismatch');
    END IF;

    IF v_order.status = 'completed' THEN
        RETURN jsonb_build_object('status', 'already_completed');
    END IF;

    IF v_order.status <> 'pending' THEN
        RETURN jsonb_build_object('status', 'not_pending');
    END IF;

    IF ROUND(v_order.amount, 0) <> ROUND(p_amount, 0)
       OR ROUND(COALESCE(v_order.amount_ugx, 0), 0) <> ROUND(p_amount, 0)
       OR UPPER(v_order.currency) <> 'UGX' THEN
        RETURN jsonb_build_object('status', 'amount_or_currency_mismatch');
    END IF;

    IF COALESCE(v_order.duration_days, 0) <= 0
       AND COALESCE(v_order.duration_months, 0) <= 0 THEN
        RETURN jsonb_build_object('status', 'invalid_plan_duration');
    END IF;

    UPDATE public.payment_orders
       SET status = 'completed',
           paid_at = NOW()
     WHERE id = v_order.id;

    SELECT MAX(expires_at)
      INTO v_existing_expiry
      FROM public.subscriptions
     WHERE user_id = v_order.user_id
       AND status = 'active'
       AND expires_at > NOW();

    -- Keep the new row immediately active for the existing quota reader,
    -- while preserving any already-paid remaining time in the expiry date.
    v_start := NOW();

    IF COALESCE(v_order.duration_days, 0) > 0 THEN
        v_expires := GREATEST(COALESCE(v_existing_expiry, NOW()), NOW())
                     + make_interval(days => v_order.duration_days);
    ELSE
        v_expires := GREATEST(COALESCE(v_existing_expiry, NOW()), NOW())
                     + make_interval(months => v_order.duration_months);
    END IF;

    INSERT INTO public.subscriptions (
        user_id,
        plan,
        amount_ugx,
        duration_months,
        duration_days,
        status,
        starts_at,
        expires_at,
        payment_provider,
        payment_reference,
        amount,
        currency
    )
    VALUES (
        v_order.user_id,
        v_order.plan,
        ROUND(p_amount)::integer,
        v_order.duration_months,
        COALESCE(v_order.duration_days, 0),
        'active',
        v_start,
        v_expires,
        'Relworx',
        COALESCE(NULLIF(p_confirmation_code, ''), p_internal_reference),
        p_amount,
        'UGX'
    );

    RETURN jsonb_build_object(
        'status', 'completed',
        'subscription_expires_at', v_expires
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.complete_relworx_payment(text, text, numeric, text, text)
  FROM PUBLIC, anon, authenticated;

GRANT EXECUTE ON FUNCTION public.complete_relworx_payment(text, text, numeric, text, text)
  TO service_role;
