"""Managed-VPS risk settings shared by the connector and its tests."""
from __future__ import annotations

import math


RISK_DEFAULTS = {
    "risk_per_trade": 0.25,
    "max_daily_loss_percent": 2.0,
    "max_open_positions": 7,
    "max_trades_per_day": 20,
    "max_lot": 0.20,
    "profit_target_usd": 50.0,
}

RISK_LIMITS = {
    "risk_per_trade": (0.1, 1.0, float),
    "max_daily_loss_percent": (0.5, 5.0, float),
    "max_open_positions": (1, 10, int),
    "max_trades_per_day": (1, 50, int),
    "max_lot": (0.01, 0.50, float),
    "profit_target_usd": (5.0, 100.0, float),
}


def validate_risk_settings(value: dict | None) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("Risk settings must be an object.")
    merged = {**RISK_DEFAULTS, **value}
    result = {}
    for key, (minimum, maximum, converter) in RISK_LIMITS.items():
        raw = merged[key]
        if isinstance(raw, bool):
            raise ValueError("Invalid risk setting: " + key)
        try:
            converted = converter(raw)
            numeric = float(converted)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Invalid risk setting: " + key) from exc
        if not math.isfinite(numeric):
            raise ValueError("Invalid risk setting: " + key)
        if numeric < minimum or numeric > maximum:
            raise ValueError("{} must be between {} and {}.".format(key, minimum, maximum))
        if converter is int and float(raw) != converted:
            raise ValueError("{} must be a whole number.".format(key))
        result[key] = converted
    return result
