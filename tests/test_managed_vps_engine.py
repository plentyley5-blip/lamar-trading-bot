import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from managed_vps.settings import RISK_DEFAULTS, validate_risk_settings
from managed_vps.strategy import direction_from_scores, market_scores, reversal_from_scores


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

    def test_confirmed_opposing_score_is_a_reversal(self):
        self.assertTrue(reversal_from_scores("BUY", 55, 75))
        self.assertTrue(reversal_from_scores("SELL", 76, 55))
        self.assertFalse(reversal_from_scores("BUY", 70, 72))


if __name__ == "__main__":
    unittest.main()
