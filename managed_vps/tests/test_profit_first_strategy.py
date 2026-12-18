"""Regression tests for the LM Gold profit-first exit policy."""
import unittest

from managed_vps.strategy import (
    account_tier_slots_used,
    balance_equity_entry_plan,
    consecutive_loss_streak,
    basket_exit_reason,
    basket_profit_exit_allowed,
    broker_emergency_stop_price,
    confirmed_spike_entry_direction,
    risk_limited_volume,
    entry_spread_allowed,
    direction_from_tick_delta,
    direction_from_micro_spike,
    direction_from_recent_price_drift,
    pending_spike_entry_is_current,
    effective_basket_order_count,
    position_exit_reason,
)



class TickReactiveSignalTests(unittest.TestCase):
    def test_neutral_price_pause_does_not_erase_pending_reversal_entry(self):
        self.assertTrue(pending_spike_entry_is_current(-1, 0, 0.50))
    
    def test_pending_reversal_is_cancelled_when_price_reverses_again(self):
        self.assertFalse(pending_spike_entry_is_current(-1, 1, 0.50))

    def test_pending_reversal_expires_after_short_handoff_window(self):
        self.assertFalse(pending_spike_entry_is_current(-1, 0, 1.51))

    def test_new_buy_spike_requires_matching_context(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=1,
            tick_direction=1,
            previous_spike_direction=0,
        )
        self.assertEqual((direction, state), (1, 1))

    def test_new_sell_spike_requires_matching_context(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=-1,
            tick_direction=-1,
            previous_spike_direction=0,
        )
        self.assertEqual((direction, state), (-1, -1))

    def test_spike_is_not_retraded_on_every_tick_of_the_same_burst(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=1,
            tick_direction=1,
            previous_spike_direction=1,
        )
        self.assertEqual((direction, state), (0, 1))

    def test_neutral_tick_rearms_a_new_spike(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=0,
            tick_direction=0,
            previous_spike_direction=1,
        )
        self.assertEqual((direction, state), (0, 0))

    def test_reversal_is_a_new_spike_event(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=-1,
            tick_direction=-1,
            previous_spike_direction=1,
        )
        self.assertEqual((direction, state), (-1, -1))

    def test_countertrend_sell_spike_is_rejected_during_buy_context(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=1,
            tick_direction=-1,
            previous_spike_direction=0,
        )
        self.assertEqual((direction, state), (0, 0))

    def test_countertrend_buy_spike_is_rejected_during_sell_context(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=-1,
            tick_direction=1,
            previous_spike_direction=0,
        )
        self.assertEqual((direction, state), (0, 0))

    def test_micro_spike_is_rejected_when_context_is_neutral(self):
        direction, state = confirmed_spike_entry_direction(
            context_direction=0,
            tick_direction=1,
            previous_spike_direction=0,
        )
        self.assertEqual((direction, state), (0, 0))

    def test_spread_filter_rejects_costs_that_are_too_large_for_m1_atr(self):
        self.assertTrue(entry_spread_allowed(0.20, 1.00))
        self.assertFalse(entry_spread_allowed(0.20, 0.50))
        self.assertFalse(entry_spread_allowed(0.20, 0.0))

    def test_broker_emergency_stop_is_placed_125_atr_from_buy_entry(self):
        stop = broker_emergency_stop_price("BUY", 2400.00, 0.80, 0.01, 10)
        self.assertAlmostEqual(stop, 2399.00)

    def test_broker_emergency_stop_is_placed_125_atr_from_sell_entry(self):
        stop = broker_emergency_stop_price("SELL", 2400.00, 0.80, 0.01, 10)
        self.assertAlmostEqual(stop, 2401.00)

    def test_broker_stop_that_cannot_fit_inside_strategy_risk_boundary_is_rejected(self):
        stop = broker_emergency_stop_price("BUY", 2400.00, 0.80, 0.01, 100)
        self.assertIsNone(stop)

    def test_broker_emergency_stop_rejects_invalid_prices_or_atr(self):
        self.assertIsNone(broker_emergency_stop_price("BUY", 0.0, 0.8, 0.01))
        self.assertIsNone(broker_emergency_stop_price("SELL", 2400.0, 0.0, 0.01))

    def test_risk_budget_caps_volume_below_the_balance_tier_ceiling(self):
        volume = risk_limited_volume(
            tier_volume=0.05,
            minimum_volume=0.01,
            volume_step=0.01,
            maximum_volume=1.0,
            per_ticket_risk_budget_usd=1.00,
            minimum_lot_stop_loss_usd=0.50,
        )
        self.assertAlmostEqual(volume, 0.02)

    def test_risk_budget_rejects_minimum_lot_when_it_exceeds_allowed_loss(self):
        volume = risk_limited_volume(
            tier_volume=0.01,
            minimum_volume=0.01,
            volume_step=0.01,
            maximum_volume=1.0,
            per_ticket_risk_budget_usd=0.10,
            minimum_lot_stop_loss_usd=0.50,
        )
        self.assertEqual(volume, 0.0)

    def test_risk_sizing_rejects_invalid_or_unavailable_broker_loss_calculation(self):
        self.assertEqual(risk_limited_volume(0.1, 0.01, 0.01, 1.0, 0.5, 0.0), 0.0)
        self.assertEqual(risk_limited_volume(0.1, 0.01, 0.0, 1.0, 0.5, 0.5), 0.0)

    def test_micro_spike_detects_a_short_upward_burst(self):
        self.assertEqual(
            direction_from_micro_spike(
                [(0.0, 100.00), (0.25, 100.03), (0.50, 100.07), (0.75, 100.09)],
                now=0.75,
                lookback_seconds=0.75,
                minimum_move=0.05,
            ),
            1,
        )

    def test_micro_spike_detects_a_short_downward_burst(self):
        self.assertEqual(
            direction_from_micro_spike(
                [(0.0, 100.10), (0.25, 100.07), (0.50, 100.03), (0.75, 100.00)],
                now=0.75,
                lookback_seconds=0.75,
                minimum_move=0.05,
            ),
            -1,
        )

    def test_micro_spike_rejects_small_stale_or_insufficient_samples(self):
        small = direction_from_micro_spike(
            [(0.0, 100.00), (0.25, 100.01), (0.50, 100.02), (0.75, 100.02)],
            now=0.75,
            lookback_seconds=0.75,
            minimum_move=0.05,
        )
        stale = direction_from_micro_spike(
            [(0.0, 100.00), (0.25, 100.03), (0.50, 100.07)],
            now=1.0,
            lookback_seconds=0.75,
            minimum_move=0.05,
        )
        insufficient = direction_from_micro_spike(
            [(0.50, 100.00), (0.75, 100.08)],
            now=0.75,
            lookback_seconds=0.75,
            minimum_move=0.05,
        )
        self.assertEqual((small, stale, insufficient), (0, 0, 0))

    def test_positive_tick_selects_buy(self):
        self.assertEqual(direction_from_tick_delta(0.01), 1)

    def test_negative_tick_selects_sell(self):
        self.assertEqual(direction_from_tick_delta(-0.01), -1)

    def test_unchanged_tick_waits(self):
        self.assertEqual(direction_from_tick_delta(0.0), 0)

    def test_invalid_tick_waits(self):
        self.assertEqual(direction_from_tick_delta(float("nan")), 0)

    def test_exit_direction_requires_a_full_five_second_price_window(self):
        self.assertEqual(
            direction_from_recent_price_drift(
                [(0.0, 100.0), (2.5, 101.0), (5.0, 102.0)],
                now=5.0,
                lookback_seconds=5.0,
                minimum_move=0.1,
            ),
            1,
        )

    def test_exit_direction_detects_sustained_downward_price_drift(self):
        self.assertEqual(
            direction_from_recent_price_drift(
                [(0.0, 102.0), (2.5, 101.0), (5.0, 100.0)],
                now=5.0,
                lookback_seconds=5.0,
                minimum_move=0.1,
            ),
            -1,
        )

    def test_exit_direction_ignores_small_or_stale_price_moves(self):
        small = direction_from_recent_price_drift(
            [(0.0, 100.0), (5.0, 100.01)],
            now=5.0,
            lookback_seconds=5.0,
            minimum_move=0.05,
        )
        stale = direction_from_recent_price_drift(
            [(0.0, 100.0), (5.0, 101.0)],
            now=7.0,
            lookback_seconds=5.0,
            minimum_move=0.05,
        )
        insufficient_history = direction_from_recent_price_drift(
            [(3.0, 100.0), (5.0, 101.0)],
            now=5.0,
            lookback_seconds=5.0,
            minimum_move=0.05,
        )
        self.assertEqual(small, 0)
        self.assertEqual(stale, 0)
        self.assertEqual(insufficient_history, 0)


