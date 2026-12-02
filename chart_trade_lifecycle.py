"""Persistent state rules for screenshot-based LM Analyzer trade recommendations.

This is not a broker connector. It tracks AI recommendations and compares later
uploaded chart observations so repeated screenshots cannot create duplicate
orders or silently reverse an active recommendation.
"""
import math
import re
import uuid
from datetime import datetime, timedelta, timezone


ACTIVE_STATES = {
    "PENDING",
    "RECOMMENDED",
    "TRIGGERED",
    "TARGET1_REACHED",
    "TARGET2_REACHED",
    "CANCEL_REQUIRED",
    "STOP_CONFIRM_REQUIRED",
}
TERMINAL_STATES = {"CLEAR", "STOPPED", "INVALIDATED", "CANCELLED", "CLOSED"}


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        number = float(raw.replace(",", ""))
        if math.isfinite(number):
            return number
    except ValueError:
        pass
    match = re.search(r"[-+]?(?:\d+\.?\d*|\.\d+)", raw.replace(",", ""))
    if not match:
        return None
    try:
        number = float(match.group(0))
        return number if math.isfinite(number) else None
    except ValueError:
        return None


def _chart_time(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    candidate = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
        return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed
    except ValueError:
        pass
    for pattern in (
        "%Y.%m.%d %H:%M",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
        "%d.%m.%Y %H:%M",
        "%b %d %Y %H:%M",
    ):
        try:
            return datetime.strptime(raw, pattern)
        except ValueError:
            continue
    return None


def _is_newer_chart(previous_time, current_time):
    current = _chart_time(current_time)
    if current is None:
        return False
    previous = _chart_time(previous_time)
    if previous is None:
        return True
    return current > previous


def _add_warning(result, message):
    warnings = list(result.get("warnings") or [])
    if message and message not in warnings:
        warnings.append(message)
    result["warnings"] = warnings
    result["trade_lifecycle_message"] = message
    result["data_analysis"] = (str(result.get("data_analysis", "")).strip()
                               + ("\n" if result.get("data_analysis") else "")
                               + "TRADE LIFECYCLE: " + message)
    result["explanation"] = (str(result.get("explanation", "")).strip()
                             + ("\n" if result.get("explanation") else "")
                             + message)


def _clear_new_trade(result, message, status="NO TRADE"):
    result["signal"] = "NO TRADE"
    result["setup_status"] = "INVALID"
    result["order_type"] = "NONE"
    result["entry"] = ""
    result["stop_loss"] = ""
    result["take_profit_1"] = ""
    result["take_profit_2"] = ""
    result["risk_reward"] = ""
    result["trade_lifecycle_status"] = status
    _add_warning(result, message)
    return result


def _valid_candidate(result):
    # A fresh setup requires an explicit NEW_SETUP review decision. An
    # ambiguous or maintain/cancel response must never create a new order.
    if str(result.get("setup_review_action", "")).upper() != "NEW_SETUP":
        return False
    direction = str(result.get("signal", "")).upper()
    if direction not in {"BUY", "SELL"}:
        return False
    if str(result.get("setup_status", "")).upper() not in {"READY", "WAITING", "LATE ENTRY"}:
        return False
    order_type = str(result.get("order_type", "")).upper()
    if order_type not in {"MARKET", "LIMIT", "STOP"}:
        return False
    entry = _number(result.get("entry"))
    stop = _number(result.get("stop_loss"))
    tp1 = _number(result.get("take_profit_1"))
    tp2 = _number(result.get("take_profit_2"))
    current = _number(result.get("observed_current_price"))
    high = _number(result.get("observed_latest_15m_high"))
    low = _number(result.get("observed_latest_15m_low"))
    candle_time = _chart_time(result.get("observed_latest_15m_time"))
    if (entry is None or stop is None or tp1 is None or current is None
            or high is None or low is None or high < low
            or not low <= current <= high or candle_time is None):
        return False
    if direction == "BUY":
        if not stop < entry < tp1:
            return False
        if tp2 is not None and tp2 <= tp1:
            return False
    else:
        if not stop > entry > tp1:
            return False
        if tp2 is not None and tp2 >= tp1:
            return False
    # Do not create a pending order that is already on the triggered side or
    # has already been touched inside the latest visible M15 candle.
    if order_type != "MARKET":
        if direction == "BUY":
            if order_type == "LIMIT" and (current <= entry or low <= entry):
                return False
            if order_type == "STOP" and (current >= entry or high >= entry):
                return False
        else:
            if order_type == "LIMIT" and (current >= entry or high >= entry):
                return False
            if order_type == "STOP" and (current <= entry or low <= entry):
                return False
    return True


def _new_state(result, user_id, instrument, job_nonce):
    direction = str(result["signal"]).upper()
    order_type = str(result["order_type"]).upper()
    status = "PENDING" if order_type in {"LIMIT", "STOP"} else "RECOMMENDED"
    trade_focus = str(result.get("trade_horizon") or "DAY TRADE").upper()
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    # Pending limits/stops expire by trade focus so missed retraces are not left live forever.
    pending_lifetime_minutes = {"SCALP": 45, "DAY TRADE": 240, "SWING": 1440}.get(trade_focus, 240)
    expires_at = (now_dt + timedelta(minutes=pending_lifetime_minutes)).isoformat() if status == "PENDING" else None
    return {
        "setup_id": str(uuid.uuid4()),
        "user_id": str(user_id),
        "instrument": str(instrument).upper(),
        "trade_focus": trade_focus,
        "status": status,
        "direction": direction,
        "order_type": order_type,
        "entry": _number(result.get("entry")),
        "stop_loss": _number(result.get("stop_loss")),
        "take_profit_1": _number(result.get("take_profit_1")),
        "take_profit_2": _number(result.get("take_profit_2")),
        "expires_at": expires_at,
        "last_chart_bar_time": str(result.get("observed_latest_15m_time") or "").strip(),
        "last_observed_current_price": _number(result.get("observed_current_price")),
        "last_observed_15m_high": _number(result.get("observed_latest_15m_high")),
        "last_observed_15m_low": _number(result.get("observed_latest_15m_low")),
        "last_job_nonce": str(job_nonce),
        "revision": 1,
        "created_at": now,
        "updated_at": now,
        "metadata": {
            "confidence": int(result.get("confidence") or 0),
            "trade_idea": str(result.get("trade_idea") or "")[:500],
            "invalidation": str(result.get("invalidation") or "")[:300],
            "display_entry": str(result.get("entry") or "")[:100],
            "display_stop_loss": str(result.get("stop_loss") or "")[:100],
            "display_take_profit_1": str(result.get("take_profit_1") or "")[:100],
            "display_take_profit_2": str(result.get("take_profit_2") or "")[:100],
        },
    }


def _existing_fields(result, previous, status, message, *, pending=False):
    result["trade_lifecycle_status"] = status
    result["previous_setup"] = {
        "setup_id": previous.get("setup_id"),
        "status": status,
        "direction": previous.get("direction"),
        "order_type": previous.get("order_type"),
        "entry": previous.get("entry"),
        "stop_loss": previous.get("stop_loss"),
        "take_profit_1": previous.get("take_profit_1"),
        "take_profit_2": previous.get("take_profit_2"),
    }
    # The result card is an action surface. Display WAIT so a maintained
    # recommendation is never mistaken for a fresh order to place again.
    # The original direction and levels remain visible in previous_setup and
    # in the persistent Current Trade Setup panel.
    result["signal"] = "WAIT"
    result["previous_direction"] = str(previous.get("direction") or "")
    metadata = previous.get("metadata") if isinstance(previous.get("metadata"), dict) else {}
    result["entry"] = str(metadata.get("display_entry") or previous.get("entry") or "")
    result["stop_loss"] = str(metadata.get("display_stop_loss") or previous.get("stop_loss") or "")
    result["take_profit_1"] = str(metadata.get("display_take_profit_1") or previous.get("take_profit_1") or "")
    result["take_profit_2"] = str(metadata.get("display_take_profit_2") or previous.get("take_profit_2") or "")
    if metadata.get("trade_idea"):
        result["trade_idea"] = str(metadata.get("trade_idea"))
    result["setup_status"] = "WAITING"
    result["order_type"] = "WAIT"
    _add_warning(result, message)
    return result


def _retired_zone_is_repeated(previous, result):
    old_entry = _number(previous.get("entry"))
    old_stop = _number(previous.get("stop_loss"))
    new_entry = _number(result.get("entry"))
    if old_entry is None or old_stop is None or new_entry is None:
        return True
    old_risk = abs(old_entry - old_stop)
    tolerance = max(old_risk * 1.25, abs(old_entry) * 0.0001, 0.00000001)
    return min(abs(new_entry - old_entry), abs(new_entry - old_stop)) <= tolerance


def _bar_touches(previous, result):
    direction = str(previous.get("direction") or "").upper()
    order_type = str(previous.get("order_type") or "").upper()
    entry = _number(previous.get("entry"))
    stop = _number(previous.get("stop_loss"))
    tp1 = _number(previous.get("take_profit_1"))
    tp2 = _number(previous.get("take_profit_2"))
    current = _number(result.get("observed_current_price"))
    high = _number(result.get("observed_latest_15m_high"))
    low = _number(result.get("observed_latest_15m_low"))
    if current is None or high is None or low is None or high < low:
        return None
    if direction == "BUY":
        stop_hit = stop is not None and (low <= stop or current <= stop)
        tp2_hit = tp2 is not None and (high >= tp2 or current >= tp2)
        tp1_hit = tp1 is not None and (high >= tp1 or current >= tp1)
        entry_hit = entry is not None and (
            (low <= entry) if order_type == "LIMIT"
            else (high >= entry) if order_type == "STOP"
            else True
        )
    elif direction == "SELL":
        stop_hit = stop is not None and (high >= stop or current >= stop)
        tp2_hit = tp2 is not None and (low <= tp2 or current <= tp2)
        tp1_hit = tp1 is not None and (low <= tp1 or current <= tp1)
        entry_hit = entry is not None and (
            (high >= entry) if order_type == "LIMIT"
            else (low <= entry) if order_type == "STOP"
            else True
        )
    else:
        return None
    observed = str(result.get("observed_previous_setup_event") or "UNCERTAIN").upper()
    stop_hit = stop_hit or observed == "STOP_TOUCHED"
    tp2_hit = tp2_hit or observed == "TP2_TOUCHED"
    tp1_hit = tp1_hit or observed == "TP1_TOUCHED"
    entry_hit = entry_hit or observed == "ENTRY_TOUCHED"
    return {
        "stop_hit": bool(stop_hit),
        "tp2_hit": bool(tp2_hit),
        "tp1_hit": bool(tp1_hit),
        "entry_hit": bool(entry_hit),
        "current": current,
        "high": high,
        "low": low,
    }


def apply_setup_lifecycle(previous, result, user_id, instrument, job_nonce):
    """Reconcile one AI result with the prior setup; return (result, state)."""
    result = dict(result)
    previous = previous if isinstance(previous, dict) else None
    action = str(result.get("setup_review_action", "UNCERTAIN")).upper()
    observed_event = str(result.get("observed_previous_setup_event", "UNCERTAIN")).upper()
    chart_time = str(result.get("observed_latest_15m_time") or "").strip()

    if not previous:
        if not _valid_candidate(result):
            return _clear_new_trade(
                result,
                "NO TRADE. The analysis did not pass the server-side setup, price and pending-entry checks. Wait for a fresh, readable chart.",
                "NO_ACTIVE_SETUP",
            ), None
        state = _new_state(result, user_id, instrument, job_nonce)
        result["trade_lifecycle_status"] = state["status"]
        result["trade_lifecycle_setup_id"] = state["setup_id"]
        _add_warning(
            result,
            "NEW SETUP RECORDED. LM Analyzer tracks this recommendation across uploads, "
            "but does not know whether you placed or filled it at your broker. Verify execution in MT5.",
        )
        return result, state

    status = str(previous.get("status") or "").upper()
    last_time = str(previous.get("last_chart_bar_time") or "").strip()
    chart_advanced = _is_newer_chart(last_time, chart_time)

    # Pending limits/stops expire by trade focus. Expiry never cancels a broker
    # order; it moves the setup to CANCEL_REQUIRED until the user confirms MT5.
    if status == "PENDING":
        raw_expiry = str(previous.get("expires_at") or "").strip()
        try:
            expiry = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            expiry = None
        if expiry is not None and datetime.now(timezone.utc) >= expiry.astimezone(timezone.utc):
            expired_state = dict(previous)
            expired_state.update({
                "status": "CANCEL_REQUIRED",
                "last_job_nonce": str(job_nonce),
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "revision": int(previous.get("revision") or 1) + 1,
            })
            result["previous_setup"] = {
                "setup_id": previous.get("setup_id"),
                "direction": previous.get("direction"),
                "entry": previous.get("entry"),
                "stop_loss": previous.get("stop_loss"),
                "take_profit_1": previous.get("take_profit_1"),
                "take_profit_2": previous.get("take_profit_2"),
                "expires_at": raw_expiry,
            }
            message = (
                "PENDING SETUP EXPIRED. The market did not return to the planned entry within its allowed window. "
                "Cancel the old pending order in MT5, or confirm it was never placed. Do not chase the missed zone."
            )
            return _clear_new_trade(result, message, "CANCEL_REQUIRED"), expired_state

    # Active recommendations always take precedence over a newly generated idea.
    if status in ACTIVE_STATES:
        if not chart_advanced:
            message = (
                "EXISTING SETUP PRESERVED — this upload is the same or an older 15M chart snapshot, "
                "or its candle timestamp cannot be verified. No duplicate or replacement order was generated."
            )
            return _existing_fields(
                result, previous, status, message,
                pending=status == "PENDING",
            ), dict(previous)

        touches = _bar_touches(previous, result)
        if touches is None:
            message = (
                "EXISTING SETUP PRESERVED — the latest 15M price/candle values could not be verified. "
                "Do not create another order until the existing setup is reconciled against a clear, newer chart."
            )
            return _existing_fields(
                result, previous, status, message,
                pending=status == "PENDING",
            ), dict(previous)

        new_state = dict(previous)
        new_state.update({
            "last_chart_bar_time": chart_time,
            "last_observed_current_price": touches["current"],
            "last_observed_15m_high": touches["high"],
            "last_observed_15m_low": touches["low"],
            "last_job_nonce": str(job_nonce),
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "revision": int(previous.get("revision") or 1) + 1,
        })

        if status == "STOP_CONFIRM_REQUIRED":
            message = (
                "STOP LEVEL WAS PREVIOUSLY TRADED. Confirm in MT5 that no pending order and no open position remain. "
                "LM Analyzer will not issue a new direction until you explicitly confirm the broker account is flat."
            )
            return _clear_new_trade(result, message, "STOP_CONFIRM_REQUIRED"), new_state

        if touches["stop_hit"]:
            # A screenshot candle can cross both a pending entry and its stop.
            # OHLC does not reveal the broker execution sequence. Always require
            # the user to verify that neither the pending order nor a position
            # remains before releasing this instrument for a new setup.
            new_state["status"] = "STOP_CONFIRM_REQUIRED"
            status_message = (
                "The chart traded through the stop level. Confirm in MT5 that no pending order and no open position remain."
            )
            message = (
                "PREVIOUS SETUP STOP LEVEL TRADED. {} Previous entry {} / stop {}. "
                "No replacement order is allowed until you confirm the broker state."
            ).format(status_message, previous.get("entry"), previous.get("stop_loss"))
            result["previous_setup"] = {
                "setup_id": previous.get("setup_id"),
                "direction": previous.get("direction"),
                "entry": previous.get("entry"),
                "stop_loss": previous.get("stop_loss"),
                "take_profit_1": previous.get("take_profit_1"),
                "take_profit_2": previous.get("take_profit_2"),
            }
            return _clear_new_trade(result, message, new_state["status"]), new_state

        # If this was still a pending order, determine whether the planned
        # entry was reached before treating a target touch as a completed trade.
        # When entry and target are both inside one M15 candle, the broker state
        # is ambiguous, so require a manual MT5 check rather than calling TP hit.
        if status == "PENDING" and touches["entry_hit"]:
            new_state["status"] = "TRIGGERED"
            message = (
                "PREVIOUS ENTRY LEVEL REACHED. This only confirms that the chart price touched the planned entry; "
                "it does NOT prove your broker filled the order. Check MT5 for an active position or pending order. "
                "No second entry was issued."
            )
            return _existing_fields(result, new_state, "TRIGGERED", message), new_state

        if status in {"PENDING", "CANCEL_REQUIRED"} and not touches["entry_hit"] and (touches["tp1_hit"] or touches["tp2_hit"]):
            new_state["status"] = "CANCEL_REQUIRED"
            message = (
                "PENDING ENTRY MISSED. Price already reached the planned target area without reaching the entry. "
                "Cancel the old pending order in MT5 (or confirm that it was never placed). Do not chase the move."
            )
            return _clear_new_trade(result, message, "CANCEL_REQUIRED"), new_state

        if status == "CANCEL_REQUIRED":
            message = (
                "CANCELLATION / EXECUTION CHECK REQUIRED. The earlier pending recommendation may still exist at the broker. "
                "Confirm in MT5 that no pending order and no open position remain before another setup is allowed."
            )
            return _clear_new_trade(result, message, "CANCEL_REQUIRED"), new_state

        if touches["tp2_hit"]:
            new_state["status"] = "TARGET2_REACHED"
            message = (
                "PREVIOUS SETUP TP2 LEVEL TRADED. Do not create another order from this upload. "
                "Confirm the existing trade is closed or managed in MT5 before requesting a fresh setup."
            )
            return _existing_fields(result, new_state, "TARGET2_REACHED", message), new_state

        if touches["tp1_hit"]:
            new_state["status"] = "TARGET1_REACHED"
            message = (
                "PREVIOUS SETUP TP1 LEVEL TRADED. This is still the same trade-management lifecycle, "
                "not a new entry. Manage the existing position in MT5; no duplicate order was issued."
            )
            return _existing_fields(result, new_state, "TARGET1_REACHED", message), new_state

        candidate_direction = str(result.get("signal") or "").upper()
        conflict = (
            candidate_direction in {"BUY", "SELL"}
            and candidate_direction != str(previous.get("direction") or "").upper()
        )
        if status == "PENDING" and (action == "CANCEL_EXISTING" or conflict):
            new_state["status"] = "CANCEL_REQUIRED"
            message = (
                "CONFLICT WITH EXISTING PENDING ORDER. Do not take the new opposite signal. "
                "Cancel the previous pending order in MT5 first. LM Analyzer will not issue a replacement while it may still be active."
            )
            result["previous_setup"] = {
                "setup_id": previous.get("setup_id"),
                "direction": previous.get("direction"),
                "entry": previous.get("entry"),
                "stop_loss": previous.get("stop_loss"),
                "take_profit_1": previous.get("take_profit_1"),
                "take_profit_2": previous.get("take_profit_2"),
            }
            return _clear_new_trade(result, message, "CANCEL_REQUIRED"), new_state

        if status != "PENDING" and (action == "CANCEL_EXISTING" or conflict):
            message = (
                "EXISTING ENTRY WAS ALREADY REACHED. Do not reverse or create another trade from this upload. "
                "Confirm in MT5 whether the original position is open, then manage or close it there. "
                "Screenshot analysis cannot verify broker fill or closure."
            )
            return _existing_fields(result, new_state, status, message), new_state

        message = (
            "EXISTING SETUP MAINTAINED. The AI has not been allowed to replace its original entry, stop or targets. "
            "Do not add a second order; manage the existing recommendation in MT5."
        )
        return _existing_fields(
            result, new_state, new_state["status"], message,
            pending=new_state["status"] == "PENDING",
        ), new_state

    # A stopped/invalidated/cancelled idea can be replaced only by a newer chart
    # and a genuinely distinct setup. This blocks repeated uploads recreating
    # another limit at the previous stop.
    if status in TERMINAL_STATES or status in {"TARGET2_REACHED"}:
        if not chart_advanced:
            message = (
                "NO REPLACEMENT SETUP. This chart snapshot is not newer than the previous review. "
                "Do not repeat the stopped or completed trade."
            )
            return _clear_new_trade(result, message, status), dict(previous)
        if status == "TARGET2_REACHED":
            message = (
                "PREVIOUS SETUP REACHED TP2. Verify the broker position is closed before asking for a new trade. "
                "No automatic replacement has been created."
            )
            return _clear_new_trade(result, message, status), dict(previous)
        if not _valid_candidate(result):
            return _clear_new_trade(
                result,
                "NO TRADE. The previous setup is closed, and this upload does not contain a fresh, distinct entry that passes the price and risk checks.",
                status,
            ), dict(previous)
        old_direction = str(previous.get("direction") or "").upper()
        new_direction = str(result.get("signal") or "").upper()
        if new_direction == old_direction and _retired_zone_is_repeated(previous, result):
            message = (
                "RE-ENTRY BLOCKED. The proposed entry is still too close to the previous stopped/inactivated setup. "
                "Wait for a materially new structure and a separate price zone; do not buy/sell again beside the old stop."
            )
            return _clear_new_trade(result, message, "REENTRY_BLOCKED"), dict(previous)
        if action != "NEW_SETUP":
            message = (
                "PREVIOUS SETUP IS CLOSED/INVALIDATED, BUT THE AI HAS NOT CONFIRMED A DISTINCT NEW SETUP. "
                "No replacement order was issued."
            )
            return _clear_new_trade(result, message, "REENTRY_BLOCKED"), dict(previous)
        state = _new_state(result, user_id, instrument, job_nonce)
        state["revision"] = int(previous.get("revision") or 1) + 1
        state["metadata"]["previous_setup_id"] = previous.get("setup_id")
        _add_warning(
            result,
            "A DISTINCT NEW SETUP has been recorded after the previous setup ended. "
            "Check the old broker position is closed before placing this new recommendation.",
        )
        result["trade_lifecycle_status"] = state["status"]
        result["trade_lifecycle_setup_id"] = state["setup_id"]
        return result, state

    result["trade_lifecycle_status"] = status or "REVIEW_REQUIRED"
    _add_warning(result, "The prior setup state is not recognized. No new order was issued.")
    return _clear_new_trade(result, "Unknown prior trade setup state; no replacement order is allowed.", "REVIEW_REQUIRED"), dict(previous)


def state_payload_for_storage(state):
    """Drop fields that are owned by the database and normalize the JSON metadata."""
    allowed = (
        "setup_id", "user_id", "instrument", "trade_focus", "status", "direction",
        "order_type", "entry", "stop_loss", "take_profit_1", "take_profit_2",
        "expires_at", "last_chart_bar_time", "last_observed_current_price",
        "last_observed_15m_high", "last_observed_15m_low", "last_job_nonce",
        "revision", "metadata",
    )
    return {key: state.get(key) for key in allowed}
