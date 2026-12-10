-- LM Analyzer unified high-impact news monitoring queue.
-- Preserve old queue records in a restricted audit table. The active queue
-- accepts and claims only CONTINUOUS jobs.

CREATE TABLE IF NOT EXISTS public.lm_news_signal_jobs_archive (
  id bigint PRIMARY KEY,
  archived_at timestamptz NOT NULL DEFAULT now(),
  record jsonb NOT NULL
);

ALTER TABLE public.lm_news_signal_jobs_archive ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE public.lm_news_signal_jobs_archive FROM anon, authenticated;

-- Retire old pending jobs before archiving them. Completed/failed history is
-- retained as well; no user signal rows or subscriptions are touched.
UPDATE public.lm_news_signal_jobs
SET status = 'skipped',
    error = 'Superseded by the unified continuous news monitor.',
    locked_at = NULL,
    updated_at = now()
WHERE stage IN ('PRE_NEWS', 'POST_NEWS')
  AND status IN ('pending', 'processing');

INSERT INTO public.lm_news_signal_jobs_archive (id, record)
SELECT job.id,
       to_jsonb(job) || jsonb_build_object('stage', 'ARCHIVED')
FROM public.lm_news_signal_jobs AS job
WHERE job.stage IN ('PRE_NEWS', 'POST_NEWS')
ON CONFLICT (id) DO NOTHING;

-- Clear the active queue of the retired phase-specific jobs.
DELETE FROM public.lm_news_signal_jobs
WHERE stage IN ('PRE_NEWS', 'POST_NEWS');

ALTER TABLE public.lm_news_signal_jobs
  DROP CONSTRAINT IF EXISTS lm_news_signal_jobs_stage_check;

ALTER TABLE public.lm_news_signal_jobs
  ADD CONSTRAINT lm_news_signal_jobs_stage_check
  CHECK (stage = 'CONTINUOUS');

-- Retain the existing UNIQUE(event_key, instrument, stage) constraint:
-- the REST worker uses those exact conflict columns for safe upserts.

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
      AND (
        job.expires_at > now()
        OR job.error LIKE 'Could not expire stored signal levels:%'
      )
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
  'Claims one unified CONTINUOUS high-impact news signal job.';
