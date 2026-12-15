"""LM Analyzer chart-analysis submission endpoint.

Queue-only endpoint: validates the request, authenticates the user, reserves
one daily analysis slot when applicable, stores a queued job in Supabase, and
returns a signed job token consumed by the existing analysis_status/worker
flow. It deliberately does not bypass subscription or daily-limit checks.
"""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler

from analysis_common import (
    json_response,
    validate_focus,
    validate_image_data_url,
    validate_instrument,
)
from api.user_security import (
    extract_bearer_token,
    is_owner_user,
    verify_access_token,
)
from handlers.chart_trade_plan import load_chart_plan_context

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
# Vercel functions reject request bodies above 4.5 MB. Keep a buffer for JSON/base64 overhead.
MAX_REQUEST_BYTES = 4 * 1024 * 1024
WORKER_WAKE_TIMEOUT_SECONDS = 4
DEFAULT_PRODUCTION_HOST = "lamar-trading-bot.vercel.app"


def get_job_secret():
    # Keep the same precedence as the existing job-token verification flow.
    secret = os.environ.get("JOB_TOKEN_SECRET", "").strip()
    if not secret:
        secret = os.environ.get("GEMINI_API_KEY", "").strip()
    if not secret:
        raise RuntimeError("JOB_TOKEN_SECRET is not configured.")
    return secret.encode("utf-8")


