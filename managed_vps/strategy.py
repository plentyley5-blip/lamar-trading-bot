"""Fast M1 impulse scalping signals with M5 directional context.

The live forming M1 candle and current bid/ask are used deliberately so the
engine can react to developing price movement instead of waiting for an H1
setup or a fully completed M1 candle. M5 is a short-term context/weighting
input, not a slow hard gate.
"""
from __future__ import annotations

from math import ceil, isfinite
from typing import Sequence


def balance_equity_entry_plan(balance_usd: float, equity_usd: float) -> tuple[float, int]:
    """Return (lot size, max open Gold positions) for the lower USD account value.

    Tiers are deliberately stepped and bounded to the user's requested schedule.
    Above $500 the final tier remains in force until a new schedule is specified.
    """
    balance = float(balance_usd)
    equity = float(equity_usd)
    if not isfinite(balance) or not isfinite(equity):
        return 0.0, 0
    capital = min(balance, equity)
    if capital < 5.0:
        return 0.0, 0
    if capital <= 30.0:
        return 0.01, 2
    if capital <= 50.0:
        return 0.02, 3
    if capital <= 100.0:
        return 0.03, 4
    if capital <= 300.0:
        return 0.04, 5
    if capital < 400.0:
        return 0.05, 6
    return 0.06, 7

def account_tier_slots_used(open_positions: int, open_volume: float, entry_volume: float) -> int:
    """Count occupied account-tier entry slots on both hedging and netting MT5 accounts."""
    positions = max(0, int(open_positions))
    volume = max(0.0, float(open_volume))
    unit = float(entry_volume)
    if not isfinite(volume) or not isfinite(unit) or unit <= 0.0:
        return positions
    volume_slots = ceil(max(0.0, volume - 1e-12) / unit) if volume > 0.0 else 0
    return max(positions, volume_slots)



def _ema(values: Sequence[float], period: int) -> list[float]:
    if period < 1 or len(values) < period:
        return []
    alpha = 2.0 / (period + 1.0)
    value = float(values[0])
    result = [value]
    for item in values[1:]:
        value = alpha * float(item) + (1.0 - alpha) * value
        result.append(value)
    return result


def _atr(rates: Sequence[dict], period: int = 14) -> float | None:
    if len(rates) < period + 1:
        return None
    ranges = []
    for index in range(1, len(rates)):
        current = rates[index]
        previous_close = float(rates[index - 1]["close"])
        high = float(current["high"])
        low = float(current["low"])
        ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    value = sum(ranges[-period:]) / period
    return value if isfinite(value) and value > 0 else None


def market_scores(
    m1_rates: Sequence[dict],
    m5_rates: Sequence[dict],
    bid: float,
    ask: float,
    previous_bid: float = 0.0,
    previous_delta: float = 0.0,
) -> tuple[int, int, float, float, float] | None:
    """Return BUY/SELL impulse scores, M1 ATR, current bid and tick delta."""
    if len(m1_rates) < 40 or len(m5_rates) < 40 or bid <= 0 or ask <= 0:
        return None

    m1_close = [float(row["close"]) for row in m1_rates]
    m5_close = [float(row["close"]) for row in m5_rates]
    fast_m1 = _ema(m1_close, 3)
    slow_m1 = _ema(m1_close, 8)
    fast_m5 = _ema(m5_close, 5)
    slow_m5 = _ema(m5_close, 13)
    atr_value = _atr(m1_rates, 14)
    if not all((fast_m1, slow_m1, fast_m5, slow_m5)) or atr_value is None:
        return None

    mid = (float(bid) + float(ask)) / 2.0
    live_m1 = m1_rates[-1]       # current, still-forming one-minute candle
    live_m5 = m5_rates[-1]       # current, still-forming five-minute candle
    m1_body = mid - float(live_m1["open"])
    m5_body = mid - float(live_m5["open"])
    impulse = mid - float(m1_close[-4])
    tick_delta = float(bid) - float(previous_bid) if previous_bid > 0 else 0.0

    buy = 50
    sell = 50

    # M1 is the entry engine: fast/slow alignment and live price location.
    if fast_m1[-1] > slow_m1[-1]:
        buy += 7
    elif fast_m1[-1] < slow_m1[-1]:
        sell += 7
    if mid > fast_m1[-1]:
        buy += 6
    elif mid < fast_m1[-1]:
        sell += 6

    # React to the developing candle body, not only the previous closed candle.
    body_ratio = m1_body / atr_value
    if body_ratio >= 0.05:
        buy += 7
    elif body_ratio <= -0.05:
        sell += 7
    if body_ratio >= 0.15:
        buy += 5
    elif body_ratio <= -0.15:
        sell += 5

    # Short burst over the latest few M1 bars catches the first push.
    impulse_ratio = impulse / atr_value
    if impulse_ratio >= 0.08:
        buy += 8
    elif impulse_ratio <= -0.08:
        sell += 8
    if impulse_ratio >= 0.20:
        buy += 5
    elif impulse_ratio <= -0.20:
        sell += 5

    # M5 is context only. Keep its weight light so a fresh M1 reversal can
    # turn the entry direction instead of remaining pinned to the prior trend.
    m5_up = fast_m5[-1] > slow_m5[-1]
    m5_down = fast_m5[-1] < slow_m5[-1]
    if m5_up:
        buy += 4
        if m5_body > 0:
            buy += 1
    elif m5_down:
        sell += 4
        if m5_body < 0:
            sell += 1

    # Recent micro-breakout adds confirmation without waiting for candle close.
    prior_high = max(float(row["high"]) for row in m1_rates[-5:-1])
    prior_low = min(float(row["low"]) for row in m1_rates[-5:-1])
    if mid > prior_high:
        buy += 7
    elif mid < prior_low:
        sell += 7

    # Tick direction is a small tie-breaker, never the sole entry reason.
    if tick_delta > 0:
        buy += 3
    elif tick_delta < 0:
        sell += 3
    if previous_delta > 0 and tick_delta < previous_delta:
        sell += 1
    elif previous_delta < 0 and tick_delta > previous_delta:
        buy += 1

    return min(100, buy), min(100, sell), atr_value, float(bid), tick_delta


