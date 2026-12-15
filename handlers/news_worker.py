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
    RELATED, TZ, NEWS_MONITOR_BEFORE_HOURS, NEWS_MONITOR_AFTER_HOURS,
    parse_event_dt, verify_event, validate_candles,
    ai_assess, assess_news_lifecycle, get_news_candles, get_news_live_quote,
    reconcile_existing_news_lifecycle,
    _event_key as setup_event_key
)
from handlers.geopolitical_context import get_geopolitical_context

LOCAL = ZoneInfo("Africa/Kampala")
MONITOR_BEFORE_HOURS = NEWS_MONITOR_BEFORE_HOURS
MONITOR_AFTER_HOURS = NEWS_MONITOR_AFTER_HOURS
RESCAN_SECONDS = 5 * 60
# New structural evidence is based on completed 15-minute candles. Rechecking
# every 90 seconds only repeats the same M15 bar and wastes provider quota.
# The cron remains frequent so queued instruments are drained promptly.
MAX_JOBS_PER_RUN = 1
MAX_EVENT_REMINDERS_PER_RUN = 3
EVENT_REMINDER_RETRY_SECONDS = 5 * 60
EVENT_REMINDER_MAX_ATTEMPTS = 8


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


def _enqueue_upcoming_events(events=None):
    events = fetch_calendar() if events is None else events
    now = datetime.now(LOCAL)
    jobs = []
    event_updates = {}
    for event in events:
        currency = str(event.get("currency", "")).upper()
        if currency not in RELATED:
            continue
        if str(event.get("impact", "")).strip().lower() != "high":
            continue
        event_dt = parse_event_dt(event)
        # The same event cycle is scheduled from 12 hours before release until
        # 24 hours after. It is deliberately not limited to the release spike.
        if event_dt < now - timedelta(hours=MONITOR_AFTER_HOURS):
            continue
        if event_dt > now + timedelta(hours=MONITOR_BEFORE_HOURS):
            continue
        key = _event_key(event)
        expires_at = (event_dt + timedelta(hours=MONITOR_AFTER_HOURS)).astimezone(timezone.utc)
        if expires_at <= now.astimezone(timezone.utc):
            continue
        expires_iso = expires_at.isoformat()
        for symbol in _instruments(currency):
            jobs.append({
                "event_key": key,
                "event_data": event,
                "instrument": symbol,
                "stage": "CONTINUOUS",
                "due_at": now.astimezone(timezone.utc).isoformat(),
                "expires_at": expires_iso,
            })
        event_updates[key] = (event, expires_iso, expires_at)

    if jobs:
        conflict_query = urllib.parse.urlencode({
            "on_conflict": "event_key,instrument,stage",
        })
        _request(
            "POST",
            "/rest/v1/lm_news_signal_jobs?" + conflict_query,
            jobs,
            prefer="resolution=ignore-duplicates,return=minimal",
        )

    # Extend jobs created by the previous 3-hour monitor without resetting
    # active retry/lock state. A previously completed old-window job is
    # reactivated exactly once when its expiry is extended into the new window.
    for event_key, (event, expires_iso, expires_at) in event_updates.items():
        lookup = urllib.parse.urlencode({
            "select": "id,status,event_data,expires_at",
            "event_key": "eq." + event_key,
            "stage": "eq.CONTINUOUS",
            "status": "in.(pending,processing,completed,failed)",
        })
        existing = _request("GET", "/rest/v1/lm_news_signal_jobs?" + lookup)
        for row in existing or []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            patch = {}
            if row.get("event_data") != event:
                patch["event_data"] = event
            try:
                old_expiry = datetime.fromisoformat(
                    str(row.get("expires_at", "")).replace("Z", "+00:00")
                )
                if old_expiry.tzinfo is None:
                    old_expiry = old_expiry.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                old_expiry = datetime.min.replace(tzinfo=timezone.utc)
            if old_expiry < expires_at:
                patch["expires_at"] = expires_iso
                if str(row.get("status", "")).lower() == "completed":
                    patch.update({
                        "status": "pending",
                        "due_at": now.astimezone(timezone.utc).isoformat(),
                        "attempt_count": 0,
                        "error": None,
                        "locked_at": None,
                    })
            if patch:
                patch["updated_at"] = now.astimezone(timezone.utc).isoformat()
                _patch_job(row["id"], patch)
    return len(jobs)


