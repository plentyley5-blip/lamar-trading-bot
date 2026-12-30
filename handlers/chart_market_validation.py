"""Market-data context and deterministic validation for screenshot chart analysis.

Twelve Data OHLC is reference data, not the user's broker quote. This module
uses completed candles only, records source timestamps, and refuses to treat
stale provider data as fresh. It never claims an order was filled.
"""
import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
import time
from datetime import datetime, timedelta, timezone

from handlers.market_candles import SYMBOLS, _candles
from service_cache import (
    SharedCacheError,
    claim_provider_credits,
    claim_shared_cache_refresh,
    read_shared_cache,
    release_shared_cache_refresh,
    write_shared_cache,
)

_INTERVAL_SECONDS = {"15min": 15 * 60, "4h": 4 * 60 * 60}
_MAX_CANDLES = 30
_CACHE_FRESH_SECONDS = 55
_MAX_AGE_SECONDS = {"15min": 40 * 60, "4h": 5 * 60 * 60}

# Hard floors designed to keep ordinary execution-timeframe noise from
# consuming the whole stop before the structural idea is actually invalidated.
_MIN_STOP_ATR = 0.80
_MIN_STRUCTURE_BUFFER_ATR = 0.15
_MIN_REWARD_RISK = 1.50
# Decimal price levels often produce 1.499999999999... for an exact 1.50R
# calculation. Tolerate floating-point representation noise only.
_REWARD_RISK_EPSILON = 1e-8


