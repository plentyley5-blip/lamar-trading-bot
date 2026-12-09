"""Scheduled high-impact news assessment worker."""
import hashlib
import hmac
from concurrent.futures import ThreadPoolExecutor
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from zoneinfo import ZoneInfo

from analysis_common import json_response
from api.lm_push import notify_user_ids
from api.user_security import get_supabase_service_key, get_supabase_url, get_owner_email
from handlers.news import fetch as fetch_calendar
from handlers.news_signal import (
    RELATED, TZ, parse_event_dt, verify_event, validate_candles,
    ai_assess, assess_news_lifecycle, _event_key as setup_event_key
)
from handlers.geopolitical_context import get_geopolitical_context
from handlers.market_candles import _candles
from service_cache import claim_provider_credits

LOCAL = ZoneInfo("Africa/Kampala")
PRE_MINUTES = 60
POST_MINUTES = 15
POST_WINDOW_HOURS = 1
# Supabase Cron invokes this worker every 10 seconds. Keep one instrument per
# invocation to protect the Vercel execution window and provider-credit budget.
MAX_JOBS_PER_RUN = 1


def _base():
    return get_supabase_url().rstrip("/")


def _headers():
    key = get_supabase_service_key()
    return {"apikey": key, "Authorization": "Bearer " + key,
            "Accept": "application/json", "Content-Type": "application/json"}


def _request(method, path, payload=None, prefer=None):
    headers = _headers()
    if prefer:
        headers["Prefer"] = prefer
    data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    req = urllib.request.Request(_base() + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=12) as response:
        raw = response.read().decode("utf-8", "replace")
        return json.loads(raw) if raw else None


