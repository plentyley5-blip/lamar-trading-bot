"""Regression tests for the LM Gold profit-first exit policy."""
import unittest

from managed_vps.strategy import (
    balance_equity_entry_volume,
    basket_exit_reason,
    basket_profit_exit_allowed,
    position_exit_reason,
)



class BalanceEquityLotSizingTests(unittest.TestCase):
    def test_five_dollar_account_starts_at_point_zero_one_lot(self):
        self.assertEqual(balance_equity_entry_volume(5.00, 5.00), 0.01)

    def test_lot_size_increases_by_point_zero_one_each_five_dollars(self):
        cases = [
            ((10.00, 10.00), 0.02),
            ((25.00, 25.00), 0.05),
            ((50.00, 50.00), 0.10),
            ((100.00, 100.00), 0.20),
            ((500.00, 500.00), 1.00),
        ]
        for (balance, equity), expected in cases:
            with self.subTest(balance=balance, equity=equity):
                self.assertEqual(balance_equity_entry_volume(balance, equity), expected)

    def test_equity_drawdown_reduces_new_entry_size(self):
        self.assertEqual(balance_equity_entry_volume(100.00, 75.00), 0.15)

    def test_floating_equity_profit_does_not_raise_size_above_balance_tier(self):
        self.assertEqual(balance_equity_entry_volume(100.00, 125.00), 0.20)

    def test_small_positive_account_keeps_point_zero_one_floor(self):
        self.assertEqual(balance_equity_entry_volume(4.00, 3.50), 0.01)

    def test_non_positive_or_invalid_sizing_capital_blocks_new_entry(self):
        self.assertEqual(balance_equity_entry_volume(10.00, 0.00), 0.0)
        self.assertEqual(balance_equity_entry_volume(float("nan"), 10.00), 0.0)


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

    def test_small_positive_basket_closes_after_short_scalping_hold(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=2.5,
            net_profit=0.06,
            peak_profit=0.06,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.0,
            profit_target=0.05,
        )
        self.assertEqual(reason, "close_profitable_basket")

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

    def test_whole_basket_closes_when_combined_profit_covers_all_costs(self):
        self.assertTrue(basket_profit_exit_allowed(
            net_profit=2.40,
            estimated_close_costs=1.75,
            minimum_profit=0.10,
        ))

    def test_whole_basket_waits_when_net_profit_does_not_cover_all_costs(self):
        self.assertFalse(basket_profit_exit_allowed(
            net_profit=1.20,
            estimated_close_costs=1.75,
            minimum_profit=0.10,
        ))

    def test_whole_basket_waits_for_minimum_scalp_profit(self):
        self.assertFalse(basket_profit_exit_allowed(
            net_profit=0.05,
            estimated_close_costs=0.02,
            minimum_profit=0.10,
        ))


if __name__ == "__main__":
    unittest.main()