def direction_from_tick_delta(tick_delta: float) -> int:
    """Return the direction of the most recently observed bid-price change."""
    try:
        delta = float(tick_delta)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not isfinite(delta) or delta == 0.0:
        return 0
    return 1 if delta > 0.0 else -1


def direction_from_scores(
    buy_score: int,
    sell_score: int,
    minimum_entry_score: int = 60,
    minimum_advantage: int = 8,
) -> int:
    """Return 1 for BUY, -1 for SELL, or 0 when M1 has no clear impulse."""
    if buy_score >= minimum_entry_score and buy_score - sell_score >= minimum_advantage:
        return 1
    if sell_score >= minimum_entry_score and sell_score - buy_score >= minimum_advantage:
        return -1
    return 0


def direction_from_recent_price_drift(
    samples: Sequence[tuple[float, float]],
    now: float,
    lookback_seconds: float = 5.0,
    minimum_move: float = 0.0,
) -> int:
    """Confirm exit direction from net price drift across a full lookback window.

    A single quote/tick cannot confirm an exit. Samples are (monotonic_time, bid).
    Returns 1 for rising price, -1 for falling price, or 0 when history is too
    short/stale or the net move is smaller than the requested threshold.
    """
    try:
        current_time = float(now)
        lookback = float(lookback_seconds)
        threshold = max(0.0, float(minimum_move))
    except (TypeError, ValueError, OverflowError):
        return 0
    if (
        not isfinite(current_time)
        or not isfinite(lookback)
        or not isfinite(threshold)
        or lookback <= 0.0
    ):
        return 0

    valid = []
    for sample in samples:
        try:
            sample_time, sample_price = float(sample[0]), float(sample[1])
        except (TypeError, ValueError, OverflowError, IndexError):
            continue
        if isfinite(sample_time) and isfinite(sample_price) and sample_price > 0:
            valid.append((sample_time, sample_price))
    if len(valid) < 2:
        return 0

    # The newest sample must be recent; stale market data cannot confirm exit.
    latest_time, latest_price = max(valid, key=lambda item: item[0])
    if latest_time > current_time or current_time - latest_time > 1.0:
        return 0

    cutoff = current_time - lookback
    start_candidates = [item for item in valid if item[0] <= cutoff]
    if not start_candidates:
        return 0
    start_time, start_price = max(start_candidates, key=lambda item: item[0])
    if latest_time - start_time < lookback:
        return 0

    drift = latest_price - start_price
    if abs(drift) < threshold:
        return 0
    return 1 if drift > 0.0 else -1


POSITION_MIN_HOLD_SECONDS = 8.0
POSITION_INVALIDATION_SECONDS = 10.0
POSITION_INVALIDATION_ATR = 0.20
PROFIT_GIVEBACK_FRACTION = 0.40


def position_exit_reason(
    side: str,
    age_seconds: float,
    net_profit: float,
    peak_profit: float,
    buy_score: int,
    sell_score: int,
    adverse_move_atr: float,
    profit_arm: float = 0.10,
) -> str:
    """Return software exit signals only for positions already in net profit.

    A reversal while red is deliberately not a close instruction. This worker
    does not attach an individual SL/TP; broker stop-out rules can still liquidate
    the account when margin is insufficient.
    """
    age = max(0.0, float(age_seconds))
    net = float(net_profit)
    peak = max(0.0, float(peak_profit))
    adverse = max(0.0, float(adverse_move_atr))

    if age < POSITION_MIN_HOLD_SECONDS:
        return ""

    reversed_signal = reversal_from_scores(
        side,
        buy_score,
        sell_score,
        minimum_reversal_score=64,
        minimum_advantage=10,
    )

    if reversed_signal and net > 0.0:
        return "secure_profit_on_confirmed_reversal"

    if (
        peak >= max(0.0, float(profit_arm))
        and net > 0.0
        and net <= peak * (1.0 - PROFIT_GIVEBACK_FRACTION)
    ):
        return "secure_profit_after_giveback"

    # An opposite signal while the trade is red is not a market-close
    # instruction. The worker keeps managing it toward a protected exit.
    return ""



