import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from managed_vps.settings import RISK_DEFAULTS, validate_risk_settings
from managed_vps.strategy import (
    configurable_basket_exit_reason,
    direction_from_scores,
    lot_size_for_balance,
    m1_ema_rsi_momentum_signal,
    within_trading_hours,
)


def trend_rates(direction: int):
    """Build a strong trend, a one-candle pullback, then a live candle."""
    closes = [100.0]
    for _ in range(38):
        closes.append(closes[-1] + direction * 0.3)
    closes.append(closes[-1] - direction * 1.5)

    rows = [
        {
            "open": value - 0.05,
            "high": value + 0.2,
            "low": value - 0.2,
            "close": value,
        }
        for value in closes
    ]
    live_open = closes[-1] - direction * 0.1
    rows.append({
        "open": live_open,
        "high": max(live_open, closes[-1]) + 0.1,
        "low": min(live_open, closes[-1]) - 0.1,
        "close": closes[-1],
    })
    return rows, closes[-1] + direction * 1.4


class BasketSettingsTests(unittest.TestCase):
    def test_defaults_have_the_requested_batch_and_manual_compounding_ladder(self):
        self.assertEqual(RISK_DEFAULTS["basket_order_count"], 5)
        self.assertFalse(RISK_DEFAULTS["auto_lot_enabled"])
        self.assertEqual(
            RISK_DEFAULTS["manual_lot_steps"],
            [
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
        )

    def test_batch_count_only_allows_five_through_nine(self):
        for count in (5, 6, 7, 8, 9):
            self.assertEqual(validate_risk_settings({"basket_order_count": count})["basket_order_count"], count)
        for count in (4, 10):
            with self.assertRaises(ValueError):
                validate_risk_settings({"basket_order_count": count})

    def test_basket_tp_modes_and_percent_sl_are_configurable(self):
        result = validate_risk_settings({
            "basket_tp_mode": "PERCENT",
            "basket_tp_percent": 30,
            "basket_sl_percent": 40,
            "basket_order_count": 9,
        })
        self.assertEqual(result["basket_tp_mode"], "PERCENT")
        self.assertEqual(result["basket_tp_percent"], 30.0)
        self.assertEqual(result["basket_sl_percent"], 40.0)
        self.assertEqual(result["basket_order_count"], 9)

    def test_manual_steps_must_be_ordered_and_valid(self):
        with self.assertRaises(ValueError):
            validate_risk_settings({
                "manual_lot_steps": [
                    {"balance_min_usd": 100, "lot": 0.01},
                    {"balance_min_usd": 90, "lot": 0.02},
                ]
            })

    def test_maximum_lot_caps_manual_steps_instead_of_rejecting_them(self):
        result = validate_risk_settings({"max_lot": 0.20})
        self.assertEqual(result["max_lot"], 0.20)
        self.assertEqual(result["manual_lot_steps"][-1]["lot"], 5.45)


class BasketSizingTests(unittest.TestCase):
    def test_auto_lot_uses_the_requested_balance_formula(self):
        self.assertAlmostEqual(lot_size_for_balance(500.0, True, 2.0, []), 1.0)
        self.assertAlmostEqual(lot_size_for_balance(5.0, True, 2.0, []), 0.01)

    def test_manual_lot_steps_match_the_supplied_compounding_examples(self):
        steps = RISK_DEFAULTS["manual_lot_steps"]
        expected = {
            5: 0.01,
            10: 0.01,
            90: 0.03,
            152: 0.05,
            362: 0.19,
            524: 0.26,
            959: 1.12,
            1793: 1.93,
            4181: 2.36,
            10028: 3.22,
            31422: 5.45,
        }
        for balance, lot in expected.items():
            with self.subTest(balance=balance):
                self.assertEqual(lot_size_for_balance(balance, False, 2.0, steps), lot)

    def test_manual_mode_below_minimum_returns_zero(self):
        self.assertEqual(lot_size_for_balance(4.99, False, 2.0, RISK_DEFAULTS["manual_lot_steps"]), 0.0)


class M1EntrySignalTests(unittest.TestCase):
    def test_aggressive_score_entry_accepts_small_live_directional_edge(self):
        # The live worker heartbeat showed BUY=68 / SELL=74. This is a valid
        # aggressive SELL edge under the primary score-based entry policy.
        self.assertEqual(direction_from_scores(68, 74, 60, 5), -1)
        self.assertEqual(direction_from_scores(74, 68, 60, 5), 1)

    def test_score_entry_still_rejects_weak_or_tied_scores(self):
        self.assertEqual(direction_from_scores(68, 64, 60, 5), 0)
        self.assertEqual(direction_from_scores(64, 68, 60, 5), 0)
        self.assertEqual(direction_from_scores(64, 68, 70, 5), 0)

    def test_buy_requires_ema_cross_rsi_and_bullish_candle(self):
        rates, price = trend_rates(1)
        self.assertEqual(m1_ema_rsi_momentum_signal(rates, price), 1)

    def test_sell_requires_ema_cross_rsi_and_bearish_candle(self):
        rates, price = trend_rates(-1)
        self.assertEqual(m1_ema_rsi_momentum_signal(rates, price), -1)

    def test_invalid_or_insufficient_m1_history_waits(self):
        self.assertEqual(m1_ema_rsi_momentum_signal([], 100.0), 0)
        rates, price = trend_rates(1)
        self.assertEqual(m1_ema_rsi_momentum_signal(rates[:10], price), 0)


class BasketExitTests(unittest.TestCase):
    def test_basket_take_profit_closes_all_when_total_profit_reaches_target(self):
        self.assertEqual(
            configurable_basket_exit_reason(1.70, 1.65, 5.0, False),
            "close_basket_take_profit",
        )

    def test_percent_based_basket_stop_closes_at_or_beyond_loss_limit(self):
        self.assertEqual(
            configurable_basket_exit_reason(-40.0, 20.0, 40.0, False),
            "close_basket_stop_loss",
        )

    def test_opposite_m1_signal_closes_old_basket(self):
        self.assertEqual(
            configurable_basket_exit_reason(-2.0, 10.0, 40.0, True),
            "close_basket_on_opposite_signal",
        )

    def test_opposite_signal_can_be_disabled_and_flat_basket_is_held(self):
        self.assertEqual(
            configurable_basket_exit_reason(-2.0, 10.0, 40.0, True, False),
            "",
        )
        self.assertEqual(
            configurable_basket_exit_reason(1.0, 10.0, 40.0, False),
            "",
        )


class TradingHoursTests(unittest.TestCase):
    def test_normal_day_window_is_start_inclusive_stop_exclusive(self):
        self.assertTrue(within_trading_hours(8, True, 8, 17))
        self.assertTrue(within_trading_hours(16, True, 8, 17))
        self.assertFalse(within_trading_hours(17, True, 8, 17))
        self.assertFalse(within_trading_hours(7, True, 8, 17))

    def test_overnight_window_and_disabled_window(self):
        self.assertTrue(within_trading_hours(23, True, 22, 4))
        self.assertTrue(within_trading_hours(2, True, 22, 4))
        self.assertFalse(within_trading_hours(12, True, 22, 4))
        self.assertTrue(within_trading_hours(12, False, 22, 4))
        self.assertTrue(within_trading_hours(12, True, 0, 0))


if __name__ == "__main__":
    unittest.main()