def _event_key(event):
    raw = "LM_NEWS_LIFECYCLE_V2|" + "|".join(
        str(event.get(k, "")) for k in ("currency", "title", "date", "time")
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _instruments(currency):
    return sorted(RELATED.get(str(currency).upper(), set()))


def _enqueue_upcoming_events():
    events = fetch_calendar()
    now = datetime.now(LOCAL)
    jobs = []
    for event in events:
        currency = str(event.get("currency", "")).upper()
        if currency not in RELATED:
            continue
        event_dt = parse_event_dt(event)
        if event_dt < now - timedelta(hours=POST_WINDOW_HOURS):
            continue
        key = _event_key(event)
        for symbol in _instruments(currency):
            pre_due = event_dt - timedelta(minutes=PRE_MINUTES)
            post_due = event_dt + timedelta(minutes=POST_MINUTES)
            # PRE_NEWS setups are created only after an authenticated user
            # selects this exact event/instrument inside the final 60-minute window.
            # Do not pre-generate or push plans for every related instrument.
            if now <= event_dt + timedelta(minutes=20):
                jobs.append({
                    "event_key": key, "event_data": event, "instrument": symbol,
                    "stage": "POST_NEWS", "due_at": post_due.isoformat(),
                    "expires_at": (event_dt + timedelta(minutes=20)).isoformat(),
                })
    if jobs:
        conflict_query = urllib.parse.urlencode({
            "on_conflict": "event_key,instrument,stage",
        })
        # New jobs only. Merging the calendar payload every poll overwrote
        # retry due_at/status and repeatedly pulled the same waiting job to
        # the front of the queue, starving later instruments.
        _request("POST", "/rest/v1/lm_news_signal_jobs?" + conflict_query,
                 jobs, prefer="resolution=ignore-duplicates,return=minimal")

        # Refresh only POST event data when the calendar publisher has supplied
        # a real actual value. Preserve queue state, retry due_at and attempts.
        actual_events = {}
        for candidate in jobs:
            event = candidate.get("event_data") or {}
            actual = str(event.get("actual", "")).strip()
            if candidate.get("stage") == "POST_NEWS" and actual:
                actual_events[candidate["event_key"]] = event
        for event_key, event in actual_events.items():
            lookup = urllib.parse.urlencode({
                "select": "id,status",
                "event_key": "eq." + event_key,
                "stage": "eq.POST_NEWS",
                "status": "in.(pending,processing)",
            })
            existing = _request("GET", "/rest/v1/lm_news_signal_jobs?" + lookup)
            for row in existing or []:
                _patch_job(row["id"], {"event_data": event, "updated_at": now.astimezone(timezone.utc).isoformat()})
    return len(jobs)


def _claim_job():
    result = _request("POST", "/rest/v1/rpc/claim_lm_news_signal_job", {})
    if isinstance(result, list):
        return result[0] if result else None
    return result if isinstance(result, dict) and result.get("id") else None


def _patch_job(job_id, payload):
    query = urllib.parse.urlencode({"id": "eq." + str(job_id)})
    _request("PATCH", "/rest/v1/lm_news_signal_jobs?" + query,
             payload, prefer="return=minimal")


def _active_subscriber_ids():
    query = urllib.parse.urlencode({
        "select": "user_id", "status": "eq.active",
        "expires_at": "gt." + datetime.now(timezone.utc).isoformat(),
        "limit": "1000",
    })
    rows = _request("GET", "/rest/v1/subscriptions?" + query)
    user_ids = [str(x.get("user_id", "")).strip()
                for x in (rows or []) if x.get("user_id")]

    # Owner access bypasses subscriptions in the interactive endpoint, so it
    # must also be included in the worker's push-recipient set.
    owner_email = get_owner_email()
    if owner_email:
        admin_query = urllib.parse.urlencode({"page": "1", "per_page": "1000"})
        users = _request("GET", "/auth/v1/admin/users?" + admin_query)
        for user in (users or {}).get("users", []) if isinstance(users, dict) else []:
            if str(user.get("email", "")).strip().lower() == owner_email:
                owner_id = str(user.get("id", "")).strip()
                if owner_id:
                    user_ids.append(owner_id)
                break
    return list(dict.fromkeys(user_ids))


def _assess(job):
    """Run one shared market/news assessment and persist the same setup lifecycle per subscriber."""
    raw_event = job.get("event_data") or {}
    # Rebuild the same-time macro release bundle from the already-cached calendar.
    # One assessment per instrument now covers NFP, wages and unemployment data
    # released together instead of queueing duplicate AI jobs for each headline.
    target_dt = parse_event_dt(raw_event)
    related_events = []
    for candidate in fetch_calendar():
        if not isinstance(candidate, dict):
            continue
        if str(candidate.get("currency", "")).upper() != str(raw_event.get("currency", "")).upper():
            continue
        if str(candidate.get("title", "")).strip().casefold() == str(raw_event.get("title", "")).strip().casefold():
            continue
        try:
            candidate_dt = parse_event_dt(candidate)
        except Exception:
            continue
        if candidate_dt != target_dt:
            continue
        related_events.append({
            key: str(candidate.get(key, "")).strip()
            for key in ("currency", "title", "date", "time", "actual", "forecast", "previous", "impact")
        })
    event = verify_event({**raw_event, "related_events": related_events[:8]})
    symbol = str(job.get("instrument", "")).upper()
    stage = str(job.get("stage", ""))
    if symbol not in _instruments(event.get("currency")):
        raise ValueError("Instrument is not related to the event currency.")
    if stage not in ("PRE_NEWS", "POST_NEWS"):
        raise ValueError("Invalid scheduled news stage.")

    selected_event_key = setup_event_key(event, parse_event_dt(event))
    setup_query = urllib.parse.urlencode({
        "select": "user_id", "event_key": "eq." + selected_event_key,
        "instrument": "eq." + symbol, "setup_status": "eq.STAGED", "limit": "1000",
    })
    saved_setups = _request("GET", "/rest/v1/lm_news_trade_setups?" + setup_query)
    selected_user_ids = {str(x.get("user_id", "")).strip() for x in (saved_setups or []) if x.get("user_id")}
    user_ids = [uid for uid in _active_subscriber_ids() if uid in selected_user_ids]
    if not user_ids:
        return {"results": [], "market_data_age_seconds": None, "reason": "no_user_selected_setup"}

    api_key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
    intervals = ("15min", "1h", "4h")
    for _ in intervals:
        if claim_provider_credits(1, credit_limit=8, window_seconds=60) < 1:
            raise RuntimeError("The shared market-data credit allowance is temporarily used. Retry next cycle.")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {interval: pool.submit(_candles, symbol, interval, api_key) for interval in intervals}
        raw_bundle = {interval: futures[interval].result() for interval in intervals}
    bundle = {}
    for interval in intervals:
        bundle[interval], interval_age = validate_candles(
            raw_bundle[interval].get("candles"), raw_bundle[interval].get("updated_at"), False, interval
        )
        if interval == "15min":
            age = interval_age
    rows = bundle["15min"]

    # One identical evidence review is shared across users for this exact
    # event/instrument/stage; each user still receives a separate immutable DB setup.
    geo = get_geopolitical_context(event.get("currency"))
    assessment = ai_assess(event, symbol, stage, rows, geo, {"1h": bundle["1h"], "4h": bundle["4h"]})
    results = []
    for user_id in user_ids:
        try:
            result = assess_news_lifecycle(
                {"id": user_id}, event, symbol, rows, age,
                precomputed_assessment=assessment,
                shared_geo=geo,
            )
            results.append({"user_id": user_id, "result": result})
        except Exception as exc:
            results.append({
                "user_id": user_id,
                "error": str(exc)[:180],
            })
    return {
        "event_key": job.get("event_key"),
        "instrument": symbol,
        "event_title": event.get("title", ""),
        "event_currency": event.get("currency", ""),
        "stage": stage,
        "market_data_age_seconds": age,
        "results": results,
    }


def _notify_lifecycle(job, assessed):
    stage = str((job.get("stage") or "")).upper()
    groups = {}
    for item in assessed.get("results", []):
        result = item.get("result") if isinstance(item, dict) else None
        if not isinstance(result, dict):
            continue
        status = str(result.get("setup_status", ""))
        signal = str(result.get("signal", ""))
        if stage == "PRE_NEWS" and status == "STAGED" and signal in ("BUY", "SELL"):
            kind = "PRE_NEWS_STAGED"
        elif stage == "POST_NEWS" and status == "CONFIRMED":
            kind = "POST_NEWS_CONFIRMED"
        elif stage == "POST_NEWS" and status == "INVALIDATED":
            kind = "POST_NEWS_INVALIDATED"
        else:
            continue
        key = (
            kind, signal, str(result.get("order_type", "")),
            str(result.get("entry", "")), str(result.get("stop_loss", "")),
            str(result.get("take_profit_1", "")), str(result.get("take_profit_2", "")),
            str(result.get("setup_id", "")),
        )
        groups.setdefault(key, {"user_ids": [], "result": result})
        groups[key]["user_ids"].append(str(item.get("user_id", "")))

    sent = 0
    for key, group in groups.items():
        kind, signal, order_type, entry, stop, tp1, tp2, setup_id = key
        result = group["result"]
        instrument = str(result.get("instrument", job.get("instrument", "")))
        if kind == "PRE_NEWS_STAGED":
            title = "{} PRE-NEWS {} · {}".format(instrument, signal, order_type.replace("_", " "))
            body = (
                "PRE-NEWS CONDITIONAL LIMIT PLAN — not a guaranteed fill or outcome. Recheck live quote, spread and risk before placement. "
                "Then recheck live broker price, spread and risk manually. Entry {} | SL {} | TP1 {} | TP2 {}"
            ).format(entry, stop, tp1, tp2)
        elif kind == "POST_NEWS_CONFIRMED":
            title = "{} {} · NEWS CONFIRMED".format(instrument, signal)
            body = (
                "Post-news evidence confirmed the original pre-news direction. Keep managing the original setup manually in MT5; "
                "LM Analyzer does not execute trades. Entry {} | SL {} | TP1 {} | TP2 {}"
            ).format(entry, stop, tp1, tp2)
        else:
            title = "{} PRE-NEWS SETUP INVALIDATED".format(instrument)
            body = "The post-news reaction contradicted the original setup. Cancel any pending order you placed manually. No reverse trade has been created."
        geo = result.get("geopolitical_intelligence") or {}
        if geo.get("used_as_confirmation") and geo.get("summary"):
            body += " | Geo context: " + str(geo["summary"])[:110]
        user_ids = list(dict.fromkeys(x for x in group["user_ids"] if x))
        push = notify_user_ids(
            user_ids,
            title=title,
            body=body,
            data={
                "type": "high_impact_news_signal",
                "event_key": str(job.get("event_key", "")),
                "job_id": str(job.get("id", "")),
                "setup_id": setup_id,
                "instrument": instrument,
                "stage": "PRE_NEWS" if kind == "PRE_NEWS_STAGED" else "POST_NEWS",
                "event_title": str(result.get("event_title", job.get("event_data", {}).get("title", ""))),
                "event_currency": str(result.get("event_currency", job.get("event_data", {}).get("currency", ""))),
                "event_date": str(job.get("event_data", {}).get("date", "")),
                "event_time": str(job.get("event_data", {}).get("time", "")),
                "signal": signal,
                "setup_status": str(result.get("setup_status", "")),
                "manual_execution_only": True,
                "order_type": order_type,
                "entry": entry,
                "stop_loss": stop,
                "take_profit_1": tp1,
                "take_profit_2": tp2,
                "geopolitical_used_as_confirmation": bool(geo.get("used_as_confirmation")),
                "geopolitical_direction": str(geo.get("instrument_direction", "NEUTRAL")),
            },
        ) if user_ids else {"sent": 0, "failed": 0}
        sent += int(push.get("sent", 0) or 0)
    return sent


def _process_one():
    job = _claim_job()
    if not job:
        return {"processed": False, "reason": "queue_empty"}
    now = datetime.now(timezone.utc)
    try:
        expires = datetime.fromisoformat(str(job["expires_at"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        expires = now - timedelta(seconds=1)
    if expires <= now:
        _patch_job(job["id"], {
            "status": "skipped", "error": "Assessment window expired.",
            "updated_at": now.isoformat(), "locked_at": None,
        })
        return {"processed": True, "status": "skipped"}

    try:
        assessed = _assess(job)
        results = assessed.get("results", [])
        waiting_flags = []
        for item in results:
            result = item.get("result") if isinstance(item, dict) else None
            if not isinstance(result, dict):
                continue
            setup_state = str(result.get("setup_status", ""))
            validation = result.get("post_news_validation") if isinstance(result.get("post_news_validation"), dict) else {}
            validation_state = str(validation.get("status", ""))
            waiting_flags.append(
                setup_state in ("WAITING_FOR_T_MINUS_5", "WAITING_FOR_INITIAL_REACTION")
                or validation_state in ("WAITING_FOR_INITIAL_REACTION", "WAITING_FOR_ACTUAL_DATA", "NOT_CONFIRMED")
                or result.get("stage") == "PRE_NEWS_SCHEDULED"
            )
        waiting = bool(waiting_flags) and all(waiting_flags)
        if waiting and now < expires:
            retry_at = min(expires, now + timedelta(seconds=15))
            _patch_job(job["id"], {
                "status": "pending",
                "due_at": retry_at.isoformat(),
                "locked_at": None,
                "error": None,
                "result": assessed,
                "updated_at": now.isoformat(),
            })
            return {"processed": True, "status": "rescheduled", "next_attempt_at": retry_at.isoformat()}

        sent = _notify_lifecycle(job, assessed) if not bool(job.get("notification_sent")) else 0
        _patch_job(job["id"], {
            "status": "completed",
            "result": assessed,
            "error": None,
            "notification_sent": sent > 0 or bool(job.get("notification_sent")),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "locked_at": None,
        })
        return {
            "processed": True, "status": "completed",
            "users_assessed": len(results), "notifications_sent": sent,
        }
    except Exception as exc:
        attempts = int(job.get("attempt_count") or 1)
        error_text = str(exc)[:240]
        lowered = error_text.lower()
        retryable = any(marker in lowered for marker in (
            "credit allowance", "temporarily unavailable", "http 429",
            "http 503", "overloaded", "timed out", "timeout",
            "connection reset", "try again",
        ))
        retry_at = now + timedelta(seconds=30)
        can_retry = retryable and attempts < 8 and retry_at < expires
        status = "pending" if can_retry else "failed"
        patch = {
            "status": status,
            "error": error_text,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "locked_at": None,
        }
        if can_retry:
            patch["due_at"] = retry_at.isoformat()
        _patch_job(job["id"], patch)
        return {
            "processed": True,
            "status": status,
            "retry_at": retry_at.isoformat() if can_retry else None,
            "error": error_text[:160],
        }


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        json_response(self, 204, {})

    def do_POST(self):
        secret = os.environ.get("LM_NEWS_WORKER_SECRET", "").strip()
        timestamp = str(self.headers.get("X-LM-Timestamp", "")).strip()
        signature = str(self.headers.get("X-LM-Signature", "")).strip().lower()
        try:
            ts = int(timestamp)
        except (TypeError, ValueError):
            ts = 0
        expected = hmac.new(secret.encode(), timestamp.encode(), hashlib.sha256).hexdigest() if secret else ""
        if (not secret or not ts or abs(int(time.time()) - ts) > 180
                or not hmac.compare_digest(signature, expected)):
            json_response(self, 403, {"error": "Worker authentication failed."})
            return
        try:
            queued = _enqueue_upcoming_events()
            processed_jobs = []
            for _ in range(MAX_JOBS_PER_RUN):
                processed = _process_one()
                if not processed.get("processed"):
                    break
                processed_jobs.append(processed)
            json_response(self, 200, {
                "ok": True,
                "queued_candidates": queued,
                "processed_jobs": len(processed_jobs),
                "jobs": processed_jobs,
            })
        except Exception as exc:
            print("news_worker error:", str(exc)[:240])
            json_response(self, 503, {"error": "News worker could not complete this cycle."})

    def log_message(self, *_args):
        return