def create_job_token(job_nonce, instrument, trade_focus, user_id):
    payload = {
        "job_nonce": job_nonce,
        "instrument": instrument,
        "trade_focus": trade_focus,
        "user_id": user_id,
        "created_at": int(time.time()),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    signature = hmac.new(get_job_secret(), encoded.encode("ascii"), hashlib.sha256).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    return encoded + "." + encoded_signature


def supabase_request(method, path, payload=None, timeout=30, extra_headers=None):
    if not SUPABASE_URL:
        raise RuntimeError("SUPABASE_URL is not configured.")
    if not SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError("SUPABASE_SERVICE_ROLE_KEY is not configured.")

    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": "Bearer " + SUPABASE_SERVICE_ROLE_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        SUPABASE_URL + path,
        data=data,
        headers=headers,
        method=method,
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError("Supabase request failed ({}): {}".format(exc.code, detail[:2500])) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Supabase connection failed: " + str(exc)) from exc



KAMPALA = ZoneInfo("Africa/Kampala")


ACTIVE_QUOTA_STATUSES = "in.%28queued%2Cprocessing%2Ccompleted%29"


def _get_rows(path, timeout=15):
    result = supabase_request("GET", path, timeout=timeout)
    if not isinstance(result, list):
        raise RuntimeError("Supabase returned an invalid quota response.")
    return result


def _get_quota(user_id):
    """Compatibility/read-only quota preview; submission uses the atomic SQL RPC."""
    from handlers.subscription_access import get_lm_analyzer_entitlement

    entitlement = get_lm_analyzer_entitlement(user_id)
    access_kind = str(entitlement.get("access_kind") or "blocked")
    if access_kind == "trial" and entitlement.get("premium_access"):
        return {
            "allowed": True, "reason": "ok", "quota_type": "trial",
            "limit": None, "used": 0, "remaining": None,
            "trial_expires_at": entitlement.get("trial_expires_at"),
        }
    if access_kind != "subscription" or not entitlement.get("premium_access"):
        reason = "trial_expired" if access_kind == "expired_trial" else "subscription_expired"
        return {
            "allowed": False, "reason": reason, "quota_type": "blocked",
            "limit": 0, "used": 0, "remaining": 0,
        }

    sub = entitlement.get("subscription") if isinstance(entitlement.get("subscription"), dict) else {}
    try:
        months = int(sub.get("duration_months") or 0)
        days = int(sub.get("duration_days") or 0)
    except (TypeError, ValueError):
        months, days = 0, 0
    plan_name = str(sub.get("plan") or "").strip().lower()
    limit = 5 if plan_name in {"weekly", "week"} and days == 7 and months == 0 else {1: 10, 3: 30, 6: 50}.get(months)
    if not limit:
        return {
            "allowed": False, "reason": "unsupported_plan", "quota_type": "blocked",
            "limit": 0, "used": 0, "remaining": 0,
        }

    uid = urllib.parse.quote(str(user_id), safe="")
    now_local = datetime.now(timezone.utc).astimezone(KAMPALA)
    day_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    jobs = _get_rows(
        "/rest/v1/analysis_jobs?user_id=eq." + uid
        + "&status=" + ACTIVE_QUOTA_STATUSES
        + "&created_at=gte." + urllib.parse.quote(day_start.astimezone(timezone.utc).isoformat(), safe="")
        + "&created_at=lt." + urllib.parse.quote(day_end.astimezone(timezone.utc).isoformat(), safe="")
        + "&select=id&limit=1000"
    )
    used = len(jobs)
    return {
        "allowed": used < limit,
        "reason": "ok" if used < limit else "daily_limit",
        "quota_type": "paid_daily",
        "limit": limit,
        "used": used,
        "remaining": max(0, limit - used),
        "plan": str(sub.get("plan") or ""),
    }


def _sync_legacy_profile_count(user_id, used):
    """Best-effort profile counter for existing clients; quota checks use history."""
    uid = urllib.parse.quote(str(user_id), safe="")
    today = datetime.now(KAMPALA).date().isoformat()
    try:
        supabase_request(
            "PATCH", "/rest/v1/profiles?id=eq." + uid,
            {"daily_analysis_count": int(used), "last_analysis_date": today},
            timeout=10, extra_headers={"Prefer": "return=minimal"},
        )
    except Exception:
        # Do not fail an otherwise valid queued analysis due to a legacy UI counter.
        pass


OPTIONAL_TIMEFRAMES = ("1D", "1H", "5M", "1M")

def normalize_optional_images(value):
    """Normalize the legacy inline optional image map, if an older client sends it."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Additional timeframe images must be an object.")
    if len(value) > len(OPTIONAL_TIMEFRAMES):
        raise ValueError("Too many additional timeframe images.")
    normalized = {}
    for raw_timeframe, image in value.items():
        timeframe = str(raw_timeframe).strip().upper()
        if timeframe not in OPTIONAL_TIMEFRAMES:
            raise ValueError("Unsupported additional timeframe: " + timeframe)
        if timeframe in normalized:
            raise ValueError("Duplicate additional timeframe: " + timeframe)
        normalized[timeframe] = validate_image_data_url(image, timeframe + " chart")
    return normalized

def verify_optional_upload_ids(user_id, value):
    """Ensure every staged chart upload belongs to this user and timeframe."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Additional timeframe upload IDs must be an object.")
    if len(value) > len(OPTIONAL_TIMEFRAMES):
        raise ValueError("Too many additional timeframe uploads.")
    uid = urllib.parse.quote(str(user_id), safe="")
    normalized = {}
    for raw_timeframe, raw_id in value.items():
        timeframe = str(raw_timeframe).strip().upper()
        if timeframe not in OPTIONAL_TIMEFRAMES:
            raise ValueError("Unsupported additional timeframe: " + timeframe)
        if timeframe in normalized:
            raise ValueError("Duplicate additional timeframe: " + timeframe)
        try:
            upload_id = str(uuid.UUID(str(raw_id).strip()))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("The uploaded " + timeframe + " chart reference is invalid.") from exc
        rows = supabase_request(
            "GET",
            "/rest/v1/analysis_chart_uploads?id=eq." + upload_id
            + "&user_id=eq." + uid
            + "&timeframe=eq." + urllib.parse.quote(timeframe, safe="")
            + "&select=id,timeframe&limit=1",
            timeout=15,
        )
        if not isinstance(rows, list) or not rows or str(rows[0].get("timeframe", "")).upper() != timeframe:
            raise ValueError("The uploaded " + timeframe + " chart is missing or expired. Please select it again.")
        normalized[timeframe] = upload_id
    return normalized

