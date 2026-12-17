"""Regression tests for the LM Gold profit-first exit policy."""
import unittest

from managed_vps.strategy import (
    account_tier_slots_used,
    balance_equity_entry_plan,
    basket_exit_reason,
    basket_profit_exit_allowed,
    direction_from_tick_delta,
    position_exit_reason,
)



class TickReactiveSignalTests(unittest.TestCase):
    def test_positive_tick_selects_buy(self):
        self.assertEqual(direction_from_tick_delta(0.01), 1)

    def test_negative_tick_selects_sell(self):
        self.assertEqual(direction_from_tick_delta(-0.01), -1)

    def test_unchanged_tick_waits(self):
        self.assertEqual(direction_from_tick_delta(0.0), 0)

    def test_invalid_tick_waits(self):
        self.assertEqual(direction_from_tick_delta(float("nan")), 0)


class BalanceEquityLotSizingTests(unittest.TestCase):
    def test_five_to_thirty_dollars_uses_one_hundredth_lot_and_two_positions(self):
        for capital in (5.0, 15.0, 30.0):
            with self.subTest(capital=capital):
                self.assertEqual(balance_equity_entry_plan(capital, capital), (0.01, 2))

    def test_each_balance_tier_uses_requested_lot_and_position_limit(self):
        cases = [
            (30.01, 0.02, 3),
            (50.00, 0.02, 3),
            (50.01, 0.03, 4),
            (100.00, 0.03, 4),
            (100.01, 0.04, 5),
            (300.00, 0.04, 5),
            (300.01, 0.05, 6),
            (399.99, 0.05, 6),
            (400.00, 0.06, 7),
            (500.00, 0.06, 7),
            (750.00, 0.06, 7),
        ]
        for capital, expected_lot, expected_positions in cases:
            with self.subTest(capital=capital):
                self.assertEqual(
                    balance_equity_entry_plan(capital, capital),
                    (expected_lot, expected_positions),
                )


    def test_position_ceiling_counts_separate_hedging_positions(self):
        self.assertEqual(account_tier_slots_used(2, 0.02, 0.01), 2)

    def test_position_ceiling_counts_accumulated_volume_on_netting_accounts(self):
        self.assertEqual(account_tier_slots_used(1, 0.03, 0.01), 3)

    def test_larger_tier_reinterprets_existing_smaller_entries_as_slots(self):
        self.assertEqual(account_tier_slots_used(1, 0.02, 0.03), 1)

    def test_equity_drawdown_selects_the_lower_account_tier(self):
        self.assertEqual(balance_equity_entry_plan(100.00, 75.00), (0.03, 4))

    def test_equity_above_balance_does_not_raise_the_balance_tier(self):
        self.assertEqual(balance_equity_entry_plan(100.00, 150.00), (0.03, 4))

    def test_below_five_dollars_blocks_new_entries(self):
        self.assertEqual(balance_equity_entry_plan(4.99, 4.99), (0.0, 0))

    def test_invalid_balance_or_equity_blocks_new_entries(self):
        self.assertEqual(balance_equity_entry_plan(float("nan"), 10.00), (0.0, 0))
        self.assertEqual(balance_equity_entry_plan(10.00, 0.00), (0.0, 0))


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

    def test_opposite_tick_closes_basket_after_one_second_even_when_red(self):
        result = basket_exit_reason(
            "BUY", 1.0, -0.05, 0.0, 50, 50, 0.0, 0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(result, "close_basket_on_tick_reversal")

    def test_opposite_tick_waits_until_one_second_basket_age(self):
        result = basket_exit_reason(
            "BUY", 0.99, -0.05, 0.0, 50, 50, 0.0, 0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(result, "")

    def test_red_basket_closes_after_confirmed_fast_reversal(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=12.0,
            net_profit=-1.0,
            peak_profit=0.0,
            buy_score=50,
            sell_score=80,
            adverse_move_atr=0.20,
            profit_target=0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(result, "close_losing_basket_on_confirmed_reversal")

    def test_red_basket_does_not_cut_without_confirmed_direction_or_adverse_move(self):
        no_direction = basket_exit_reason(
            "BUY", 12.0, -1.0, 0.0, 50, 80, 0.30, 0.10,
            confirmed_direction=0,
        )
        small_move = basket_exit_reason(
            "BUY", 12.0, -1.0, 0.0, 50, 80, 0.19, 0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(no_direction, "")
        self.assertEqual(small_move, "close_basket_on_tick_reversal")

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