class BalanceEquityLotSizingTests(unittest.TestCase):
    def test_five_to_ten_dollars_uses_one_001_lot_position(self):
        for capital in (5.0, 7.5, 10.0):
            with self.subTest(capital=capital):
                self.assertEqual(balance_equity_entry_plan(capital, capital), (0.01, 1))

    def test_above_ten_through_thirty_dollars_uses_two_001_lot_positions(self):
        for capital in (10.01, 15.0, 30.0):
            with self.subTest(capital=capital):
                self.assertEqual(balance_equity_entry_plan(capital, capital), (0.01, 2))

    def test_larger_accounts_scale_lot_size_but_never_raise_two_position_cap(self):
        cases = [
            (30.01, 0.02, 2),
            (50.00, 0.02, 2),
            (50.01, 0.03, 2),
            (100.00, 0.03, 2),
            (100.01, 0.04, 2),
            (300.00, 0.04, 2),
            (300.01, 0.05, 2),
            (399.99, 0.05, 2),
            (400.00, 0.06, 2),
            (500.00, 0.06, 2),
            (750.00, 0.06, 2),
        ]
        for capital, expected_lot, expected_positions in cases:
            with self.subTest(capital=capital):
                self.assertEqual(
                    balance_equity_entry_plan(capital, capital),
                    (expected_lot, expected_positions),
                )

    def test_saved_app_setting_cannot_raise_small_account_order_count(self):
        self.assertEqual(effective_basket_order_count(6, 1), 1)
        self.assertEqual(effective_basket_order_count(6, 2), 2)
        self.assertEqual(effective_basket_order_count(1, 2), 1)
        self.assertEqual(effective_basket_order_count(6, 0), 0)


    def test_position_ceiling_counts_separate_hedging_positions(self):
        self.assertEqual(account_tier_slots_used(2, 0.02, 0.01), 2)

    def test_position_ceiling_counts_accumulated_volume_on_netting_accounts(self):
        self.assertEqual(account_tier_slots_used(1, 0.03, 0.01), 3)

    def test_larger_tier_reinterprets_existing_smaller_entries_as_slots(self):
        self.assertEqual(account_tier_slots_used(1, 0.02, 0.03), 1)

    def test_equity_drawdown_selects_the_lower_account_tier(self):
        self.assertEqual(balance_equity_entry_plan(100.00, 75.00), (0.03, 2))

    def test_equity_above_balance_does_not_raise_the_balance_tier(self):
        self.assertEqual(balance_equity_entry_plan(100.00, 150.00), (0.03, 2))

    def test_positive_balance_below_five_dollars_uses_one_minimum_lot(self):
        self.assertEqual(balance_equity_entry_plan(4.99, 4.99), (0.01, 1))
        self.assertEqual(balance_equity_entry_plan(0.0, 0.0), (0.0, 0))

    def test_invalid_balance_or_equity_blocks_new_entries(self):
        self.assertEqual(balance_equity_entry_plan(float("nan"), 10.00), (0.0, 0))
        self.assertEqual(balance_equity_entry_plan(10.00, 0.00), (0.0, 0))


