"""Persistent chart-analysis setup state.

The ledger stores the app's suggested plan only. It does not represent a
broker order, execution, fill, or confirmed stop/target event.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from analysis_common import json_default


SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()


def _request(method, path, payload=None, timeout=18):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise RuntimeError("Chart setup memory is not configured.")
    headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": "Bearer " + SUPABASE_SERVICE_ROLE_KEY,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    body = None if payload is None else json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), default=json_default
    ).encode("utf-8")
    request = urllib.request.Request(
        SUPABASE_URL + path, data=body, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        print("Chart setup memory request failed:", exc.code, detail[:180])
        raise RuntimeError("Chart setup memory is temporarily unavailable.") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Chart setup memory is temporarily unavailable.") from exc


def _query(**params):
    return urllib.parse.urlencode(params, safe="(),.*:")


def load_chart_plan_context(user_id, instrument, trade_focus):
    """Read the single saved plan for this user/instrument, across all focuses."""
    path = "/rest/v1/lm_chart_trade_setups?" + _query(
        select=(
            "trade_focus,legacy_reconciled,status,signal,order_type,entry,stop_loss,take_profit_1,take_profit_2,"
            "entry_price,stop_price,take_profit_1_price,take_profit_2_price,"
            "observed_current_price,expires_at,cooldown_until,updated_at"
        ),
        user_id="eq." + str(user_id),
        instrument="eq." + str(instrument).upper(),
        limit="1",
    )
    rows = _request("GET", path)
    if not isinstance(rows, list) or not rows:
        return {"status": "UNINITIALIZED", "legacy_reconciled": False}
    row = rows[0] if isinstance(rows[0], dict) else {}
    if not bool(row.get("legacy_reconciled")):
        return {"status": "UNINITIALIZED", "legacy_reconciled": False}
    allowed = {
        "trade_focus", "legacy_reconciled", "status", "signal", "order_type", "entry", "stop_loss",
        "take_profit_1", "take_profit_2", "entry_price", "stop_price",
        "take_profit_1_price", "take_profit_2_price",
        "observed_current_price", "expires_at", "cooldown_until", "updated_at",
    }
    context = {key: row.get(key) for key in allowed if key in row}
    if str(context.get("status", "")).upper() == "PENDING" and context.get("expires_at"):
        try:
            from datetime import datetime, timezone
            expiry = datetime.fromisoformat(str(context["expires_at"]).replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= datetime.now(timezone.utc):
                context["status"] = "CANCEL_REQUIRED"
        except (TypeError, ValueError):
            context["status"] = "CANCEL_REQUIRED"
    cooldown = context.get("cooldown_until")
    if cooldown:
        try:
            from datetime import datetime, timezone
            stamp = datetime.fromisoformat(str(cooldown).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if stamp > datetime.now(timezone.utc):
                context["status"] = "COOLDOWN"
        except (TypeError, ValueError):
            context["status"] = "COOLDOWN"
    return context


def load_chart_setup_for_ui(user_id, instrument):
    """Load the tracked setup used by the existing Android Analyzer screen."""
    path = "/rest/v1/lm_chart_trade_setups?" + _query(
        select=(
            "instrument,trade_focus,legacy_reconciled,status,signal,order_type,"
            "entry,stop_loss,take_profit_1,take_profit_2,entry_price,stop_price,"
            "take_profit_1_price,take_profit_2_price,observed_current_price,"
            "expires_at,cooldown_until,updated_at"
        ),
        user_id="eq." + str(user_id),
        instrument="eq." + str(instrument).upper(),
        limit="1",
    )
    rows = _request("GET", path)
    if not isinstance(rows, list) or not rows or not bool(rows[0].get("legacy_reconciled")):
        return None
    row = rows[0] if isinstance(rows[0], dict) else {}
    status = str(row.get("status", "NONE")).upper()
    if status == "CLEAR" and row.get("cooldown_until"):
        try:
            from datetime import datetime, timezone
            cooldown = datetime.fromisoformat(str(row["cooldown_until"]).replace("Z", "+00:00"))
            if cooldown.tzinfo is None:
                cooldown = cooldown.replace(tzinfo=timezone.utc)
            if cooldown > datetime.now(timezone.utc):
                status = "COOLDOWN"
        except (TypeError, ValueError):
            status = "COOLDOWN"
    if status == "PENDING" and row.get("expires_at"):
        try:
            from datetime import datetime, timezone
            expiry = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= datetime.now(timezone.utc):
                status = "CANCEL_REQUIRED"
        except (TypeError, ValueError):
            status = "CANCEL_REQUIRED"
    status_map = {
        "ENTRY_ZONE_REACHED_UNVERIFIED": "TRIGGERED",
        "STOP_ZONE_TRADED_UNVERIFIED": "STOP_CONFIRM_REQUIRED",
        "TARGET_ZONE_REACHED_UNVERIFIED": "TARGET1_REACHED",
        "EXPIRED": "CANCEL_REQUIRED",
    }
    visible_status = status_map.get(status, status)
    if visible_status not in {
        "CLEAR", "COOLDOWN", "RECOMMENDED", "PENDING", "TRIGGERED", "TARGET1_REACHED",
        "TARGET2_REACHED", "STOP_CONFIRM_REQUIRED", "CANCEL_REQUIRED",
    }:
        return None
    return {
        "instrument": str(row.get("instrument") or instrument).upper(),
        "direction": str(row.get("signal") or "").upper(),
        "status": visible_status,
        "entry": str(row.get("entry") or ""),
        "stop_loss": str(row.get("stop_loss") or ""),
        "take_profit_1": str(row.get("take_profit_1") or ""),
        "take_profit_2": str(row.get("take_profit_2") or ""),
        "expires_at": row.get("expires_at"),
        "trade_focus": row.get("trade_focus"),
    }


def apply_chart_setup_action(user_id, instrument, action):
    """Perform the user's explicit MT5 reconciliation confirmation atomically."""
    response = _request(
        "POST",
        "/rest/v1/rpc/lm_chart_trade_setup_action",
        {
            "p_user_id": str(user_id),
            "p_instrument": str(instrument).upper(),
            "p_action": str(action).upper(),
        },
        timeout=18,
    )
    if isinstance(response, list) and response and isinstance(response[0], dict):
        response = response[0]
    if not isinstance(response, dict) or not response.get("confirmed"):
        message = response.get("message") if isinstance(response, dict) else ""
        raise ValueError(str(message or "The trade setup action was not accepted."))
    return response