# Video-matched basket management: hold through ordinary tick noise, let the
# position develop, and only treat a sustained five-second adverse drift as a
# possible loss invalidation. These are minimums, not guaranteed exit times.
BASKET_MIN_HOLD_SECONDS = 15.0
BASKET_LOSS_INVALIDATION_SECONDS = 25.0
BASKET_LOSS_INVALIDATION_ATR = 0.35
BASKET_PROFIT_GIVEBACK_FRACTION = 0.25
BASKET_PROFIT_LOCK_TRIGGER = 0.10

EXIT_TREND_LOOKBACK_SECONDS = 5.0
EXIT_TREND_MIN_MOVE_ATR = 0.05


def basket_profit_exit_allowed(
    net_profit: float,
    estimated_close_costs: float,
    minimum_profit: float = 0.10,
) -> bool:
    """Allow a whole-basket close only after net P/L covers all close costs."""
    net = float(net_profit)
    costs = max(0.0, float(estimated_close_costs))
    minimum = max(0.0, float(minimum_profit))
    return isfinite(net) and isfinite(costs) and isfinite(minimum) and net >= max(costs, minimum)


def basket_exit_reason(
    side: str,
    age_seconds: float,
    net_profit: float,
    peak_profit: float,
    buy_score: int,
    sell_score: int,
    adverse_move_atr: float,
    profit_target: float = 0.10,
    confirmed_direction: int = 0,
) -> str:
    """Evaluate same-direction Gold positions as one profit-managed scalping basket.

    Ordinary opposite ticks do not close a basket. Profit exits are delayed until
    the youngest ticket has been held for at least 15 seconds. A losing basket is
    cut only after at least 25 seconds, >=0.35 ATR adverse movement, and a
    sustained opposite direction supplied by the five-second price-drift filter.
    Individual tickets deliberately have no fixed SL/TP.
    """
    age = max(0.0, float(age_seconds))
    net = float(net_profit)
    peak = max(0.0, float(peak_profit))
    adverse = max(0.0, float(adverse_move_atr))
    target = max(0.0, float(profit_target))

    opposite_direction = (
        (side.upper() == "BUY" and int(confirmed_direction) < 0)
        or (side.upper() == "SELL" and int(confirmed_direction) > 0)
    )
    if (
        net < 0.0
        and opposite_direction
        and age >= BASKET_LOSS_INVALIDATION_SECONDS
        and adverse >= BASKET_LOSS_INVALIDATION_ATR
    ):
        return "close_losing_basket_on_confirmed_reversal"

    # A single opposite tick is normal market noise for a fast scalper.
    # The worker passes an exit direction only after a full price-drift window.

    if age < BASKET_MIN_HOLD_SECONDS:
        return ""

    reversed_signal = reversal_from_scores(
        side,
        buy_score,
        sell_score,
        minimum_reversal_score=60,
        minimum_advantage=8,
    )

    # Close the group together once the combined P/L is positive.
    if net >= target and target > 0.0:
        return "close_profitable_basket"

    if reversed_signal and net > 0.0:
        return "secure_basket_profit_on_reversal"

    # Arm protection as soon as the basket has earned a small net gain,
    # not only after it has reached the larger full scalp target. Once armed,
    # protect at least 75% of the peak by closing after a 25% giveback.
    lock_trigger = min(target, BASKET_PROFIT_LOCK_TRIGGER) if target > 0.0 else BASKET_PROFIT_LOCK_TRIGGER
    if (
        peak >= lock_trigger
        and net > 0.0
        and net <= peak * (1.0 - BASKET_PROFIT_GIVEBACK_FRACTION)
    ):
        return "secure_basket_profit_after_giveback"

    # A red basket without the confirmed, aged, adverse reversal conditions
    # remains open. Broker margin/stop-out rules remain external to this worker.
    return ""

def reversal_from_scores(
    side: str,
    buy_score: int,
    sell_score: int,
    minimum_reversal_score: int = 64,
    minimum_advantage: int = 10,
) -> bool:
    side = side.upper()
    if side == "BUY":
        return sell_score >= minimum_reversal_score and sell_score - buy_score >= minimum_advantage
    if side == "SELL":
        return buy_score >= minimum_reversal_score and buy_score - sell_score >= minimum_advantage
    return False
