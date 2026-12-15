"""Broker-independent signal scoring helpers for the LM managed Gold scalper."""
from __future__ import annotations

from math import isfinite
from typing import Iterable, Sequence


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


def _rsi(values: Sequence[float], period: int = 7) -> float | None:
    if len(values) < period + 1:
        return None
    changes = [float(values[i]) - float(values[i - 1]) for i in range(1, len(values))]
    recent = changes[-period:]
    gains = sum(max(change, 0.0) for change in recent) / period
    losses = sum(max(-change, 0.0) for change in recent) / period
    if losses <= 0:
        return 100.0 if gains > 0 else 50.0
    return 100.0 - (100.0 / (1.0 + gains / losses))


def _atr(rates: Sequence[dict], period: int = 14) -> float | None:
    if len(rates) < period + 1:
        return None
    values = []
    for i in range(1, len(rates)):
        current = rates[i]
        previous_close = float(rates[i - 1]["close"])
        high = float(current["high"])
        low = float(current["low"])
        values.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    recent = values[-period:]
    result = sum(recent) / len(recent)
    return result if isfinite(result) and result > 0 else None


def market_scores(
    m1_rates: Sequence[dict],
    m5_rates: Sequence[dict],
    bid: float,
    ask: float,
    previous_bid: float = 0.0,
    previous_delta: float = 0.0,
) -> tuple[int, int, float, float, float] | None:
    """Return buy score, sell score, M1 ATR, current bid, latest bid delta."""
    if len(m1_rates) < 40 or len(m5_rates) < 40 or bid <= 0 or ask <= 0:
        return None

    m1_close = [float(row["close"]) for row in m1_rates]
    m5_close = [float(row["close"]) for row in m5_rates]
    ema_fast_m1 = _ema(m1_close, 8)
    ema_slow_m1 = _ema(m1_close, 21)
    ema_fast_m5 = _ema(m5_close, 8)
    ema_slow_m5 = _ema(m5_close, 21)
    if not all((ema_fast_m1, ema_slow_m1, ema_fast_m5, ema_slow_m5)):
        return None

    rsi_now = _rsi(m1_close, 7)
    rsi_previous = _rsi(m1_close[:-1], 7)
    atr_value = _atr(m1_rates, 14)
    momentum = (m1_close[-1] / m1_close[-6] * 100.0) if m1_close[-6] else None
    macd_series = [a - b for a, b in zip(_ema(m1_close, 8), _ema(m1_close, 21))]
    macd_signal = _ema(macd_series, 5)
    if rsi_now is None or rsi_previous is None or atr_value is None or momentum is None or not macd_signal:
        return None

    buy = 50
    sell = 50
    if ema_fast_m1[-1] > ema_slow_m1[-1]:
        buy += 13
    else:
        sell += 13
    if ema_fast_m5[-1] > ema_slow_m5[-1]:
        buy += 17
    else:
        sell += 17
    if 53.0 < rsi_now < 76.0:
        buy += 10
    if 24.0 < rsi_now < 47.0:
        sell += 10
    if rsi_now > rsi_previous + 0.25:
        buy += 6
    if rsi_now < rsi_previous - 0.25:
        sell += 6
    if macd_series[-1] > macd_signal[-1]:
        buy += 12
    elif macd_series[-1] < macd_signal[-1]:
        sell += 12
    if momentum > 100.015:
        buy += 8
    if momentum < 99.985:
        sell += 8

    mid = (bid + ask) / 2.0
    if mid > ema_fast_m1[-1]:
        buy += 7
    elif mid < ema_fast_m1[-1]:
        sell += 7

    # Use the last completed M1 candle rather than the still-forming candle.
    last_closed = m1_rates[-2]
    if float(last_closed["close"]) > float(last_closed["open"]):
        buy += 5
    elif float(last_closed["close"]) < float(last_closed["open"]):
        sell += 5

    delta = bid - previous_bid if previous_bid > 0 else 0.0
    if delta > 0:
        buy += 4
    elif delta < 0:
        sell += 4
    if previous_delta > 0 and delta < previous_delta:
        sell += 2
    if previous_delta < 0 and delta > previous_delta:
        buy += 2

    return min(100, buy), min(100, sell), atr_value, bid, delta


def direction_from_scores(
    buy_score: int,
    sell_score: int,
    minimum_entry_score: int = 68,
    minimum_advantage: int = 10,
) -> int:
    """Return 1 for BUY, -1 for SELL, or 0 for WAIT."""
    if buy_score >= minimum_entry_score and buy_score - sell_score >= minimum_advantage:
        return 1
    if sell_score >= minimum_entry_score and sell_score - buy_score >= minimum_advantage:
        return -1
    return 0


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