def reconcile_chart_plan(
    user_id, instrument, trade_focus, analysis, job_nonce, job_created_at
):
    """Atomically preserve, advance or replace the user's one saved setup."""
    if not isinstance(analysis, dict):
        raise ValueError("A completed chart analysis is required.")
    response = _request(
        "POST",
        "/rest/v1/rpc/lm_reconcile_chart_trade_setup",
        {
            "p_user_id": str(user_id),
            "p_instrument": str(instrument).upper(),
            "p_trade_focus": str(trade_focus).upper(),
            "p_analysis": analysis,
            "p_job_nonce": str(job_nonce or ""),
            "p_job_created_at": job_created_at,
        },
        timeout=22,
    )
    if isinstance(response, list) and response and isinstance(response[0], dict):
        response = response[0]
    if not isinstance(response, dict):
        raise RuntimeError("Chart setup memory returned an invalid reconciliation result.")
    result = response.get("analysis")
    if not isinstance(result, dict):
        raise RuntimeError("Chart setup memory did not return a reconciled analysis.")
    lifecycle_status = str(
        result.get("plan_lifecycle_status") or response.get("status") or ""
    ).upper()
    result["trade_lifecycle_status"] = lifecycle_status
    result["trade_lifecycle_setup_id"] = str(response.get("setup_id") or "")
    return result


def plan_context_summary(context):
    """Return a small, prompt-safe copy of the persisted plan state."""
    if not isinstance(context, dict):
        return {"status": "NONE"}
    fields = (
        "trade_focus", "status", "signal", "order_type", "entry", "stop_loss",
        "take_profit_1", "take_profit_2", "entry_price", "stop_price",
        "take_profit_1_price", "take_profit_2_price",
        "observed_current_price", "expires_at", "cooldown_until",
    )
    return {key: context.get(key) for key in fields if key in context}
