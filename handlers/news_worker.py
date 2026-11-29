"""Scheduled high-impact news assessment worker. One queued instrument per invocation."""
import hashlib
import hmac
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
from api.user_security import get_supabase_service_key, get_supabase_url
from handlers.news import fetch as fetch_calendar
from handlers.news_signal import (
    RELATED, TZ, parse_event_dt, validate_candles, ai_assess, trade_levels, fmt
)
from handlers.geopolitical_context import get_geopolitical_context
from handlers.market_candles import _candles
from service_cache import claim_provider_credits

LOCAL = ZoneInfo("Africa/Kampala")
PRE_MINUTES = 5
POST_MINUTES = 5
POST_WINDOW_HOURS = 4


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
    raw = "|".join(str(event.get(k, "")) for k in ("currency", "title", "date", "time"))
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
            if now <= event_dt:
                jobs.append({
                    "event_key": key, "event_data": event, "instrument": symbol,
                    "stage": "PRE_NEWS", "due_at": pre_due.isoformat(),
                    "expires_at": event_dt.isoformat(),
                })
            if now <= event_dt + timedelta(hours=POST_WINDOW_HOURS):
                jobs.append({
                    "event_key": key, "event_data": event, "instrument": symbol,
                    "stage": "POST_NEWS", "due_at": post_due.isoformat(),
                    "expires_at": (event_dt + timedelta(hours=POST_WINDOW_HOURS)).isoformat(),
                })
    if jobs:
        conflict_query = urllib.parse.urlencode({
            "on_conflict": "event_key,instrument,stage",
        })
        _request("POST", "/rest/v1/lm_news_signal_jobs?" + conflict_query,
                 jobs, prefer="resolution=ignore-duplicates,return=minimal")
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
    return list(dict.fromkeys(str(x.get("user_id", "")).strip()
                              for x in (rows or []) if x.get("user_id")))



def _find_pre_news_setup(event_key, instrument):
    """Load the one original pre-release setup; never manufacture a replacement."""
    query = urllib.parse.urlencode({
        "select": "id,result,status,updated_at",
        "event_key": "eq." + str(event_key),
        "instrument": "eq." + str(instrument),
        "stage": "eq.PRE_NEWS",
        "status": "eq.completed",
        "order": "updated_at.desc",
        "limit": "1",
    })
    rows = _request("GET", "/rest/v1/lm_news_signal_jobs?" + query)
    if not isinstance(rows, list) or not rows:
        return None
    result = rows[0].get("result")
    if not isinstance(result, dict):
        return None
    if result.get("signal") not in ("BUY", "SELL"):
        return None
    if not all(result.get(k) for k in ("entry", "stop_loss", "take_profit_1", "take_profit_2")):
        return None
    return result


def evaluate_original_setup(original, post_assessment):
    """Post-release analysis may confirm/invalidate only the saved original setup."""
    original_signal = str(original.get("signal", "")).upper()
    assessed_signal = str(post_assessment.get("signal", "WAIT")).upper()
    qualified = bool(post_assessment.get("setup_qualified"))
    severe = bool(post_assessment.get("severe_conflict"))
    if severe or (qualified and assessed_signal in ("BUY", "SELL") and assessed_signal != original_signal):
        status = "INVALIDATED"
        explanation = (
            post_assessment.get("severe_conflict_reason")
            or "Post-release evidence now materially supports the opposite direction."
        )
    elif qualified and assessed_signal == original_signal:
        status = "CONFIRMED"
        explanation = "Post-release price structure and independent evidence support the original pre-news direction."
    else:
        status = "PENDING"
        explanation = "Post-release evidence is not strong enough to confirm or invalidate the original setup yet."
    return {
        "signal": original_signal,
        "original_signal": original_signal,
        "setup_status": status,
        "confirmation_status": status,
        "order_type": "NONE",
        "entry": str(original.get("entry", "")),
        "stop_loss": str(original.get("stop_loss", "")),
        "take_profit_1": str(original.get("take_profit_1", "")),
        "take_profit_2": str(original.get("take_profit_2", "")),
        "confidence": int(original.get("confidence", 0) or 0),
        "confirmation_explanation": str(explanation)[:320],
        "post_news_assessment": {
            "signal": assessed_signal,
            "confidence": int(post_assessment.get("confidence", 0) or 0),
            "setup_qualified": qualified,
            "confirmed_factors": post_assessment.get("confirmed_factors", []),
            "conflicting_factors": post_assessment.get("conflicting_factors", []),
            "severe_conflict": severe,
            "reasons": post_assessment.get("reasons", []),
            "trend_structure": post_assessment.get("trend_structure", ""),
        },
    }