def _enqueue_upcoming_event_reminders(events=None):
    """Queue one-hour and fifteen-minute reminders once per high-impact event."""
    events = fetch_calendar() if events is None else events
    now = datetime.now(timezone.utc)
    jobs = []
    for raw_event in events:
        if not isinstance(raw_event, dict):
            continue
        try:
            event = verify_event(raw_event)
            if str(event.get("impact", "")).strip().lower() != "high":
                continue
            currency = str(event.get("currency", "")).upper()
            if currency not in RELATED:
                continue
            event_at = parse_event_dt(event).astimezone(timezone.utc)
        except Exception:
            continue

        remaining = event_at - now
        if remaining <= timedelta(0) or remaining > timedelta(hours=MONITOR_BEFORE_HOURS):
            continue

        event_key = _event_key(event)
        for reminder_type, offset in (
            ("ONE_HOUR", timedelta(hours=1)),
            ("FIFTEEN_MINUTES", timedelta(minutes=15)),
        ):
            scheduled_at = event_at - offset
            if scheduled_at <= now:
                # Catch a missed 15-minute reminder when the calendar feed first
                # exposes the event late, but never send a stale one-hour alert.
                if reminder_type == "FIFTEEN_MINUTES" and remaining <= offset:
                    scheduled_at = now
                else:
                    continue
            jobs.append({
                "event_key": event_key,
                "reminder_type": reminder_type,
                "event_data": event,
                "scheduled_at": scheduled_at.isoformat(),
            })

    if jobs:
        conflict_query = urllib.parse.urlencode({
            "on_conflict": "event_key,reminder_type",
        })
        _request(
            "POST",
            "/rest/v1/lm_news_event_notifications?" + conflict_query,
            jobs,
            prefer="resolution=ignore-duplicates,return=minimal",
        )
    return len(jobs)


def _claim_event_reminder():
    result = _request("POST", "/rest/v1/rpc/claim_lm_news_event_notification", {})
    if isinstance(result, list):
        return result[0] if result else None
    return result if isinstance(result, dict) and result.get("id") else None


def _patch_event_reminder(reminder_id, payload):
    query = urllib.parse.urlencode({"id": "eq." + str(reminder_id)})
    _request(
        "PATCH",
        "/rest/v1/lm_news_event_notifications?" + query,
        payload,
        prefer="return=minimal",
    )


