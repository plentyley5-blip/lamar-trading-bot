-- LM Analyzer 72-hour trial + LM Chart user preferences
-- Apply once in Supabase SQL Editor after reviewing the target project.
-- This migration is additive; it does not alter LM AUTO TRADER billing.

ALTER TABLE public.profiles
    ADD COLUMN IF NOT EXISTS trial_started_at timestamptz;

-- Existing accounts without LM Analyzer subscription history receive one
-- introductory trial at rollout. Existing paid/expired subscription accounts
-- do not receive a second trial.
UPDATE public.profiles p
SET trial_started_at = COALESCE(p.trial_started_at, now())
WHERE NOT EXISTS (
    SELECT 1
    FROM public.subscriptions s
    WHERE s.user_id = p.id
      AND s.starts_at IS NOT NULL
      AND s.expires_at IS NOT NULL
      AND lower(coalesce(s.status, '')) NOT IN ('pending', 'failed', 'rejected', 'initiated')
);

ALTER TABLE public.profiles
    ALTER COLUMN trial_started_at SET DEFAULT now();

CREATE TABLE IF NOT EXISTS public.lm_chart_user_state (
    user_id uuid PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    watchlist_symbols text[] NOT NULL DEFAULT ARRAY['EURUSD','GBPUSD','USDJPY','XAUUSD','BTCUSD','ETHUSD','AUDJPY']::text[],
    drawing_favorites text[] NOT NULL DEFAULT ARRAY['trendline','horizontal_line','rectangle','fibonacci']::text[],
    toolbar_position text NOT NULL DEFAULT 'bottom'
        CHECK (toolbar_position IN ('bottom','left','right')),
    toolbar_offset_x integer NOT NULL DEFAULT 0,
    toolbar_offset_y integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.lm_chart_drawings (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9._-]{3,24}$'),
    timeframe text NOT NULL CHECK (timeframe IN ('1min','5min','15min','30min','1h','4h','1day')),
    drawing_type text NOT NULL,
    created_by text NOT NULL DEFAULT 'user' CHECK (created_by IN ('user','lm_ai')),
    anchors jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(anchors) = 'array'),
    style jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(style) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS lm_chart_drawings_user_symbol_idx
    ON public.lm_chart_drawings(user_id, symbol, timeframe, created_at DESC);

ALTER TABLE public.lm_chart_user_state ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.lm_chart_drawings ENABLE ROW LEVEL SECURITY;

GRANT SELECT, INSERT, UPDATE, DELETE ON public.lm_chart_user_state TO authenticated;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.lm_chart_drawings TO authenticated;

-- The backend uses the Supabase service role after verifying the user's JWT and
-- ownership. Keep service-role access explicit; never expose this key to Android.
GRANT ALL ON public.lm_chart_user_state TO service_role;
GRANT ALL ON public.lm_chart_drawings TO service_role;

-- Trial start is server-managed and immutable for ordinary authenticated clients.
-- New profile inserts receive a server timestamp; client UPDATE requests cannot
-- move the timestamp forward/backward or clear it to restart the trial.
CREATE OR REPLACE FUNCTION public.protect_lm_analyzer_trial_started_at()
RETURNS trigger
LANGUAGE plpgsql
AS $lm_trial$
BEGIN
    IF current_user NOT IN ('service_role', 'postgres', 'supabase_admin') THEN
        IF TG_OP = 'INSERT' THEN
            NEW.trial_started_at := COALESCE(NEW.trial_started_at, now());
        ELSE
            NEW.trial_started_at := OLD.trial_started_at;
        END IF;
    END IF;
    RETURN NEW;
END;
$lm_trial$;

DROP TRIGGER IF EXISTS protect_lm_analyzer_trial_started_at ON public.profiles;
CREATE TRIGGER protect_lm_analyzer_trial_started_at
BEFORE INSERT OR UPDATE ON public.profiles
FOR EACH ROW
EXECUTE FUNCTION public.protect_lm_analyzer_trial_started_at();

REVOKE ALL ON FUNCTION public.protect_lm_analyzer_trial_started_at() FROM PUBLIC;

DROP POLICY IF EXISTS "Users manage own LM Chart state" ON public.lm_chart_user_state;
CREATE POLICY "Users manage own LM Chart state"
ON public.lm_chart_user_state
FOR ALL TO authenticated
USING ((SELECT auth.uid()) = user_id)
WITH CHECK ((SELECT auth.uid()) = user_id);

DROP POLICY IF EXISTS "Users manage own LM Chart drawings" ON public.lm_chart_drawings;
CREATE POLICY "Users manage own LM Chart drawings"
ON public.lm_chart_drawings
FOR ALL TO authenticated
USING ((SELECT auth.uid()) = user_id)
WITH CHECK ((SELECT auth.uid()) = user_id);
