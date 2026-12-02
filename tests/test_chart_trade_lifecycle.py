import unittest
from datetime import datetime, timedelta, timezone

from chart_trade_lifecycle import apply_setup_lifecycle


USER_ID = "11111111-1111-1111-1111-111111111111"
INSTRUMENT = "EURUSD"


def analysis(**overrides):
    result = {
        "signal": "BUY",
        "setup_status": "WAITING",
        "order_type": "LIMIT",
        "entry": "1.0800",
        "stop_loss": "1.0770",
        "take_profit_1": "1.0860",
        "take_profit_2": "1.0900",
        "risk_reward": "1:2",
        "confidence": 82,
        "trade_horizon": "DAY TRADE",
        "trade_idea": "Buy a confirmed retest of support.",
        "setup_review_action": "NEW_SETUP",
        "observed_previous_setup_event": "NONE",
        "observed_current_price": "1.0830",
        "observed_latest_15m_high": "1.0840",
        "observed_latest_15m_low": "1.0820",
        "observed_latest_15m_time": "2026-12-02T12:15:00Z",
        "warnings": [],
        "data_analysis": "Chart data.",
        "explanation": "Chart explanation.",
    }
    result.update(overrides)
    return result


def clean_baseline():
    return {
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "setup_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        "user_id": USER_ID,
        "instrument": INSTRUMENT,
        "trade_focus": "DAY TRADE",
        "status": "CLEAR",
        "direction": "NONE",
        "order_type": "NONE",
        "entry": None,
        "stop_loss": None,
        "take_profit_1": None,
        "take_profit_2": None,
        "expires_at": None,
        "last_chart_bar_time": "",
        "last_job_nonce": "user-confirmed-clean",
        "revision": 1,
        "metadata": {"clean_baseline": True},
        "updated_at": "2026-12-02T09:00:00+00:00",
    }


def pending_setup(result=None):
    result = result or analysis()
    _, state = apply_setup_lifecycle(
        clean_baseline(), result, USER_ID, INSTRUMENT, "job-1"
    )
    return state