def _process_one_event_reminder():
    reminder = _claim_event_reminder()
    if not reminder:
        return {"processed": False, "reason": "reminder_queue_empty"}

    now = datetime.now(timezone.utc)
    reminder_id = reminder.get("id")
    attempts = int(reminder.get("attempt_count") or 1)
    try:
        event = verify_event(reminder.get("event_data") or {})
        event_at = parse_event_dt(event).astimezone(timezone.utc)
    except Exception as exc:
        _patch_event_reminder(reminder_id, {
            "status": "failed",
            "error": "Invalid calendar event: " + type(exc).__name__,
            "locked_at": None,
            "updated_at": now.isoformat(),
        })
        return {"processed": True, "status": "failed", "reason": "invalid_event"}

    if event_at <= now:
        _patch_event_reminder(reminder_id, {
            "status": "skipped",
            "error": "The calendar event release time has passed.",
            "locked_at": None,
            "updated_at": now.isoformat(),
        })
        return {"processed": True, "status": "skipped", "reason": "event_already_released"}

    user_ids = _active_subscriber_ids()
    event_local = event_at.astimezone(LOCAL)
    minutes_left = max(1, int((event_at - now).total_seconds() / 60 + 0.999))
    event_label = "{} {}".format(
        str(event.get("currency", "")).upper(),
        str(event.get("title", "High-impact economic news")).strip(),
    )
    display_time = event_local.strftime("%a %d %b, %I:%M %p EAT")
    reminder_type = str(reminder.get("reminder_type", "")).upper()
    if reminder_type == "ONE_HOUR":
        title = "HIGH IMPACT NEWS · UPCOMING"
    else:
        title = "HIGH IMPACT NEWS · RELEASE IN ABOUT {} MIN".format(minutes_left)
    body = (
        "{} is scheduled for {} (about {} minutes from now). "
        "Open LM Analyzer > High Impact News to review related instruments."
    ).format(event_label, display_time, minutes_left)

    try:
        push = notify_user_ids(
            user_ids,
            title=title,
            body=body,
            data={
                "type": "high_impact_news_event_reminder",
                "event_key": str(reminder.get("event_key", "")),
                "event_title": str(event.get("title", "")),
                "event_currency": str(event.get("currency", "")),
                "event_date": str(event.get("date", "")),
                "event_time": str(event.get("time", "")),
                "reminder_type": reminder_type,
            },
        ) if user_ids else {"sent": 0, "failed": 0}
    except Exception as exc:
        push = {"sent": 0, "failed": 1, "failure_types": {type(exc).__name__: 1}}

    sent = int((push or {}).get("sent", 0) or 0)
    failed = int((push or {}).get("failed", 0) or 0)
    if sent > 0:
        _patch_event_reminder(reminder_id, {
            "status": "sent",
            "sent_at": now.isoformat(),
            "recipient_count": len(user_ids),
            "sent_count": sent,
            "failed_count": failed,
            "error": None,
            "locked_at": None,
            "updated_at": now.isoformat(),
        })
        return {
            "processed": True, "status": "sent",
            "sent": sent, "failed": failed,
            "reminder_type": reminder_type,
        }

    retry_at = now + timedelta(seconds=EVENT_REMINDER_RETRY_SECONDS)
    can_retry = attempts < EVENT_REMINDER_MAX_ATTEMPTS and retry_at < event_at
    _patch_event_reminder(reminder_id, {
        "status": "pending" if can_retry else ("failed" if failed else "skipped"),
        "scheduled_at": retry_at.isoformat() if can_retry else reminder.get("scheduled_at"),
        "recipient_count": len(user_ids),
        "sent_count": 0,
        "failed_count": failed,
        "error": (
            "Firebase did not accept a push; retry scheduled."
            if can_retry else
            "No active registered devices or all push attempts failed before release."
        ),
        "locked_at": None,
        "updated_at": now.isoformat(),
    })
    return {
        "processed": True,
        "status": "pending" if can_retry else ("failed" if failed else "skipped"),
        "sent": 0,
        "failed": failed,
        "retry_at": retry_at.isoformat() if can_retry else None,
    }


def _process_event_reminders():
    processed = []
    for _ in range(MAX_EVENT_REMINDERS_PER_RUN):
        result = _process_one_event_reminder()
        if not result.get("processed"):
            break
        processed.append(result)
    return processed

def _claim_job():
    result = _request("POST", "/rest/v1/rpc/claim_lm_news_signal_job", {})
    if isinstance(result, list):
        return result[0] if result else None
    return result if isinstance(result, dict) and result.get("id") else None


def _patch_job(job_id, payload):
    query = urllib.parse.urlencode({"id": "eq." + str(job_id)})
    _request("PATCH", "/rest/v1/lm_news_signal_jobs?" + query,
             payload, prefer="return=minimal")