def _parse_time(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _number(value):
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _load_interval(symbol, interval):
    cache_key = "market_candles_{}_{}".format(symbol, interval)
    cached = None
    try:
        cached = read_shared_cache(cache_key)
    except SharedCacheError:
        cached = None

    payload = cached.get("payload") if isinstance(cached, dict) else None
    cache_stamp = _parse_time(cached.get("updated_at")) if isinstance(cached, dict) else None
    cache_age = (datetime.now(timezone.utc) - cache_stamp).total_seconds() if cache_stamp else float("inf")
    if isinstance(payload, dict) and isinstance(payload.get("candles"), list) and cache_age <= _CACHE_FRESH_SECONDS:
        return payload

    if not SYMBOLS.get(symbol):
        raise ValueError("No verified Twelve Data symbol is configured for this instrument.")

    owns_refresh = False
    try:
        owns_refresh = claim_shared_cache_refresh(cache_key, lock_seconds=25)
    except SharedCacheError:
        owns_refresh = False

    if owns_refresh:
        try:
            granted = claim_provider_credits(1, credit_limit=8, window_seconds=60)
            if granted >= 1:
                fresh = _candles(symbol, interval, os.environ.get("TWELVE_DATA_API_KEY", "").strip())
                write_shared_cache(cache_key, fresh)
                return fresh
        except Exception:
            # Stale cache is only a fallback. Age checks below decide whether
            # it may be used; an upstream outage never makes stale data fresh.
            pass
        finally:
            release_shared_cache_refresh(cache_key)

    if isinstance(payload, dict) and isinstance(payload.get("candles"), list):
        return payload
    raise RuntimeError("No recent market candle data is available.")


def _quote_timestamp(value):
    """Parse Twelve Data quote timestamps without treating missing time as fresh."""
    if isinstance(value, (int, float)) or str(value or "").strip().isdigit():
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    return _parse_time(value)


def _load_live_quote(symbol, now):
    """Fetch a timestamped Twelve Data quote; never substitute a candle close."""
    provider_symbol = SYMBOLS.get(symbol)
    if not provider_symbol:
        raise ValueError("No verified quote symbol is configured for this instrument.")
    api_key = os.environ.get("TWELVE_DATA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Live quote credentials are not configured.")

    cache_key = "chart_live_quote_" + symbol
    cached = None
    try:
        cached = read_shared_cache(cache_key)
    except SharedCacheError:
        cached = None
    cached_payload = cached.get("payload") if isinstance(cached, dict) else None
    cache_stamp = _parse_time(cached.get("updated_at")) if isinstance(cached, dict) else None
    cache_age = (now - cache_stamp).total_seconds() if cache_stamp else float("inf")
    if isinstance(cached_payload, dict) and cached_payload.get("price") and cache_age <= 10:
        quote = cached_payload
    else:
        owns_refresh = False
        try:
            owns_refresh = claim_shared_cache_refresh(cache_key, lock_seconds=12)
        except SharedCacheError:
            owns_refresh = False
        if owns_refresh:
            try:
                if claim_provider_credits(1, credit_limit=8, window_seconds=60) < 1:
                    raise RuntimeError("The live quote provider credit allowance is temporarily used.")
                query = urllib.parse.urlencode({"symbol": provider_symbol})
                request = urllib.request.Request(
                    "https://api.twelvedata.com/quote?" + query,
                    headers={"Accept": "application/json", "Authorization": "apikey " + api_key},
                )
                with urllib.request.urlopen(request, timeout=8) as response:
                    payload = json.loads(response.read().decode("utf-8", errors="replace"))
                if not isinstance(payload, dict) or payload.get("status") == "error" or payload.get("code"):
                    raise RuntimeError(str((payload or {}).get("message") or "The quote provider returned an error.")[:180])
                quote = {
                    "symbol": str(payload.get("symbol") or provider_symbol),
                    "price": payload.get("close") or payload.get("price") or payload.get("last"),
                    "bid": payload.get("bid"),
                    "ask": payload.get("ask"),
                    "quote_at": payload.get("last_update_at") or payload.get("timestamp") or payload.get("datetime"),
                }
                write_shared_cache(cache_key, quote)
            except (urllib.error.URLError, TimeoutError) as exc:
                raise RuntimeError("The live quote provider is temporarily unavailable.") from exc
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("The quote provider returned invalid data.") from exc
            finally:
                release_shared_cache_refresh(cache_key)
        elif isinstance(cached_payload, dict) and cached_payload.get("price"):
            quote = cached_payload
        else:
            # Another invocation may be fetching the first quote for this
            # symbol. Wait briefly for its shared-cache write instead of
            # immediately converting normal lock contention into NO TRADE.
            quote = None
            for _ in range(8):
                time.sleep(0.5)
                try:
                    latest = read_shared_cache(cache_key)
                except SharedCacheError:
                    latest = None
                latest_payload = latest.get("payload") if isinstance(latest, dict) else None
                if isinstance(latest_payload, dict) and latest_payload.get("price"):
                    quote = latest_payload
                    break
            if quote is None:
                raise RuntimeError("The live quote refresh is still in progress or unavailable; retry shortly.")

    price = _number(quote.get("price"))
    quote_at = _quote_timestamp(quote.get("quote_at"))
    if price is None or price <= 0 or quote_at is None:
        raise RuntimeError("The quote is missing a valid price or timestamp.")
    age = (now - quote_at).total_seconds()
    if age < -30 or age > 180:
        raise RuntimeError("The latest live quote is stale or has an invalid timestamp.")
    bid = _number(quote.get("bid"))
    ask = _number(quote.get("ask"))
    if bid is not None and ask is not None and (bid <= 0 or ask < bid or ask <= 0):
        raise RuntimeError("The quote provider returned an invalid bid/ask spread.")
    return {
        "price": price,
        "bid": bid,
        "ask": ask,
        "as_of": quote_at.isoformat().replace("+00:00", "Z"),
        "age_seconds": max(0, int(age)),
        "spread": (ask - bid) if bid is not None and ask is not None else None,
    }


def _true_ranges(candles):
    ranges = []
    previous_close = None
    for bar in candles:
        high, low, close = bar["high"], bar["low"], bar["close"]
        values = [high - low]
        if previous_close is not None:
            values.extend((abs(high - previous_close), abs(low - previous_close)))
        ranges.append(max(values))
        previous_close = close
    return ranges


def _ema(values, period):
    if not values:
        return 0.0
    alpha = 2.0 / (period + 1.0)
    current = values[0]
    output = [current]
    for value in values[1:]:
        current = alpha * value + (1.0 - alpha) * current
        output.append(current)
    return output


def _pivots(candles, lookback=24):
    recent = candles[-lookback:]
    highs, lows = [], []
    for index in range(1, len(recent) - 1):
        bar = recent[index]
        if bar["high"] > recent[index - 1]["high"] and bar["high"] >= recent[index + 1]["high"]:
            highs.append({"price": bar["high"], "time": bar["time"]})
        if bar["low"] < recent[index - 1]["low"] and bar["low"] <= recent[index + 1]["low"]:
            lows.append({"price": bar["low"], "time": bar["time"]})
    return (highs[-3:], lows[-3:])


def _trend(candles):
    """Classify directional structure only when movement is material vs ATR.

    A close barely above EMA20 with a tiny positive EMA slope is common in
    sideways markets. Treating that as BULLISH/BEARISH caused false higher-
    timeframe vetoes on otherwise valid intraday range reactions.
    """
    closes = [bar["close"] for bar in candles]
    if len(closes) < 30:
        return "RANGE"
    averages = _ema(closes, 20)
    ranges = _true_ranges(candles)
    atr = sum(ranges[-14:]) / min(14, len(ranges))
    if atr <= 0:
        return "RANGE"

    highs, lows = _pivots(candles)
    higher_highs = len(highs) >= 2 and highs[-1]["price"] > highs[-2]["price"]
    higher_lows = len(lows) >= 2 and lows[-1]["price"] > lows[-2]["price"]
    lower_highs = len(highs) >= 2 and highs[-1]["price"] < highs[-2]["price"]
    lower_lows = len(lows) >= 2 and lows[-1]["price"] < lows[-2]["price"]

    ema_slope = averages[-1] - averages[-5]
    price_gap = closes[-1] - averages[-1]
    meaningful_rise = ema_slope >= 0.08 * atr
    meaningful_fall = ema_slope <= -0.08 * atr
    above_ema = price_gap >= 0.10 * atr
    below_ema = price_gap <= -0.10 * atr

    bullish_structure = higher_highs and higher_lows and meaningful_rise
    bearish_structure = lower_highs and lower_lows and meaningful_fall
    bullish_momentum = above_ema and meaningful_rise
    bearish_momentum = below_ema and meaningful_fall

    if bullish_structure or bullish_momentum:
        return "BULLISH"
    if bearish_structure or bearish_momentum:
        return "BEARISH"
    return "RANGE"


def _timeframe_context(symbol, interval, now):
    payload = _load_interval(symbol, interval)
    raw = payload.get("candles")
    if not isinstance(raw, list):
        raise RuntimeError("The provider returned an invalid candle series.")

    bars = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        stamp = _parse_time(row.get("time"))
        opening = _number(row.get("open"))
        high = _number(row.get("high"))
        low = _number(row.get("low"))
        close = _number(row.get("close"))
        if stamp is None or None in (opening, high, low, close):
            continue
        if min(opening, high, low, close) <= 0 or high < max(opening, close, low) or low > min(opening, close, high):
            continue
        # Do not use an in-progress candle as confirmed evidence.
        if stamp + timedelta(seconds=_INTERVAL_SECONDS[interval]) > now:
            continue
        bars.append({
            "time": stamp,
            "open": opening,
            "high": high,
            "low": low,
            "close": close,
        })

    bars.sort(key=lambda item: item["time"])
    unique = {}
    for bar in bars:
        unique[bar["time"]] = bar
    bars = list(unique.values())[-100:]
    if len(bars) < 30:
        raise RuntimeError("Not enough completed {} candles to validate a setup.".format(interval))

    newest = bars[-1]
    # Twelve Data timestamps intraday candles by their opening time. The
    # close-time check above excludes unfinished bars, so calculate staleness
    # from the close timestamp, not the opening timestamp. Otherwise a fresh
    # completed 4H candle appears up to four hours older than it really is.
    candle_close_time = newest["time"] + timedelta(seconds=_INTERVAL_SECONDS[interval])
    age = max(0.0, (now - candle_close_time).total_seconds())
    if age > _MAX_AGE_SECONDS[interval]:
        raise RuntimeError("The latest completed {} candle is stale.".format(interval))

    ranges = _true_ranges(bars)
    atr = sum(ranges[-14:]) / min(14, len(ranges))
    highs, lows = _pivots(bars)
    return {
        # Report when the candle became complete. Individual candle "time"
        # values below remain opening timestamps for sequence calculations.
        "as_of": candle_close_time.isoformat().replace("+00:00", "Z"),
        "candle_opened_at": newest["time"].isoformat().replace("+00:00", "Z"),
        "age_seconds": int(age),
        "close": newest["close"],
        "atr14": atr,
        "trend": _trend(bars),
        "recent_swing_high": highs[-1] if highs else None,
        "recent_swing_low": lows[-1] if lows else None,
        "candles": [
            {
                "time": bar["time"].isoformat().replace("+00:00", "Z"),
                "open": round(bar["open"], 10),
                "high": round(bar["high"], 10),
                "low": round(bar["low"], 10),
                "close": round(bar["close"], 10),
            }
            for bar in bars[-_MAX_CANDLES:]
        ],
    }


def build_chart_market_context(instrument, trade_focus=None):
    """Return independently sourced 4H/15M context or a transparent failure state."""
    symbol = str(instrument or "").strip().upper()
    if not SYMBOLS.get(symbol):
        return {
            "status": "UNSUPPORTED",
            "provider": "Twelve Data",
            "message": "No verified Twelve Data symbol is configured for this instrument.",
        }
    if not os.environ.get("TWELVE_DATA_API_KEY", "").strip():
        return {
            "status": "UNAVAILABLE",
            "provider": "Twelve Data",
            "message": "Live market-data credentials are not configured.",
        }
    now = datetime.now(timezone.utc)
    try:
        # Completed OHLC candles are useful independently of the live quote.
        # Keep them when the quote timestamp is stale, rather than discarding
        # valid 4H/15M structure together with the unusable quote.
        context_4h = _timeframe_context(symbol, "4h", now)
        context_15m = _timeframe_context(symbol, "15min", now)
    except (ValueError, RuntimeError, SharedCacheError) as exc:
        return {
            "status": "UNAVAILABLE",
            "provider": "Twelve Data",
            "instrument": symbol,
            "message": str(exc)[:220],
        }
    except Exception as exc:
        print("chart candle context failed:", type(exc).__name__)
        return {
            "status": "UNAVAILABLE",
            "provider": "Twelve Data",
            "instrument": symbol,
            "message": "The completed market candles could not be verified.",
        }

    try:
        live_quote = _load_live_quote(symbol, now)
    except Exception as exc:
        # The last completed 15M close is a reference, not a live quote.
        # It may be used only to calculate WAITING/conditional planning levels
        # after the uploaded chart's visible price agrees with that close.
        # No MARKET/LIMIT/STOP order may be made executable from this branch.
        return {
            "status": "CANDLES_READY",
            "provider": "Twelve Data",
            "instrument": symbol,
            "as_of": context_15m["as_of"],
            "reference_price": context_15m["close"],
            "price_basis": "latest completed 15M candle close; not a live quote or broker bid/ask",
            "quote_status": "UNAVAILABLE",
            "message": str(exc)[:220] or "A fresh timestamped live quote is unavailable.",
            "timeframes": {"4H": context_4h, "15M": context_15m},
        }

    return {
        "status": "READY",
        "provider": "Twelve Data",
        "price_basis": "timestamped Twelve Data quote; not the user's broker bid/ask",
        "instrument": symbol,
        "as_of": live_quote["as_of"],
        "quote_as_of": live_quote["as_of"],
        "reference_price": live_quote["price"],
        "quote_age_seconds": live_quote["age_seconds"],
        "quote_bid": live_quote["bid"],
        "quote_ask": live_quote["ask"],
        "quote_spread": live_quote["spread"],
        "timeframes": {"4H": context_4h, "15M": context_15m},
    }


def _clear_levels(result):
    result.update({
        "entry": "",
        "stop_loss": "",
        "take_profit_1": "",
        "take_profit_2": "",
        "risk_reward": "",
        "entry_price": 0.0,
        "stop_price": 0.0,
        "take_profit_1_price": 0.0,
        "take_profit_2_price": 0.0,
    })


def _reject(result, reason, status="REJECTED"):
    # Separate directional structure from the validity of its proposed prices.
    # A structurally invalid stop, insufficient R:R, or volatility-distance
    # failure must block the plan, but must not erase a clearly identified
    # BUY/SELL bias. Return WAITING with no levels and no executable order.
    direction = str(result.get("signal") or "").strip().upper()
    preserve_direction = direction in {"BUY", "SELL"} and status in {
        "STRUCTURAL_STOP",
        "VOLATILITY_RISK",
        "POOR_RISK_REWARD",
        "SCALP_TP2_WINDOW_EXCEEDED",
    }
    if preserve_direction:
        result["signal"] = direction
        result["setup_status"] = "WAITING"
        result["order_type"] = "WAIT"
    else:
        result["signal"] = "NO TRADE"
        result["setup_status"] = "NO_SETUP"
        result["order_type"] = "NONE"
    _clear_levels(result)
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    warning = "INDEPENDENT MARKET VALIDATION — {}: {}".format(status, reason)
    if warning not in warnings:
        warnings.append(warning)
    if preserve_direction:
        directional_note = (
            "DIRECTIONAL SETUP RETAINED — {} bias remains visible, but the proposed "
            "price plan failed independent risk validation. This is WAITING, not an "
            "order. Entry, stop-loss and targets are withheld; do not place a trade "
            "until a new exact plan passes every check.".format(direction)
        )
        if directional_note not in warnings:
            warnings.append(directional_note)
    result["warnings"] = warnings
    result["market_validation_status"] = status
    result["market_validation_reasons"] = [reason]
    result["explanation"] = (str(result.get("explanation") or "").strip() + " " + reason).strip()
    return result


def _price(value):
    parsed = _number(value)
    return parsed if parsed is not None and parsed > 0 else None


_SCALP_TP2_MAX_R = 2.0


def _cap_scalp_tp2(result, signal, trade_focus, entry, stop, target, target2):
    """Keep SCALP TP2 within 2R, deriving it only when the core plan is exact.

    TP1 remains independently required to offer at least 1.50R. If TP1 already
    consumes the full 2R scalp target window, the plan cannot contain a later
    TP2 inside the cap and is rejected instead of stretching TP2 farther away.
    """
    if str(trade_focus or "").strip().upper() != "SCALP":
        return target2, True
    side = str(signal or "").upper()
    if side not in {"BUY", "SELL"} or None in (entry, stop, target):
        return target2, False
    risk = abs(entry - stop)
    if risk <= 0:
        return target2, False
    tp1_r = abs(target - entry) / risk
    if tp1_r >= _SCALP_TP2_MAX_R - _REWARD_RISK_EPSILON:
        return target2, False

    capped_target = entry + (_SCALP_TP2_MAX_R * risk if side == "BUY" else -_SCALP_TP2_MAX_R * risk)
    changed = target2 is None or (
        target2 > capped_target + 1e-9 if side == "BUY"
        else target2 < capped_target - 1e-9
    )
    if changed:
        target2 = capped_target
        result["take_profit_2_price"] = target2
        result["take_profit_2"] = format(target2, ".10g")
        warnings = result.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        note = (
            "SCALP TP2 CAPPED AT 2.00R — the second target is limited to a shorter "
            "scalp objective. TP1 remains subject to the minimum 1.50R validation. "
            "These prices are planning levels, not an execution guarantee."
        )
        if note not in warnings:
            warnings.append(note)
        result["warnings"] = warnings

    sequence_ok = target2 > target if side == "BUY" else target2 < target
    return target2, bool(sequence_ok)


def _derive_waiting_reference_levels(result, signal, current, swing, atr, max_pending_distance):
    """Build conditional planning levels from completed-candle structure and ATR.

    A waiting continuation can retest a confirmed minor 15M pivot without
    returning all the way to the broader 30-candle swing. Prefer the nearest
    confirmed micro-pivot when the broad pivot is outside the allowed entry
    distance. The protective stop still clears the broader structural swing,
    and the caller still enforces the normal stop/ATR/R:R checks. This creates
    planning levels only; it never creates or stages an order.
    """
    side = str(signal or "").upper()
    if side not in {"BUY", "SELL"} or current is None or atr is None or atr <= 0:
        return False

    entry = _price(result.get("entry_price"))
    stop = _price(result.get("stop_price"))
    target = _price(result.get("take_profit_1_price"))
    target2 = _price(result.get("take_profit_2_price"))

    # Preserve a complete AI-proposed core plan; derive only a missing TP2.
    # Never combine a model's entry with a newly guessed stop or TP1.
    if None not in (entry, stop, target):
        risk = abs(entry - stop)
        if risk <= 0:
            return False
        if target2 is None:
            target2 = entry + (2.5 * risk if side == "BUY" else -2.5 * risk)
            result["take_profit_2_price"] = target2
            result["take_profit_2"] = format(target2, ".10g")
        return True

    bars = swing.get("candles") if isinstance(swing.get("candles"), list) else []
    valid_bars = []
    for bar in bars[-30:]:
        if not isinstance(bar, dict):
            continue
        opening = _price(bar.get("open"))
        high = _price(bar.get("high"))
        low = _price(bar.get("low"))
        close = _price(bar.get("close"))
        if None in (opening, high, low, close):
            continue
        if high < max(opening, close, low) or low > min(opening, close, high):
            continue
        valid_bars.append({"open": opening, "high": high, "low": low, "close": close})

    anchor_key = "recent_swing_low" if side == "BUY" else "recent_swing_high"
    broad_anchor = _price((swing.get(anchor_key) or {}).get("price"))

    # A broader pivot remains the preferred anchor when it is nearby. If it
    # is too far away, scan only completed bars for a confirmed local pivot
    # in the last 12 candles. A pivot must have a completed candle on each
    # side, so the still-forming/current bar is never used as evidence.
    broad_is_nearby = (
        broad_anchor is not None
        and abs(current - broad_anchor) > 0
        and abs(current - broad_anchor) <= max_pending_distance
        and (broad_anchor < current if side == "BUY" else broad_anchor > current)
    )
    if broad_is_nearby:
        # Preserve the established broad-pivot selection whenever it already
        # qualifies; the micro-pivot path is only a fallback for a distant
        # broad swing.
        anchor = broad_anchor
    else:
        micro_candidates = []
        first_index = max(1, len(valid_bars) - 12)
        for index in range(first_index, len(valid_bars) - 1):
            previous = valid_bars[index - 1]
            pivot = valid_bars[index]
            following = valid_bars[index + 1]
            if side == "BUY":
                candidate = pivot["low"]
                confirmed = (
                    candidate <= previous["low"]
                    and candidate <= following["low"]
                    and candidate < current
                )
            else:
                candidate = pivot["high"]
                confirmed = (
                    candidate >= previous["high"]
                    and candidate >= following["high"]
                    and candidate > current
                )
            if (
                confirmed
                and abs(current - candidate) > 0
                and abs(current - candidate) <= max_pending_distance
            ):
                micro_candidates.append(candidate)

        if micro_candidates:
            # Choose the nearest confirmed retest: highest support below
            # current price for BUY, or lowest resistance above it for SELL.
            anchor = max(micro_candidates) if side == "BUY" else min(micro_candidates)
        elif broad_anchor is None:
            # Retain the old conservative fallback only when no broad pivot
            # exists. A raw extreme cannot replace a known distant pivot.
            recent = valid_bars[-12:]
            values = [bar["low" if side == "BUY" else "high"] for bar in recent]
            if not values:
                return False
            anchor = min(values) if side == "BUY" else max(values)
            if (
                anchor <= 0
                or abs(current - anchor) <= 0
                or abs(current - anchor) > max_pending_distance
                or (side == "BUY" and anchor >= current)
                or (side == "SELL" and anchor <= current)
            ):
                return False
        else:
            return False

    distance = abs(current - anchor)
    if distance <= 0 or distance > max_pending_distance:
        return False
    if side == "BUY" and not anchor < current:
        return False
    if side == "SELL" and not anchor > current:
        return False

    # Place the stop beyond BOTH the selected minor entry pivot and the
    # broader 15M structural swing. The downstream validator checks that the
    # resulting risk remains between its ATR limits.
    if side == "BUY":
        structural_values = [
            _price((swing.get("recent_swing_low") or {}).get("price"))
        ]
        if structural_values[0] is None and valid_bars:
            structural_values.append(min(bar["low"] for bar in valid_bars[-12:]))
        structural_values = [value for value in structural_values if value is not None]
        if not structural_values:
            return False
        structural_low = min(structural_values)
        stop = min(anchor - 0.85 * atr, structural_low - _MIN_STRUCTURE_BUFFER_ATR * atr)
        risk = anchor - stop
        target = anchor + 1.60 * risk
        target2 = anchor + 2.50 * risk
    else:
        structural_values = [
            _price((swing.get("recent_swing_high") or {}).get("price"))
        ]
        if structural_values[0] is None and valid_bars:
            structural_values.append(max(bar["high"] for bar in valid_bars[-12:]))
        structural_values = [value for value in structural_values if value is not None]
        if not structural_values:
            return False
        structural_high = max(structural_values)
        stop = max(anchor + 0.85 * atr, structural_high + _MIN_STRUCTURE_BUFFER_ATR * atr)
        risk = stop - anchor
        target = anchor - 1.60 * risk
        target2 = anchor - 2.50 * risk

    if risk <= 0:
        return False

    result.update({
        "entry_price": anchor,
        "stop_price": stop,
        "take_profit_1_price": target,
        "take_profit_2_price": target2,
        "entry": format(anchor, ".10g"),
        "stop_loss": format(stop, ".10g"),
        "take_profit_1": format(target, ".10g"),
        "take_profit_2": format(target2, ".10g"),
        "risk_reward": "TP1 1:1.6 / TP2 1:2.5",
    })
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    note = (
        "CONDITIONAL LEVELS CALCULATED FROM VERIFIED 15M STRUCTURE — NOT AN ORDER: "
        "entry uses the nearest confirmed 15M pullback pivot within the permitted "
        "distance; the stop clears the broader structural swing and volatility "
        "buffer; TP1 is 1.60R and TP2 is 2.50R. Wait for the retest/confirmation "
        "described in the analysis and recheck the live broker quote. No order is active."
    )
    if note not in warnings:
        warnings.append(note)
    result["warnings"] = warnings
    return True

def _retain_screenshot_waiting_levels(result, provider_message, trade_focus=None):
    """Preserve only a complete, arithmetically valid screenshot-based WAIT plan.

    This is a deliberate fallback for provider outages. It cannot verify live
    price, spreads, ATR or current candles, so it never returns an executable
    MARKET/LIMIT/STOP instruction. Missing or invalid core prices still fail
    closed and are cleared by the caller.
    """
    signal = str(result.get("signal") or "").upper()
    setup = str(result.get("setup_status") or "").upper()
    order_type = str(result.get("order_type") or "").upper()
    if signal not in {"BUY", "SELL"} or setup != "WAITING" or order_type != "WAIT":
        return False

    current = _price(result.get("observed_current_price"))
    entry = _price(result.get("entry_price"))
    stop = _price(result.get("stop_price"))
    target = _price(result.get("take_profit_1_price"))
    target2 = _price(result.get("take_profit_2_price"))
    if None in (current, entry, stop, target):
        return False

    if signal == "BUY":
        if not (stop < entry < target and entry < current):
            return False
    else:
        if not (target < entry < stop and entry > current):
            return False

    risk = abs(entry - stop)
    if risk <= 0:
        return False

    entry_distance = abs(current - entry)
    if entry_distance > 2.0 * risk:
        return False

    if target2 is None:
        target2 = entry + (2.5 * risk if signal == "BUY" else -2.5 * risk)
    target2, scalp_tp2_ok = _cap_scalp_tp2(
        result, signal, trade_focus, entry, stop, target, target2
    )
    if not scalp_tp2_ok:
        return False
    if not (target2 > target if signal == "BUY" else target2 < target):
        return False

    ratio = abs(target - entry) / risk
    if ratio + _REWARD_RISK_EPSILON < _MIN_REWARD_RISK:
        return False

    # Keep every human-readable display field aligned with the numeric values
    # used in the checks. A stale string such as "N/A" must not survive.
    result.update({
        "setup_status": "WAITING",
        "order_type": "WAIT",
        "entry": format(entry, ".10g"),
        "stop_loss": format(stop, ".10g"),
        "take_profit_1": format(target, ".10g"),
        "take_profit_2": format(target2, ".10g"),
        "entry_price": entry,
        "stop_price": stop,
        "take_profit_1_price": target,
        "take_profit_2_price": target2,
        "risk_reward": "1:{:.2f}".format(ratio).rstrip("0").rstrip("."),
    })

    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    warning = (
        "SCREENSHOT-ONLY CONDITIONAL PLAN — NOT LIVE-VERIFIED AND NOT AN ORDER: "
        "these exact levels passed directional price geometry and the 1.50R "
        "minimum using the uploaded chart values only. Twelve Data candles, "
        "ATR, spread and a fresh broker quote were unavailable. Wait for the "
        "stated 15M pullback/continuation confirmation; recheck every level "
        "against the live broker chart before considering any order."
    )
    if warning not in warnings:
        warnings.append(warning)
    result["warnings"] = warnings
    result["market_validation_status"] = "SCREENSHOT_CONDITIONAL_ONLY"
    result["market_validation_reasons"] = [
        "Provider unavailable: conditional levels were retained from the uploaded chart only after exact price geometry, entry-distance and minimum reward-to-risk checks.",
        str(provider_message or "Independent market reference data is unavailable.")[:220],
    ]
    result["explanation"] = (
        str(result.get("explanation") or "").strip()
        + " Conditional prices are screenshot-derived only and are not verified against a live market feed or broker quote."
    ).strip()
    return True


def _validate_screenshot_only(result, market_context, trade_focus=None):
    """Conservative fallback for instruments absent from the configured OHLC feed.

    This mode checks arithmetic and order geometry only. It explicitly does
    not claim independent trend, ATR, spread or broker-price verification.
    """
    signal = str(result.get("signal") or "").upper()
    setup = str(result.get("setup_status") or "").upper()
    order_type = str(result.get("order_type") or "").upper()
    result["market_data_status"] = "UNSUPPORTED"
    result["market_validation_status"] = "SCREENSHOT_ONLY"
    result["market_validation_reasons"] = [
        "No independent Twelve Data symbol is configured; only exact chart levels and order geometry were checked."
    ]
    if signal not in {"BUY", "SELL"} or setup not in {"READY", "WAITING", "LATE ENTRY"} or order_type not in {"MARKET", "LIMIT", "STOP"}:
        return result

    current = _price(result.get("observed_current_price"))
    entry = _price(result.get("entry_price"))
    stop = _price(result.get("stop_price"))
    target = _price(result.get("take_profit_1_price"))
    target2 = _price(result.get("take_profit_2_price"))
    if None in (current, entry, stop, target):
        return _reject(result, "This instrument has no independent candle feed and the screenshot does not provide complete exact numeric levels. No trade is issued.", "SCREENSHOT_ONLY_INCOMPLETE")

    if signal == "BUY" and not (stop < entry < target):
        return _reject(result, "BUY levels are invalid: require SL below entry and TP1 above entry.", "INVALID_LEVEL_GEOMETRY")
    if signal == "SELL" and not (target < entry < stop):
        return _reject(result, "SELL levels are invalid: require TP1 below entry and SL above entry.", "INVALID_LEVEL_GEOMETRY")

    risk = abs(entry - stop)
    target2, scalp_tp2_ok = _cap_scalp_tp2(
        result, signal, trade_focus, entry, stop, target, target2
    )
    if not scalp_tp2_ok:
        return _reject(
            result,
            "TP1 leaves no room for a later TP2 within the 2.00R SCALP target limit. A farther second target is not issued.",
            "SCALP_TP2_WINDOW_EXCEEDED",
        )
    if target2 is not None and not (target2 > target if signal == "BUY" else target2 < target):
        return _reject(result, "TP2 must be farther in the trade direction than TP1.", "INVALID_TARGET_SEQUENCE")
    ratio = abs(target - entry) / risk if risk > 0 else 0.0
    if ratio + _REWARD_RISK_EPSILON < _MIN_REWARD_RISK:
        return _reject(result, "TP1 offers less than 1.50 reward-to-risk based on the exact proposed prices.", "POOR_RISK_REWARD")

    distance = abs(entry - current)
    if order_type == "MARKET" and distance > 0.30 * risk:
        result["setup_status"] = "WAITING"
        result["order_type"] = "WAIT"
        result["market_validation_status"] = "SCREENSHOT_ONLY_ENTRY_TOO_FAR"
        result["market_validation_reasons"] = ["Screenshot reference price is too far from the proposed market entry relative to stop risk."]
    elif order_type in {"LIMIT", "STOP"}:
        correct_side = (
            (signal == "BUY" and order_type == "LIMIT" and entry < current)
            or (signal == "SELL" and order_type == "LIMIT" and entry > current)
            or (signal == "BUY" and order_type == "STOP" and entry > current)
            or (signal == "SELL" and order_type == "STOP" and entry < current)
        )
        if not correct_side:
            return _reject(result, "Pending entry is already crossed or positioned on the wrong side of the screenshot reference price.", "ENTRY_ALREADY_CROSSED")
        if distance > 2.0 * risk:
            result["setup_status"] = "WAITING"
            result["order_type"] = "WAIT"
            result["market_validation_status"] = "SCREENSHOT_ONLY_ENTRY_TOO_FAR"
            result["market_validation_reasons"] = ["Pending entry is more than twice the proposed stop risk away from the screenshot reference price; no return to that level is assumed."]

    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    warning = "LIMITED MARKET VERIFICATION: this instrument has no configured Twelve Data candle feed. Levels were checked arithmetically against the uploaded screenshot only; trend, volatility and live broker price were not independently verified."
    if warning not in warnings:
        warnings.append(warning)
    result["warnings"] = warnings
    result["risk_reward"] = "1:{}".format(round(ratio, 2))
    return result


def _entry_timing_evidence(frame, signal, current, atr):
    """Summarise completed-candle pullback / breakout evidence for one timeframe."""
    raw = frame.get("candles") if isinstance(frame, dict) else None
    if not isinstance(raw, list):
        return {"available": False, "reason": "Completed execution-timeframe candles are unavailable."}

    bars = []
    for item in raw[-30:]:
        if not isinstance(item, dict):
            continue
        opening = _price(item.get("open"))
        high = _price(item.get("high"))
        low = _price(item.get("low"))
        close = _price(item.get("close"))
        if None in (opening, high, low, close) or high < max(opening, close, low) or low > min(opening, close, high):
            continue
        bars.append({"open": opening, "high": high, "low": low, "close": close})

    if len(bars) < 12 or atr <= 0:
        return {"available": False, "reason": "At least 12 valid completed execution-timeframe candles are required."}

    recent = bars[-5:]
    last_three = bars[-3:]
    prior_range = bars[-13:-1]
    range_high = max(bar["high"] for bar in prior_range)
    range_low = min(bar["low"] for bar in prior_range)
    side = str(signal or "").upper()

    if side == "BUY":
        anchor = _price((frame.get("recent_swing_low") or {}).get("price"))
        counter_count = sum(1 for bar in last_three if bar["close"] < bar["open"])
        retracement = max(bar["high"] for bar in recent) - current
        pullback_active = counter_count >= 2 and retracement >= 0.15 * atr
    else:
        anchor = _price((frame.get("recent_swing_high") or {}).get("price"))
        counter_count = sum(1 for bar in last_three if bar["close"] > bar["open"])
        retracement = current - min(bar["low"] for bar in recent)
        pullback_active = counter_count >= 2 and retracement >= 0.15 * atr

    return {
        "available": True,
        "anchor": anchor,
        "anchor_distance_atr": abs(anchor - current) / atr if anchor is not None else None,
        "pullback_active": bool(pullback_active),
        "counter_direction_candles_last_3": counter_count,
        "retracement_atr": max(0.0, retracement / atr),
        "range_high": range_high,
        "range_low": range_low,
        "range_boundary_distance_atr": (
            abs(current - (range_high if side == "BUY" else range_low)) / atr
        ),
    }


def _range_edge_reversal_evidence(frame, signal, current, atr):
    """Require an actual completed-candle rejection at the relevant 15M range edge."""
    raw = frame.get("candles") if isinstance(frame, dict) else None
    if not isinstance(raw, list) or current is None or atr is None or atr <= 0:
        return {"confirmed": False, "reason": "Completed 15M range evidence is unavailable."}

    bars = []
    for item in raw[-12:]:
        if not isinstance(item, dict):
            continue
        opening = _price(item.get("open"))
        high = _price(item.get("high"))
        low = _price(item.get("low"))
        close = _price(item.get("close"))
        if None in (opening, high, low, close):
            continue
        if high < max(opening, close, low) or low > min(opening, close, high):
            continue
        bars.append({"open": opening, "high": high, "low": low, "close": close})

    if len(bars) < 12:
        return {"confirmed": False, "reason": "At least 12 completed 15M candles are required to verify a range edge."}

    range_high = max(bar["high"] for bar in bars)
    range_low = min(bar["low"] for bar in bars)
    width = range_high - range_low
    if width <= 0 or current < range_low or current > range_high:
        return {"confirmed": False, "reason": "Current price is outside the completed 15M range; no range-edge reversal is confirmed."}

    position = (current - range_low) / width
    latest = bars[-1]
    previous = bars[-2]
    candle_range = latest["high"] - latest["low"]
    if candle_range <= 0:
        return {"confirmed": False, "reason": "The latest completed 15M candle has no usable range."}

    if str(signal or "").upper() == "BUY":
        at_edge = position <= 0.30
        close_location = (latest["close"] - latest["low"]) / candle_range
        lower_wick = min(latest["open"], latest["close"]) - latest["low"]
        rejected = (
            latest["close"] > latest["open"]
            and close_location >= 0.65
            and (lower_wick >= 0.15 * atr or latest["close"] > previous["high"])
        )
        edge_name = "lower"
    else:
        at_edge = position >= 0.70
        close_location = (latest["high"] - latest["close"]) / candle_range
        upper_wick = latest["high"] - max(latest["open"], latest["close"])
        rejected = (
            latest["close"] < latest["open"]
            and close_location >= 0.65
            and (upper_wick >= 0.15 * atr or latest["close"] < previous["low"])
        )
        edge_name = "upper"

    return {
        "confirmed": bool(at_edge and rejected),
        "position": position,
        "range_high": range_high,
        "range_low": range_low,
        "edge": edge_name,
        "reason": (
            "Completed 15M candles show a {}-edge rejection and directional close.".format(edge_name)
            if at_edge and rejected
            else "Price is not at the {} 30% of the 15M range, or the latest completed candle has not confirmed a directional rejection.".format(edge_name)
        ),
    }


def _has_powerful_opposing_expansion(frame, signal, atr):
    """Detect a fresh, unusually large 4H candle closing against a scalp idea."""
    raw = frame.get("candles") if isinstance(frame, dict) else None
    if not isinstance(raw, list) or atr is None or atr <= 0:
        return False
    side = str(signal or "").upper()
    for bar in raw[-2:]:
        if not isinstance(bar, dict):
            continue
        opening = _price(bar.get("open"))
        high = _price(bar.get("high"))
        low = _price(bar.get("low"))
        close = _price(bar.get("close"))
        if None in (opening, high, low, close) or high <= low:
            continue
        candle_range = high - low
        body = abs(close - opening)
        against_trade = close < opening if side == "BUY" else close > opening
        closes_at_extreme = (
            (close - low) / candle_range <= 0.20
            if side == "BUY"
            else (high - close) / candle_range <= 0.20
        )
        if (
            against_trade
            and candle_range >= 1.25 * atr
            and body >= 0.75 * atr
            and closes_at_extreme
        ):
            return True
    return False


def _withhold_pending_entry(
    result, reason, status="ENTRY_TIMING_NOT_CONFIRMED",
    retain_reference_levels=True,
):
    """Withhold execution but preserve a complete, already validated price plan."""
    result["setup_status"] = "WAITING"
    result["order_type"] = "WAIT"
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []

    retained = False
    if retain_reference_levels:
        side = str(result.get("signal") or "").upper()
        entry = _price(result.get("entry_price"))
        stop = _price(result.get("stop_price"))
        target = _price(result.get("take_profit_1_price"))
        target2 = _price(result.get("take_profit_2_price"))
        complete = None not in (entry, stop, target, target2)
        geometry = bool(
            complete and (
                (side == "BUY" and stop < entry < target < target2)
                or (side == "SELL" and target2 < target < entry < stop)
            )
        )
        risk = abs(entry - stop) if complete else 0.0
        reward = abs(target - entry) if complete else 0.0
        ratio = reward / risk if risk > 0 else 0.0
        retained = bool(
            geometry and risk > 0
            and ratio + _REWARD_RISK_EPSILON >= _MIN_REWARD_RISK
        )
        if retained:
            for display_key, value in (
                ("entry", entry),
                ("stop_loss", stop),
                ("take_profit_1", target),
                ("take_profit_2", target2),
            ):
                result[display_key] = format(value, ".10g")
            result["entry_price"] = entry
            result["stop_price"] = stop
            result["take_profit_1_price"] = target
            result["take_profit_2_price"] = target2
            result["risk_reward"] = "1:" + format(ratio, ".2f").rstrip("0").rstrip(".")
            conditional_note = (
                "CONDITIONAL LEVELS PRESERVED — NOT AN ORDER: entry, stop and targets "
                "passed independent price geometry, structural-stop, volatility and "
                "minimum reward-to-risk checks. Only entry timing remains unconfirmed. "
                "Do not place an order until the stated confirmation occurs."
            )
            if conditional_note not in warnings:
                warnings.append(conditional_note)
        else:
            _clear_levels(result)
    else:
        _clear_levels(result)

    prefix = (
        "ENTRY TIMING — ORDER WITHHELD, VALIDATED LEVELS RETAINED: "
        if retained else "ENTRY TIMING — NO PENDING ORDER ISSUED: "
    )
    warning = prefix + reason
    if warning not in warnings:
        warnings.append(warning)
    result["warnings"] = warnings
    result["market_validation_status"] = status
    reasons = result.get("market_validation_reasons")
    if not isinstance(reasons, list):
        reasons = []
    reasons.append(reason)
    result["market_validation_reasons"] = reasons
    result["explanation"] = (str(result.get("explanation") or "").strip() + " " + reason).strip()
    return result


def ensure_waiting_plan_complete(result, trade_focus=None):
    """Keep a valid directional WAITING read visible without inventing prices.

    This runs after market validation and saved-plan reconciliation. A WAITING
    idea is not an order. Missing exact levels must not erase the BUY/SELL
    direction; only complete but invalid price geometry/R:R is rejected here.
    """
    if not isinstance(result, dict):
        return result
    side = str(result.get("signal") or "").upper()
    setup = str(result.get("setup_status") or "").upper()
    if side not in {"BUY", "SELL"} or setup != "WAITING":
        return result

    entry = _price(result.get("entry_price"))
    stop = _price(result.get("stop_price"))
    target = _price(result.get("take_profit_1_price"))
    target2 = _price(result.get("take_profit_2_price"))

    if None not in (entry, stop, target) and target2 is None:
        risk = abs(entry - stop)
        if risk > 0:
            focus = str(trade_focus or result.get("trade_horizon") or "").upper()
            target2_r = 2.0 if focus == "SCALP" else 2.5
            target2 = entry + (target2_r * risk if side == "BUY" else -target2_r * risk)

    complete = None not in (entry, stop, target, target2)
    if not complete:
        # Preserve only levels that were actually supplied and parsed. Never
        # manufacture a stop/target to make the result look like a trade.
        for display_key, value in (
            ("entry", entry),
            ("stop_loss", stop),
            ("take_profit_1", target),
            ("take_profit_2", target2),
        ):
            result[display_key] = format(value, ".10g") if value is not None else ""
        result["entry_price"] = entry if entry is not None else 0.0
        result["stop_price"] = stop if stop is not None else 0.0
        result["take_profit_1_price"] = target if target is not None else 0.0
        result["take_profit_2_price"] = target2 if target2 is not None else 0.0
        result["risk_reward"] = ""
        result["setup_status"] = "WAITING"
        result["order_type"] = "WAIT"
        warnings = result.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        note = (
            "DIRECTIONAL SETUP RETAINED — exact entry/stop/target levels could not "
            "all be independently verified. This is a BUY/SELL watch idea only, "
            "NOT an order. Wait for fresh chart evidence and a complete validated plan."
        )
        if note not in warnings:
            warnings.append(note)
        result["warnings"] = warnings
        result["market_validation_status"] = (
            result.get("market_validation_status") or "WAITING_LEVELS_UNAVAILABLE"
        )
        reasons = result.get("market_validation_reasons")
        if not isinstance(reasons, list):
            reasons = []
        if note not in reasons:
            reasons.append(note)
        result["market_validation_reasons"] = reasons
        return result

    geometry = (
        (side == "BUY" and stop < entry < target < target2)
        or (side == "SELL" and target2 < target < entry < stop)
    )
    risk = abs(entry - stop)
    reward = abs(target - entry)
    ratio = reward / risk if risk > 0 else 0.0

    if (
        not geometry or risk <= 0
        or ratio + _REWARD_RISK_EPSILON < _MIN_REWARD_RISK
    ):
        return _reject(
            result,
            "A complete WAITING price plan failed exact price geometry or the minimum 1.50R TP1 requirement.",
            "WAITING_PLAN_INVALID",
        )

    for display_key, value in (
        ("entry", entry),
        ("stop_loss", stop),
        ("take_profit_1", target),
        ("take_profit_2", target2),
    ):
        result[display_key] = format(value, ".10g")
    result["entry_price"] = entry
    result["stop_price"] = stop
    result["take_profit_1_price"] = target
    result["take_profit_2_price"] = target2
    result["risk_reward"] = "1:" + format(ratio, ".2f").rstrip("0").rstrip(".")
    return result


def _recover_direction_from_consistent_evidence(result, market_context, trade_focus):
    """Recover a missing direction only when AI narrative and candle trends agree."""
    if not isinstance(result, dict) or not isinstance(market_context, dict):
        return False
    if str(result.get("signal") or "").upper() != "NO TRADE":
        return False
    if str(result.get("setup_status") or "").upper() not in {"NO_SETUP", "INVALID"}:
        return False
    if str(market_context.get("status") or "").upper() not in {"READY", "CANDLES_READY"}:
        return False
    frames = market_context.get("timeframes") or {}
    frame_4h = frames.get("4H") or {}
    frame_15m = frames.get("15M") or {}
    trend_4h = str(frame_4h.get("trend") or "").upper()
    trend_15m = str(frame_15m.get("trend") or "").upper()
    focus = str(trade_focus or "DAY TRADE").upper()
    required_trend = trend_4h if focus == "SWING" else trend_15m
    if required_trend not in {"BULLISH", "BEARISH"}:
        return False
    if focus == "DAY TRADE" and trend_4h not in {required_trend, "RANGE"}:
        return False
    if focus == "SCALP" and trend_4h not in {required_trend, "RANGE"}:
        return False
    narrative = " ".join(str(result.get(key) or "") for key in (
        "explanation", "data_analysis", "trade_idea", "trend",
        "higher_timeframe_context", "lower_timeframe_confirmation"
    ))
    patterns = result.get("chart_patterns")
    if isinstance(patterns, list):
        narrative += " " + " ".join(str(item) for item in patterns)
    narrative = narrative.lower()
    if required_trend == "BEARISH":
        explicit = ("bearish continuation" in narrative or
                    "bearish breakdown" in narrative or
                    ("breakdown" in narrative and "bearish" in narrative) or
                    "bearish displacement" in narrative)
        side = "SELL"
    else:
        explicit = ("bullish continuation" in narrative or
                    "bullish breakout" in narrative or
                    ("breakout" in narrative and "bullish" in narrative) or
                    "bullish displacement" in narrative)
        side = "BUY"
    if not explicit:
        return False
    result["signal"] = side
    result["setup_status"] = "WAITING"
    result["order_type"] = "WAIT"
    warnings = result.get("warnings")
    if not isinstance(warnings, list):
        warnings = []
    note = ("DIRECTIONAL DECISION RECOVERED FROM CONSISTENT EVIDENCE — AI narrative "
            "identified a specific " + side + " continuation setup and independent "
            + ("4H" if focus == "SWING" else "15M")
            + " completed-candle trend agrees. Conditional levels will be derived "
            "from verified candle pivots and must pass full market validation. "
            "This is not an order.")
    if note not in warnings:
        warnings.append(note)
    result["warnings"] = warnings
    return True

def validate_chart_analysis(result, market_context, trade_focus):
    """Hard-check trade geometry, recency, volatility and independently observed trend."""
    if not isinstance(result, dict):
        raise ValueError("A parsed chart analysis is required.")
    if not isinstance(market_context, dict):
        return _reject(result, "Market reference data was not supplied.", "UNAVAILABLE")

    data_status = str(market_context.get("status") or "").upper()
    _recover_direction_from_consistent_evidence(result, market_context, trade_focus)
    result["market_data_provider"] = str(market_context.get("provider") or "Unavailable")
    result["market_data_as_of"] = str(market_context.get("as_of") or "")
    result["market_data_status"] = data_status

    # Unsupported symbols keep a conservative screenshot-only path so that
    # existing instruments do not disappear from the Analyzer.
    if data_status == "UNSUPPORTED":
        return _validate_screenshot_only(result, market_context, trade_focus)

    if data_status == "CANDLES_READY":
        signal = str(result.get("signal") or "").upper()
        setup = str(result.get("setup_status") or "").upper()
        if signal in {"BUY", "SELL"} and setup in {"READY", "WAITING", "LATE ENTRY"}:
            frames = market_context.get("timeframes") or {}
            frame_4h = frames.get("4H") or {}
            frame_15m = frames.get("15M") or {}
            result["market_trend_4h"] = str(frame_4h.get("trend") or "RANGE").upper()
            result["market_trend_15m"] = str(frame_15m.get("trend") or "RANGE").upper()
            result["trend"] = "4H {} · 15M {}".format(
                result["market_trend_4h"], result["market_trend_15m"]
            )
            result["higher_timeframe_context"] = {
                "BULLISH": "4H BULLISH — broader market structure supports the upside.",
                "BEARISH": "4H BEARISH — broader market structure supports the downside.",
                "RANGE": "4H RANGE — no clear broad directional trend is confirmed.",
            }.get(result["market_trend_4h"], "4H trend could not be classified.")
            result["lower_timeframe_confirmation"] = {
                "BULLISH": "15M BULLISH — completed candles show short-term upside structure.",
                "BEARISH": "15M BEARISH — completed candles show short-term downside structure.",
                "RANGE": "15M RANGE — no confirmed short-term direction; wait for a completed-candle trigger.",
            }.get(result["market_trend_15m"], "15M trend could not be classified.")
            candle_reference = _price(market_context.get("reference_price"))
            atr_15m = _price(frame_15m.get("atr14"))
            screenshot_price = _price(result.get("observed_current_price"))

            if candle_reference is None or atr_15m is None or screenshot_price is None:
                return _withhold_pending_entry(
                    result,
                    "A fresh live quote is unavailable and the uploaded chart price cannot be cross-checked against a valid completed 15M candle. Exact conditional levels are withheld.",
                    "CANDLE_ONLY_PRICE_UNVERIFIED",
                    retain_reference_levels=False,
                )

            price_tolerance = max(0.75 * atr_15m, candle_reference * 0.0008)
            if abs(screenshot_price - candle_reference) > price_tolerance:
                # A stale or mismatched chart cannot be used to publish
                # directional conditional levels when the live quote is absent.
                # Do not downgrade this into a screenshot-only order suggestion.
                return _reject(
                    result,
                    "The uploaded chart price differs materially from the last completed 15M candle and no fresh live quote is available. No BUY/SELL plan or price levels are issued. Refresh the charts and run a new analysis.",
                    "CANDLE_ONLY_PRICE_MISMATCH",
                )

            # Without a fresh timestamped quote, never return an actionable
            # order. Re-run the normal geometry/ATR/structure/R:R validator
            # using the completed 15M close as a reference, and force WAIT.
            result["setup_status"] = "WAITING"
            result["order_type"] = "WAIT"
            warnings = result.get("warnings")
            if not isinstance(warnings, list):
                warnings = []
            candle_only_note = (
                "CANDLE-ONLY CONDITIONAL LEVELS — calculated from verified completed "
                "4H/15M candles after the uploaded chart price matched the latest "
                "completed 15M close. These are planning references, NOT an order; "
                "recheck a fresh broker quote before any placement."
            )
            if candle_only_note not in warnings:
                warnings.append(candle_only_note)
            result["warnings"] = warnings

            candle_reference_context = dict(market_context)
            candle_reference_context["status"] = "READY"
            candle_reference_context["quote_bid"] = candle_reference
            candle_reference_context["quote_ask"] = candle_reference
            validated = validate_chart_analysis(result, candle_reference_context, trade_focus)
            validated["market_data_status"] = "CANDLES_READY"
            validated["market_data_as_of"] = str(
                market_context.get("as_of") or frame_15m.get("as_of") or ""
            )
            if validated.get("market_validation_status") == "PASSED":
                validated["market_validation_status"] = "CANDLE_ONLY_CONDITIONAL"
                reasons = validated.get("market_validation_reasons")
                if not isinstance(reasons, list):
                    reasons = []
                reasons.append(
                    "Live quote unavailable; chart price matched the latest completed 15M close. "
                    "All returned prices are conditional references and order_type WAIT is not executable."
                )
                validated["market_validation_reasons"] = reasons
            return validated

    if data_status != "READY":
        message = str(market_context.get("message") or "No fresh independent market reference is available.")
        signal = str(result.get("signal") or "").upper()
        setup = str(result.get("setup_status") or "").upper()
        if signal in {"BUY", "SELL"} and setup in {"READY", "WAITING", "LATE ENTRY"}:
            # A complete WAITING chart plan may retain exact screenshot-derived
            # conditional levels when the independent provider is unavailable.
            # This remains WAIT only: no live verification and no executable order.
            if _retain_screenshot_waiting_levels(result, message, trade_focus):
                return result

            # Without a complete, geometrically valid screenshot plan, preserve
            # the directional read but fail closed on every price field.
            result["setup_status"] = "WAITING"
            result["order_type"] = "WAIT"
            _clear_levels(result)
            warnings = result.get("warnings")
            if not isinstance(warnings, list):
                warnings = []
            warning = (
                "DIRECTIONAL READ ONLY — independent market data is unavailable. "
                "A complete, valid screenshot-only conditional price plan was not "
                "available, so exact levels and any executable order are withheld "
                "until readable prices and independent market data return."
            )
            if warning not in warnings:
                warnings.append(warning)
            result["warnings"] = warnings
            result["market_validation_status"] = "DIRECTIONAL_ONLY_UNAVAILABLE"
            result["market_validation_reasons"] = [message]
            result["explanation"] = (str(result.get("explanation") or "").strip() + " " + warning + " " + message).strip()
            return result
        return _reject(result, message + " No directional setup was confirmed from the screenshots; no actionable trade is issued.", "UNAVAILABLE")

    frames = market_context.get("timeframes") or {}
    frame_4h = frames.get("4H") or {}
    frame_15m = frames.get("15M") or {}
    current = _price(market_context.get("reference_price"))
    quote_side = "quote_ask" if str(result.get("signal") or "").upper() == "BUY" else "quote_bid"
    entry_reference = _price(market_context.get(quote_side)) or current
    atr_15m = _price(frame_15m.get("atr14"))
    atr_4h = _price(frame_4h.get("atr14"))
    if current is None or atr_15m is None or atr_4h is None:
        return _reject(result, "The independent candle feed did not contain valid price and volatility measurements.", "INVALID_DATA")

    result["market_reference_price"] = current
    result["market_entry_reference_price"] = entry_reference
    result["market_atr_15m"] = atr_15m
    result["market_atr_4h"] = atr_4h
    result["market_trend_4h"] = str(frame_4h.get("trend") or "RANGE").upper()
    result["market_trend_15m"] = str(frame_15m.get("trend") or "RANGE").upper()
    result["trend"] = "4H {} · 15M {}".format(
        result["market_trend_4h"], result["market_trend_15m"]
    )
    result["higher_timeframe_context"] = {
        "BULLISH": "4H BULLISH — broader market structure supports the upside.",
        "BEARISH": "4H BEARISH — broader market structure supports the downside.",
        "RANGE": "4H RANGE — no clear broad directional trend is confirmed.",
    }.get(result["market_trend_4h"], "4H trend could not be classified.")
    result["lower_timeframe_confirmation"] = {
        "BULLISH": "15M BULLISH — completed candles show short-term upside structure.",
        "BEARISH": "15M BEARISH — completed candles show short-term downside structure.",
        "RANGE": "15M RANGE — no confirmed short-term direction; wait for a completed-candle trigger.",
    }.get(result["market_trend_15m"], "15M trend could not be classified.")

    signal = str(result.get("signal") or "").upper()
    setup = str(result.get("setup_status") or "").upper()
    order_type = str(result.get("order_type") or "").upper()
    if signal not in {"BUY", "SELL"} or setup not in {"READY", "WAITING", "LATE ENTRY"}:
        result["market_validation_status"] = "NOT_ACTIONABLE"
        result["market_validation_reasons"] = []
        return result
    if order_type not in {"MARKET", "LIMIT", "STOP", "WAIT"}:
        result["market_validation_status"] = "WAITING"
        result["market_validation_reasons"] = ["No executable order was proposed."]
        return result

    # If the visible chart's stated current price is materially different from
    # the independent completed-candle reference, the upload may be old or
    # the wrong market feed may be selected.
    screenshot_price = _price(result.get("observed_current_price"))
    price_tolerance = max(0.75 * atr_15m, current * 0.0008)
    if screenshot_price is None or abs(screenshot_price - current) > price_tolerance:
        return _reject(
            result,
            "The price read from the uploaded chart does not agree with the latest completed 15M provider candle. Refresh both charts and upload them again.",
            "PRICE_MISMATCH",
        )

    trend_4h = str(frame_4h.get("trend") or "RANGE").upper()
    trend_15m = str(frame_15m.get("trend") or "RANGE").upper()
    if trade_focus in {"SCALP", "DAY TRADE"}:
        execution_atr = atr_15m
        swing = frame_15m
        max_pending_distance = 0.65 * atr_15m
        max_stop_distance = 3.0 * atr_15m
        min_stop_distance = _MIN_STOP_ATR * atr_15m
        expected_trend = "BULLISH" if signal == "BUY" else "BEARISH"
        opposite_trend = "BEARISH" if signal == "BUY" else "BULLISH"
        # A neutral/ranging 15M reading is not the same as an opposing
        # trend. The screenshot analysis may identify a valid local reversal,
        # sweep/reclaim or pullback while the simple provider trend classifier
        # remains RANGE. Reject only a genuinely opposite 15M trend; retain
        # the structural stop, ATR, entry-distance and reward/risk checks below.
        if trend_15m == opposite_trend:
            return _reject(result, "Independent 15M candle structure is materially opposite to the proposed direction.", "TREND_CONFLICT")
        if trend_15m == "RANGE":
            warnings = result.get("warnings")
            if not isinstance(warnings, list):
                warnings = []
            neutral_note = (
                "15M provider trend is neutral/ranging. The chart-based setup is retained for full "
                "independent price, structure, stop-distance and reward-to-risk validation; this is "
                "not treated as directional confirmation by itself."
            )
            if neutral_note not in warnings:
                warnings.append(neutral_note)
            result["warnings"] = warnings
        if trend_4h == opposite_trend:
            # A countertrend scalp needs affirmative 15M evidence; a neutral
            # RANGE label is not confirmation by itself. Day trades cannot use
            # a ranging 15M chart to override a materially opposing 4H trend.
            if _has_powerful_opposing_expansion(frame_4h, signal, atr_4h):
                return _reject(
                    result,
                    "A fresh 4H expansion candle is strongly driving against the proposed direction. The countertrend setup is blocked until that impulse weakens.",
                    "HIGHER_TIMEFRAME_CONFLICT",
                )

            if trend_15m == "RANGE" and trade_focus == "SCALP":
                edge_evidence = _range_edge_reversal_evidence(
                    frame_15m, signal, current, execution_atr
                )
                if not edge_evidence.get("confirmed"):
                    return _reject(
                        result,
                        "COUNTERTREND SCALP BLOCKED: 4H is {} and 15M is ranging. The latest completed 15M candles do not confirm a rejection at the {} 30% of the range. No directional setup is issued; wait for a completed-candle sweep/reclaim or rejection.".format(
                            trend_4h, "lower" if signal == "BUY" else "upper"
                        ),
                        "COUNTERTREND_RANGE_NOT_CONFIRMED",
                    )
                warnings = result.get("warnings")
                if not isinstance(warnings, list):
                    warnings = []
                edge_note = (
                    "COUNTERTREND SCALP — completed 15M candles confirm a {}-range-edge rejection, "
                    "but 4H remains {}. This is a short-duration scalp only; wait for the stated "
                    "entry trigger and cancel the idea if the edge fails."
                ).format(edge_evidence.get("edge"), trend_4h)
                if edge_note not in warnings:
                    warnings.append(edge_note)
                result["warnings"] = warnings
            elif trade_focus == "SCALP" and trend_15m == expected_trend:
                warnings = result.get("warnings")
                if not isinstance(warnings, list):
                    warnings = []
                countertrend_scalp_note = (
                    "COUNTERTREND SCALP RISK: 4H is {}, but completed 15M structure confirms {}. "
                    "Treat this strictly as a short-duration scalp, use the validated 15M "
                    "invalidation, and do not convert it into a day trade."
                ).format(trend_4h, expected_trend)
                if countertrend_scalp_note not in warnings:
                    warnings.append(countertrend_scalp_note)
                result["warnings"] = warnings
            else:
                return _reject(
                    result,
                    "The 4H structure materially opposes the proposed direction and 15M does not provide a confirmed aligned trend or an allowed countertrend scalp range-edge rejection.",
                    "HIGHER_TIMEFRAME_CONFLICT",
                )
    else:
        execution_atr = atr_4h
        swing = frame_4h
        max_pending_distance = 0.75 * atr_4h
        max_stop_distance = 3.0 * atr_4h
        min_stop_distance = _MIN_STOP_ATR * atr_4h
        expected_trend = "BULLISH" if signal == "BUY" else "BEARISH"
        if trend_4h != expected_trend:
            return _reject(result, "Independent 4H structure does not confirm the proposed swing direction.", "TREND_CONFLICT")

    entry = _price(result.get("entry_price"))
    stop = _price(result.get("stop_price"))
    target = _price(result.get("take_profit_1_price"))
    target2 = _price(result.get("take_profit_2_price"))
    if order_type == "WAIT" and setup == "WAITING" and (
        None in (entry, stop, target) or target2 is None
    ):
        derived = _derive_waiting_reference_levels(
            result, signal, current, swing, execution_atr, max_pending_distance
        )
        if derived:
            entry = _price(result.get("entry_price"))
            stop = _price(result.get("stop_price"))
            target = _price(result.get("take_profit_1_price"))
            target2 = _price(result.get("take_profit_2_price"))
    if None in (entry, stop, target):
            if order_type == "WAIT":
                _clear_levels(result)
                result["market_validation_status"] = "WAITING_NO_REFERENCE_LEVELS"
                result["market_validation_reasons"] = [
                    "No nearby confirmed execution-timeframe swing anchor or complete validated conditional price plan is available. The directional idea remains WAITING, but exact levels cannot be responsibly calculated from the current market data."
                ]
                return result
            return _reject(result, "The proposed entry, stop and TP1 must all be exact numeric prices.", "MISSING_LEVELS")

    if signal == "BUY" and not (stop < entry < target):
        return _reject(result, "BUY levels are invalid: require SL below entry and TP1 above entry.", "INVALID_LEVEL_GEOMETRY")
    if signal == "SELL" and not (target < entry < stop):
        return _reject(result, "SELL levels are invalid: require TP1 below entry and SL above entry.", "INVALID_LEVEL_GEOMETRY")
    if target2 is not None and not (target2 > target if signal == "BUY" else target2 < target):
        return _reject(result, "TP2 must be farther in the trade direction than TP1.", "INVALID_TARGET_SEQUENCE")

    risk = abs(entry - stop)
    reward = abs(target - entry)
    ratio = reward / risk if risk > 0 else 0

    # A stop must clear a confirmed execution-timeframe pivot by a volatility
    # buffer, not merely sit one tick beyond the wick. Missing swing evidence
    # is not treated as permission to guess a structural stop.
    required_structure_buffer = _MIN_STRUCTURE_BUFFER_ATR * execution_atr
    if signal == "BUY":
        swing_low = _price((swing.get("recent_swing_low") or {}).get("price"))
        if swing_low is None:
            bars = swing.get("candles") if isinstance(swing.get("candles"), list) else []
            lows = [_price(bar.get("low")) for bar in bars[-12:] if isinstance(bar, dict)]
            lows = [value for value in lows if value is not None]
            swing_low = min(lows) if lows else None
        structural_stop_invalid = (
            swing_low is None
            or stop > swing_low - required_structure_buffer + 1e-9
        )
    else:
        swing_high = _price((swing.get("recent_swing_high") or {}).get("price"))
        if swing_high is None:
            bars = swing.get("candles") if isinstance(swing.get("candles"), list) else []
            highs = [_price(bar.get("high")) for bar in bars[-12:] if isinstance(bar, dict)]
            highs = [value for value in highs if value is not None]
            swing_high = max(highs) if highs else None
        structural_stop_invalid = (
            swing_high is None
            or stop < swing_high + required_structure_buffer - 1e-9
        )

    if structural_stop_invalid:
        # If the AI stop fails independent pivot clearance, only a scalp may
        # be rebuilt as a fresh conditional retest plan from verified structure.
        # The replacement is always WAIT, never an executable market order.
        rebuilt = False
        if trade_focus == "SCALP":
            # A bad AI stop must not erase an otherwise valid directional
            # scalp when verified 15M structure can produce a safe retest plan.
            # Rebuild the ENTIRE plan from a confirmed pivot, then downgrade
            # it to WAIT. Never silently widen/replace a live market stop.
            _clear_levels(result)
            rebuilt = _derive_waiting_reference_levels(
                result, signal, current, swing, execution_atr, max_pending_distance
            )
            if rebuilt:
                entry = _price(result.get("entry_price"))
                stop = _price(result.get("stop_price"))
                target = _price(result.get("take_profit_1_price"))
                target2 = _price(result.get("take_profit_2_price"))
                if trade_focus == "SCALP" and None not in (entry, stop, target):
                    target2, scalp_tp2_ok = _cap_scalp_tp2(
                        result, signal, trade_focus, entry, stop, target, target2
                    )
                    if not scalp_tp2_ok:
                        rebuilt = False
                rebuilt_geometry_valid = (
                    None not in (entry, stop, target, target2)
                    and (
                        (signal == "BUY" and stop < entry < target < target2)
                        or (signal == "SELL" and target2 < target < entry < stop)
                    )
                )
                if signal == "BUY":
                    rebuilt_structure_valid = (
                        swing_low is not None
                        and stop is not None
                        and stop <= swing_low - required_structure_buffer + 1e-9
                    )
                else:
                    rebuilt_structure_valid = (
                        swing_high is not None
                        and stop is not None
                        and stop >= swing_high + required_structure_buffer - 1e-9
                    )
                if rebuilt_geometry_valid and rebuilt_structure_valid:
                    # The replacement is a conditional pending plan, not the
                    # original market entry. Keep it in WAITING state so the
                    # normal market-entry distance check cannot discard its
                    # newly calculated limit reference.
                    result["setup_status"] = "WAITING"
                    result["order_type"] = "WAIT"
                    setup = "WAITING"
                    order_type = "WAIT"
                    risk = abs(entry - stop)
                    reward = abs(target - entry)
                    ratio = reward / risk if risk > 0 else 0.0
                    warnings = result.get("warnings")
                    if not isinstance(warnings, list):
                        warnings = []
                    repair_note = (
                        "WAITING SCALP PLAN REBUILT AFTER STRUCTURAL-STOP CHECK — the original "
                        "AI stop did not clear the confirmed 15M swing. Entry, stop and targets "
                        "were recalculated from the verified 15M pullback pivot. These are "
                        "conditional planning levels only; no order is active."
                    )
                    if repair_note not in warnings:
                        warnings.append(repair_note)
                    result["warnings"] = warnings
                else:
                    rebuilt = False

        if not rebuilt:
            reason = (
                "BUY stop loss must sit at least {:.2f} ATR14 below a confirmed execution-timeframe swing low.".format(_MIN_STRUCTURE_BUFFER_ATR)
                if signal == "BUY"
                else "SELL stop loss must sit at least {:.2f} ATR14 above a confirmed execution-timeframe swing high.".format(_MIN_STRUCTURE_BUFFER_ATR)
            )
            return _reject(result, reason, "STRUCTURAL_STOP")

    if risk < min_stop_distance or risk > max_stop_distance:
        # A WAITING scalp is a conditional plan, so an oversized AI stop must
        # not erase an otherwise valid direction when verified 15M structure
        # can produce a tighter, still-structural retest plan. Never resize a
        # READY/MARKET trade and never widen a stop to force a pass.
        rebuilt_for_volatility = False
        if trade_focus == "SCALP" and setup == "WAITING" and order_type == "WAIT":
            _clear_levels(result)
            rebuilt_for_volatility = _derive_waiting_reference_levels(
                result, signal, current, swing, execution_atr, max_pending_distance
            )
            if rebuilt_for_volatility:
                rebuilt_entry = _price(result.get("entry_price"))
                rebuilt_stop = _price(result.get("stop_price"))
                rebuilt_target = _price(result.get("take_profit_1_price"))
                rebuilt_target2 = _price(result.get("take_profit_2_price"))
                rebuilt_geometry = (
                    None not in (rebuilt_entry, rebuilt_stop, rebuilt_target, rebuilt_target2)
                    and (
                        (signal == "BUY" and rebuilt_stop < rebuilt_entry < rebuilt_target < rebuilt_target2)
                        or (signal == "SELL" and rebuilt_target2 < rebuilt_target < rebuilt_entry < rebuilt_stop)
                    )
                )
                rebuilt_risk = abs(rebuilt_entry - rebuilt_stop) if rebuilt_geometry else 0.0
                rebuilt_reward = abs(rebuilt_target - rebuilt_entry) if rebuilt_geometry else 0.0
                rebuilt_ratio = rebuilt_reward / rebuilt_risk if rebuilt_risk > 0 else 0.0
                rebuilt_target2, rebuilt_tp2_ok = _cap_scalp_tp2(
                    result, signal, trade_focus, rebuilt_entry, rebuilt_stop,
                    rebuilt_target, rebuilt_target2
                ) if rebuilt_geometry else (None, False)
                rebuilt_for_volatility = bool(
                    rebuilt_geometry and rebuilt_tp2_ok
                    and min_stop_distance <= rebuilt_risk <= max_stop_distance
                    and rebuilt_ratio + _REWARD_RISK_EPSILON >= _MIN_REWARD_RISK
                )
                if rebuilt_for_volatility:
                    entry, stop, target, target2 = (
                        rebuilt_entry, rebuilt_stop, rebuilt_target, rebuilt_target2
                    )
                    risk, reward, ratio = rebuilt_risk, rebuilt_reward, rebuilt_ratio
                    warnings = result.get("warnings")
                    if not isinstance(warnings, list):
                        warnings = []
                    note = (
                        "WAITING SCALP LEVELS REBUILT AFTER VOLATILITY CHECK — the original "
                        "AI stop exceeded the scalp risk limit. Entry and stop were recalculated "
                        "from verified completed 15M structure; the replacement passed the "
                        "0.80–3.00 ATR stop range and minimum 1.50R TP1 check. This is a "
                        "conditional plan only, not an order."
                    )
                    if note not in warnings:
                        warnings.append(note)
                    result["warnings"] = warnings
        if not rebuilt_for_volatility:
            return _reject(
                result,
                "Stop distance is {:.2f} ATR14; it must be between {:.2f} and 3.00 ATR14 for this trade horizon.".format(
                    risk / execution_atr, _MIN_STOP_ATR
                ),
                "VOLATILITY_RISK",
            )
    if ratio + _REWARD_RISK_EPSILON < _MIN_REWARD_RISK:
        return _reject(
            result,
            "TP1 offers {:.2f}R; at least {:.2f}R is required after the structural stop is applied.".format(
                ratio, _MIN_REWARD_RISK
            ),
            "POOR_RISK_REWARD",
        )

    # Apply the scalp target window only after structural stop and volatility
    # checks so a more important safety rejection is never masked by TP2.
    target2, scalp_tp2_ok = _cap_scalp_tp2(
        result, signal, trade_focus, entry, stop, target, target2
    )
    if not scalp_tp2_ok:
        return _reject(
            result,
            "TP1 leaves no room for a later TP2 within the 2.00R SCALP target limit. A farther second target is not issued.",
            "SCALP_TP2_WINDOW_EXCEEDED",
        )

    # A buy is triggered on the ask and a sell on the bid when supplied.
    distance = abs(entry - entry_reference)
    if order_type == "MARKET":
        market_tolerance = (0.35 if trade_focus != "SWING" else 0.75) * execution_atr
        if distance > market_tolerance:
            result["setup_status"] = "WAITING"
            result["order_type"] = "WAIT"
            result["market_validation_status"] = "ENTRY_TOO_FAR"
            result["market_validation_reasons"] = ["Current price is too far from the proposed market entry; do not chase it."]
            result.setdefault("warnings", []).append("MARKET ENTRY WITHHELD: price has moved too far from the proposed entry. Wait for a new confirmation.")
            return result
    elif order_type in {"LIMIT", "STOP"}:
        correct_side = (
            (signal == "BUY" and order_type == "LIMIT" and entry < entry_reference)
            or (signal == "SELL" and order_type == "LIMIT" and entry > entry_reference)
            or (signal == "BUY" and order_type == "STOP" and entry > entry_reference)
            or (signal == "SELL" and order_type == "STOP" and entry < entry_reference)
        )
        if not correct_side:
            return _reject(result, "The pending-order entry is already crossed or is on the wrong side of the independent reference price.", "ENTRY_ALREADY_CROSSED")

        timing = _entry_timing_evidence(swing, signal, entry_reference, execution_atr)
        if not timing.get("available"):
            return _withhold_pending_entry(
                result,
                str(timing.get("reason") or "Entry timing cannot be checked from completed candles."),
            )

        if distance > max_pending_distance:
            return _withhold_pending_entry(
                result,
                "The proposed pending entry is {:.2f} ATR from current price; the limit is {:.2f} ATR. A return to a distant zone is not assumed.".format(
                    distance / execution_atr, max_pending_distance / execution_atr
                ),
                "ENTRY_TOO_FAR",
            )

        if order_type == "LIMIT":
            anchor = timing.get("anchor")
            if anchor is None:
                return _withhold_pending_entry(
                    result,
                    "No confirmed execution-timeframe swing anchor supports this limit entry.",
                )
            anchor_distance = abs(entry - anchor) / execution_atr
            if anchor_distance > 0.25:
                return _withhold_pending_entry(
                    result,
                    "The proposed limit is {:.2f} ATR from the latest confirmed swing anchor; it must be within 0.25 ATR of that anchor.".format(anchor_distance),
                )
            if not timing.get("pullback_active") and distance > 0.18 * execution_atr:
                return _withhold_pending_entry(
                    result,
                    "The latest completed candles do not show an active pullback toward the proposed limit zone. Do not assume price will return; wait for a fresh retest or a nearby continuation trigger.",
                    retain_reference_levels=True,
                )

        elif order_type == "STOP":
            range_edge = timing["range_high"] if signal == "BUY" else timing["range_low"]
            breakout_gap = (entry - range_edge) if signal == "BUY" else (range_edge - entry)
            already_broken = current >= range_edge if signal == "BUY" else current <= range_edge
            if already_broken:
                return _withhold_pending_entry(
                    result,
                    "The latest completed price has already crossed the recent range boundary. The proposed STOP is stale; wait for a fresh structure.",
                    "BREAKOUT_ALREADY_CROSSED",
                )
            if breakout_gap <= 0 or breakout_gap > 0.20 * execution_atr:
                return _withhold_pending_entry(
                    result,
                    "The STOP trigger must sit just beyond the recent 12-candle range boundary, no more than 0.20 ATR away.",
                )

    result["observed_current_price"] = current
    result["risk_reward"] = "1:{}".format(round(ratio, 2))
    if order_type == "WAIT":
        warnings = result.get("warnings")
        if not isinstance(warnings, list):
            warnings = []
        conditional_note = (
            "CONDITIONAL LEVELS ONLY — NOT AN ORDER: do not place or stage an "
            "order until the stated entry confirmation occurs; recheck all levels "
            "against the live chart."
        )
        if conditional_note not in warnings:
            warnings.append(conditional_note)
        result["warnings"] = warnings
    result["market_validation_status"] = "PASSED"
    result["market_validation_reasons"] = [
        "Reference price and timestamps verified against completed Twelve Data candles.",
        "Independent 4H/15M structure checked; neutral 15M readings are not treated as opposing trends.",
        "Stop clears the confirmed execution-timeframe swing by at least 0.15 ATR14.",
        "Stop distance is at least 0.80 ATR14 and TP1 reward-to-risk is at least 1.50R.",
    ]
    if order_type == "WAIT":
        result["market_validation_reasons"].append(
            "Conditional planning levels passed validation; order_type WAIT is not executable."
        )
    return result