def _assess(job):
    event = job.get("event_data") or {}
    symbol = str(job.get("instrument", "")).upper()
    stage = str(job.get("stage", ""))
    if symbol not in _instruments(event.get("currency")):
        raise ValueError("Instrument is not related to the event currency.")
    api_key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
    if claim_provider_credits(1, credit_limit=8, window_seconds=60) < 1:
        raise RuntimeError("The shared market-data credit allowance is temporarily used. Retry next cycle.")
    candles = _candles(symbol, "1min", api_key)
    rows, age = validate_candles(
        candles.get("candles"), candles.get("updated_at"), False
    )
    geopolitical_context = get_geopolitical_context(event.get("currency"))
    assessment = ai_assess(event, symbol, stage, rows, geopolitical_context)
    result = {
        "event_key": job.get("event_key"), "instrument": symbol,
        "event_title": event.get("title", ""),
        "event_currency": event.get("currency", ""),
        "stage": stage, **assessment,
        "current_price": fmt(rows[-1]["close"]),
        "market_data_age_seconds": age,
        "setup_status": "NO_SETUP", "order_type": "NONE",
        "entry": "", "stop_loss": "", "take_profit_1": "", "take_profit_2": "",
        "warning": "News-related market analysis is uncertain. This is not a guaranteed prediction or financial advice.",
    }
    if stage == "POST_NEWS":
        original = _find_pre_news_setup(job.get("event_key"), symbol)
        if original is None:
            result.update({
                "signal": "WAIT",
                "setup_status": "NO_ORIGINAL_SETUP",
                "confirmation_status": "NO_ORIGINAL_SETUP",
                "order_type": "NONE",
                "warning": "No completed pre-news BUY/SELL setup exists for this event and instrument. No new post-news trade signal will be created.",
            })
            return result
        confirmation = evaluate_original_setup(original, assessment)
        result.update(confirmation)
        result["warning"] = "Post-news confirmation only. The original pre-news levels are preserved; place or manage trades manually in MT5."
        return result

    if not assessment.get("setup_qualified", False):
        result["signal"] = "WAIT"
        result["setup_status"] = "NO_SETUP"
        result["order_type"] = "NONE"
        return result

    levels = trade_levels(rows, assessment["signal"])
    if not levels:
        result["signal"] = "WAIT"
        result["confidence"] = min(result["confidence"], 50)
        result["reasons"].append("A safe structural entry and stop-loss could not be calculated.")
        return result

    reached = levels.pop("entry_reached")
    late = levels.pop("late_entry")
    result.update(levels)
    if stage == "PRE_NEWS":
        result["setup_status"] = "PRE_NEWS_POTENTIAL_" + assessment["signal"]
        # Entry is placed beyond the recent swing boundary, so the matching
        # pending-order family is a stop order. This is a suggestion only;
        # LM Analyzer never submits it to the user's broker.
        result["order_type"] = "BUY_STOP" if assessment["signal"] == "BUY" else "SELL_STOP"
        result["warning"] = "Pre-news setup for manual placement in MT5. Suggested pending order only; no broker order is submitted."
    elif late:
        result["setup_status"] = "LATE_ENTRY"
        result["signal"] = "WAIT"
        result["warning"] = "The entry has moved too far or TP1 has been reached. Do not chase price."
    else:
        result["setup_status"] = "READY" if reached else "WAITING"
        result["order_type"] = "MARKET" if reached else "WAIT"
        if reached:
            result["headline"] = symbol + " " + assessment["signal"] + " NOW"
        else:
            result["warning"] = "Entry has not been reached. Wait for price to reach the stated entry; do not chase."
    return result


