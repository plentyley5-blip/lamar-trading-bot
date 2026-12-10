-- LM Analyzer unified high-impact news monitoring queue.
-- Legacy PRE/POST records remain as skipped audit history only; the worker
-- creates and claims new work exclusively as CONTINUOUS.

ALTER TABLE public.lm_news_signal_jobs
  DROP CONSTRAINT IF EXISTS lm_news_signal_jobs_stage_check;

ALTER TABLE public.lm_news_signal_jobs
  ADD CONSTRAINT lm_news_signal_jobs_stage_check
  CHECK (stage IN ('PRE_NEWS', 'POST_NEWS', 'CONTINUOUS'));

-- Stop old phase-specific jobs from competing with the unified worker.
UPDATE public.lm_news_signal_jobs
SET status = 'skipped',
    error = 'Superseded by the unified continuous news monitor.',
    locked_at = NULL,
    updated_at = now()
WHERE stage IN ('PRE_NEWS', 'POST_NEWS')
  AND status IN ('pending', 'processing');

-- The existing UNIQUE(event_key, instrument, stage) key is intentionally
-- retained because the Supabase REST upsert uses those exact conflict columns.
-- New queue rows use only CONTINUOUS; old records are never claimed.

CREATE OR REPLACE FUNCTION public.claim_lm_news_signal_job()
RETURNS SETOF public.lm_news_signal_jobs
LANGUAGE plpgsql
SET search_path TO ''
AS $function$
BEGIN
  UPDATE public.lm_news_signal_jobs
  SET status = 'pending',
      locked_at = NULL,
      updated_at = now()
  WHERE status = 'processing'
    AND locked_at < now() - interval '5 minutes';

  RETURN QUERY
  WITH candidate AS (
    SELECT job.id
    FROM public.lm_news_signal_jobs AS job
    WHERE job.stage = 'CONTINUOUS'
      AND job.status = 'pending'
      AND job.due_at <= now()
      AND job.expires_at > now()
    ORDER BY job.due_at ASC, job.expires_at ASC, job.id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
  )
  UPDATE public.lm_news_signal_jobs AS job
  SET status = 'processing',
      locked_at = now(),
      attempt_count = job.attempt_count + 1,
      updated_at = now()
  FROM candidate
  WHERE job.id = candidate.id
  RETURNING job.*;
END;
$function$;

COMMENT ON FUNCTION public.claim_lm_news_signal_job() IS
  'Claims one phase-neutral CONTINUOUS high-impact news signal job.';