class ChartTradeLifecycleTests(unittest.TestCase):
    def test_clean_legacy_baseline_allows_one_new_setup(self):
        baseline = {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "setup_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "user_id": USER_ID,
            "instrument": INSTRUMENT,
            "trade_focus": "DAY TRADE",
            "status": "CLEAR",
            "direction": "NONE",
            "order_type": "NONE",
            "entry": None,
            "stop_loss": None,
            "take_profit_1": None,
            "take_profit_2": None,
            "expires_at": None,
            "last_chart_bar_time": "",
            "last_job_nonce": "user-confirmed-clean",
            "revision": 1,
            "metadata": {"clean_baseline": True},
            "updated_at": "2026-12-02T09:00:00+00:00",
        }
        result, state = apply_setup_lifecycle(
            baseline, analysis(), USER_ID, INSTRUMENT, "job-after-clean"
        )
        self.assertEqual(state["status"], "PENDING")
        self.assertEqual(state["direction"], "BUY")
        self.assertEqual(state["revision"], 2)
        self.assertEqual(result["trade_lifecycle_status"], "PENDING")

    def test_clear_baseline_does_not_allow_unqualified_setup(self):
        baseline = {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "setup_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "user_id": USER_ID,
            "instrument": INSTRUMENT,
            "trade_focus": "DAY TRADE",
            "status": "CLEAR",
            "direction": "NONE",
            "order_type": "NONE",
            "entry": None,
            "stop_loss": None,
            "take_profit_1": None,
            "take_profit_2": None,
            "expires_at": None,
            "last_chart_bar_time": "",
            "last_job_nonce": "user-confirmed-clean",
            "revision": 1,
            "metadata": {"clean_baseline": True},
            "updated_at": "2026-12-02T09:00:00+00:00",
        }
        result, state = apply_setup_lifecycle(
            baseline,
            analysis(setup_review_action="UNCERTAIN"),
            USER_ID,
            INSTRUMENT,
            "job-not-qualified",
        )
        self.assertEqual(state["status"], "CLEAR")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "CLEAR")

    def test_first_valid_setup_is_blocked_until_legacy_mt5_reconciliation(self):
        result, state = apply_setup_lifecycle(
            None, analysis(), USER_ID, INSTRUMENT, "job-1"
        )
        self.assertIsNone(state)
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "RECONCILIATION_REQUIRED")
        self.assertTrue(any("TRADE TRACKING NOT INITIALISED" in x for x in result["warnings"]))

    def test_new_pending_setup_has_trade_focus_expiry(self):
        state = pending_setup()
        expiry = datetime.fromisoformat(state["expires_at"])
        minutes = (expiry - datetime.now(expiry.tzinfo)).total_seconds() / 60
        self.assertGreater(minutes, 235)
        self.assertLess(minutes, 245)
        self.assertEqual(state["trade_focus"], "DAY TRADE")

    def test_scalp_pending_setup_expires_after_45_minutes(self):
        scalp = analysis(trade_horizon="SCALP")
        state = pending_setup(scalp)
        expiry = datetime.fromisoformat(state["expires_at"])
        minutes = (expiry - datetime.now(expiry.tzinfo)).total_seconds() / 60
        self.assertGreater(minutes, 40)
        self.assertLess(minutes, 50)

    def test_swing_pending_setup_expires_after_24_hours(self):
        swing = analysis(trade_horizon="SWING")
        state = pending_setup(swing)
        expiry = datetime.fromisoformat(state["expires_at"])
        hours = (expiry - datetime.now(expiry.tzinfo)).total_seconds() / 3600
        self.assertGreater(hours, 23.5)
        self.assertLess(hours, 24.5)

    def test_pending_expiry_is_included_in_persisted_state(self):
        from chart_trade_lifecycle import state_payload_for_storage
        state = pending_setup()
        payload = state_payload_for_storage(state)
        self.assertEqual(payload["expires_at"], state["expires_at"])

    def test_expired_pending_setup_requires_broker_cancellation(self):
        previous = pending_setup()
        previous["expires_at"] = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat()
        result, state = apply_setup_lifecycle(
            previous, analysis(), USER_ID, INSTRUMENT, "job-expired"
        )
        self.assertEqual(state["status"], "CANCEL_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "CANCEL_REQUIRED")
        self.assertTrue(any("PENDING SETUP EXPIRED" in x for x in result["warnings"]))

    def test_pending_order_is_cancel_required_when_target_is_reached_before_entry(self):
        previous = pending_setup()
        newer = analysis(
            observed_current_price="1.0865",
            observed_latest_15m_high="1.0870",
            observed_latest_15m_low="1.0820",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-missed"
        )
        self.assertEqual(state["status"], "CANCEL_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertTrue(any("PENDING ENTRY MISSED" in x for x in result["warnings"]))

    def test_entry_and_target_in_same_m15_bar_require_broker_check_not_tp_claim(self):
        previous = pending_setup()
        newer = analysis(
            observed_current_price="1.0865",
            observed_latest_15m_high="1.0870",
            observed_latest_15m_low="1.0790",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-ambiguous"
        )
        self.assertEqual(state["status"], "TRIGGERED")
        self.assertEqual(result["trade_lifecycle_status"], "TRIGGERED")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertTrue(any("does NOT prove your broker filled" in x for x in result["warnings"]))

    def test_uncertain_ai_review_cannot_create_a_new_setup(self):
        candidate = analysis(setup_review_action="UNCERTAIN")
        result, state = apply_setup_lifecycle(
            clean_baseline(), candidate, USER_ID, INSTRUMENT, "job-uncertain"
        )
        self.assertEqual(state["status"], "CLEAR")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "CLEAR")

    def test_pending_entry_already_touched_in_latest_m15_bar_is_not_created(self):
        candidate = analysis(
            order_type="LIMIT",
            observed_current_price="1.0830",
            observed_latest_15m_high="1.0840",
            observed_latest_15m_low="1.0790",
        )
        result, state = apply_setup_lifecycle(
            clean_baseline(), candidate, USER_ID, INSTRUMENT, "job-stale-entry"
        )
        self.assertEqual(state["status"], "CLEAR")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "CLEAR")

    def test_candidate_without_current_m15_evidence_is_rejected(self):
        candidate = analysis(observed_current_price="", observed_latest_15m_time="")
        result, state = apply_setup_lifecycle(
            clean_baseline(), candidate, USER_ID, INSTRUMENT, "job-no-price"
        )
        self.assertEqual(state["status"], "CLEAR")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "CLEAR")

    def test_same_chart_cannot_create_a_second_setup_or_change_direction(self):
        previous = pending_setup()
        fresh_upload = analysis(
            signal="SELL",
            entry="1.0790",
            stop_loss="1.0820",
            take_profit_1="1.0730",
            observed_latest_15m_time="2026-12-02T12:15:00Z",
            setup_review_action="NEW_SETUP",
        )
        result, state = apply_setup_lifecycle(
            previous, fresh_upload, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["setup_id"], previous["setup_id"])
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["previous_direction"], "BUY")
        self.assertEqual(result["entry"], "1.0800")
        self.assertEqual(result["stop_loss"], "1.0770")
        self.assertEqual(result["trade_lifecycle_status"], "PENDING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertTrue(any("same or an older" in x for x in result["warnings"]))

    def test_pending_entry_touch_transitions_to_triggered_without_new_order(self):
        previous = pending_setup()
        newer = analysis(
            observed_current_price="1.0790",
            observed_latest_15m_high="1.0810",
            observed_latest_15m_low="1.0780",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["status"], "TRIGGERED")
        self.assertEqual(result["trade_lifecycle_status"], "TRIGGERED")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["previous_direction"], "BUY")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertTrue(any("does NOT prove your broker filled" in x for x in result["warnings"]))

    def test_pending_stop_touch_requires_confirmation_that_no_order_or_position_remains(self):
        previous = pending_setup()
        newer = analysis(
            observed_current_price="1.0765",
            observed_latest_15m_high="1.0800",
            observed_latest_15m_low="1.0760",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["status"], "STOP_CONFIRM_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["order_type"], "NONE")
        self.assertEqual(result["entry"], "")
        self.assertTrue(any("Confirm in MT5 that no pending order and no open position remain" in x for x in result["warnings"]))

    def test_cancel_required_pending_order_does_not_assume_later_entry_is_a_fill(self):
        previous = pending_setup()
        previous["status"] = "CANCEL_REQUIRED"
        previous["last_chart_bar_time"] = "2026-12-02T12:15:00Z"
        newer = analysis(
            observed_current_price="1.0805",
            observed_latest_15m_high="1.0810",
            observed_latest_15m_low="1.0790",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["status"], "CANCEL_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["order_type"], "NONE")
        self.assertTrue(any("Confirm in MT5 that no pending order and no open position remain" in x for x in result["warnings"]))

    def test_stop_touch_after_entry_requires_close_confirmation_before_new_setup(self):
        previous = pending_setup()
        previous["status"] = "TRIGGERED"
        previous["last_chart_bar_time"] = "2026-12-02T12:15:00Z"
        newer = analysis(
            signal="SELL",
            entry="1.0750",
            stop_loss="1.0780",
            take_profit_1="1.0690",
            observed_current_price="1.0765",
            observed_latest_15m_high="1.0785",
            observed_latest_15m_low="1.0760",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["status"], "STOP_CONFIRM_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "STOP_CONFIRM_REQUIRED")
        self.assertTrue(any("Confirm in MT5" in x for x in result["warnings"]))

    def test_stop_confirm_required_state_blocks_a_second_direction(self):
        previous = pending_setup()
        previous["status"] = "STOP_CONFIRM_REQUIRED"
        previous["last_chart_bar_time"] = "2026-12-02T12:30:00Z"
        newer = analysis(
            signal="SELL",
            entry="1.0750",
            stop_loss="1.0780",
            take_profit_1="1.0690",
            observed_current_price="1.0760",
            observed_latest_15m_high="1.0770",
            observed_latest_15m_low="1.0755",
            observed_latest_15m_time="2026-12-02T12:45:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-3"
        )
        self.assertEqual(state["status"], "STOP_CONFIRM_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["order_type"], "NONE")
        self.assertTrue(any("Confirm in MT5" in x for x in result["warnings"]))

    def test_active_triggered_buy_cannot_flip_to_sell(self):
        previous = pending_setup()
        previous["status"] = "TRIGGERED"
        previous["last_chart_bar_time"] = "2026-12-02T12:15:00Z"
        newer = analysis(
            signal="SELL",
            entry="1.0790",
            stop_loss="1.0820",
            take_profit_1="1.0730",
            observed_current_price="1.0820",
            observed_latest_15m_high="1.0830",
            observed_latest_15m_low="1.0810",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["status"], "TRIGGERED")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["previous_direction"], "BUY")
        self.assertEqual(result["entry"], "1.0800")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertTrue(any("Confirm in MT5" in x for x in result["warnings"]))

    def test_stopped_same_direction_reentry_near_old_stop_is_blocked(self):
        previous = pending_setup()
        previous.update({
            "status": "CLOSED",
            "last_chart_bar_time": "2026-12-02T12:30:00Z",
        })
        newer = analysis(
            signal="BUY",
            entry="1.0772",
            stop_loss="1.0740",
            take_profit_1="1.0830",
            observed_current_price="1.0780",
            observed_latest_15m_high="1.0790",
            observed_latest_15m_low="1.0775",
            observed_latest_15m_time="2026-12-02T12:45:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-3"
        )
        self.assertEqual(state["status"], "CLOSED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["trade_lifecycle_status"], "REENTRY_BLOCKED")
        self.assertTrue(any("RE-ENTRY BLOCKED" in x for x in result["warnings"]))

    def test_distinct_opposite_setup_can_follow_a_confirmed_closed_trade(self):
        previous = pending_setup()
        previous.update({
            "status": "CLOSED",
            "last_chart_bar_time": "2026-12-02T12:30:00Z",
        })
        newer = analysis(
            signal="SELL",
            order_type="STOP",
            entry="1.0750",
            stop_loss="1.0780",
            take_profit_1="1.0690",
            take_profit_2="1.0660",
            observed_current_price="1.0760",
            observed_latest_15m_high="1.0770",
            observed_latest_15m_low="1.0755",
            observed_latest_15m_time="2026-12-02T12:45:00Z",
            setup_review_action="NEW_SETUP",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-3"
        )
        self.assertEqual(state["status"], "PENDING")
        self.assertEqual(state["direction"], "SELL")
        self.assertEqual(result["signal"], "SELL")
        self.assertTrue(any("DISTINCT NEW SETUP" in x for x in result["warnings"]))

    def test_new_opposite_bias_cancels_old_pending_without_issuing_reverse_order(self):
        previous = pending_setup()
        newer = analysis(
            signal="SELL",
            entry="1.0790",
            stop_loss="1.0820",
            take_profit_1="1.0730",
            observed_current_price="1.0820",
            observed_latest_15m_high="1.0830",
            observed_latest_15m_low="1.0810",
            observed_latest_15m_time="2026-12-02T12:30:00Z",
        )
        result, state = apply_setup_lifecycle(
            previous, newer, USER_ID, INSTRUMENT, "job-2"
        )
        self.assertEqual(state["status"], "CANCEL_REQUIRED")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["order_type"], "NONE")
        self.assertTrue(result["previous_setup"]["entry"] is not None)
        self.assertTrue(any("Cancel the previous pending order" in x for x in result["warnings"]))


if __name__ == "__main__":
    unittest.main()