def _recover_daily_quota_jobs(now=None):
    """Requeue unexpired jobs that failed only because yesterday's daily API quota was used."""
    now = now or datetime.now(timezone.utc)
    utc_day_start = now.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    params = urllib.parse.urlencode({
        "select": "id,updated_at,error",
        "stage": "eq.CONTINUOUS",
        "status": "eq.failed",
        "expires_at": "gt." + now.astimezone(timezone.utc).isoformat(),
        "updated_at": "lt." + utc_day_start.isoformat(),
        "error": "ilike.*API credits for the day*",
        "limit": "1000",
    })
    rows = _request("GET", "/rest/v1/lm_news_signal_jobs?" + params) or []
    recovered = 0
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        _patch_job(row["id"], {
            "status": "pending",
            "due_at": now.astimezone(timezone.utc).isoformat(),
            "attempt_count": 0,
            "error": None,
            "locked_at": None,
            "updated_at": now.astimezone(timezone.utc).isoformat(),
        })
        recovered += 1
    return recovered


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
    """Assess one event/instrument independently for every eligible subscriber."""
    raw_event = job.get("event_data") or {}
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
    if str(job.get("stage", "")).upper() != "CONTINUOUS":
        raise ValueError("Invalid continuous news-signal job.")
    if symbol not in _instruments(event.get("currency")):
        raise ValueError("Instrument is not related to the event currency.")

    user_ids = _active_subscriber_ids()
    if not user_ids:
        return {
            "event_key": job.get("event_key"), "instrument": symbol,
            "event_title": event.get("title", ""), "event_currency": event.get("currency", ""),
            "stage": "CONTINUOUS", "results": [],
            "reason": "no_active_subscribers",
        }

    api_key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
    required_intervals = ("15min", "1h", "4h")
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {
            interval: pool.submit(get_news_candles, symbol, interval, api_key)
            for interval in required_intervals + ("5min",)
        }
        raw_bundle = {}
        for interval in required_intervals + ("5min",):
            try:
                raw_bundle[interval] = futures[interval].result()
            except Exception as exc:
                if interval in required_intervals:
                    raise
                print("News fast execution candles unavailable:", str(exc)[:160])
    bundle, age = {}, None
    for interval in required_intervals:
        bundle[interval], interval_age = validate_candles(
            raw_bundle[interval].get("candles"), raw_bundle[interval].get("updated_at"),
            False, interval,
        )
        if interval == "15min":
            age = interval_age
    execution_rows = None
    if isinstance(raw_bundle.get("5min"), dict):
        try:
            execution_rows, _ = validate_candles(
                raw_bundle["5min"].get("candles"), raw_bundle["5min"].get("updated_at"),
                False, "5min",
            )
        except Exception as exc:
            print("News fast execution candles failed freshness validation:", str(exc)[:160])
    try:
        live_quote = get_news_live_quote(symbol, api_key)
    except Exception as exc:
        live_quote = None
        print("News live quote unavailable; new entries will be blocked:", str(exc)[:160])
    rows = bundle["15min"]

    geo = get_geopolitical_context(event.get("currency"))
    assessment = None
    ai_error_type = None
    try:
        assessment = ai_assess(
            event, symbol, "CONTINUOUS", rows, geo,
            {"5min": execution_rows or [], "1h": bundle["1h"], "4h": bundle["4h"], "live_quote": live_quote},
        )
    except Exception as exc:
        # Do not let an AI quota/outage prevent deterministic lifecycle checks.
        # Existing setups can still be checked against completed candles for
        # entry, stop, ambiguity and TP2 transitions. No new setup is created.
        ai_error_type = type(exc).__name__
        print(
            "News AI assessment unavailable; reconciling existing setup from market data only:",
            str(exc)[:180],
        )

    results = []
    for user_id in user_ids:
        try:
            if assessment is None:
                result = reconcile_existing_news_lifecycle(
                    {"id": user_id}, event, symbol, rows, age, shared_geo=geo,
                    execution_rows=execution_rows, live_quote=live_quote,
                )
                if isinstance(result, dict):
                    results.append({"user_id": user_id, "result": result})
                else:
                    results.append({
                        "user_id": user_id,
                        "error": "AI unavailable; no existing active setup was available for market-only reconciliation.",
                    })
            else:
                result = assess_news_lifecycle(
                    {"id": user_id}, event, symbol, rows, age,
                    precomputed_assessment=assessment,
                    shared_geo=geo,
                    higher_timeframes={
                        "5min": execution_rows or [], "1h": bundle["1h"],
                        "4h": bundle["4h"], "live_quote": live_quote,
                    },
                )
                results.append({"user_id": user_id, "result": result})
        except Exception as exc:
            results.append({"user_id": user_id, "error": str(exc)[:180]})
    return {
        "event_key": job.get("event_key"),
        "instrument": symbol,
        "event_title": event.get("title", ""),
        "event_currency": event.get("currency", ""),
        "stage": "CONTINUOUS",
        "market_data_age_seconds": age,
        "ai_assessment_available": assessment is not None,
        "ai_error_type": ai_error_type,
        "results": results,
    }