def _process_one():
    job = _claim_job()
    if not job:
        return {"processed": False, "reason": "queue_empty"}
    now = datetime.now(timezone.utc)
    event = job.get("event_data") or {}
    expires = datetime.fromisoformat(str(job["expires_at"]).replace("Z", "+00:00"))
    if expires <= now:
        _patch_job(job["id"], {"status": "skipped", "error": "Assessment window expired.",
                               "updated_at": now.isoformat()})
        return {"processed": True, "status": "skipped"}
    try:
        result = _assess(job)
        patch = {"status": "completed", "result": result, "error": None,
                 "updated_at": datetime.now(timezone.utc).isoformat()}
        stage = str(job.get("stage", ""))
        complete_levels = bool(
            result.get("entry") and result.get("stop_loss")
            and result.get("take_profit_1") and result.get("take_profit_2")
        )
        pre_news_potential = (
            stage == "PRE_NEWS"
            and str(result.get("setup_status", "")).startswith("PRE_NEWS_POTENTIAL_")
            and result.get("signal") in ("BUY", "SELL")
            and complete_levels
        )
        post_news_confirmed = (
            stage == "POST_NEWS"
            and result.get("confirmation_status") in ("CONFIRMED", "INVALIDATED")
            and result.get("original_signal") in ("BUY", "SELL")
            and complete_levels
        )
        # Notify only when the model and risk checks produced a complete signal.
        # PRE_NEWS alerts are explicitly conditional; POST_NEWS alerts require READY.
        should_notify = (
            (pre_news_potential or post_news_confirmed)
            and not bool(job.get("notification_sent"))
        )
        _patch_job(job["id"], patch)
        if should_notify:
            is_pre = stage == "PRE_NEWS"
            instrument = str(result["instrument"])
            signal = str(result["signal"])
            confirmation_status = str(result.get("confirmation_status", ""))
            title = (
                instrument + " PRE-NEWS " + signal
                if is_pre else
                instrument + " ORIGINAL SETUP " + confirmation_status
            )
            body = (
                "Pre-news setup published for manual MT5 execution. "
                if is_pre else
                "Post-news review of the original pre-news setup: " + confirmation_status + ". No replacement signal was created. "
            )
            body += (
                "Entry " + result["entry"]
                + " | SL " + result["stop_loss"] + " | TP1 " + result["take_profit_1"]
                + " | TP2 " + result["take_profit_2"]
            )
            geo = result.get("geopolitical_intelligence") or {}
            if geo.get("used_as_confirmation") and geo.get("summary"):
                body += " | Geo context: " + str(geo["summary"])[:110]
            user_ids = _active_subscriber_ids()
            push_result = notify_user_ids(
                user_ids,
                title=title,
                body=body,
                data={"type": "high_impact_news_signal", "event_key": str(job["event_key"]),
                      "job_id": str(job["id"]), "instrument": instrument,
                      "stage": stage, "confirmation_status": str(result.get("confirmation_status", "")),
                      "original_signal": str(result.get("original_signal", "")),
                      "event_title": str(event.get("title", "")),
                      "event_currency": str(event.get("currency", "")),
                      "event_date": str(event.get("date", "")),
                      "event_time": str(event.get("time", "")),
                      "signal": signal, "entry": str(result.get("entry", "")),
                      "stop_loss": str(result.get("stop_loss", "")),
                      "take_profit_1": str(result.get("take_profit_1", "")),
                      "take_profit_2": str(result.get("take_profit_2", "")),
                      "geopolitical_used_as_confirmation": bool((result.get("geopolitical_intelligence") or {}).get("used_as_confirmation")),
                      "geopolitical_direction": str((result.get("geopolitical_intelligence") or {}).get("instrument_direction", "NEUTRAL"))},
            ) if user_ids else {"sent": 0, "failed": 0}
            _patch_job(job["id"], {
                "notification_sent": int(push_result.get("sent", 0)) > 0,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
        return {"processed": True, "status": "completed",
                "notification_eligible": should_notify}
    except Exception as exc:
        attempts = int(job.get("attempt_count") or 1)
        status = "pending" if attempts < 3 else "failed"
        _patch_job(job["id"], {"status": status, "error": str(exc)[:240],
                               "updated_at": datetime.now(timezone.utc).isoformat(),
                               "locked_at": None})
        return {"processed": True, "status": status, "error": str(exc)[:160]}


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
            processed = _process_one()
            json_response(self, 200, {"ok": True, "queued_candidates": queued, **processed})
        except Exception as exc:
            print("news_worker error:", str(exc)[:240])
            json_response(self, 503, {"error": "News worker could not complete this cycle."})

    def log_message(self, *_args):
        return
