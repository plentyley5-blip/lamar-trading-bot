import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from handlers import chart_trade_plan as plans


class ChartTradePlanTests(unittest.TestCase):
    def test_supabase_payload_serializes_datetime_as_iso8601(self):
        stamp = datetime(2026, 12, 3, 12, 30, tzinfo=timezone.utc)
        with patch.object(plans, "SUPABASE_URL", "https://supabase.example"), \
             patch.object(plans, "SUPABASE_SERVICE_ROLE_KEY", "test-key"), \
             patch("handlers.chart_trade_plan.urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"{}"
            plans._request("POST", "/rest/v1/rpc/test", {"created_at": stamp})

        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(payload["created_at"], "2026-12-03T12:30:00+00:00")

class ChartTradePlanTests(unittest.TestCase):
    def test_plan_context_is_scoped_to_one_user_symbol_and_focus(self):
        row = {
            "instrument": "EURUSD",
            "trade_focus": "SCALP",
            "legacy_reconciled": True,
            "status": "PENDING",
            "signal": "BUY",
            "order_type": "LIMIT",
            "entry": "Buy limit 1.0800",
            "stop_loss": "1.0770",
            "entry_price": 1.08,
            "stop_price": 1.077,
            "observed_current_price": 1.082,
        }
        with patch.object(plans, "_request", return_value=[row]) as request:
            context = plans.load_chart_plan_context(
                "user-1", "eurusd", "day trade"
            )
        self.assertEqual(context["trade_focus"], "SCALP")
        self.assertEqual(context["status"], "PENDING")
        self.assertEqual(context["signal"], "BUY")
        self.assertEqual(context["entry_price"], 1.08)
        args = request.call_args
        self.assertEqual(args.args[0], "GET")
        self.assertIn("user_id=eq.user-1", args.args[1])
        self.assertIn("instrument=eq.EURUSD", args.args[1])
        self.assertNotIn("trade_focus=eq.", args.args[1])

    def test_unreconciled_legacy_plan_is_not_sent_to_the_ai(self):
        with patch.object(plans, "_request", return_value=[{
            "legacy_reconciled": False,
            "status": "NONE",
            "signal": None,
        }]):
            self.assertEqual(
                plans.load_chart_plan_context("user-1", "EURUSD", "SCALP"),
                {"status": "UNINITIALIZED", "legacy_reconciled": False},
            )

    def test_ui_tracker_maps_entry_and_stop_state_to_existing_android_contract(self):
        with patch.object(plans, "_request", return_value=[{
            "instrument": "EURUSD",
            "trade_focus": "SCALP",
            "legacy_reconciled": True,
            "status": "STOP_ZONE_TRADED_UNVERIFIED",
            "signal": "BUY",
            "entry": "1.0800",
            "stop_loss": "1.0770",
            "take_profit_1": "1.0860",
            "take_profit_2": "1.0900",
        }]):
            setup = plans.load_chart_setup_for_ui("user-1", "EURUSD")
        self.assertEqual(setup["status"], "STOP_CONFIRM_REQUIRED")
        self.assertEqual(setup["direction"], "BUY")
        self.assertEqual(setup["entry"], "1.0800")

    def test_ui_tracker_returns_no_setup_until_legacy_mt5_check_is_confirmed(self):
        with patch.object(plans, "_request", return_value=[{
            "legacy_reconciled": False,
            "status": "NONE",
        }]):
            self.assertIsNone(plans.load_chart_setup_for_ui("user-1", "EURUSD"))

    def test_chart_setup_action_uses_atomic_rpc(self):
        with patch.object(plans, "_request", return_value={
            "confirmed": True,
            "setup_status": "CLEAR",
            "message": "MT5 checked",
        }) as request:
            result = plans.apply_chart_setup_action("user-1", "EURUSD", "INITIALIZE_CLEAN")
        self.assertTrue(result["confirmed"])
        self.assertEqual(request.call_args.args[1], "/rest/v1/rpc/lm_chart_trade_setup_action")
        self.assertEqual(request.call_args.args[2]["p_action"], "INITIALIZE_CLEAN")

    def test_missing_plan_returns_none_context(self):
        with patch.object(plans, "_request", return_value=[]):
            self.assertEqual(
                plans.load_chart_plan_context("user-1", "EURUSD", "SCALP"),
                {"status": "UNINITIALIZED", "legacy_reconciled": False},
            )

    def test_expired_pending_plan_requires_cancellation_instead_of_replacement(self):
        with patch.object(plans, "_request", return_value=[{
            "legacy_reconciled": True,
            "trade_focus": "SCALP",
            "status": "PENDING",
            "expires_at": "2020-01-01T00:00:00Z",
        }]):
            context = plans.load_chart_plan_context("user-1", "EURUSD", "SCALP")
        self.assertEqual(context["status"], "CANCEL_REQUIRED")

    def test_active_stop_cooldown_blocks_analysis(self):
        from datetime import datetime, timedelta, timezone
        cooldown_until = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
        with patch.object(plans, "_request", return_value=[{
            "legacy_reconciled": True,
            "status": "CLEAR",
            "cooldown_until": cooldown_until,
        }]):
            context = plans.load_chart_plan_context("user-1", "EURUSD", "SCALP")
        self.assertEqual(context["status"], "COOLDOWN")

    def test_prompt_context_exposes_only_saved_plan_fields(self):
        context = plans.plan_context_summary({
            "status": "ENTRY_ZONE_REACHED_UNVERIFIED",
            "signal": "BUY",
            "entry_price": 1.08,
            "password": "must-not-be-copied",
            "private_note": "not allowed",
        })
        self.assertEqual(context["status"], "ENTRY_ZONE_REACHED_UNVERIFIED")
        self.assertEqual(context["entry_price"], 1.08)
        self.assertNotIn("password", context)
        self.assertNotIn("private_note", context)

    def test_reconcile_calls_transaction_rpc_with_user_scoped_arguments(self):
        expected = {
            "signal": "BUY",
            "setup_status": "WAITING",
            "order_type": "LIMIT",
            "plan_lifecycle_status": "PENDING",
        }
        with patch.object(
            plans, "_request",
            return_value={
                "decision": "NEW_PLAN_SAVED",
                "status": "PENDING",
                "setup_id": "setup-123",
                "analysis": expected,
            },
        ) as request:
            result = plans.reconcile_chart_plan(
                "user-1", "EURUSD", "SCALP",
                {"signal": "BUY"}, "job-1", "2026-12-02T09:00:00Z",
            )
        self.assertEqual(result["signal"], expected["signal"])
        self.assertEqual(result["trade_lifecycle_status"], "PENDING")
        self.assertEqual(result["trade_lifecycle_setup_id"], "setup-123")
        self.assertEqual(request.call_args.args[0], "POST")
        self.assertEqual(
            request.call_args.args[1],
            "/rest/v1/rpc/lm_reconcile_chart_trade_setup",
        )
        payload = request.call_args.args[2]
        self.assertEqual(payload["p_user_id"], "user-1")
        self.assertEqual(payload["p_instrument"], "EURUSD")
        self.assertEqual(payload["p_trade_focus"], "SCALP")
        self.assertEqual(payload["p_job_nonce"], "job-1")

    def test_invalid_rpc_response_fails_closed(self):
        with patch.object(plans, "_request", return_value={"decision": "NO_PLAN_SAVED"}):
            with self.assertRaises(RuntimeError):
                plans.reconcile_chart_plan(
                    "user-1", "EURUSD", "SCALP",
                    {"signal": "BUY"}, "job-1", None,
                )


if __name__ == "__main__":
    unittest.main()
