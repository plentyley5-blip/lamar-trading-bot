import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from managed_vps.settings import RISK_DEFAULTS, validate_risk_settings
from managed_vps.strategy import basket_exit_reason, direction_from_scores, market_scores, reversal_from_scores


def rates(direction: int, count: int = 100):
    rows = []
    base = 2300.0
    for index in range(count):
        close = base + direction * index * 0.2
        previous = base + direction * (index - 1) * 0.2 if index else close
        rows.append({
            "open": previous,
            "high": max(previous, close) + 0.5,
            "low": min(previous, close) - 0.5,
            "close": close,
        })
    return rows


class ManagedVpsSettingsTests(unittest.TestCase):
    def test_defaults_match_the_existing_mini_app(self):
        self.assertEqual(
            validate_risk_settings({}),
            RISK_DEFAULTS,
        )

    def test_six_existing_controls_are_preserved(self):
        body = {
            "risk_per_trade": 0.4,
            "max_daily_loss_percent": 2.5,
            "max_open_positions": 10,
            "max_trades_per_day": 50,
            "max_lot": 0.2,
            "profit_target_usd": 75,
        }
        validated = validate_risk_settings(body)
        for key, value in body.items():
            self.assertEqual(validated[key], value)
        self.assertEqual(validated["basket_order_count"], 5)
        self.assertEqual(validated["basket_tp_mode"], "USD")

    def test_out_of_range_settings_are_rejected(self):
        invalid = [
            {"risk_per_trade": 1.01},
            {"max_daily_loss_percent": 5.01},
            {"max_open_positions": 11},
            {"max_trades_per_day": 51},
            {"max_lot": 100.01},
            {"profit_target_usd": 4.99},
        ]
        for body in invalid:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    validate_risk_settings(body)

    def test_lot_ceiling_supports_scaled_gold_entries(self):
        for maximum in (0.51, 1.0, 2.5, 5.0):
            with self.subTest(max_lot=maximum):
                self.assertEqual(
                    validate_risk_settings({"max_lot": maximum})["max_lot"],
                    maximum,
                )

    def test_fractional_position_count_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_risk_settings({"max_open_positions": 3.5})

    def test_fractional_daily_trade_count_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_risk_settings({"max_trades_per_day": 8.5})


class ManagedGoldScoringTests(unittest.TestCase):
    def test_uptrend_prefers_buy(self):
        result = market_scores(rates(1), rates(1), 2320.0, 2320.2, 2319.8, 0.1)
        self.assertIsNotNone(result)
        buy, sell, atr, _, _ = result
        self.assertGreater(buy, sell)
        self.assertGreater(atr, 0)

    def test_downtrend_prefers_sell(self):
        result = market_scores(rates(-1), rates(-1), 2280.0, 2280.2, 2280.3, -0.1)
        self.assertIsNotNone(result)
        buy, sell, atr, _, _ = result
        self.assertGreater(sell, buy)
        self.assertGreater(atr, 0)

    def test_direction_waits_when_scores_are_close(self):
        self.assertEqual(direction_from_scores(75, 70), 0)

    def test_entry_requires_a_stronger_edge_than_noise_level(self):
        self.assertEqual(direction_from_scores(59, 50), 0)
        self.assertEqual(direction_from_scores(61, 55), 0)
        self.assertEqual(direction_from_scores(61, 53), 1)
        self.assertEqual(direction_from_scores(70, 62), 1)

    def test_confirmed_opposing_score_is_a_reversal(self):
        self.assertTrue(reversal_from_scores("BUY", 55, 75))
        self.assertTrue(reversal_from_scores("SELL", 76, 55))
        self.assertFalse(reversal_from_scores("BUY", 70, 72))



class ManagedGoldBasketLifecycleTests(unittest.TestCase):
    def test_basket_waits_through_initial_small_floating_loss(self):
        result = basket_exit_reason(
            "SELL", 8.0, -4.56, 0.0, 50, 80, 0.05, 0.10
        )
        self.assertEqual(result, "")

    def test_losing_basket_waits_for_confirmed_swing_after_recovery_window(self):
        reason = basket_exit_reason(
            "BUY", 12.0, -0.20, 0.0, 78, 40, 0.40, 0.0,
            confirmed_direction=-1,
        )
        self.assertEqual(reason, "close_losing_basket_on_confirmed_swing_reversal")

    def test_basket_observes_eight_second_minimum_hold(self):
        early = basket_exit_reason(
            "SELL", 7.99, 10.0, 10.0, 50, 80, 0.0, 0.10
        )
        ready = basket_exit_reason(
            "SELL", 8.0, 10.0, 10.0, 50, 80, 0.0, 0.10
        )
        self.assertEqual(early, "")
        self.assertEqual(ready, "close_profitable_basket")

    def test_positive_basket_closes_after_confirmed_opposite_swing(self):
        result = basket_exit_reason(
            "SELL", 8.0, 0.25, 0.30, 55, 60, 0.0, 0.50,
            confirmed_direction=1,
        )
        self.assertEqual(result, "secure_basket_profit_on_confirmed_swing_reversal")

    def test_positive_basket_holds_until_minimum_hold_and_confirmed_price_reversal(self):
        early = basket_exit_reason(
            "SELL", 7.0, 0.25, 0.30, 80, 50, 0.0, 0.50,
            confirmed_direction=1,
        )
        ready = basket_exit_reason(
            "SELL", 8.0, 0.25, 0.30, 80, 50, 0.0, 0.50,
            confirmed_direction=1,
        )
        self.assertEqual(early, "")
        self.assertEqual(ready, "secure_basket_profit_on_confirmed_swing_reversal")

    def test_losing_basket_is_not_closed_just_because_sixty_seconds_elapsed(self):
        after_review = basket_exit_reason(
            "SELL", 75.0, -1.0, 0.0, 80, 50, 0.80, 0.10,
            confirmed_direction=-1,
        )
        hard_stop = basket_exit_reason(
            "SELL", 75.0, -1.0, 0.0, 80, 50, 1.75, 0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(after_review, "")
        self.assertEqual(hard_stop, "close_losing_basket_hard_stop")

    def test_losing_basket_does_not_close_on_reversal(self):
        result = basket_exit_reason(
            "SELL", 30.0, -1.0, 0.0, 80, 50, 0.40, 0.50
        )
        self.assertEqual(result, "")

    def test_basket_protects_positive_profit_after_giveback(self):
        result = basket_exit_reason(
            "SELL", 15.0, 0.20, 0.80, 55, 60, 0.0, 0.50,
            confirmed_direction=-1,
        )
        self.assertEqual(result, "secure_basket_profit_after_giveback")


if __name__ == "__main__":
    unittest.main()
