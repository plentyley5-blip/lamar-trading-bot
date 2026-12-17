"""Managed-VPS configuration and validation for the LM basket scalper."""
from __future__ import annotations

import math


RISK_DEFAULTS = {
    # Retained for compatibility with existing LM AUTO TRADER dashboard clients.
    "risk_per_trade": 0.25,
    "max_daily_loss_percent": 2.0,
    "max_open_positions": 7,
    "max_trades_per_day": 20,
    "max_lot": 5.45,
    "profit_target_usd": 50.0,

    # One-direction basket controls.
    "basket_order_count": 5,
    "basket_tp_mode": "USD",
    "basket_tp_usd": 1.65,
    "basket_tp_percent": 1.0,
    "basket_sl_percent": 5.0,
    "close_on_opposite_signal": True,

    # The example schedule supplied for manual balance-to-lot sizing.
    # With auto_lot_enabled=False, the last threshold not above balance is used.
    "auto_lot_enabled": False,
    "auto_lot_risk_percent": 2.0,
    "manual_lot_steps": [
        {"balance_min_usd": 5.0, "lot": 0.01},
        {"balance_min_usd": 90.0, "lot": 0.03},
        {"balance_min_usd": 152.0, "lot": 0.05},
        {"balance_min_usd": 362.0, "lot": 0.19},
        {"balance_min_usd": 524.0, "lot": 0.26},
        {"balance_min_usd": 959.0, "lot": 1.12},
        {"balance_min_usd": 1793.0, "lot": 1.93},
        {"balance_min_usd": 4181.0, "lot": 2.36},
        {"balance_min_usd": 10028.0, "lot": 3.22},
        {"balance_min_usd": 31422.0, "lot": 5.45},
    ],

    # M1 EMA/RSI/momentum signal and execution filters.
    "entry_ema_period": 9,
    "entry_rsi_period": 14,
    "entry_rsi_buy": 55.0,
    "entry_rsi_sell": 45.0,
    "spread_filter_points": 30,
    "trading_hours_enabled": False,
    "trading_start_hour": 0,
    "trading_stop_hour": 0,
}

RISK_RANGES = {
    "risk_per_trade": (0.1, 1.0, float),
    "max_daily_loss_percent": (0.5, 5.0, float),
    "max_open_positions": (1, 10, int),
    "max_trades_per_day": (1, 50, int),
    "max_lot": (0.01, 100.0, float),
    "profit_target_usd": (5.0, 100.0, float),
    "basket_order_count": (5, 9, int),
    "basket_tp_usd": (0.1, 100000.0, float),
    "basket_tp_percent": (0.1, 100.0, float),
    "basket_sl_percent": (0.1, 100.0, float),
    "auto_lot_risk_percent": (0.01, 100.0, float),
    "entry_ema_period": (2, 50, int),
    "entry_rsi_period": (2, 50, int),
    "entry_rsi_buy": (50.1, 90.0, float),
    "entry_rsi_sell": (10.0, 49.9, float),
    "spread_filter_points": (1, 2000, int),
    "trading_start_hour": (0, 23, int),
    "trading_stop_hour": (0, 23, int),
}

BOOLEAN_SETTINGS = {
    "auto_lot_enabled",
    "close_on_opposite_signal",
    "trading_hours_enabled",
}


def _validate_manual_lot_steps(value):
    if not isinstance(value, list) or not value or len(value) > 50:
        raise ValueError("manual_lot_steps must contain between 1 and 50 balance/lot steps.")
    result = []
    previous_balance = -1.0
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError("Each manual_lot_steps item must be an object.")
        raw_balance = item.get("balance_min_usd")
        raw_lot = item.get("lot")
        if isinstance(raw_balance, bool) or isinstance(raw_lot, bool):
            raise ValueError("Manual lot step values must be numeric.")
        try:
            balance = float(raw_balance)
            lot = float(raw_lot)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Manual lot step {} must contain numeric balance_min_usd and lot.".format(index + 1)) from exc
        if not math.isfinite(balance) or balance < 0 or balance <= previous_balance:
            raise ValueError("manual_lot_steps balance thresholds must be finite, non-negative and strictly increasing.")
        if not math.isfinite(lot) or lot < 0.01 or lot > 100.0:
            raise ValueError("Each manual lot must be between 0.01 and 100.0 lots.")
        result.append({"balance_min_usd": balance, "lot": lot})
        previous_balance = balance
    return result


def validate_risk_settings(value: dict | None, *, partial: bool = False) -> dict:
    """Validate settings; partial=True validates only supplied keys for PATCH-style updates."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("Risk settings must be an object.")

    allowed = set(RISK_DEFAULTS)
    unknown = set(value) - allowed
    if unknown:
        raise ValueError("Unsupported risk setting: " + sorted(unknown)[0])

    merged = dict(value) if partial else {**RISK_DEFAULTS, **value}
    result = {}
    for key, (minimum, maximum, converter) in RISK_RANGES.items():
        if key not in merged:
            continue
        raw = merged[key]
        if isinstance(raw, bool) or raw is None:
            raise ValueError("Invalid risk setting: " + key)
        try:
            converted = converter(raw)
            numeric = float(converted)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Invalid risk setting: " + key) from exc
        if not math.isfinite(numeric) or numeric < minimum or numeric > maximum:
            raise ValueError("{} must be between {} and {}.".format(key, minimum, maximum))
        if converter is int and float(raw) != converted:
            raise ValueError("{} must be a whole number.".format(key))
        result[key] = converted

    for key in BOOLEAN_SETTINGS:
        if key in merged:
            if not isinstance(merged[key], bool):
                raise ValueError("{} must be true or false.".format(key))
            result[key] = merged[key]

    if "basket_tp_mode" in merged:
        mode = str(merged["basket_tp_mode"]).strip().upper()
        if mode not in ("USD", "PERCENT"):
            raise ValueError("basket_tp_mode must be USD or PERCENT.")
        result["basket_tp_mode"] = mode

    if "manual_lot_steps" in merged:
        result["manual_lot_steps"] = _validate_manual_lot_steps(merged["manual_lot_steps"])

    if not partial:
        for key in RISK_DEFAULTS:
            if key not in result:
                result[key] = RISK_DEFAULTS[key]
        if result["entry_rsi_buy"] <= result["entry_rsi_sell"]:
            raise ValueError("entry_rsi_buy must be greater than entry_rsi_sell.")
        if result["manual_lot_steps"][-1]["lot"] > result["max_lot"]:
            # Keep the saved schedule intact but require the cap to be high enough
            # to honour its final configured tier.
            raise ValueError("max_lot must be at least the largest manual lot step.")

    return result
