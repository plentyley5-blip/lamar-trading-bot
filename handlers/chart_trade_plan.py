"""Persistent chart-analysis setup state.

The ledger stores the app's suggested plan only. It does not represent a
broker order, execution, fill, or confirmed stop/target event.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request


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
        payload, ensure_ascii=False, separators=(",", ":")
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
    """Read the single saved plan for this user/instrument/trade-focus scope."""
    path = "/rest/v1/lm_chart_trade_setups?" + _query(
        select=(
            "status,signal,order_type,entry,stop_loss,take_profit_1,take_profit_2,"
            "entry_price,stop_price,take_profit_1_price,take_profit_2_price,"
            "observed_current_price,expires_at,cooldown_until,updated_at"
        ),
        user_id="eq." + str(user_id),
        instrument="eq." + str(instrument).upper(),
        trade_focus="eq." + str(trade_focus).upper(),
        limit="1",
    )
    rows = _request("GET", path)
    if not isinstance(rows, list) or not rows:
        return {"status": "NONE"}
    row = rows[0] if isinstance(rows[0], dict) else {}
    allowed = {
        "status", "signal", "order_type", "entry", "stop_loss",
        "take_profit_1", "take_profit_2", "entry_price", "stop_price",
        "take_profit_1_price", "take_profit_2_price",
        "observed_current_price", "expires_at", "cooldown_until", "updated_at",
    }
    return {key: row.get(key) for key in allowed if key in row}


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
    return result


def plan_context_summary(context):
    """Return a small, prompt-safe copy of the persisted plan state."""
    if not isinstance(context, dict):
        return {"status": "NONE"}
    fields = (
        "status", "signal", "order_type", "entry", "stop_loss",
        "take_profit_1", "take_profit_2", "entry_price", "stop_price",
        "take_profit_1_price", "take_profit_2_price",
        "observed_current_price", "expires_at", "cooldown_until",
    )
    return {key: context.get(key) for key in fields if key in context}
