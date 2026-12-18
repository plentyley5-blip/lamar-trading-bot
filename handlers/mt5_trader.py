"""Authenticated LM Analyzer <-> MetaTrader 5 bridge.

The MT5 client can trade only after the account owner links the terminal and
explicitly enables auto trading with bounded risk settings. Server-side live
trading is feature-gated and defaults OFF. This endpoint never places trades
or moves money; execution occurs only inside the user's MT5 terminal.
"""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler

from analysis_common import json_response
from managed_vps.settings import validate_risk_settings
from api.user_security import (
    extract_bearer_token,
    get_supabase_service_key,
    get_supabase_url,
    verify_access_token,
)

MAX_BODY_BYTES = 32 * 1024
DEVICE_TOKEN_BYTES = 48
LINK_CODE_BYTES = 32
LINK_CODE_TTL_SECONDS = 15 * 60
MAX_SIGNAL_AGE_MINUTES = 120
MT5_MAGIC_NUMBER = 26112701
PRICE_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")


class RequestError(ValueError):
    pass


def _json_body(handler):
    try:
        size = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as exc:
        raise RequestError("Invalid request length.") from exc
    if size <= 0 or size > MAX_BODY_BYTES:
        raise RequestError("Request body is empty or too large.")
    try:
        body = json.loads(handler.rfile.read(size).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RequestError("Request body must be valid JSON.") from exc
    if not isinstance(body, dict):
        raise RequestError("Request body must be a JSON object.")
    return body


def _text_response(handler, status, text):
    body = str(text).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if handler.command != "HEAD" and body:
        handler.wfile.write(body)


def _db_request(method, path, payload=None, prefer=None, timeout=12):
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    data = None if payload is None else json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        if exc.code == 409:
            raise RequestError("This signal or deal has already been recorded.") from exc
        raise RuntimeError("Trading database request failed ({}).".format(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Trading database is temporarily unavailable.") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Trading database returned an invalid response.") from exc


def _secret_key():
    secret = os.environ.get("LM_MT5_TOKEN_PEPPER", "").strip()
    if not secret:
        secret = os.environ.get("JOB_TOKEN_SECRET", "").strip()
    if not secret:
        secret = os.environ.get("GEMINI_API_KEY", "").strip()
    if not secret:
        raise RuntimeError("LM_MT5_TOKEN_PEPPER or JOB_TOKEN_SECRET is required.")
    return secret.encode("utf-8")


def _token_hash(token):
    return hmac.new(_secret_key(), str(token).encode("utf-8"), hashlib.sha256).hexdigest()


def _query(table, **params):
    encoded = urllib.parse.urlencode(params, safe="(),.*:")
    return "/rest/v1/{}?{}".format(table, encoded)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_device(handler):
    token = extract_bearer_token(handler)
    if len(token) < 40:
        raise RequestError("MT5 terminal is not linked. Generate a new link code in LM Analyzer.")
    token_hash = _token_hash(token)
    rows = _db_request(
        "GET",
        _query(
            "lm_mt5_devices",
            select="id,user_id,account_login,broker_server,account_mode,auto_trade_enabled,risk_per_trade,max_daily_loss_percent,max_open_positions,max_trades_per_day,max_lot,min_confidence,max_signal_age_minutes,max_entry_deviation_points,max_spread_points,revoked_at,last_seen_at",
            token_hash="eq." + token_hash,
            revoked_at="is.null",
            limit="1",
        ),
    )
    if not isinstance(rows, list) or not rows:
        raise RequestError("MT5 link is invalid or has been revoked. Link the account again.")
    device = rows[0]
    # Avoid writing the device row on every terminal poll; one-minute heartbeat is enough.
    last_seen = device.get("last_seen_at")
    should_touch = True
    if last_seen:
        try:
            last_seen_dt = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
            if last_seen_dt.tzinfo is None:
                last_seen_dt = last_seen_dt.replace(tzinfo=timezone.utc)
            should_touch = (datetime.now(timezone.utc) - last_seen_dt).total_seconds() >= 60
        except (TypeError, ValueError):
            should_touch = True
    if should_touch:
        _db_request(
            "PATCH",
            _query("lm_mt5_devices", id="eq." + str(device["id"])),
            {"last_seen_at": _now_iso()},
            prefer="return=minimal",
        )
    return device


def _check_account_identity(device, account_login=None, broker_server=None):
    if account_login is not None:
        try:
            login_number = float(account_login)
            if not login_number.is_integer():
                raise ValueError("integer required")
            login = int(login_number)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RequestError("Invalid MT5 account number.") from exc
        if login != int(device["account_login"]):
            raise RequestError("This MT5 link belongs to a different trading account.")
    if broker_server is not None:
        server = str(broker_server).strip()
        if not server or not hmac.compare_digest(server, str(device["broker_server"])):
            raise RequestError("This MT5 link belongs to a different broker server.")


def _number(value, field, minimum, maximum, integer=False):
    if isinstance(value, bool) or value is None:
        raise RequestError("Invalid " + field.replace("_", " ") + ".")
    try:
        raw_number = float(value)
        if integer and not raw_number.is_integer():
            raise ValueError("integer required")
        number = int(raw_number) if integer else raw_number
    except (TypeError, ValueError, OverflowError) as exc:
        raise RequestError("Invalid " + field.replace("_", " ") + ".") from exc
    if not math.isfinite(float(number)) or number < minimum or number > maximum:
        raise RequestError(field.replace("_", " ").capitalize() + " must be between {} and {}.".format(minimum, maximum))
    return number


def _single_price(value):
    """Accept one exact numeric price only; reject ambiguous ranges and prose."""
    text = str(value or "").strip().replace(",", "")
    if not PRICE_RE.fullmatch(text):
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _eligible_signal(result, instrument, min_confidence):
    if not isinstance(result, dict):
        return None
    direction = str(result.get("signal", "")).strip().upper()
    if direction not in ("BUY", "SELL"):
        return None
    if str(result.get("setup_status", "")).strip().upper() != "READY":
        return None
    if str(result.get("order_type", "")).strip().upper() != "MARKET":
        return None
    # Instrument identity is the authoritative fallback when older completed
    # analysis records predate chart_instrument_status. Never override an
    # explicit MISMATCH (or any other explicit non-MATCH value).
    chart_status = str(result.get("chart_instrument_status", "")).strip().upper()
    result_instrument = re.sub(r"[^A-Z0-9]", "", str(result.get("instrument", "")).upper())
    row_instrument = re.sub(r"[^A-Z0-9]", "", str(instrument or "").upper())
    if not row_instrument or not result_instrument or result_instrument != row_instrument:
        return None
    if chart_status and chart_status != "MATCH":
        return None
    # Missing status is accepted only after exact normalized instrument equality
    # above, preserving the mismatch guard for legacy analysis payloads.
    try:
        confidence_value = float(result.get("confidence", 0))
        if not confidence_value.is_integer():
            return None
        confidence = int(confidence_value)
    except (TypeError, ValueError, OverflowError):
        return None
    if confidence < int(min_confidence) or confidence > 100:
        return None
    entry = _single_price(result.get("entry"))
    stop = _single_price(result.get("stop_loss"))
    target = _single_price(result.get("take_profit_1"))
    if entry is None or stop is None or target is None:
        return None
    if direction == "BUY" and not (stop < entry < target):
        return None
    if direction == "SELL" and not (target < entry < stop):
        return None
    return {
        "instrument": row_instrument,
        "direction": direction,
        "entry": entry,
        "stop_loss": stop,
        "take_profit_1": target,
        "confidence": confidence,
    }


def _decode_job_result(encoded):
    text = str(encoded or "").strip()
    if not text:
        return None
    try:
        padded = text + "=" * (-len(text) % 4)
        import base64
        result = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    return result if isinstance(result, dict) else None


def _create_link_code(user):
    code = secrets.token_urlsafe(LINK_CODE_BYTES)
    code_hash = _token_hash(code)
    expires = datetime.now(timezone.utc) + timedelta(seconds=LINK_CODE_TTL_SECONDS)
    _db_request(
        "POST",
        "/rest/v1/lm_mt5_link_codes",
        {
            "user_id": str(user["id"]),
            "code_hash": code_hash,
            "expires_at": expires.isoformat(timespec="seconds").replace("+00:00", "Z"),
        },
        prefer="return=minimal",
    )
    return {
        "link_code": code,
        "expires_in_seconds": LINK_CODE_TTL_SECONDS,
        "expires_at": expires.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "instructions": "Enter this one-time code in LM AUTO TRADER inside MT5. It expires after 15 minutes and can be used once.",
    }


def _link_terminal(body):
    code = str(body.get("link_code", "")).strip()
    if len(code) < 40 or len(code) > 128:
        raise RequestError("Generate a valid one-time MT5 link code in LM Analyzer.")
    try:
        login_value = float(body.get("account_login"))
        if not login_value.is_integer():
            raise ValueError("integer required")
        account_login = int(login_value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RequestError("Invalid MT5 account number.") from exc
    if account_login <= 0:
        raise RequestError("Invalid MT5 account number.")
    broker_server = str(body.get("broker_server", "")).strip()[:120]
    if not broker_server:
        raise RequestError("MT5 broker server is required.")
    account_mode = str(body.get("account_mode", "")).strip().lower()
    if account_mode not in ("demo", "real", "contest"):
        raise RequestError("Invalid MT5 account type.")

    code_hash = _token_hash(code)
    code_rows = _db_request(
        "PATCH",
        _query(
            "lm_mt5_link_codes",
            code_hash="eq." + code_hash,
            consumed_at="is.null",
            expires_at="gt." + _now_iso(),
            select="id,user_id",
        ),
        {"consumed_at": _now_iso()},
        prefer="return=representation",
    )
    if not isinstance(code_rows, list) or not code_rows:
        raise RequestError("This MT5 link code is invalid, expired or already used.")
    user_id = str(code_rows[0]["user_id"])
    token = secrets.token_urlsafe(DEVICE_TOKEN_BYTES)
    token_hash = _token_hash(token)
    existing = _db_request(
        "GET",
        _query(
            "lm_mt5_devices",
            select="id,user_id",
            account_login="eq." + str(account_login),
            broker_server="eq." + broker_server,
            limit="1",
        ),
    )
    device_values = {
        "user_id": user_id,
        "account_login": account_login,
        "broker_server": broker_server,
        "account_mode": account_mode,
        "token_hash": token_hash,
        "auto_trade_enabled": False,
        "revoked_at": None,
        "last_seen_at": _now_iso(),
    }
    if isinstance(existing, list) and existing:
        current = existing[0]
        if str(current.get("user_id")) != user_id:
            raise RequestError("This MT5 account is already linked to another LM Analyzer user.")
        rows = _db_request(
            "PATCH",
            _query("lm_mt5_devices", id="eq." + str(current["id"])),
            device_values,
            prefer="return=representation",
        )
    else:
        rows = _db_request(
            "POST",
            "/rest/v1/lm_mt5_devices",
            device_values,
            prefer="return=representation",
        )
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("MT5 account link was not saved.")
    return {
        "device_token": token,
        "account_login": account_login,
        "broker_server": broker_server,
        "auto_trade_enabled": False,
        "live_trading_enabled": False,
        "message": "MT5 account linked. Auto trading remains OFF until enabled in the EA settings.",
    }


def _configure_device(device, body):
    _check_account_identity(device, body.get("account_login"), body.get("broker_server"))
    enabled = (bool(device.get("auto_trade_enabled", False)) if "auto_trade_enabled" not in body else body.get("auto_trade_enabled") is True)
    values = {
        "auto_trade_enabled": enabled,
        "risk_per_trade": _number(body.get("risk_per_trade", 0.25), "risk_per_trade", 0.1, 1.0),
        "max_daily_loss_percent": _number(body.get("max_daily_loss_percent", 2.0), "max_daily_loss_percent", 0.5, 5.0),
        "max_open_positions": _number(body.get("max_open_positions", 1), "max_open_positions", 1, 3, integer=True),
        "max_trades_per_day": _number(body.get("max_trades_per_day", 3), "max_trades_per_day", 1, 300, integer=True),
        "max_lot": _number(body.get("max_lot", 0.1), "max_lot", 0.01, 5.0),
        "min_confidence": _number(body.get("min_confidence", 75), "min_confidence", 50, 100, integer=True),
        "max_signal_age_minutes": _number(body.get("max_signal_age_minutes", 10), "max_signal_age_minutes", 1, MAX_SIGNAL_AGE_MINUTES, integer=True),
        "max_entry_deviation_points": _number(body.get("max_entry_deviation_points", 50), "max_entry_deviation_points", 1, 2000, integer=True),
        "max_spread_points": _number(body.get("max_spread_points", 50), "max_spread_points", 1, 2000, integer=True),
        "updated_at": _now_iso(),
    }
    _db_request(
        "PATCH",
        _query("lm_mt5_devices", id="eq." + str(device["id"]), revoked_at="is.null"),
        values,
        prefer="return=minimal",
    )
    return {"saved": True, "auto_trade_enabled": enabled, "live_trading_enabled": False}


def _load_candidates(device):
    max_age = int(device.get("max_signal_age_minutes") or 10)
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=max_age)).isoformat(timespec="seconds").replace("+00:00", "Z")
    jobs = _db_request(
        "GET",
        _query(
            "analysis_jobs",
            select="id,user_id,instrument,trade_focus,status,created_at,openai_response_id",
            user_id="eq." + str(device["user_id"]),
            status="eq.completed",
            created_at="gte." + cutoff,
            order="created_at.desc",
            limit="40",
        ),
    )
    if not isinstance(jobs, list) or not jobs:
        return []
    executions = _db_request(
        "GET",
        _query(
            "lm_mt5_execution_records",
            select="signal_id",
            device_id="eq." + str(device["id"]),
            created_at="gte." + (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds").replace("+00:00", "Z"),
            limit="1000",
        ),
    )
    already_claimed = {
        str(row.get("signal_id")) for row in (executions or []) if isinstance(row, dict)
    }
    candidates = []
    for job in jobs:
        if not isinstance(job, dict) or str(job.get("id")) in already_claimed:
            continue
        result = _decode_job_result(job.get("openai_response_id"))
        parsed = _eligible_signal(result, job.get("instrument"), int(device.get("min_confidence") or 75))
        if not parsed:
            continue
        try:
            created = datetime.fromisoformat(str(job.get("created_at", "")).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            epoch = int(created.timestamp())
        except (TypeError, ValueError, OverflowError):
            continue
        age = time.time() - epoch
        if age < -60 or age > max_age * 60:
            continue
        candidates.append((job, parsed, epoch))
    return candidates


def _runtime_state(device):
    """Cheap, authenticated status poll for the autonomous MT5 scalper."""
    enabled = bool(device.get("auto_trade_enabled"))
    mode = str(device.get("account_mode", "demo")).lower()
    live_enabled = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        return "STATE|AUTO_DISABLED|LIVE=0\n"
    if mode == "real" and not live_enabled:
        return "STATE|LIVE_BLOCKED|LIVE=0\n"
    if mode not in ("demo", "contest", "real"):
        return "STATE|ACCOUNT_MODE_BLOCKED|LIVE=0\n"
    return "STATE|ACTIVE|LIVE={}\n".format("1" if live_enabled else "0")


def _poll_signal(device):
    if not bool(device.get("auto_trade_enabled")):
        return "STATE|AUTO_DISABLED|LIVE=0\n"
    live_enabled = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    account_mode = str(device.get("account_mode", "demo")).lower()
    if account_mode == "real" and not live_enabled:
        return "STATE|LIVE_BLOCKED|LIVE=0\n"
    if account_mode not in ("demo", "contest", "real"):
        return "STATE|ACCOUNT_MODE_BLOCKED|LIVE=0\n"
    candidates = _load_candidates(device)
    live_value = "1" if live_enabled else "0"
    output = "STATE|ACTIVE|LIVE={}\n".format(live_value)
    if not candidates:
        return output
    job, parsed, epoch = candidates[0]
    fields = [
        "SIGNAL",
        str(job["id"]),
        parsed["instrument"],
        parsed["direction"],
        "{:.10f}".format(parsed["entry"]),
        "{:.10f}".format(parsed["stop_loss"]),
        "{:.10f}".format(parsed["take_profit_1"]),
        str(parsed["confidence"]),
        str(epoch),
    ]
    return output + "|".join(fields) + "\n"


def _claim_signal(device, body):
    signal_id = str(body.get("signal_id", "")).strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", signal_id):
        raise RequestError("Invalid signal reference.")
    if not bool(device.get("auto_trade_enabled")):
        raise RequestError("Auto trading is disabled for this MT5 account.")
    live_enabled = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    if str(device.get("account_mode", "demo")).lower() == "real" and not live_enabled:
        raise RequestError("Live trading is disabled for this service. Use an MT5 demo account.")
    jobs = _db_request(
        "GET",
        _query(
            "analysis_jobs",
            select="id,user_id,instrument,created_at,openai_response_id,status",
            id="eq." + signal_id,
            user_id="eq." + str(device["user_id"]),
            status="eq.completed",
            limit="1",
        ),
    )
    if not isinstance(jobs, list) or not jobs:
        raise RequestError("This signal is no longer available to this MT5 account.")
    job = jobs[0]
    result = _decode_job_result(job.get("openai_response_id"))
    parsed = _eligible_signal(result, job.get("instrument"), int(device.get("min_confidence") or 75))
    if not parsed:
        raise RequestError("This signal does not meet the current auto-trading rules.")
    try:
        created = datetime.fromisoformat(str(job.get("created_at", "")).replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - created).total_seconds()
    except (TypeError, ValueError, OverflowError) as exc:
        raise RequestError("This signal has an invalid timestamp and cannot be traded.") from exc
    maximum_age = int(device.get("max_signal_age_minutes") or 10) * 60
    if age_seconds < -60 or age_seconds > maximum_age:
        raise RequestError("This signal has expired and cannot be traded.")
    _db_request(
        "POST",
        "/rest/v1/lm_mt5_execution_records",
        {
            "device_id": str(device["id"]),
            "user_id": str(device["user_id"]),
            "signal_id": signal_id,
            "symbol": parsed["instrument"],
            "direction": parsed["direction"],
            "status": "claimed",
        },
        prefer="return=minimal",
    )
    return {"claimed": True}


def _report_execution(device, body):
    signal_id = str(body.get("signal_id", "")).strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", signal_id):
        raise RequestError("Invalid signal reference.")
    status = str(body.get("status", "")).strip().lower()
    if status not in ("executed", "rejected"):
        raise RequestError("Invalid execution result.")
    updates = {"status": status, "updated_at": _now_iso()}
    if status == "executed":
        updates.update({
            "order_ticket": int(_number(body.get("order_ticket", 0), "order_ticket", 1, 9223372036854775807, integer=True)),
            "position_id": int(_number(body.get("position_id", 0), "position_id", 0, 9223372036854775807, integer=True)),
            "requested_volume": _number(body.get("requested_volume"), "requested_volume", 0.001, 1000),
            "filled_volume": _number(body.get("filled_volume"), "filled_volume", 0.001, 1000),
            "fill_price": _number(body.get("fill_price"), "fill_price", 0.00000001, 100000000),
        })
    else:
        updates["reason"] = str(body.get("reason", "Trade was not executed."))[:300]
    rows = _db_request(
        "PATCH",
        _query(
            "lm_mt5_execution_records",
            device_id="eq." + str(device["id"]),
            signal_id="eq." + signal_id,
            status="eq.claimed",
            select="id",
        ),
        updates,
        prefer="return=representation",
    )
    if not isinstance(rows, list) or not rows:
        raise RequestError("Execution record was not found or has already been finalized.")
    return {"saved": True, "status": status}


def _record_deal(device, body):
    try:
        magic = int(body.get("magic_number", 0))
        deal_ticket = int(body.get("deal_ticket", 0))
        position_id = int(body.get("position_id", 0))
    except (TypeError, ValueError) as exc:
        raise RequestError("Invalid MT5 deal identifiers.") from exc
    if magic != MT5_MAGIC_NUMBER or deal_ticket <= 0 or position_id <= 0:
        raise RequestError("This MT5 deal is not identified as an LM AUTO TRADER deal.")
    try:
        deal_time = datetime.fromtimestamp(int(body.get("deal_time_epoch", 0)), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise RequestError("Invalid MT5 deal time.") from exc
    symbol = str(body.get("symbol", "")).strip()[:32]
    if not symbol:
        raise RequestError("MT5 deal symbol is missing.")
    actual_symbol = re.sub(r"[^A-Z0-9]", "", symbol.upper())
    strategy = str(body.get("strategy", "")).strip().lower()
    if strategy == "gold_scalper":
        # Autonomous scalper deals are accepted only for the linked account,
        # the configured LM magic number, and a broker-specific XAUUSD symbol.
        if not actual_symbol.startswith("XAUUSD"):
            raise RequestError("The autonomous Gold scalper can only report XAUUSD deals.")
    else:
        # Legacy signal-bridge deals must match a verified completed signal.
        execution_rows = _db_request(
            "GET",
            _query(
                "lm_mt5_execution_records",
                select="id,signal_id,symbol,status",
                device_id="eq." + str(device["id"]),
                position_id="eq." + str(position_id),
                status="eq.executed",
                limit="1",
            ),
        )
        if not isinstance(execution_rows, list) or not execution_rows:
            raise RequestError("This MT5 position is not linked to a verified LM Analyzer execution.")
        stored_symbol = re.sub(r"[^A-Z0-9]", "", str(execution_rows[0].get("symbol", "")).upper())
        if not stored_symbol or not actual_symbol.startswith(stored_symbol):
            raise RequestError("MT5 deal symbol does not match the linked LM Analyzer signal.")
    payload = {
        "device_id": str(device["id"]),
        "user_id": str(device["user_id"]),
        "account_login": int(device["account_login"]),
        "broker_server": str(device["broker_server"]),
        "deal_ticket": deal_ticket,
        "position_id": position_id,
        "symbol": symbol,
        "deal_entry": str(body.get("deal_entry", ""))[:16],
        "deal_type": str(body.get("deal_type", ""))[:16],
        "volume": _number(body.get("volume", 0), "volume", 0, 1000),
        "price": _number(body.get("price", 0), "price", 0, 100000000),
        "profit": _number(body.get("profit", 0), "profit", -1000000000, 1000000000),
        "commission": _number(body.get("commission", 0), "commission", -1000000000, 1000000000),
        "swap": _number(body.get("swap", 0), "swap", -1000000000, 1000000000),
        "deal_time": deal_time.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    try:
        _db_request("POST", "/rest/v1/lm_mt5_trade_deals", payload, prefer="return=minimal")
        return {"saved": True, "duplicate": False}
    except RequestError as exc:
        if "already been recorded" in str(exc):
            return {"saved": True, "duplicate": True}
        raise


def _record_account_snapshot(device, body):
    """Store validated MT5 account telemetry and broker-specific symbol specifications."""
    currency = str(body.get("currency", "")).strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{3,8}", currency):
        raise RequestError("Invalid MT5 account currency.")

    raw_positions = body.get("positions", [])
    if not isinstance(raw_positions, list) or len(raw_positions) > 100:
        raise RequestError("Invalid MT5 open-position snapshot.")

    positions = []
    for row in raw_positions:
        if not isinstance(row, dict):
            raise RequestError("Invalid MT5 open-position record.")
        ticket = int(_number(row.get("ticket"), "position ticket", 1, 9223372036854775807, integer=True))
        symbol = str(row.get("symbol", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", symbol):
            raise RequestError("Invalid MT5 position symbol.")
        side = str(row.get("side", "")).strip().upper()
        if side not in ("BUY", "SELL"):
            raise RequestError("Invalid MT5 position direction.")
        opened_epoch = int(_number(row.get("opened_at_epoch", 0), "position open time", 0, 4102444800, integer=True))
        positions.append({
            "ticket": ticket,
            "symbol": symbol,
            "side": side,
            "volume": _number(row.get("volume"), "position volume", 0.00000001, 1000),
            "open_price": _number(row.get("open_price"), "position open price", 0, 100000000),
            "stop_loss": _number(row.get("stop_loss", 0), "position stop loss", 0, 100000000),
            "take_profit": _number(row.get("take_profit", 0), "position take profit", 0, 100000000),
            "profit": _number(row.get("profit", 0), "position profit", -1000000000000, 1000000000000),
            "swap": _number(row.get("swap", 0), "position swap", -1000000000000, 1000000000000),
            "magic_number": int(_number(row.get("magic_number", 0), "position magic number", 0, 9223372036854775807, integer=True)),
            "opened_at": datetime.fromtimestamp(opened_epoch, timezone.utc).isoformat() if opened_epoch else None,
        })

    raw_specs = body.get("symbol_specs", {})
    if not isinstance(raw_specs, dict) or len(raw_specs) > 64:
        raise RequestError("Invalid MT5 symbol specification snapshot.")
    symbol_specs = {}
    for instrument, row in raw_specs.items():
        canonical = re.sub(r"[^A-Z0-9]", "", str(instrument).upper())
        if not re.fullmatch(r"[A-Z0-9]{3,12}", canonical) or not isinstance(row, dict):
            raise RequestError("Invalid MT5 instrument specification.")
        broker_symbol = str(row.get("symbol", "")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,32}", broker_symbol):
            raise RequestError("Invalid broker symbol in MT5 specification.")
        tick_size = _number(row.get("tick_size"), "tick size", 0.0000000001, 100000000)
        tick_loss = _number(row.get("tick_value_loss"), "tick value loss", 0.0000000001, 1000000000000)
        tick_profit = _number(row.get("tick_value_profit"), "tick value profit", 0.0000000001, 1000000000000)
        volume_step = _number(row.get("volume_step"), "volume step", 0.00000001, 1000)
        volume_min = _number(row.get("volume_min"), "minimum volume", 0.00000001, 1000)
        volume_max = _number(row.get("volume_max"), "maximum volume", volume_min, 1000000)
        if volume_max < volume_min:
            raise RequestError("MT5 maximum volume cannot be below minimum volume.")
        symbol_specs[canonical] = {
            "instrument": canonical,
            "symbol": broker_symbol,
            "tick_size": tick_size,
            "tick_value_loss": tick_loss,
            "tick_value_profit": tick_profit,
            "volume_step": volume_step,
            "volume_min": volume_min,
            "volume_max": volume_max,
        }

    payload = {
        "account_balance": _number(body.get("balance"), "account balance", 0, 1000000000000),
        "account_equity": _number(body.get("equity"), "account equity", 0, 1000000000000),
        "account_margin": _number(body.get("margin", 0), "account margin", 0, 1000000000000),
        "account_free_margin": _number(body.get("free_margin", 0), "free margin", -1000000000000, 1000000000000),
        "account_floating_profit": _number(body.get("floating_profit", 0), "floating profit", -1000000000000, 1000000000000),
        "account_currency": currency,
        "account_positions": positions,
        "account_symbol_specs": symbol_specs,
        "account_ea_auto_trade_enabled": body.get("ea_auto_trade_enabled") is True,
        "account_snapshot_at": _now_iso(),
    }
    rows = _db_request(
        "PATCH",
        _query("lm_mt5_devices", id="eq." + str(device["id"]), revoked_at="is.null"),
        payload,
        prefer="return=representation",
    )
    if not isinstance(rows, list) or not rows:
        raise RequestError("MT5 account snapshot could not be stored for this linked terminal.")
    return {
        "saved": True,
        "position_count": len(positions),
        "symbol_spec_count": len(symbol_specs),
        "updated_at": payload["account_snapshot_at"],
    }


def _user_symbol_spec(user, body):
    """Return only the authenticated user's fresh broker spec for one instrument."""
    instrument = re.sub(r"[^A-Z0-9]", "", str(body.get("instrument", "")).upper())
    if not re.fullmatch(r"[A-Z0-9]{3,12}", instrument):
        raise RequestError("Select a valid instrument before requesting its MT5 specification.")

    rows = _db_request(
        "GET",
        _query(
            "lm_mt5_devices",
            select="id,account_currency,account_symbol_specs,account_snapshot_at",
            user_id="eq." + str(user["id"]),
            revoked_at="is.null",
            order="created_at.desc",
            limit="5",
        ),
    )
    if not isinstance(rows, list) or not rows:
        return {
            "available": False,
            "reason": "mt5_not_linked",
            "message": "Link your MT5 account in LM AUTO TRADER and keep the terminal connected to sync exact broker specifications.",
        }

    device = rows[0]
    try:
        stamp = datetime.fromisoformat(str(device.get("account_snapshot_at") or "").replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (TypeError, ValueError, OverflowError):
        age_seconds = float("inf")
    if age_seconds < 0 or age_seconds > 90:
        return {
            "available": False,
            "reason": "mt5_snapshot_stale",
            "message": "The MT5 symbol feed is stale. Keep LM AUTO TRADER running in the terminal, then refresh the Risk Calculator.",
        }

    specs = device.get("account_symbol_specs")
    spec = specs.get(instrument) if isinstance(specs, dict) else None
    if not isinstance(spec, dict):
        return {
            "available": False,
            "reason": "symbol_not_reported",
            "message": "The linked MT5 terminal has not reported this symbol. Make sure the instrument is available in the broker's Market Watch, then refresh.",
            "account_currency": str(device.get("account_currency") or ""),
            "updated_at": device.get("account_snapshot_at"),
        }

    return {
        "available": True,
        "instrument": instrument,
        "account_currency": str(device.get("account_currency") or ""),
        "symbol_spec": spec,
        "updated_at": device.get("account_snapshot_at"),
    }


def _ensure_session_start_allowed(device):
    snapshot_at = device.get("account_snapshot_at")
    try:
        stamp = datetime.fromisoformat(str(snapshot_at).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (TypeError, ValueError):
        age = float("inf")
    if age > 90:
        raise RequestError("The MT5 account feed is not live. Keep the terminal and LM AUTO TRADER EA running, then refresh.")
    if device.get("account_ea_auto_trade_enabled") is not True:
        raise RequestError("Enable InpEnableAutoTrading in the LM AUTO TRADER EA inputs, then start the session here.")
    live_enabled = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    if str(device.get("account_mode", "demo")).lower() == "real" and not live_enabled:
        raise RequestError("Real-account execution is disabled by the server. Connect a demo account for validation.")


def _set_user_session(user, body, enabled):
    """Start/stop new EA entries without resetting any stored risk settings."""
    params = {
        "select": "id,account_login,broker_server,account_mode,risk_per_trade,max_daily_loss_percent,"
                  "max_open_positions,max_trades_per_day,max_lot,min_confidence,max_signal_age_minutes,"
                  "max_entry_deviation_points,max_spread_points,account_snapshot_at,"
                  "account_ea_auto_trade_enabled,revoked_at",
        "user_id": "eq." + str(user["id"]),
        "revoked_at": "is.null",
        "order": "created_at.desc",
        "limit": "1",
    }
    device_id = str(body.get("device_id", "")).strip()
    if device_id:
        params["id"] = "eq." + device_id
    devices = _db_request("GET", _query("lm_mt5_devices", **params))
    if not isinstance(devices, list) or not devices:
        raise RequestError("No active MT5 terminal is linked to this LM Analyzer account.")
    device = devices[0]

    if enabled:
        _ensure_session_start_allowed(device)

    settings = {key: device.get(key) for key in (
        "account_login", "broker_server", "risk_per_trade", "max_daily_loss_percent",
        "max_open_positions", "max_trades_per_day", "max_lot", "min_confidence",
        "max_signal_age_minutes", "max_entry_deviation_points", "max_spread_points",
    )}
    settings["auto_trade_enabled"] = bool(enabled)
    result = _configure_device(device, settings)
    result["device_id"] = str(device["id"])
    result["session"] = {"status": "active" if enabled else "stopped"}
    result["message"] = (
        "New MT5 entries are enabled. Existing risk limits remain in force."
        if enabled else
        "New MT5 entries are stopped. Existing positions remain under MT5 protective management."
    )
    return result


def _revoke_user_devices(user):
    _db_request(
        "PATCH",
        _query("lm_mt5_devices", user_id="eq." + str(user["id"]), revoked_at="is.null"),
        {"revoked_at": _now_iso(), "auto_trade_enabled": False},
        prefer="return=minimal",
    )
    return {"revoked": True}



def _user_dashboard(user):
    """Return the account owner's MT5 device and verified execution ledger."""
    user_id = str(user["id"])
    devices = _db_request(
        "GET",
        _query(
            "lm_mt5_devices",
            select="id,user_id,account_login,broker_server,account_mode,auto_trade_enabled,risk_per_trade,max_daily_loss_percent,max_open_positions,max_trades_per_day,max_lot,min_confidence,max_signal_age_minutes,max_entry_deviation_points,max_spread_points,created_at,updated_at,last_seen_at,revoked_at,account_balance,account_equity,account_margin,account_free_margin,account_floating_profit,account_currency,account_positions,account_snapshot_at,account_ea_auto_trade_enabled",
            user_id="eq." + user_id,
            revoked_at="is.null",
            order="created_at.desc",
            limit="5",
        ),
    )
    device = devices[0] if isinstance(devices, list) and devices else None
    if not device:
        return {
            "connected": False,
            "device": None,
            "telemetry_status": "not_connected",
            "session": {"status": "stopped"},
            "risk_config": None,
            "executions": [],
            "recent_deals": [],
            "ai_decisions": [],
            "account": None,
            "open_positions": [],
        }

    last_seen = device.get("last_seen_at")
    telemetry_status = "not_connected"
    if last_seen:
        try:
            stamp = datetime.fromisoformat(str(last_seen).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - stamp).total_seconds()
            telemetry_status = "live" if age <= 90 else "stale"
        except (TypeError, ValueError, OverflowError):
            telemetry_status = "unknown"

    account_positions = device.get("account_positions")
    if not isinstance(account_positions, list):
        account_positions = []
    account = None
    if device.get("account_snapshot_at"):
        snapshot_stale = True
        try:
            snapshot_stamp = datetime.fromisoformat(str(device["account_snapshot_at"]).replace("Z", "+00:00"))
            if snapshot_stamp.tzinfo is None:
                snapshot_stamp = snapshot_stamp.replace(tzinfo=timezone.utc)
            snapshot_stale = (datetime.now(timezone.utc) - snapshot_stamp).total_seconds() > 90
        except (TypeError, ValueError, OverflowError):
            snapshot_stale = True
        account = {
            "balance": device.get("account_balance"),
            "equity": device.get("account_equity"),
            "margin": device.get("account_margin"),
            "free_margin": device.get("account_free_margin"),
            "floating_profit": device.get("account_floating_profit"),
            "currency": device.get("account_currency") or "USD",
            "positions": account_positions,
            "updated_at": device.get("account_snapshot_at"),
            "stale": snapshot_stale,
            "ea_auto_trade_enabled": device.get("account_ea_auto_trade_enabled") is True,
        }

    executions = _db_request(
        "GET",
        _query(
            "lm_mt5_execution_records",
            select="id,signal_id,symbol,direction,status,order_ticket,position_id,requested_volume,filled_volume,fill_price,reason,created_at,updated_at",
            device_id="eq." + str(device["id"]),
            order="created_at.desc",
            limit="30",
        ),
    )
    deals = _db_request(
        "GET",
        _query(
            "lm_mt5_trade_deals",
            select="deal_ticket,position_id,symbol,deal_entry,deal_type,volume,price,profit,commission,swap,deal_time,created_at",
            device_id="eq." + str(device["id"]),
            order="deal_time.desc",
            limit="30",
        ),
    )
    jobs = _db_request(
        "GET",
        _query(
            "analysis_jobs",
            select="id,instrument,trade_focus,status,created_at,openai_response_id",
            user_id="eq." + user_id,
            status="eq.completed",
            order="created_at.desc",
            limit="20",
        ),
    )
    decisions = []
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict):
            continue
        result = _decode_job_result(job.get("openai_response_id")) or {}
        signal = str(result.get("signal") or result.get("direction") or "WAIT").upper()
        decisions.append({
            "id": str(job.get("id") or ""),
            "instrument": str(job.get("instrument") or result.get("instrument") or "—"),
            "signal": signal if signal in ("BUY", "SELL", "NO TRADE", "WAIT") else "WAIT",
            "confidence": result.get("confidence"),
            "reasoning": str(result.get("reasoning") or result.get("market_analysis") or result.get("explanation") or "")[:1200],
            "created_at": job.get("created_at"),
            "execution_status": "Recorded in MT5 ledger" if any(
                str(row.get("signal_id")) == str(job.get("id")) for row in (executions or []) if isinstance(row, dict)
            ) else "Not executed",
        })

    safe_device = {k: device.get(k) for k in (
        "id", "account_login", "broker_server", "account_mode", "auto_trade_enabled",
        "risk_per_trade", "max_daily_loss_percent", "max_open_positions",
        "max_trades_per_day", "max_lot", "min_confidence",
        "max_signal_age_minutes", "max_entry_deviation_points",
        "max_spread_points", "created_at", "updated_at", "last_seen_at", "account_snapshot_at",
    )}
    return {
        "connected": True,
        "device": safe_device,
        "telemetry_status": telemetry_status,
        "session": {"status": "active" if device.get("auto_trade_enabled") else "stopped"},
        "risk_config": {k: device.get(k) for k in (
            "risk_per_trade", "max_daily_loss_percent", "max_open_positions",
            "max_trades_per_day", "max_lot", "min_confidence",
            "max_signal_age_minutes", "max_entry_deviation_points", "max_spread_points",
        )},
        "account": account,
        "open_positions": account_positions,
        "executions": executions if isinstance(executions, list) else [],
        "recent_deals": deals if isinstance(deals, list) else [],
        "ai_decisions": decisions,
        "message": "Dashboard values reflect the latest validated snapshot from the linked MT5 terminal. Check the snapshot timestamp before relying on live account figures.",
    }


def _configure_user_device(user, body):
    user_id = str(user["id"])
    device_id = str(body.get("device_id", "")).strip()
    params = {
        "select": "id,user_id,account_login,broker_server,account_mode,auto_trade_enabled,risk_per_trade,max_daily_loss_percent,max_open_positions,max_trades_per_day,max_lot,min_confidence,max_signal_age_minutes,max_entry_deviation_points,max_spread_points,account_snapshot_at,account_ea_auto_trade_enabled,revoked_at",
        "user_id": "eq." + user_id,
        "revoked_at": "is.null",
        "order": "created_at.desc",
        "limit": "5",
    }
    if device_id:
        params["id"] = "eq." + device_id
    devices = _db_request("GET", _query("lm_mt5_devices", **params))
    if not isinstance(devices, list) or not devices:
        raise RequestError("No active MT5 terminal is linked to this LM Analyzer account.")
    device = devices[0]
    if body.get("auto_trade_enabled") is True:
        _ensure_session_start_allowed(device)
    result = _configure_device(device, body)
    result["device_id"] = str(device["id"])
    return result


def _vps_risk_settings(body):
    """Validate configurable basket settings, excluding the request-routing action."""
    if not isinstance(body, dict) or not body:
        raise RequestError("Change at least one LM AUTO TRADER setting before saving.")
    # The API body includes action='vps_configure'. It selects the route and is
    # not a risk setting, so remove only that field before strict validation.
    settings = {key: value for key, value in body.items() if key != "action"}
    if not settings:
        raise RequestError("Change at least one LM AUTO TRADER setting before saving.")
    try:
        return validate_risk_settings(settings, partial=True)
    except ValueError as exc:
        raise RequestError(str(exc)) from exc


def _sanitize_vps_response(value):
    """Never reflect submitted secrets back to the browser."""
    if isinstance(value, dict):
        blocked = {"password", "master_password", "investor_password", "credentials", "secret", "token"}
        return {str(k): _sanitize_vps_response(v) for k, v in value.items() if str(k).lower() not in blocked}
    if isinstance(value, list):
        return [_sanitize_vps_response(item) for item in value[:200]]
    return value


def _vps_request(action, user, payload=None, allow_unconfigured=False):
    """Relay authenticated account operations to the dedicated Windows MT5 VPS.

    Broker passwords are not stored in Supabase by this API. They are forwarded
    over HTTPS only when the operator has configured the private VPS connector.
    """
    # Vercel applies changed project environment variables only to new deployments.
    base = os.environ.get("LM_MT5_VPS_URL", "").strip().rstrip("/")
    secret = os.environ.get("LM_MT5_VPS_SECRET", "").strip()
    if not base or not secret:
        if allow_unconfigured:
            return {
                "configured": False,
                "connected": False,
                "status": "vps_not_configured",
                "message": "The Windows MT5 VPS connector has not been configured yet. No broker credentials were stored.",
            }
        raise RuntimeError("The Windows MT5 VPS connector is not configured. No broker credentials were stored.")
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError("LM_MT5_VPS_URL must be a valid HTTPS endpoint.")
    request_body = {
        "action": str(action),
        "user_id": str(user["id"]),
        "payload": payload if isinstance(payload, dict) else {},
    }
    request = urllib.request.Request(
        base + "/api/lm-mt5",
        data=json.dumps(request_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-LM-VPS-Secret": secret,
            "Cache-Control": "no-store",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=50) as response:
            raw = response.read(128 * 1024).decode("utf-8", errors="replace")
            result = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw_detail = exc.read(16 * 1024).decode("utf-8", errors="replace")
            parsed_detail = json.loads(raw_detail) if raw_detail else {}
            if isinstance(parsed_detail, dict):
                detail = str(parsed_detail.get("error") or parsed_detail.get("message") or "")[:300]
        except Exception:
            detail = ""
        if exc.code in (401, 403):
            raise RuntimeError("The Windows MT5 VPS rejected the connector authentication.") from exc
        if exc.code == 404:
            raise RuntimeError("The Windows MT5 VPS is reachable but its LM AUTO TRADER connector route is missing.") from exc
        if detail:
            raise RuntimeError("The Windows MT5 VPS rejected the request: " + detail) from exc
        raise RuntimeError("The Windows MT5 VPS could not complete the request (HTTP {}).".format(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        # A public /health request can succeed while the authenticated POST
        # fails from the Vercel runtime. Probe health only on failure so we
        # can distinguish VPS/network reachability from the connector POST.
        reason = getattr(exc, "reason", exc)
        reason_text = str(reason).replace("\\r", " ").replace("\\n", " ")[:180]
        host = parsed.hostname or "configured VPS"
        health_status = None
        health_detail = ""
        try:
            health_request = urllib.request.Request(
                base + "/health",
                headers={"Accept": "application/json", "Cache-Control": "no-cache"},
                method="GET",
            )
            with urllib.request.urlopen(health_request, timeout=3) as health_response:
                health_status = int(health_response.status)
                health_detail = health_response.read(2048).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as health_exc:
            health_status = int(health_exc.code)
        except Exception as health_exc:
            health_detail = str(getattr(health_exc, "reason", health_exc)).replace("\\r", " ").replace("\\n", " ")[:140]

        if health_status == 200:
            message = (
                "VPS HTTPS health check succeeded (HTTP 200), but the authenticated "
                "LM AUTO TRADER request failed. Host: {}. POST error: {}."
            ).format(host, reason_text)
        else:
            message = (
                "VPS HTTPS request failed. Host: {}. POST error: {}. "
                "Health probe status: {}{}."
            ).format(
                host,
                reason_text,
                health_status if health_status is not None else "unreachable",
                ("; " + health_detail[:140]) if health_detail else "",
            )
        print("LM VPS NETWORK DIAGNOSTIC: " + message, flush=True)
        raise RuntimeError(message) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("The Windows MT5 VPS returned an invalid response.") from exc
    if not isinstance(result, dict):
        raise RuntimeError("The Windows MT5 VPS returned an invalid response.")
    return _sanitize_vps_response(result)


def _vps_connect_payload(body):
    broker = str(body.get("broker_name", "")).strip()[:100]
    server = str(body.get("broker_server", "")).strip()[:160]
    password = body.get("password")
    if not broker:
        raise RequestError("Choose or search for your broker.")
    if not server:
        raise RequestError("Select or enter the exact MT5 broker server.")
    try:
        login_value = float(body.get("account_login"))
        if not login_value.is_integer():
            raise ValueError("integer required")
        login = int(login_value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise RequestError("Enter a valid MT5 account login number.") from exc
    if login <= 0:
        raise RequestError("Enter a valid MT5 account login number.")
    if not isinstance(password, str) or not password or len(password) > 256:
        raise RequestError("Enter your MT5 trading password.")
    # Do not trust a client-side Demo/Real selector as account truth.
    # The VPS detects the actual mode from MT5 account_info() after login.
    supplied_mode = str(body.get("account_mode", "auto")).strip().lower()
    if supplied_mode not in ("demo", "real", "auto"):
        raise RequestError("Account type must be Demo, Real, or automatic detection.")
    return {
        "broker_name": broker,
        "broker_server": server,
        "account_login": login,
        "password": password,
        "account_mode": "auto",
        "confirm_real_account": body.get("confirm_real_account") is True,
    }



class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _text_response(self, 204, "")

    def do_GET(self):
        try:
            action = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("action", [""])[0]
            if action not in ("poll", "runtime_state"):
                json_response(self, 405, {"error": "Use POST for this action."})
                return
            device = _read_device(self)
            parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            _check_account_identity(
                device,
                parsed.get("account_login", [None])[0] or self.headers.get("X-LM-Account-Login"),
                parsed.get("broker_server", [None])[0] or self.headers.get("X-LM-Broker-Server"),
            )
            if action == "runtime_state":
                _text_response(self, 200, _runtime_state(device))
            else:
                _text_response(self, 200, _poll_signal(device))
        except RequestError as exc:
            _text_response(self, 401, "STATE|UNAUTHORIZED|{}\n".format(str(exc).replace("|", "/")))
        except RuntimeError as exc:
            _text_response(self, 503, "STATE|BACKEND_UNAVAILABLE|{}\n".format(str(exc).replace("|", "/")))
        except Exception:
            _text_response(self, 500, "STATE|ERROR|Trading signal request failed.\n")

    def do_POST(self):
        try:
            body = _json_body(self)
            action = str(body.get("action", "")).strip().lower()
            if action in ("vps_dashboard", "broker_servers", "vps_connect", "vps_disconnect", "vps_session_start", "vps_session_stop", "vps_configure"):
                user = verify_access_token(extract_bearer_token(self))
                if action == "vps_dashboard":
                    result = _vps_request("dashboard", user, allow_unconfigured=True)
                elif action == "broker_servers":
                    broker = str(body.get("broker_name", "")).strip()[:100]
                    if not broker:
                        raise RequestError("Choose or search for your broker first.")
                    result = _vps_request("broker_servers", user, {"broker_name": broker})
                elif action == "vps_connect":
                    result = _vps_request("connect", user, _vps_connect_payload(body))
                elif action == "vps_disconnect":
                    result = _vps_request("disconnect", user, {})
                elif action == "vps_session_start":
                    current = _vps_request("dashboard", user)
                    account = current.get("account") if isinstance(current.get("account"), dict) else {}
                    device = current.get("device") if isinstance(current.get("device"), dict) else {}
                    account_mode = str(
                        device.get("account_mode")
                        or current.get("account_mode")
                        or account.get("account_mode")
                        or account.get("mode")
                        or "demo"
                    ).strip().lower()
                    live_enabled = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
                    if account_mode == "real" and not live_enabled:
                        raise RequestError("Real-account trading is disabled by the LM Analyzer server. Demo trading only.")
                    result = _vps_request("session_start", user, {})
                elif action == "vps_session_stop":
                    result = _vps_request("session_stop", user, {})
                else:
                    payload = _vps_risk_settings(body)
                    result = _vps_request("configure", user, payload)
                json_response(self, 200, result)
                return

            if action == "create_link_code":
                user = verify_access_token(extract_bearer_token(self))
                json_response(self, 200, _create_link_code(user))
                return
            if action == "link":
                json_response(self, 200, _link_terminal(body))
                return
            if action == "revoke_all":
                user = verify_access_token(extract_bearer_token(self))
                json_response(self, 200, _revoke_user_devices(user))
                return
            if action == "dashboard":
                user = verify_access_token(extract_bearer_token(self))
                json_response(self, 200, _user_dashboard(user))
                return
            if action == "symbol_specs":
                user = verify_access_token(extract_bearer_token(self))
                json_response(self, 200, _user_symbol_spec(user, body))
                return
            if action == "configure_user_device":
                user = verify_access_token(extract_bearer_token(self))
                json_response(self, 200, _configure_user_device(user, body))
                return
            if action in ("session_start", "session_stop"):
                user = verify_access_token(extract_bearer_token(self))
                json_response(self, 200, _set_user_session(user, body, action == "session_start"))
                return

            device = _read_device(self)
            _check_account_identity(device, body.get("account_login"), body.get("broker_server"))
            if action == "configure":
                json_response(self, 200, _configure_device(device, body))
            elif action == "claim":
                json_response(self, 200, _claim_signal(device, body))
            elif action == "report":
                json_response(self, 200, _report_execution(device, body))
            elif action == "deal":
                json_response(self, 200, _record_deal(device, body))
            elif action == "account_snapshot":
                json_response(self, 200, _record_account_snapshot(device, body))
            else:
                json_response(self, 400, {"error": "Unknown MT5 action."})
        except RequestError as exc:
            json_response(self, 400, {"error": str(exc)})
        except ValueError as exc:
            json_response(self, 401, {"error": str(exc) or "Your session is invalid."})
        except RuntimeError as exc:
            json_response(self, 503, {"error": str(exc) or "MT5 service is temporarily unavailable."})
        except Exception:
            json_response(self, 500, {"error": "MT5 service could not complete the request."})

    def log_message(self, *_args):
        return


def handler_entrypoint(request, context=None):
    return handler
