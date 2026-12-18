"""Fast M1 impulse scalping signals with M5 directional context.

The live forming M1 candle and current bid/ask are used deliberately so the
engine can react to developing price movement instead of waiting for an H1
setup or a fully completed M1 candle. M5 is a short-term context/weighting
input, not a slow hard gate.
"""
from __future__ import annotations

from math import ceil, floor, isfinite
from typing import Sequence


def balance_equity_entry_plan(balance_usd: float, equity_usd: float) -> tuple[float, int]:
    """Return the hard per-ticket lot and basket-order ceiling for account capital.

    The lower of USD balance and equity determines the tier. Any positive
    account balance up to $10 uses one 0.01-lot ticket. Above $10 through $30
    it may use two 0.01-lot tickets. Above $30, only the lot size scales upward;
    the basket remains capped at two tickets. There is no application-side
    margin pre-check: MT5/the broker decides whether the requested order is accepted.
    """
    try:
        balance = float(balance_usd)
        equity = float(equity_usd)
    except (TypeError, ValueError, OverflowError):
        return 0.0, 0
    if not isfinite(balance) or not isfinite(equity):
        return 0.0, 0
    capital = min(balance, equity)
    if capital <= 0.0:
        return 0.0, 0
    if capital <= 10.0:
        return 0.01, 1
    if capital <= 30.0:
        return 0.01, 2
    if capital <= 50.0:
        return 0.02, 2
    if capital <= 100.0:
        return 0.03, 2
    if capital <= 300.0:
        return 0.04, 2
    if capital < 400.0:
        return 0.05, 2
    return 0.06, 2


def effective_basket_order_count(configured_order_count: int, tier_max_positions: int) -> int:
    """Apply account-tier limits even when persisted app settings request more orders."""
    try:
        configured = int(configured_order_count)
        tier_limit = int(tier_max_positions)
    except (TypeError, ValueError, OverflowError):
        return 0
    if configured < 1 or tier_limit < 1:
        return 0
    return min(configured, tier_limit)

def risk_limited_volume(
    tier_volume: float,
    minimum_volume: float,
    volume_step: float,
    maximum_volume: float,
    per_ticket_risk_budget_usd: float,
    minimum_lot_stop_loss_usd: float,
) -> float:
    """Cap the tier lot so the basket stays within the configured risk budget."""
    try:
        tier = float(tier_volume)
        minimum = float(minimum_volume)
        step = float(volume_step)
        maximum = float(maximum_volume)
        budget = float(per_ticket_risk_budget_usd)
        minimum_loss = float(minimum_lot_stop_loss_usd)
    except (TypeError, ValueError, OverflowError):
        return 0.0

    values = (tier, minimum, step, maximum, budget, minimum_loss)
    if not all(isfinite(value) for value in values):
        return 0.0
    if tier <= 0.0 or minimum <= 0.0 or step <= 0.0 or maximum < minimum:
        return 0.0
    if budget <= 0.0 or minimum_loss <= 0.0:
        return 0.0

    loss_per_lot = minimum_loss / minimum
    risk_capped = min(tier, maximum, budget / loss_per_lot)
    if risk_capped < minimum - 1e-9:
        return 0.0

    volume = floor((risk_capped + 1e-12) / step) * step
    digits = max(0, min(8, len(str(step).split(".")[-1].rstrip("0"))))
    volume = round(volume, digits)
    if volume < minimum - 1e-9 or volume > maximum + 1e-9:
        return 0.0
    return volume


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
    """Return BUY/SELL only when M1/M5 impulse scores show a meaningful edge."""
    if buy_score >= minimum_entry_score and buy_score - sell_score >= minimum_advantage:
        return 1
    if sell_score >= minimum_entry_score and sell_score - buy_score >= minimum_advantage:
        return -1
    return 0


ENTRY_CONFIRMATION_SECONDS = 0.75
ENTRY_CONFIRMATION_MIN_SAMPLES = 3
ENTRY_PRICE_CONFIRMATION_SECONDS = 1.0
ENTRY_PRICE_MIN_MOVE_ATR = 0.03
MAX_ENTRY_SPREAD_ATR = 0.35


