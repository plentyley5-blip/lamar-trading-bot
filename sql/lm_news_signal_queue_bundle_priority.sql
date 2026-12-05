-- LM Analyzer: prevent simultaneous calendar indicators from starving the T-5 signal queue.
-- One canonical event per currency / release timestamp / instrument / stage is claimed.
-- The canonical event is selected by a deterministic macro-priority order; the worker
-- attaches all same-time high-impact metrics to that event before calling the AI.
CREATE OR REPLACE FUNCTION public.claim_lm_news_signal_job()
RETURNS SETOF public.lm_news_signal_jobs
LANGUAGE plpgsql
SET search_path TO ''
AS $function$
DECLARE
  claimed_id bigint;
BEGIN
  UPDATE public.lm_news_signal_jobs
  SET status = 'pending',
      locked_at = NULL,
      updated_at = now()
  WHERE status = 'processing'
    AND locked_at < now() - interval '5 minutes';

  SELECT candidate.id
  INTO claimed_id
  FROM public.lm_news_signal_jobs AS candidate
  WHERE candidate.status = 'pending'
    AND candidate.due_at <= now()
    AND candidate.expires_at > now()
    -- Ignore secondary rows for metrics that share the same currency release.
    -- This suppresses duplicate work even when those rows were pre-created by
    -- an older worker version before the bundle-aware worker was deployed.
    AND NOT EXISTS (
      SELECT 1
      FROM public.lm_news_signal_jobs AS sibling
      WHERE sibling.id <> candidate.id
        AND sibling.event_key <> candidate.event_key
        AND sibling.instrument = candidate.instrument
        AND sibling.stage = candidate.stage
        AND sibling.event_data->>'currency' = candidate.event_data->>'currency'
        AND sibling.event_data->>'date' = candidate.event_data->>'date'
        AND sibling.event_data->>'time' = candidate.event_data->>'time'
        AND (
          CASE
            WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%non-farm%'
              OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%nonfarm%' THEN 0
            WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%consumer price index%'
              OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%core pce%'
              OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%pce price%' THEN 1
            WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%interest rate%'
              OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%rate decision%'
              OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%fomc%' THEN 2
            WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%employment change%' THEN 3
            WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%average hourly earnings%' THEN 4
            WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%unemployment rate%' THEN 5
            ELSE 6
          END
          <
          CASE
            WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%non-farm%'
              OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%nonfarm%' THEN 0
            WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%consumer price index%'
              OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%core pce%'
              OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%pce price%' THEN 1
            WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%interest rate%'
              OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%rate decision%'
              OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%fomc%' THEN 2
            WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%employment change%' THEN 3
            WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%average hourly earnings%' THEN 4
            WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%unemployment rate%' THEN 5
            ELSE 6
          END
          OR (
            CASE
              WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%non-farm%'
                OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%nonfarm%' THEN 0
              WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%consumer price index%'
                OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%core pce%'
                OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%pce price%' THEN 1
              WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%interest rate%'
                OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%rate decision%'
                OR lower(coalesce(sibling.event_data->>'title','')) LIKE '%fomc%' THEN 2
              WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%employment change%' THEN 3
              WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%average hourly earnings%' THEN 4
              WHEN lower(coalesce(sibling.event_data->>'title','')) LIKE '%unemployment rate%' THEN 5
              ELSE 6
            END
            =
            CASE
              WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%non-farm%'
                OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%nonfarm%' THEN 0
              WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%consumer price index%'
                OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%core pce%'
                OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%pce price%' THEN 1
              WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%interest rate%'
                OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%rate decision%'
                OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%fomc%' THEN 2
              WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%employment change%' THEN 3
              WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%average hourly earnings%' THEN 4
              WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%unemployment rate%' THEN 5
              ELSE 6
            END
            AND lower(coalesce(sibling.event_data->>'title','')) < lower(coalesce(candidate.event_data->>'title',''))
          )
        )
    )
  ORDER BY
    CASE WHEN candidate.stage = 'PRE_NEWS' THEN 0 ELSE 1 END,
    candidate.expires_at ASC,
    CASE
      WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%non-farm%'
        OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%nonfarm%' THEN 0
      WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%consumer price index%'
        OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%core pce%'
        OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%pce price%' THEN 1
      WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%interest rate%'
        OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%rate decision%'
        OR lower(coalesce(candidate.event_data->>'title','')) LIKE '%fomc%' THEN 2
      WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%employment change%' THEN 3
      WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%average hourly earnings%' THEN 4
      WHEN lower(coalesce(candidate.event_data->>'title','')) LIKE '%unemployment rate%' THEN 5
      ELSE 6
    END,
    candidate.due_at ASC,
    candidate.id ASC
  FOR UPDATE OF candidate SKIP LOCKED
  LIMIT 1;

  IF claimed_id IS NULL THEN
    RETURN;
  END IF;

  RETURN QUERY
  UPDATE public.lm_news_signal_jobs
  SET status = 'processing',
      locked_at = now(),
      attempt_count = attempt_count + 1,
      updated_at = now()
  WHERE id = claimed_id
  RETURNING *;
END;
$function$;
