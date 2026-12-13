"""Unified LM Analyzer paid/trial entitlement checks. LM AUTO TRADER is separate."""
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
import urllib.parse

from api.user_security import get_supabase_service_key, get_supabase_url


def get_lm_analyzer_entitlement(user_id: str) -> dict:
    uid = str(user_id or "").strip()
    if not uid:
        return {"access_kind": "unauthenticated", "premium_access": False, "trial_active": False}
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key().strip()
    payload = json.dumps({"p_user_id": uid}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        base + "/rest/v1/rpc/get_or_start_lm_analyzer_trial",
        data=payload,
        headers={"apikey": key, "Authorization": "Bearer " + key,
                 "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read().decode("utf-8", errors="replace")
        result = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raise RuntimeError("LM Analyzer entitlement lookup failed (HTTP {}). Apply the 72-hour trial migration before deployment.".format(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("LM Analyzer entitlement service is temporarily unavailable.") from exc
    if isinstance(result, list) and result:
        result = result[0]
    if not isinstance(result, dict) or "premium_access" not in result:
        raise RuntimeError("LM Analyzer entitlement service returned an invalid response.")
    return result


def has_lm_analyzer_access(user_id: str) -> bool:
    return bool(get_lm_analyzer_entitlement(user_id).get("premium_access"))


def has_active_subscription(user_id: str) -> bool:
    """True only for a currently active PAID LM Analyzer subscription (not a trial)."""
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key().strip()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    query = urllib.parse.urlencode({
        "user_id": "eq." + str(user_id), "status": "eq.active",
        "starts_at": "lte." + now, "expires_at": "gt." + now,
        "select": "id", "limit": "1",
    })
    request = urllib.request.Request(
        base + "/rest/v1/subscriptions?" + query,
        headers={"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            rows = json.loads(response.read().decode("utf-8", errors="replace"))
        return isinstance(rows, list) and bool(rows)
    except Exception:
        return False