def _global_analysis_concurrency_limit():
    """Read a server-side limit; SQL clamps it to a safe range of 1–10."""
    try:
        value = int(os.environ.get("LM_MAX_CONCURRENT_ANALYSES", "3"))
    except (TypeError, ValueError):
        value = 3
    return max(1, min(value, 10))


def create_queued_job(
    user_id, instrument, trade_focus, higher_timeframe_image, lower_timeframe_image,
    additional_timeframe_images=None, additional_timeframe_upload_ids=None,
    is_owner=False,
):
    """Atomically validate entitlement/capacity and insert the queued job.

    This RPC serializes enqueue decisions in Postgres, so two requests arriving
    together cannot both pass the daily quota or concurrency checks.
    """
    job_id = str(uuid.uuid4())
    job_nonce = uuid.uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat()
    additional_timeframe_images = additional_timeframe_images or {}
    additional_timeframe_upload_ids = additional_timeframe_upload_ids or {}
    payload = {
        "id": job_id,
        "job_nonce": job_nonce,
        "user_id": user_id,
        "instrument": instrument,
        "trade_focus": trade_focus,
        "higher_timeframe_image": higher_timeframe_image,
        "lower_timeframe_image": lower_timeframe_image,
        "additional_timeframe_images": additional_timeframe_images,
        "additional_timeframe_upload_ids": additional_timeframe_upload_ids,
        "status": "queued",
        "openai_response_id": "pending",
        "error_message": None,
        "created_at": created_at,
    }
    result = supabase_request(
        "POST",
        "/rest/v1/rpc/submit_lm_analysis_job",
        {
            "p_job": payload,
            "p_is_owner": bool(is_owner),
            "p_global_max_concurrent": _global_analysis_concurrency_limit(),
        },
        timeout=30,
    )
    if isinstance(result, list) and result and isinstance(result[0], dict):
        result = result[0]
    if not isinstance(result, dict) or "accepted" not in result:
        raise RuntimeError("The analysis queue returned an invalid reservation response.")
    return result


def _production_host():
    """Prefer the stable production alias over a deployment-specific URL.

    VERCEL_URL can point at a protected, unique deployment hostname. The
    stable project production URL avoids accidentally treating Vercel's own
    401/403 deployment-protection response as a worker-secret mismatch.
    """
    host = (
        os.environ.get("VERCEL_PROJECT_PRODUCTION_URL", "").strip()
        or DEFAULT_PRODUCTION_HOST
        or os.environ.get("VERCEL_URL", "").strip()
    )
    host = host.removeprefix("https://").removeprefix("http://")
    return host.split("/", 1)[0].strip()


def _mark_failed_if_still_queued(job_nonce, user_id, reason, release_reserved_slot=False):
    """Fail a stuck job only if a worker has not already claimed it."""
    nonce = urllib.parse.quote(job_nonce, safe="")
    uid = urllib.parse.quote(user_id, safe="")
    query = (
        "/rest/v1/analysis_jobs?job_nonce=eq." + nonce
        + "&user_id=eq." + uid
        + "&status=eq.queued"
    )
    try:
        updated = supabase_request(
            "PATCH",
            query,
            {
                "status": "failed",
                "error_message": (reason or "Analysis worker could not be started.")[:2000],
            },
            timeout=15,
            extra_headers={"Prefer": "return=representation"},
        )
        # Release the reservation only when this function actually changed
        # the job from queued to failed. If a worker already claimed it, its
        # status no longer matches and its own success/failure path owns the slot.
        if isinstance(updated, list) and updated:
            # This quota implementation does not reserve the legacy RPC slot.
            # The analysis history is the usage ledger, so no slot release is needed here.
            return True
    except Exception:
        pass
    return False


