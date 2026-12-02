import unittest
from unittest.mock import patch

from handlers import chart_trade_plan as plans


class ChartTradePlanTests(unittest.TestCase):
    def test_plan_context_is_scoped_to_one_user_symbol_and_focus(self):
        row = {
            "trade_focus": "SCALP",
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

    def test_missing_plan_returns_none_context(self):
        with patch.object(plans, "_request", return_value=[]):
            self.assertEqual(
                plans.load_chart_plan_context("user-1", "EURUSD", "SCALP"),
                {"status": "NONE"},
            )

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
            return_value={"decision": "NEW_PLAN_SAVED", "analysis": expected},
        ) as request:
            result = plans.reconcile_chart_plan(
                "user-1", "EURUSD", "SCALP",
                {"signal": "BUY"}, "job-1", "2026-12-02T09:00:00Z",
            )
        self.assertEqual(result, expected)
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
