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
        self.assertEqual(validate_risk_settings(body), body)

    def test_out_of_range_settings_are_rejected(self):
        invalid = [
            {"risk_per_trade": 1.01},
            {"max_daily_loss_percent": 5.01},
            {"max_open_positions": 11},
            {"max_trades_per_day": 51},
            {"max_lot": 0.51},
            {"profit_target_usd": 4.99},
        ]
        for body in invalid:
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    validate_risk_settings(body)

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
        self.assertEqual(direction_from_scores(61, 50), 0)
        self.assertEqual(direction_from_scores(70, 62), 0)
        self.assertEqual(direction_from_scores(70, 60), 1)

    def test_confirmed_opposing_score_is_a_reversal(self):
        self.assertTrue(reversal_from_scores("BUY", 55, 75))
        self.assertTrue(reversal_from_scores("SELL", 76, 55))
        self.assertFalse(reversal_from_scores("BUY", 70, 72))



class ManagedGoldPositionLifecycleTests(unittest.TestCase):
    def test_position_is_not_software_closed_during_first_eight_seconds(self):
        result = position_exit_reason(
            "BUY", 7.9, 0.05, 0.20, 50, 80, 0.50
        )
        self.assertEqual(result, "")

    def test_small_positive_net_profit_is_secured_after_grace_on_reversal(self):
        result = position_exit_reason(
            "BUY", 8.0, 0.01, 0.04, 50, 80, 0.05
        )
        self.assertEqual(result, "secure_profit_on_confirmed_reversal")

    def test_losing_position_is_not_closed_before_ten_seconds(self):
        result = position_exit_reason(
            "BUY", 9.9, -0.10, 0.0, 50, 80, 0.50
        )
        self.assertEqual(result, "")

    def test_losing_position_is_closed_after_confirmed_adverse_reversal(self):
        result = position_exit_reason(
            "BUY", 10.0, -0.10, 0.0, 50, 80, 0.20
        )
        self.assertEqual(result, "close_invalidated_position")

    def test_losing_position_is_not_closed_on_a_weak_reversal_or_small_adverse_move(self):
        weak_signal = position_exit_reason(
            "BUY", 15.0, -0.10, 0.0, 55, 63, 0.50
        )
        small_move = position_exit_reason(
            "BUY", 15.0, -0.10, 0.0, 50, 80, 0.19
        )
        self.assertEqual(weak_signal, "")
        self.assertEqual(small_move, "")

    def test_profit_giveback_is_not_armed_until_grace_has_elapsed(self):
        result = position_exit_reason(
            "BUY", 8.0, 0.08, 0.20, 80, 55, 0.0
        )
        self.assertEqual(result, "secure_profit_after_giveback")



class ManagedGoldBasketLifecycleTests(unittest.TestCase):
    def test_basket_waits_through_initial_small_floating_loss(self):
        result = basket_exit_reason(
            "SELL", 8.0, -4.56, 0.0, 50, 80, 0.05, 0.10
        )
        self.assertEqual(result, "")

    def test_basket_waits_until_newest_position_has_held_eight_seconds(self):
        result = basket_exit_reason(
            "SELL", 7.99, 10.0, 10.0, 50, 80, 0.0, 0.10
        )
        self.assertEqual(result, "")

    def test_small_positive_combined_net_profit_closes_the_whole_basket(self):
        result = basket_exit_reason(
            "SELL", 8.0, 0.11, 0.20, 55, 60, 0.0, 0.10
        )
        self.assertEqual(result, "close_profitable_basket")

    def test_positive_basket_closes_on_confirmed_reversal_even_below_target(self):
        result = basket_exit_reason(
            "SELL", 8.0, 0.02, 0.04, 80, 50, 0.0, 0.10
        )
        self.assertEqual(result, "secure_basket_profit_on_reversal")

    def test_losing_basket_waits_for_ten_seconds_and_adverse_confirmation(self):
        early = basket_exit_reason(
            "SELL", 9.99, -1.0, 0.0, 80, 50, 0.50, 0.10
        )
        small_adverse_move = basket_exit_reason(
            "SELL", 12.0, -1.0, 0.0, 80, 50, 0.19, 0.10
        )
        self.assertEqual(early, "")
        self.assertEqual(small_adverse_move, "")

    def test_invalidated_losing_basket_closes_after_ten_seconds(self):
        result = basket_exit_reason(
            "SELL", 10.0, -1.0, 0.0, 80, 50, 0.20, 0.10
        )
        self.assertEqual(result, "close_invalidated_losing_basket")

    def test_basket_protects_positive_profit_after_giveback(self):
        result = basket_exit_reason(
            "SELL", 8.0, 0.05, 0.20, 55, 60, 0.0, 0.10
        )
        self.assertEqual(result, "secure_basket_profit_after_giveback")


if __name__ == "__main__":
    unittest.main()