def wake_analysis_worker(job_nonce, user_id, release_reserved_slot=False):
    """Actively wake the existing worker after queueing the job.

    Supabase may also invoke the worker through a database webhook. The
    worker's claim_analysis_job RPC ensures concurrent wake-ups cannot process
    the same queued row twice. The short client timeout keeps submission from
    waiting for Gemini; the worker continues its own request and the app polls
    analysis_status for the final result.
    """
    host = _production_host()
    if not host:
        _mark_failed_if_still_queued(
            job_nonce, user_id, "Could not resolve the analysis worker host.", release_reserved_slot
        )
        return

    url = "https://" + host + "/api/analysis_worker"
    payload = json.dumps({"record": {"job_nonce": job_nonce}}).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    worker_secret = os.environ.get("ANALYSIS_WORKER_SECRET", "").strip()
    if not worker_secret:
        _mark_failed_if_still_queued(
            job_nonce,
            user_id,
            "ANALYSIS_WORKER_SECRET is missing from the analysis submission function's Vercel environment. Configure it for the deployment environment and redeploy.",
            release_reserved_slot,
        )
        return
    headers["x-analysis-worker-secret"] = worker_secret

    request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(
            request, timeout=WORKER_WAKE_TIMEOUT_SECONDS
        ) as response:
            raw = response.read().decode("utf-8", errors="replace")
        try:
            outcome = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            outcome = {}

        # On "ignored", another worker may already have claimed it. Only mark
        # it failed if the database row is still queued after this response.
        if isinstance(outcome, dict) and str(outcome.get("status", "")).lower() == "ignored":
            _mark_failed_if_still_queued(
                job_nonce,
                user_id,
                "The analysis worker could not claim this job. Check the Supabase claim_analysis_job function.",
                release_reserved_slot,
            )
        # Worker failures are saved to the job row by analysis_worker.py; the
        # Android client reads that specific error from analysis_status.
        return

    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            error_payload = json.loads(detail) if detail else {}
        except json.JSONDecodeError:
            error_payload = {}
        worker_error = str(error_payload.get("error", "")) if isinstance(error_payload, dict) else ""

        if exc.code == 401 and worker_error in {"invalid_worker_secret", "Unauthorized"}:
            reason = (
                "The worker code rejected the internal secret. The analysis submission and worker functions are running with different or stale ANALYSIS_WORKER_SECRET configuration. "
                "Ensure the variable has the same value for the active Vercel environment, then redeploy the latest commit so both functions refresh their environment."
            )
        elif exc.code in {401, 403}:
            reason = (
                "Vercel returned HTTP {} before the worker's JSON authentication response. This is likely deployment protection or a protected deployment URL, not a confirmed worker-secret mismatch. "
                "The worker wake now prefers VERCEL_PROJECT_PRODUCTION_URL/the stable production alias; redeploy this file and retry. Response: {}"
            ).format(exc.code, detail[:300])
        elif exc.code == 503 and worker_error == "worker_secret_not_configured":
            reason = "ANALYSIS_WORKER_SECRET is missing in the worker function's Vercel environment. Configure it for this environment and redeploy."
        elif exc.code == 404:
            reason = "The deployed /api/analysis_worker endpoint was not found. Deploy api/analysis_worker.py from the same commit as api/analysis_submit.py."
        else:
            reason = "The analysis worker returned HTTP {}: {}".format(exc.code, detail[:500])
        _mark_failed_if_still_queued(job_nonce, user_id, reason, release_reserved_slot)

    except (urllib.error.URLError, TimeoutError) as exc:
        message = str(exc).lower()
        if "timed out" in message or "timeout" in message:
            # The internal worker request was sent but exceeded our wait limit.
            # Its separate Vercel invocation may still complete; let the app
            # poll status rather than cancelling work that may be in progress.
            return
        _mark_failed_if_still_queued(
            job_nonce,
            user_id,
            "The analysis worker could not be reached: " + str(exc)[:500],
            release_reserved_slot,
        )

    except Exception as exc:
        _mark_failed_if_still_queued(
            job_nonce,
            user_id,
            "The analysis worker could not be started: " + str(exc)[:500],
            release_reserved_slot,
        )