class ProfitFirstExitTests(unittest.TestCase):
    def test_red_basket_ignores_a_brief_opposite_micro_spike(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=0.75,
            net_profit=-0.20,
            peak_profit=0.0,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.05,
            profit_target=0.0,
            confirmed_direction=-1,
        )
        self.assertEqual(reason, "")

    def test_red_basket_exits_only_after_recovery_window_and_confirmed_adverse_swing(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=12.0,
            net_profit=-0.20,
            peak_profit=0.0,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.40,
            profit_target=0.0,
            confirmed_direction=-1,
        )
        self.assertEqual(reason, "close_losing_basket_on_confirmed_swing_reversal")

    def test_red_basket_does_not_exit_before_recovery_window_or_adverse_threshold(self):
        early = basket_exit_reason(
            "BUY", 11.99, -0.20, 0.0, 78, 40, 0.40, 0.0,
            confirmed_direction=-1,
        )
        shallow = basket_exit_reason(
            "BUY", 30.0, -0.20, 0.0, 78, 40, 0.34, 0.0,
            confirmed_direction=-1,
        )
        self.assertEqual((early, shallow), ("", ""))

    def test_red_basket_does_not_close_on_opposite_micro_spike_before_settling_window(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=0.74,
            net_profit=-0.20,
            peak_profit=0.0,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.05,
            profit_target=0.0,
            confirmed_direction=-1,
        )
        self.assertEqual(reason, "")

    def test_red_basket_stays_open_when_price_spike_has_not_reversed(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=2.0,
            net_profit=-0.20,
            peak_profit=0.0,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.05,
            profit_target=0.0,
            confirmed_direction=1,
        )
        self.assertEqual(reason, "")

    def test_red_basket_is_not_closed_on_reversal(self):
        reason = basket_exit_reason(
            side="BUY",
            age_seconds=59,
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

    def test_positive_basket_observes_minimum_swing_hold_before_exit(self):
        early = basket_exit_reason(
            side="BUY",
            age_seconds=7.99,
            net_profit=0.25,
            peak_profit=0.25,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.0,
            profit_target=0.10,
        )
        ready = basket_exit_reason(
            side="BUY",
            age_seconds=8.0,
            net_profit=0.25,
            peak_profit=0.25,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.0,
            profit_target=0.10,
        )
        self.assertEqual(early, "")
        self.assertEqual(ready, "close_profitable_basket")

    def test_profitable_basket_ignores_opposite_tick_before_minimum_hold(self):
        reason = basket_exit_reason(
            side="SELL",
            age_seconds=0.50,
            net_profit=0.35,
            peak_profit=0.35,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.0,
            profit_target=0.0,
            confirmed_direction=1,
        )
        self.assertEqual(reason, "")

    def test_profitable_basket_holds_when_exit_drift_is_neutral(self):
        reason = basket_exit_reason(
            side="SELL",
            age_seconds=15.0,
            net_profit=0.15,
            peak_profit=0.15,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.0,
            profit_target=0.0,
            confirmed_direction=0,
        )
        self.assertEqual(reason, "")

    def test_profitable_basket_banks_after_confirmed_swing_reversal(self):
        reason = basket_exit_reason(
            side="SELL",
            age_seconds=8.0,
            net_profit=0.25,
            peak_profit=0.30,
            buy_score=78,
            sell_score=40,
            adverse_move_atr=0.0,
            profit_target=0.0,
            confirmed_direction=1,
        )
        self.assertEqual(reason, "secure_basket_profit_on_confirmed_swing_reversal")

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

    def test_no_confirmed_micro_spike_does_not_close_a_red_basket(self):
        result = basket_exit_reason(
            "BUY", 59.0, -0.05, 0.0, 50, 50, 0.0, 0.50,
            confirmed_direction=0,
        )
        self.assertEqual(result, "")

    def test_losing_basket_is_given_time_to_recover_when_direction_aligns(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=59.0,
            net_profit=-0.30,
            peak_profit=0.0,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.40,
            profit_target=0.10,
            confirmed_direction=1,
        )
        self.assertEqual(result, "")

    def test_losing_basket_is_not_liquidated_by_sixty_second_clock(self):
        result_at_review = basket_exit_reason(
            side="BUY",
            age_seconds=60.0,
            net_profit=-0.30,
            peak_profit=0.0,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.40,
            profit_target=0.10,
            confirmed_direction=1,
        )
        result_after_review = basket_exit_reason(
            side="BUY",
            age_seconds=90.0,
            net_profit=-0.25,
            peak_profit=0.0,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.45,
            profit_target=0.10,
            confirmed_direction=1,
        )
        self.assertEqual(result_at_review, "")
        self.assertEqual(result_after_review, "")

    def test_hard_stop_overrides_recovery_window(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=2.0,
            net_profit=-2.00,
            peak_profit=0.0,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=1.25,
            profit_target=0.10,
            confirmed_direction=1,
        )
        self.assertEqual(result, "close_losing_basket_hard_stop")

    def test_early_loss_exit_requires_age_adverse_move_and_reversal_confirmation(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=12.0,
            net_profit=-0.50,
            peak_profit=0.0,
            buy_score=45,
            sell_score=70,
            adverse_move_atr=0.80,
            profit_target=0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(result, "close_losing_basket_on_confirmed_swing_reversal")

    def test_red_basket_waits_for_twelve_seconds_and_meaningful_adverse_swing(self):
        early_reverse = basket_exit_reason(
            "BUY", 5.99, -1.0, 0.0, 50, 80, 0.80, 0.10,
            confirmed_direction=-1,
        )
        shallow_reverse = basket_exit_reason(
            "BUY", 30.0, -1.0, 0.0, 50, 80, 0.34, 0.10,
            confirmed_direction=-1,
        )
        no_confirmed_reverse = basket_exit_reason(
            "BUY", 30.0, -1.0, 0.0, 50, 80, 0.80, 0.10,
            confirmed_direction=0,
        )
        valid_swing = basket_exit_reason(
            "BUY", 30.0, -1.0, 0.0, 50, 80, 0.40, 0.10,
            confirmed_direction=-1,
        )
        self.assertEqual(early_reverse, "")
        self.assertEqual(shallow_reverse, "")
        self.assertEqual(no_confirmed_reverse, "")
        self.assertEqual(valid_swing, "close_losing_basket_on_confirmed_swing_reversal")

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

    def test_profit_trail_waits_for_a_meaningful_peak_and_protects_after_thirty_percent_giveback(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=15.0,
            net_profit=0.20,
            peak_profit=0.30,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.0,
            profit_target=0.50,
            confirmed_direction=1,
        )
        self.assertEqual(result, "secure_basket_profit_after_giveback")

    def test_small_profit_lock_does_not_arm_below_ten_cent_peak(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=30.0,
            net_profit=0.06,
            peak_profit=0.09,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.0,
            profit_target=0.50,
            confirmed_direction=0,
        )
        self.assertEqual(result, "")

    def test_small_positive_profit_does_not_close_on_neutral_noise(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=15.0,
            net_profit=0.15,
            peak_profit=0.20,
            buy_score=55,
            sell_score=55,
            adverse_move_atr=0.0,
            profit_target=0.50,
            confirmed_direction=0,
        )
        self.assertEqual(result, "")

    def test_loss_streak_counts_only_the_newest_uninterrupted_losses(self):
        self.assertEqual(consecutive_loss_streak([-0.2, -0.1, -0.3]), 3)
        self.assertEqual(consecutive_loss_streak([-0.2, 0.1, -0.3]), 1)
        self.assertEqual(consecutive_loss_streak([-0.2, 0.0]), 0)

    def test_dynamic_scalper_does_not_use_a_fixed_profit_target(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=30.0,
            net_profit=8.50,
            peak_profit=8.50,
            buy_score=78,
            sell_score=42,
            adverse_move_atr=0.0,
            profit_target=0.0,
            confirmed_direction=1,
        )
        self.assertEqual(result, "")

    def test_small_positive_profit_holds_while_directional_followthrough_remains(self):
        result = basket_exit_reason(
            side="BUY",
            age_seconds=3.0,
            net_profit=0.15,
            peak_profit=0.16,
            buy_score=70,
            sell_score=48,
            adverse_move_atr=0.0,
            profit_target=0.50,
            confirmed_direction=1,
        )
        self.assertEqual(result, "")

    def test_small_profit_close_must_cover_costs_and_ten_cent_floor(self):
        self.assertTrue(basket_profit_exit_allowed(
            net_profit=0.15,
            estimated_close_costs=0.04,
            minimum_profit=0.10,
        ))
        self.assertFalse(basket_profit_exit_allowed(
            net_profit=0.09,
            estimated_close_costs=0.04,
            minimum_profit=0.10,
        ))


if __name__ == "__main__":
    unittest.main()
