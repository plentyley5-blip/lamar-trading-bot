-- Idempotent queue for scheduled High Impact News calendar reminders.
CREATE TABLE IF NOT EXISTS public.lm_news_event_notifications (
    id bigserial PRIMARY KEY,
    event_key text NOT NULL,
    reminder_type text NOT NULL
        CHECK (reminder_type IN ('ONE_HOUR', 'FIFTEEN_MINUTES')),
    event_data jsonb NOT NULL,
    scheduled_at timestamptz NOT NULL,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'processing', 'sent', 'failed', 'skipped')),
    attempt_count integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    locked_at timestamptz,
    sent_at timestamptz,
    recipient_count integer NOT NULL DEFAULT 0 CHECK (recipient_count >= 0),
    sent_count integer NOT NULL DEFAULT 0 CHECK (sent_count >= 0),
    failed_count integer NOT NULL DEFAULT 0 CHECK (failed_count >= 0),
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT lm_news_event_notifications_event_reminder_unique
        UNIQUE (event_key, reminder_type)
);

CREATE INDEX IF NOT EXISTS lm_news_event_notifications_due_idx
    ON public.lm_news_event_notifications (scheduled_at, id)
    WHERE status = 'pending';

ALTER TABLE public.lm_news_event_notifications ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.lm_news_event_notifications FROM anon, authenticated;
GRANT ALL ON TABLE public.lm_news_event_notifications TO service_role;
GRANT USAGE, SELECT ON SEQUENCE public.lm_news_event_notifications_id_seq TO service_role;

CREATE OR REPLACE FUNCTION public.claim_lm_news_event_notification()
RETURNS SETOF public.lm_news_event_notifications
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO ''
AS $function$
BEGIN
    UPDATE public.lm_news_event_notifications
    SET status = 'pending',
        locked_at = NULL,
        updated_at = now()
    WHERE status = 'processing'
      AND locked_at < now() - interval '5 minutes';

    RETURN QUERY
    WITH candidate AS (
        SELECT notification.id
        FROM public.lm_news_event_notifications AS notification
        WHERE notification.status = 'pending'
          AND notification.scheduled_at <= now()
        ORDER BY notification.scheduled_at ASC, notification.id ASC
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    UPDATE public.lm_news_event_notifications AS notification
    SET status = 'processing',
        locked_at = now(),
        attempt_count = notification.attempt_count + 1,
        updated_at = now()
    FROM candidate
    WHERE notification.id = candidate.id
    RETURNING notification.*;
END;
$function$;

REVOKE ALL ON FUNCTION public.claim_lm_news_event_notification() FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.claim_lm_news_event_notification() TO service_role;

COMMENT ON TABLE public.lm_news_event_notifications IS
    'Idempotent scheduled push queue for 60-minute and 15-minute High Impact News reminders.';