def read_json(handler):
    try:
        content_length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid Content-Length.") from exc
    if content_length <= 0:
        raise ValueError("Request body is empty.")
    if content_length > MAX_REQUEST_BYTES:
        raise ValueError("Request body is too large.")
    raw = handler.rfile.read(content_length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON request.") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid request body.")
    return data


def authenticate_user(handler):
    token = extract_bearer_token(handler)
    user = verify_access_token(token)
    if not isinstance(user, dict):
        raise ValueError("Invalid authentication response.")
    return user


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def do_GET(self):
        json_response(self, 200, {"status": "analysis submit online"})

    def do_POST(self):
        reserved_slot = False
        user_id = ""
        job_nonce = ""
        try:
            user = authenticate_user(self)
            user_id = str(user.get("id", "")).strip()
            if not user_id:
                raise ValueError("Invalid authenticated user.")

            body = read_json(self)
            instrument = str(body.get("instrument", "")).strip().upper()
            trade_focus = str(body.get("trade_focus", "")).strip().upper()
            higher_image = body.get("higher_timeframe_image")
            lower_image = body.get("lower_timeframe_image")
            additional_timeframe_images = normalize_optional_images(
                body.get("additional_timeframe_images", {})
            )
            additional_timeframe_upload_ids = verify_optional_upload_ids(
                user_id, body.get("additional_timeframe_upload_ids", {})
            )
            if set(additional_timeframe_images).intersection(additional_timeframe_upload_ids):
                raise ValueError("Each optional timeframe must be submitted only once.")

            # Use the project's existing validators and supported instrument list.
            validate_instrument(instrument)
            validate_focus(trade_focus)

            # Reconcile old/manual MT5 activity before the first new recommendation
            # for this instrument. This check is before quota accounting, so blocked
            # submissions do not consume an analysis allowance.
            plan_context = load_chart_plan_context(user_id, instrument, trade_focus)
            plan_status = str(plan_context.get("status", "UNINITIALIZED")).upper()
            if plan_status == "UNINITIALIZED":
                json_response(self, 409, {
                    "error": "Before analysing this instrument, check MT5 for older LM Analyzer pending orders or open positions, then confirm that MT5 is clear in the trade-tracking card above.",
                    "reason": "chart_setup_reconciliation_required",
                    "instrument": instrument,
                })
                return
            if plan_status == "CANCEL_REQUIRED":
                json_response(self, 409, {
                    "error": "The previous setup expired. Check MT5, cancel any old pending order and verify no position remains, then confirm it in the trade-tracking card before requesting another analysis.",
                    "reason": "chart_setup_cancel_confirmation_required",
                    "instrument": instrument,
                })
                return
            if plan_status in {"STOP_ZONE_TRADED_UNVERIFIED", "TARGET_ZONE_REACHED_UNVERIFIED"}:
                json_response(self, 409, {
                    "error": "The chart traded through an exit level. Check MT5 and confirm that no pending order or open position remains in the trade-tracking card before starting another analysis.",
                    "reason": "chart_setup_exit_confirmation_required",
                    "instrument": instrument,
                })
                return
            if plan_status == "COOLDOWN":
                cooldown = str(plan_context.get("cooldown_until") or "")
                json_response(self, 429, {
                    "error": "A short safety cooldown is active after the previous stop-level event. Verify MT5 is clear and wait until the cooldown expires before analysing this instrument again.",
                    "reason": "chart_setup_cooldown",
                    "cooldown_until": cooldown,
                    "instrument": instrument,
                })
                return

            validate_image_data_url(higher_image, "higher_timeframe_image")
            validate_image_data_url(lower_image, "lower_timeframe_image")

            # Confirm job-token signing is configured before reserving a slot
            # or inserting a row, so a missing secret cannot strand a queued job.
            get_job_secret()

            owner = is_owner_user(user)
            quota = create_queued_job(
                user_id=user_id,
                instrument=instrument,
                trade_focus=trade_focus,
                higher_timeframe_image=higher_image,
                lower_timeframe_image=lower_image,
                additional_timeframe_images=additional_timeframe_images,
                additional_timeframe_upload_ids=additional_timeframe_upload_ids,
                is_owner=owner,
            )

            if not quota.get("accepted"):
                reason = str(quota.get("reason") or "submission_rejected")
                if reason in {"subscription_expired", "trial_expired"}:
                    message = "Your 72-hour LM Analyzer trial or subscription has expired. View plans to unlock chart analysis."
                    status_code = 403
                elif reason == "unsupported_plan":
                    message = "This subscription plan does not include analysis access. Please contact LM Analyzer support."
                    status_code = 403
                elif reason == "analysis_already_running":
                    message = "An analysis is already running on your account. Wait for it to finish before starting another. This request was not queued or counted."
                    status_code = 409
                elif reason == "service_at_capacity":
                    message = "LM Analyzer is processing the maximum number of analyses right now. Your request was not queued or counted. Please retry in about a minute."
                    status_code = 429
                elif reason == "daily_limit":
                    message = "Your daily analysis limit has been reached. Try again after midnight Uganda time."
                    status_code = 429
                else:
                    message = "This analysis request could not be accepted. Please try again shortly."
                    status_code = 429

                json_response(self, status_code, {
                    "error": message,
                    "reason": reason,
                    "quota_type": quota.get("quota_type", "blocked"),
                    "daily_limit": quota.get("limit") or quota.get("daily_limit"),
                    "lifetime_limit": None,
                    "premium_access": reason not in {"subscription_expired", "trial_expired", "unsupported_plan"},
                    "used": quota.get("used", 0),
                    "remaining": quota.get("remaining", 0),
                    "is_owner": owner,
                    "retry_after_seconds": 60 if reason == "service_at_capacity" else None,
                })
                return

            job_nonce = str(quota.get("job_nonce") or "").strip()
            if not job_nonce:
                raise RuntimeError("The analysis queue accepted a job without returning its job reference.")
            job_token = create_job_token(job_nonce, instrument, trade_focus, user_id)

            # Explicitly wake the worker as well as supporting a Supabase
            # Database Webhook. The database RPC has already reserved capacity
            # and the applicable quota atomically before this worker is started.
            wake_analysis_worker(job_nonce, user_id, False)

            if not owner and quota.get("used") is not None:
                _sync_legacy_profile_count(user_id, int(quota.get("used", 0)))

            json_response(self, 202, {
                "status": "queued",
                "job_id": job_token,
                "job_nonce": job_nonce,
                "poll_after_seconds": 2,
                "is_owner": owner,
                "daily_limit": quota.get("daily_limit") if quota.get("quota_type") == "paid_daily" else None,
                "lifetime_limit": None,
                "quota_type": quota.get("quota_type", "blocked"),
                "used": quota.get("used"),
                "remaining": quota.get("remaining"),
            })

        except ValueError as exc:
            if job_nonce and user_id:
                _mark_failed_if_still_queued(
                    job_nonce, user_id, "Analysis submission failed: " + str(exc), False
                )
            json_response(self, 400, {"error": str(exc)})

        except RuntimeError as exc:
            if job_nonce and user_id:
                _mark_failed_if_still_queued(
                    job_nonce, user_id, "Analysis submission failed: " + str(exc), False
                )
            message = str(exc)
            lowered = message.lower()
            status = 429 if any(word in lowered for word in ("limit", "daily", "analyses")) else 500
            json_response(self, status, {"error": message})

        except Exception as exc:
            if job_nonce and user_id:
                _mark_failed_if_still_queued(
                    job_nonce, user_id, "Analysis submission failed: " + str(exc), False
                )
            json_response(self, 500, {"error": "Analysis submission failed: " + str(exc)})

    def log_message(self, format, *args):
        # Leave platform logs concise; do not log submitted chart images or tokens.
        return