def direction_from_confirmed_scores(
    samples: Sequence[tuple[float, int]],
    now: float,
    confirmation_seconds: float = ENTRY_CONFIRMATION_SECONDS,
    minimum_samples: int = ENTRY_CONFIRMATION_MIN_SAMPLES,
) -> int:
    """Require one uninterrupted score direction over a short confirmation window.

    Samples are (monotonic_time, direction). A neutral or opposite sample breaks
    the sequence; stale data cannot authorize a new market order.
    """
    try:
        current_time = float(now)
        window = float(confirmation_seconds)
        required = max(2, int(minimum_samples))
    except (TypeError, ValueError, OverflowError):
        return 0
    if not isfinite(current_time) or not isfinite(window) or window <= 0:
        return 0

    valid = []
    for sample in samples:
        try:
            stamp, direction = float(sample[0]), int(sample[1])
        except (TypeError, ValueError, OverflowError, IndexError):
            continue
        if isfinite(stamp) and direction in (-1, 0, 1) and stamp <= current_time:
            valid.append((stamp, direction))
    valid.sort(key=lambda item: item[0])
    if len(valid) < required:
        return 0

    latest_time, direction = valid[-1]
    if direction == 0 or current_time - latest_time > 0.60:
        return 0

    cutoff = current_time - window
    recent = [item for item in valid if item[0] >= cutoff]
    if len(recent) < required or recent[0][0] > cutoff + 0.15:
        return 0
    if latest_time - recent[0][0] < window - 0.15:
        return 0
    if any(item[1] != direction for item in recent):
        return 0
    return direction


def entry_spread_allowed(spread: float, atr_value: float,
                         maximum_spread_atr: float = MAX_ENTRY_SPREAD_ATR) -> bool:
    """Reject entries when transaction spread is too large relative to M1 volatility."""
    try:
        spread_value = float(spread)
        atr = float(atr_value)
        maximum = float(maximum_spread_atr)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        isfinite(spread_value) and isfinite(atr) and isfinite(maximum)
        and spread_value >= 0.0 and atr > 0.0 and maximum > 0.0
        and spread_value / atr <= maximum
    )


def confirmed_spike_entry_direction(
    context_direction: int,
    tick_direction: int,
    previous_spike_direction: int,
) -> tuple[int, int]:
    """Emit one entry event for each distinct, context-confirmed tick impulse.

    The short tick direction must agree with either the M1/M5 score or the
    EMA/RSI context. Repeated samples in the same uninterrupted impulse do not
    create duplicate entries. A neutral interval or a direction reversal
    rearms the detector for the next spike, including within the same M1 bar.
    """
    try:
        context = int(context_direction)
        tick = int(tick_direction)
        previous = int(previous_spike_direction)
    except (TypeError, ValueError, OverflowError):
        return 0, 0

    if tick not in (-1, 0, 1) or context not in (-1, 0, 1):
        return 0, 0
    if tick == 0:
        return 0, 0
    # A tick burst is only an execution trigger, never a direction signal by
    # itself. Require the M1/M5 score or EMA/RSI fallback to agree first.
    # This prevents blind entries during neutral conditions and countertrend
    # entries that are only a few fast quotes of market noise.
    if context == 0 or tick != context:
        return 0, 0
    if tick == previous:
        return 0, previous
    return tick, tick


def pending_spike_entry_is_current(
    pending_direction: int,
    tick_direction: int,
    age_seconds: float,
    maximum_age_seconds: float = 1.5,
) -> bool:
    """Keep a confirmed reversal queued through a brief neutral pause.

    A queued spike is cancelled only when it expires or price confirms a
    renewed move in the opposite direction. A neutral sample alone must not
    erase the hand-off while the previous basket is being closed.
    """
    try:
        pending = int(pending_direction)
        current = int(tick_direction)
        age = float(age_seconds)
        maximum_age = float(maximum_age_seconds)
    except (TypeError, ValueError, OverflowError):
        return False
    if (
        pending not in (-1, 1)
        or current not in (-1, 0, 1)
        or not isfinite(age)
        or not isfinite(maximum_age)
        or age < 0.0
        or maximum_age <= 0.0
        or age > maximum_age
    ):
        return False
    return current in (0, pending)


