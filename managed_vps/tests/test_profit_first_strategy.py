"""Regression tests for the LM Gold profit-first exit policy."""
import unittest

from managed_vps.strategy import basket_exit_reason, position_exit_reason


class ProfitFirstExitTests(unittest.TestCase):
    def test_red_basket_is_not_closed_on_reversal(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=60,
            net_profit=-1.25,
            peak_profit=0.0,
            buy_score=48,
            sell_score=78,
            adverse_move_atr=0.8,
            profit_target=0.10,
        )
        self.assertEqual(reason, "")

    def test_red_position_is_not_closed_on_reversal(self):
        reason = position_exit_reason(
            side="BUY",
            age_seconds=60,
            net_profit=-0.75,
            peak_profit=0.0,
            buy_score=48,
            sell_score=78,
            adverse_move_atr=0.8,
        )
        self.assertEqual(reason, "")

    def test_positive_basket_can_close_at_profit_target(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=60,
            net_profit=0.35,
            peak_profit=0.35,
            buy_score=65,
            sell_score=45,
            adverse_move_atr=0.0,
            profit_target=0.10,
        )
        self.assertEqual(reason, "close_profitable_basket")

    def test_positive_position_can_exit_on_reversal(self):
        reason = position_exit_reason(
            side="BUY",
            age_seconds=60,
            net_profit=0.35,
            peak_profit=0.35,
            buy_score=48,
            sell_score=78,
            adverse_move_atr=0.0,
        )
        self.assertEqual(reason, "secure_profit_on_confirmed_reversal")

    def test_young_losing_basket_remains_open(self):
        reason = basket_exit_reason(
            side="SELL",
            age_seconds=2,
            net_profit=-0.20,
            peak_profit=0.0,
            buy_score=78,
            sell_score=48,
            adverse_move_atr=0.3,
            profit_target=0.10,
        )
        self.assertEqual(reason, "")


if __name__ == "__main__":
    unittest.main()
