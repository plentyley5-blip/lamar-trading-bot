"""Server-authoritative LM Analyzer entitlement checks.

LM Analyzer premium access is granted by an unexpired paid subscription or a
one-time 72-hour trial stored on the user's profile. Any subscription history
prevents a later trial from being granted after paid access expires.
LM AUTO TRADER entitlements are deliberately not consulted here.
"""
import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

from api.user_security import get_supabase_service_key, get_supabase_url

TRIAL_HOURS = 72


def _rows(path):
    key = get_supabase_service_key()
    request = urllib.request.Request(
        get_supabase_url().rstrip("/") + path,
        headers={"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8") or "[]")
    except Exception as exc:
        raise RuntimeError("LM Analyzer access could not be verified.") from exc
    if not isinstance(data, list):
        raise RuntimeError("LM Analyzer access returned an invalid response.")
    return data


def _parse_timestamp(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def is_paid_subscription_record(row):
    """True only for rows representing a real subscription period, not checkout attempts."""
    if not isinstance(row, dict):
        return False
    status = str(row.get("status") or "").strip().lower()
    return status not in {"", "pending", "failed", "rejected", "initiated"} and bool(
        row.get("starts_at") and row.get("expires_at")
    )


def trial_window(trial_started_at, now=None):
    """Return (active, started, expires) for the exact 72-hour trial window."""
    now = now or datetime.now(timezone.utc)
    started = _parse_timestamp(trial_started_at)
    if started is None:
        return False, None, None
    expires = started + timedelta(hours=TRIAL_HOURS)
    return started <= now < expires, started, expires


def get_lm_analyzer_access(user_id):
    """Return a fail-closed entitlement snapshot for one authenticated user."""
    uid = urllib.parse.quote(str(user_id or "").strip(), safe="")
    if not uid:
        raise ValueError("A signed-in LM Analyzer user is required.")

    now = datetime.now(timezone.utc)
    subscriptions = _rows(
        "/rest/v1/subscriptions?user_id=eq." + uid
        + "&select=plan,status,starts_at,expires_at,duration_days,duration_months,updated_at,created_at"
        + "&order=updated_at.desc&limit=1000"
    )

    # Only a row with a recorded subscription period represents a prior paid
    # entitlement. Pending/failed checkout attempts do not consume the trial.
    paid_history = [row for row in subscriptions if is_paid_subscription_record(row)]
    if paid_history:
        subscriptions = paid_history
        active = []
        for row in subscriptions:
            if str(row.get("status") or "").strip().lower() != "active":
                continue
            starts = _parse_timestamp(row.get("starts_at"))
            expires = _parse_timestamp(row.get("expires_at"))
            if starts is not None and expires is not None and starts <= now < expires:
                active.append((row, expires))
        if active:
            active.sort(key=lambda item: item[1], reverse=True)
            row, _expires = active[0]
            return {
                "premium_access": True,
                "access_type": "subscription",
                "trial_active": False,
                "trial_started_at": None,
                "trial_expires_at": None,
                "subscription_active": True,
                "subscription": row,
                "subscription_expires_at": row.get("expires_at"),
            }
        return {
            "premium_access": False,
            "access_type": "expired_subscription",
            "trial_active": False,
            "trial_started_at": None,
            "trial_expires_at": None,
            "subscription_active": False,
            "subscription": None,
            "subscription_expires_at": None,
        }

    profiles = _rows(
        "/rest/v1/profiles?id=eq." + uid + "&select=trial_started_at&limit=1"
    )
    raw_trial_started = profiles[0].get("trial_started_at") if profiles else None
    active, started, expires = trial_window(raw_trial_started, now)
    if started is None:
        return {
            "premium_access": False,
            "access_type": "trial_unavailable",
            "trial_active": False,
            "trial_started_at": None,
            "trial_expires_at": None,
            "subscription_active": False,
            "subscription": None,
            "subscription_expires_at": None,
        }
    return {
        "premium_access": active,
        "access_type": "trial_72h" if active else "trial_expired",
        "trial_active": active,
        "trial_started_at": started.isoformat().replace("+00:00", "Z"),
        "trial_expires_at": expires.isoformat().replace("+00:00", "Z"),
        "subscription_active": False,
        "subscription": None,
        "subscription_expires_at": None,
    }


def has_lm_analyzer_premium_access(user_id):
    try:
        return bool(get_lm_analyzer_access(user_id).get("premium_access"))
    except Exception:
        return False