def _notify_lifecycle(job, assessed):
    groups = {}
    for item in assessed.get("results", []):
        result = item.get("result") if isinstance(item, dict) else None
        if not isinstance(result, dict):
            continue
        kind = str(result.get("notification_type", "")).upper()
        if kind not in ("NEW_SIGNAL", "LEVELS_CHANGED", "DIRECTION_REVERSED", "ENTRY_TRIGGERED", "INVALIDATED", "RISK_WARNING"):
            continue
        signal = str(result.get("signal", "WAIT"))
        key = (
            kind, signal, str(result.get("entry", "")),
            str(result.get("stop_loss", "")), str(result.get("take_profit_1", "")),
            str(result.get("take_profit_2", "")), str(result.get("setup_id", "")),
        )
        groups.setdefault(key, {"user_ids": [], "result": result})
        groups[key]["user_ids"].append(str(item.get("user_id", "")))

    sent = 0
    for key, group in groups.items():
        kind, signal, entry, stop, tp1, tp2, setup_id = key
        result = group["result"]
        instrument = str(result.get("instrument", job.get("instrument", "")))
        if kind == "ENTRY_TRIGGERED":
            title = "{} {} ENTRY PRICE TOUCHED · FILL UNVERIFIED".format(instrument, signal)
            body = (
                "A completed candle touched the stored entry price. This confirms a price "
                "trigger only; broker fill is NOT verified. Check the live quote and broker "
                "orders. Do not treat this as a pending order."
            )
        elif kind == "INVALIDATED":
            title = "{} NEWS SIGNAL INVALIDATED".format(instrument)
            body = "The latest market evidence invalidated the previous setup. Its levels have been withdrawn. Do not use the old entry or targets."
        elif kind == "DIRECTION_REVERSED":
            title = "{} FRESH {} SIGNAL · DIRECTION CHANGED".format(instrument, signal)
            body = "A fresh independent evaluation validated a new direction. Recheck the current quote and spread before any manual action."
        elif kind == "LEVELS_CHANGED":
            title = "{} {} SIGNAL · LEVELS UPDATED".format(instrument, signal)
            body = "The validated trade levels changed after fresh market evidence. Replace any old plan only after checking the current chart."
        elif kind == "RISK_WARNING":
            title = "{} NEWS SIGNAL · NEW RISK WARNING".format(instrument)
            warnings = result.get("risk_warnings") or []
            body = "A new risk condition was detected: " + " | ".join(str(x)[:150] for x in warnings[:2])
        else:
            title = "{} {} NEWS SIGNAL VALIDATED".format(instrument, signal)
            body = "A fresh event-linked setup passed the current evidence and price-risk checks. This is a conditional analysis, not a guaranteed outcome."
        if kind not in ("INVALIDATED", "RISK_WARNING"):
            body += " Entry {} | SL {} | TP1 {} | TP2 {}".format(entry, stop, tp1, tp2)
        geo = result.get("geopolitical_intelligence") or {}
        if geo.get("used_as_confirmation") and geo.get("summary"):
            body += " | Geopolitical context: " + str(geo["summary"])[:100]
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
                "stage": "CONTINUOUS",
                "event_title": str(result.get("event_title", job.get("event_data", {}).get("title", ""))),
                "event_currency": str(result.get("event_currency", job.get("event_data", {}).get("currency", ""))),
                "event_date": str(job.get("event_data", {}).get("date", "")),
                "event_time": str(job.get("event_data", {}).get("time", "")),
                "signal": signal,
                "setup_status": str(result.get("setup_status", "")),
                "manual_execution_only": True,
                "notification_kind": kind,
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