def direction_from_micro_spike(
    samples: Sequence[tuple[float, float]],
    now: float,
    lookback_seconds: float = 0.75,
    minimum_move: float = 0.0,
    minimum_samples: int = 3,
) -> int:
    """Detect short tick bursts with tolerance for the worker's 250 ms scan cadence.

    Samples are (monotonic_time, mid_price). The first sample may be up to
    350 ms older than the nominal lookback so scheduler jitter does not make
    a 750 ms spike detector permanently return WAIT.
    """
    try:
        current_time = float(now)
        lookback = float(lookback_seconds)
        threshold = max(0.0, float(minimum_move))
        required = max(3, int(minimum_samples))
    except (TypeError, ValueError, OverflowError):
        return 0
    if (
        not isfinite(current_time) or not isfinite(lookback)
        or not isfinite(threshold) or lookback <= 0.0
    ):
        return 0

    recent = []
    for sample in samples:
        try:
            stamp, price = float(sample[0]), float(sample[1])
        except (TypeError, ValueError, OverflowError, IndexError):
            continue
        if (
            isfinite(stamp) and isfinite(price) and price > 0.0
            and current_time - lookback - 0.35 <= stamp <= current_time
        ):
            recent.append((stamp, price))
    recent.sort(key=lambda item: item[0])
    if len(recent) < required:
        return 0

    first_time, first_price = recent[0]
    last_time, last_price = recent[-1]
    if current_time - last_time > 0.35:
        return 0
    if last_time - first_time < lookback * 0.5:
        return 0

    move = last_price - first_price
    if abs(move) < threshold:
        return 0
    return 1 if move > 0.0 else -1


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



# Profit handling only. Entry cadence and direction selection remain the
# existing tick-reactive worker behaviour.
# Fast 0.75-second micro-spikes remain the aggressive entry trigger. Exits
# deliberately use a slower confirmed swing so ordinary quote noise does not
# immediately reverse a newly opened basket.
BASKET_MIN_HOLD_SECONDS = 8.0
BASKET_REVERSAL_LOSS_EXIT_SECONDS = 12.0
BASKET_RECOVERY_REVIEW_SECONDS = 60.0
BASKET_EARLY_LOSS_EXIT_SECONDS = 12.0
BASKET_EARLY_LOSS_EXIT_ATR = 0.80
BASKET_LOSS_REVERSAL_MIN_ADVERSE_ATR = 0.35
BASKET_HARD_STOP_ATR = 1.25
BASKET_PROFIT_GIVEBACK_FRACTION = 0.30
BASKET_PROFIT_LOCK_TRIGGER = 0.20


def broker_emergency_stop_price(
    side: str,
    entry_price: float,
    atr_value: float,
    point: float,
    stops_level_points: float = 0.0,
) -> float | None:
    """Calculate the broker-side emergency SL at the software hard-stop distance.

    Refuse entry when the broker minimum stop distance is wider than the
    strategy's 1.25 ATR risk boundary. Never widen risk silently or send an
    opening order without a valid protective stop.
    """
    try:
        normalized_side = str(side).upper()
        entry = float(entry_price)
        atr = float(atr_value)
        price_point = float(point)
        minimum_points = float(stops_level_points)
    except (TypeError, ValueError, OverflowError):
        return None

    if (
        normalized_side not in ("BUY", "SELL")
        or not all(isfinite(value) for value in (entry, atr, price_point, minimum_points))
        or entry <= 0.0 or atr <= 0.0 or price_point <= 0.0 or minimum_points < 0.0
    ):
        return None

    stop_distance = atr * BASKET_HARD_STOP_ATR
    broker_minimum_distance = minimum_points * price_point
    if stop_distance <= broker_minimum_distance + price_point:
        return None

    stop = entry - stop_distance if normalized_side == "BUY" else entry + stop_distance
    return stop if isfinite(stop) and stop > 0.0 else None


# This five-second drift is exclusively for exit management, never entry gating.
EXIT_TREND_LOOKBACK_SECONDS = 5.0
EXIT_TREND_MIN_MOVE_ATR = 0.10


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


