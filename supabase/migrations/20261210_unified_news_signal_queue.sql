-- LM Analyzer unified high-impact news monitoring queue.
-- Historical PRE_NEWS / POST_NEWS rows are retained for audit only; new work
-- is queued exclusively as CONTINUOUS. No setup, subscription or user data is deleted.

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

-- A single continuous job per event/instrument is sufficient. Keep a partial
-- unique index so archived phase rows do not block the new queue.
CREATE UNIQUE INDEX IF NOT EXISTS lm_news_signal_jobs_continuous_unique
  ON public.lm_news_signal_jobs (event_key, instrument)
  WHERE stage = 'CONTINUOUS';

-- The claim routine is phase-neutral and only takes current continuous jobs.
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