def _expire_event_signals(job):
    """Withdraw any stored per-user levels when this event's queue window ends."""
    now = datetime.now(timezone.utc).isoformat()
    query = urllib.parse.urlencode({
        "event_key": "eq." + str(job.get("event_key", "")),
        "instrument": "eq." + str(job.get("instrument", "")).upper(),
        "setup_status": "not.eq.EXPIRED",
    })
    values = {
        "signal": "WAIT",
        "confidence": 0,
        "setup_status": "EXPIRED",
        "order_type": "NONE",
        "entry": None,
        "stop_loss": None,
        "take_profit_1": None,
        "take_profit_2": None,
        "execution_status": "NOT_QUEUED",
        "updated_at": now,
    }
    _request(
        "PATCH",
        "/rest/v1/lm_news_trade_setups?" + query,
        values,
        prefer="return=minimal",
    )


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
        try:
            _expire_event_signals(job)
        except Exception as exc:
            _patch_job(job["id"], {
                "status": "pending",
                "due_at": (now + timedelta(seconds=60)).isoformat(),
                "error": "Could not expire stored signal levels: " + str(exc)[:160],
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "locked_at": None,
            })
            return {"processed": True, "status": "expiry_retry"}
        _patch_job(job["id"], {
            "status": "completed",
            "error": "Continuous event-monitoring window ended.",
            "updated_at": now.isoformat(),
            "locked_at": None,
        })
        return {"processed": True, "status": "completed"}

    try:
        assessed = _assess(job)
        sent = _notify_lifecycle(job, assessed)
        next_due = datetime.now(timezone.utc) + timedelta(seconds=RESCAN_SECONDS)
        if next_due < expires:
            _patch_job(job["id"], {
                "status": "pending",
                "due_at": next_due.isoformat(),
                "locked_at": None,
                "attempt_count": 0,
                "error": None,
                "result": assessed,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "notification_sent": bool(job.get("notification_sent")) or sent > 0,
            })
            return {
                "processed": True, "status": "rescheduled",
                "next_attempt_at": next_due.isoformat(),
                "users_assessed": len(assessed.get("results", [])),
                "notifications_sent": sent,
            }
        _patch_job(job["id"], {
            "status": "completed",
            "result": assessed,
            "error": None,
            "notification_sent": bool(job.get("notification_sent")) or sent > 0,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "locked_at": None,
        })
        return {"processed": True, "status": "completed", "notifications_sent": sent}
    except Exception as exc:
        attempts = int(job.get("attempt_count") or 1)
        error_text = str(exc)[:240]
        lowered = error_text.lower()
        daily_quota = any(marker in lowered for marker in (
            "out of api credits for the day",
            "api credits for the day",
            "daily api quota",
            "daily quota",
        ))
        retryable = daily_quota or any(marker in lowered for marker in (
            "credit allowance", "temporarily unavailable", "http 429",
            "http 503", "overloaded", "timed out", "timeout",
            "connection reset", "try again",
        ))
        if daily_quota:
            # Do not hammer a hard daily limit. Retry shortly after the next UTC day.
            next_day = (now.astimezone(timezone.utc) + timedelta(days=1)).replace(
                hour=0, minute=2, second=0, microsecond=0
            )
            retry_at = next_day
        else:
            backoff = 60 if "credit allowance" in lowered else 30
            retry_at = now + timedelta(seconds=backoff)
        can_retry = retryable and attempts < 150 and retry_at < expires
        status = "pending" if can_retry else "failed"
        patch = {
            "status": status,
            "error": error_text,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "locked_at": None,
        }
        if can_retry:
            patch["due_at"] = retry_at.isoformat()
            patch["error"] = None
        _patch_job(job["id"], patch)
        return {
            "processed": True, "status": status,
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
            # Enqueue/extend active windows first, then recover daily-quota
            # failures using the extended expiry. This preserves eligible jobs
            # when the monitor window is lengthened for deployments in progress.
            calendar_events = fetch_calendar()
            queued = _enqueue_upcoming_events(calendar_events)
            queued_event_reminders = _enqueue_upcoming_event_reminders(calendar_events)
            recovered_jobs = _recover_daily_quota_jobs()
            processed_event_reminders = _process_event_reminders()
            processed_jobs = []
            for _ in range(MAX_JOBS_PER_RUN):
                processed = _process_one()
                if not processed.get("processed"):
                    break
                processed_jobs.append(processed)
            json_response(self, 200, {
                "ok": True,
                "recovered_daily_quota_jobs": recovered_jobs,
                "queued_candidates": queued,
                "queued_event_reminders": queued_event_reminders,
                "processed_event_reminders": processed_event_reminders,
                "processed_jobs": len(processed_jobs),
                "jobs": processed_jobs,
            })
        except Exception as exc:
            print("news_worker error:", str(exc)[:240])
            json_response(self, 503, {"error": "News worker could not complete this cycle."})

    def log_message(self, *_args):
        return