def consecutive_loss_streak(closed_basket_results: Sequence[float]) -> int:
    """Count consecutive losing completed baskets from newest to oldest."""
    streak = 0
    for value in reversed(closed_basket_results):
        try:
            net = float(value)
        except (TypeError, ValueError, OverflowError):
            break
        if not isfinite(net):
            break
        if net < 0.0:
            streak += 1
        else:
            break
    return streak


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
    """Manage aggressive M1 entries with deliberate swing-based exits.

    The entry engine may react to a 0.75-second price burst. That burst is
    intentionally NOT reused as an exit trigger. A losing basket gets a
    minimum recovery window and requires both a meaningful adverse excursion
    and a sustained opposite price drift. The ATR emergency stop remains the
    hard software loss boundary. A profitable basket is allowed to develop;
    it is protected by a cost-aware reversal exit or a trailing giveback rule.
    """
    age = max(0.0, float(age_seconds))
    net = float(net_profit)
    peak = max(0.0, float(peak_profit))
    adverse = max(0.0, float(adverse_move_atr))
    target = max(0.0, float(profit_target))
    normalized_side = side.upper()
    side_direction = 1 if normalized_side == "BUY" else -1 if normalized_side == "SELL" else 0

    opposite_direction = (
        side_direction != 0 and int(confirmed_direction) == -side_direction
    )

    # Emergency protection is independent of the recovery hold.
    if net <= 0.0:
        if adverse >= BASKET_HARD_STOP_ATR:
            return "close_losing_basket_hard_stop"

        # A tiny opposite tick is normal noise during a Gold pullback. Only
        # cut a red basket after it has had time to develop, price has moved
        # materially against the entry, and the slower swing detector confirms
        # the opposite direction across its full five-second window.
        if (
            age >= BASKET_REVERSAL_LOSS_EXIT_SECONDS
            and adverse >= BASKET_LOSS_REVERSAL_MIN_ADVERSE_ATR
            and opposite_direction
        ):
            return "close_losing_basket_on_confirmed_swing_reversal"
        return ""

    # Do not scalp out on an early flicker or a neutral/noisy quote sequence.
    if age < BASKET_MIN_HOLD_SECONDS:
        return ""

    if target > 0.0 and net >= target:
        return "close_profitable_basket"

    # A winning basket may bank only after a meaningful opposite swing. The
    # worker separately checks that net profit covers close-side costs and the
    # minimum profit floor before submitting the close.
    if net >= BASKET_PROFIT_LOCK_TRIGGER and opposite_direction:
        return "secure_basket_profit_on_confirmed_swing_reversal"

    # Trail a meaningful peak, not every tiny floating gain. This allows a
    # good Gold impulse to continue while still protecting a substantial
    # portion of the profit already achieved.
    if (
        peak >= BASKET_PROFIT_LOCK_TRIGGER
        and net > 0.0
        and net <= peak * (1.0 - BASKET_PROFIT_GIVEBACK_FRACTION)
    ):
        return "secure_basket_profit_after_giveback"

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



def _rsi(values: Sequence[float], period: int = 14) -> float | None:
    """Return Wilder RSI for the latest value in a price series."""
    if period < 2 or len(values) < period + 1:
        return None
    deltas = [
        float(values[index]) - float(values[index - 1])
        for index in range(1, len(values))
    ]
    if not all(isfinite(value) for value in deltas):
        return None
    gains = [max(0.0, value) for value in deltas]
    losses = [max(0.0, -value) for value in deltas]
    average_gain = sum(gains[:period]) / period
    average_loss = sum(losses[:period]) / period
    for index in range(period, len(deltas)):
        average_gain = ((average_gain * (period - 1)) + gains[index]) / period
        average_loss = ((average_loss * (period - 1)) + losses[index]) / period
    if average_loss <= 0.0:
        return 100.0 if average_gain > 0.0 else 50.0
    relative_strength = average_gain / average_loss
    value = 100.0 - (100.0 / (1.0 + relative_strength))
    return value if isfinite(value) else None


def m1_ema_rsi_momentum_signal(
    rates: Sequence[dict],
    current_price: float,
    ema_period: int = 9,
    rsi_period: int = 14,
    buy_rsi: float = 55.0,
    sell_rsi: float = 45.0,
) -> int:
    """Return a fresh M1 EMA cross confirmed by RSI and the live candle body.

    rates must include the currently-forming last M1 candle. The EMA cross is
    measured against the last completed close and the current live price; RSI
    is updated with that same live price. Returns 1=BUY, -1=SELL, 0=WAIT.
    """
    try:
        price = float(current_price)
        ema_length = int(ema_period)
        rsi_length = int(rsi_period)
        buy_level = float(buy_rsi)
        sell_level = float(sell_rsi)
        if (
            not isfinite(price) or price <= 0.0
            or ema_length < 2 or rsi_length < 2
            or not isfinite(buy_level) or not isfinite(sell_level)
            or buy_level <= sell_level
            or len(rates) < max(ema_length + 2, rsi_length + 2)
        ):
            return 0

        completed = rates[:-1]
        closed_closes = [float(row["close"]) for row in completed]
        previous_close = closed_closes[-1]
        live_open = float(rates[-1]["open"])
        if not all(isfinite(value) for value in closed_closes + [live_open]):
            return 0

        ema_values = _ema(closed_closes, ema_length)
        if len(ema_values) < 2:
            return 0
        previous_ema = float(ema_values[-1])
        alpha = 2.0 / (ema_length + 1.0)
        current_ema = previous_ema + alpha * (price - previous_ema)
        rsi_value = _rsi(closed_closes + [price], rsi_length)
        if rsi_value is None:
            return 0

        crossed_up = previous_close <= previous_ema and price > current_ema
        crossed_down = previous_close >= previous_ema and price < current_ema
        bullish_momentum = price > live_open and price > previous_close
        bearish_momentum = price < live_open and price < previous_close

        if crossed_up and rsi_value > buy_level and bullish_momentum:
            return 1
        if crossed_down and rsi_value < sell_level and bearish_momentum:
            return -1
        return 0
    except (KeyError, TypeError, ValueError, OverflowError, IndexError):
        return 0


def lot_size_for_balance(
    balance_usd: float,
    auto_lot_enabled: bool,
    risk_percent: float,
    manual_steps: Sequence[dict],
) -> float:
    """Use balance*risk_percent/1000 in auto mode, otherwise the manual ladder."""
    try:
        balance = float(balance_usd)
        risk = float(risk_percent)
        if not isfinite(balance) or balance <= 0.0:
            return 0.0
        if auto_lot_enabled:
            if not isfinite(risk) or risk <= 0.0:
                return 0.0
            return balance * risk / 1000.0

        selected = 0.0
        for step in manual_steps:
            minimum = float(step["balance_min_usd"])
            lot = float(step["lot"])
            if balance >= minimum:
                selected = lot
            else:
                break
        return selected if isfinite(selected) and selected >= 0.0 else 0.0
    except (KeyError, TypeError, ValueError, OverflowError):
        return 0.0


def configurable_basket_exit_reason(
    net_profit: float,
    take_profit_amount: float,
    stop_loss_amount: float,
    opposite_signal: bool,
    close_on_opposite_signal: bool = True,
) -> str:
    """Return a whole-basket TP, balance-percent SL, or opposite-signal exit."""
    try:
        net = float(net_profit)
        target = max(0.0, float(take_profit_amount))
        loss_limit = max(0.0, float(stop_loss_amount))
    except (TypeError, ValueError, OverflowError):
        return ""
    if not all(isfinite(value) for value in (net, target, loss_limit)):
        return ""
    if target > 0.0 and net >= target:
        return "close_basket_take_profit"
    if loss_limit > 0.0 and net <= -loss_limit:
        return "close_basket_stop_loss"
    if close_on_opposite_signal and opposite_signal:
        return "close_basket_on_opposite_signal"
    return ""


def within_trading_hours(
    hour: int,
    enabled: bool,
    start_hour: int,
    stop_hour: int,
) -> bool:
    """Check VPS-local hour; equal start/stop means 24-hour operation."""
    try:
        current = int(hour)
        start = int(start_hour)
        stop = int(stop_hour)
    except (TypeError, ValueError, OverflowError):
        return False
    if not (0 <= current <= 23 and 0 <= start <= 23 and 0 <= stop <= 23):
        return False
    if not enabled or start == stop:
        return True
    if start < stop:
        return start <= current < stop
    return current >= start or current < stop
