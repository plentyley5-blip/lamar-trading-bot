"""Regression tests for MT5 Gold scalper session loss controls."""
import importlib
import sys
import types
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

# The managed worker only needs the MetaTrader5 bridge when connecting to a
# terminal. A lightweight module stub lets these control-flow tests run on CI.
if "MetaTrader5" not in sys.modules:
    sys.modules["MetaTrader5"] = types.ModuleType("MetaTrader5")

worker_module = importlib.import_module("managed_vps.worker")
GoldScalperWorker = worker_module.GoldScalperWorker


class BrokerStopOrderTests(unittest.TestCase):
    def test_opening_market_order_carries_broker_stop_loss(self):
        worker = object.__new__(GoldScalperWorker)
        worker.symbol = "XAUUSDm"
        worker._type_filling = Mock(return_value=1)

        tick = SimpleNamespace(ask=2400.10, bid=2400.00)
        info = SimpleNamespace()
        accepted = SimpleNamespace(retcode=10009)
        with (
            patch.object(worker_module.mt5, "symbol_info_tick", return_value=tick, create=True),
            patch.object(worker_module.mt5, "symbol_info", return_value=info, create=True),
            patch.object(worker_module.mt5, "ORDER_TYPE_BUY", 0, create=True),
            patch.object(worker_module.mt5, "ORDER_TYPE_SELL", 1, create=True),
            patch.object(worker_module.mt5, "TRADE_ACTION_DEAL", 1, create=True),
            patch.object(worker_module.mt5, "ORDER_TIME_GTC", 0, create=True),
            patch.object(worker_module.mt5, "TRADE_RETCODE_INVALID_FILL", 10030, create=True),
            patch.object(worker_module.mt5, "order_send", return_value=accepted, create=True) as send,
        ):
            result = worker._send_market_order(
                is_buy=True,
                volume=0.01,
                comment="LMB:test",
                stop_loss=2399.10,
            )

        self.assertIs(result, accepted)
        request = send.call_args.args[0]
        self.assertEqual(request["sl"], 2399.10)
        self.assertNotIn("position", request)

    def test_closing_order_does_not_replace_or_attach_an_opening_stop(self):
        worker = object.__new__(GoldScalperWorker)
        worker.symbol = "XAUUSDm"
        worker._type_filling = Mock(return_value=1)

        tick = SimpleNamespace(ask=2400.10, bid=2400.00)
        info = SimpleNamespace()
        accepted = SimpleNamespace(retcode=10009)
        with (
            patch.object(worker_module.mt5, "symbol_info_tick", return_value=tick, create=True),
            patch.object(worker_module.mt5, "symbol_info", return_value=info, create=True),
            patch.object(worker_module.mt5, "ORDER_TYPE_BUY", 0, create=True),
            patch.object(worker_module.mt5, "ORDER_TYPE_SELL", 1, create=True),
            patch.object(worker_module.mt5, "TRADE_ACTION_DEAL", 1, create=True),
            patch.object(worker_module.mt5, "ORDER_TIME_GTC", 0, create=True),
            patch.object(worker_module.mt5, "TRADE_RETCODE_INVALID_FILL", 10030, create=True),
            patch.object(worker_module.mt5, "order_send", return_value=accepted, create=True) as send,
        ):
            result = worker._send_market_order(
                is_buy=False,
                volume=0.01,
                position_ticket=123456,
            )

        self.assertIs(result, accepted)
        request = send.call_args.args[0]
        self.assertEqual(request["position"], 123456)
        self.assertNotIn("sl", request)


class GoldScalperLossControlTests(unittest.TestCase):
    def make_worker(self, losing_baskets=0):
        worker = object.__new__(GoldScalperWorker)
        worker.daily_loss_hit = False
        worker.last_risk_check = 0.0
        worker.last_market_scan = {}
        worker.risk = {"max_daily_loss_percent": 5.0}
        worker.session_active = True
        worker.session_stop_reason = ""
        worker.last_error = ""
        worker._consecutive_losing_baskets_today = Mock(return_value=losing_baskets)
        worker._daily_pnl = Mock(return_value=(-100.0, 100.0))
        return worker

    def test_five_percent_daily_drawdown_does_not_stop_entries(self):
        worker = self.make_worker(losing_baskets=0)

        worker._apply_limits()

        self.assertFalse(worker.daily_loss_hit)
        self.assertTrue(worker.session_active)
        self.assertEqual(worker.last_market_scan["consecutive_losing_baskets_today"], 0)
        worker._daily_pnl.assert_not_called()

    def test_three_consecutive_losing_baskets_still_stop_new_entries(self):
        worker = self.make_worker(losing_baskets=3)

        worker._apply_limits()

        self.assertTrue(worker.daily_loss_hit)
        self.assertFalse(worker.session_active)
        self.assertEqual(
            worker.last_market_scan["risk_circuit_breaker"],
            "CONSECUTIVE_BASKET_LOSSES",
        )


    def test_manual_start_cannot_bypass_three_losses_today(self):
        worker = object.__new__(GoldScalperWorker)
        worker.daily_loss_hit = False
        worker.last_risk_check = 999.0
        worker.live_authorized = False
        worker.session_target_hit = True
        worker.session_active = False
        worker.session_started = datetime(2026, 12, 17, tzinfo=timezone.utc)
        worker.session_stop_reason = ""
        worker.last_error = ""
        worker.last_decision = 999.0
        worker.day_start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        worker.last_market_scan = {}
        worker._consecutive_losing_baskets_today = Mock(return_value=3)
        worker.step = Mock()

        account = SimpleNamespace(trade_mode=1, trade_allowed=True, trade_expert=True)
        terminal = SimpleNamespace(connected=True, trade_allowed=True, trade_expert=True, tradeapi_disabled=False)
        with (
            patch.object(worker_module.mt5, "ACCOUNT_TRADE_MODE_REAL", 2, create=True),
            patch.object(worker_module.mt5, "account_info", return_value=account, create=True),
            patch.object(worker_module.mt5, "terminal_info", return_value=terminal, create=True),
        ):
            result = worker.command("start", {})

        self.assertFalse(result["ok"])
        self.assertFalse(worker.session_active)
        self.assertTrue(worker.daily_loss_hit)
        self.assertIn("locked until broker-local midnight", result["message"])
        worker.step.assert_not_called()

    def test_manual_start_is_allowed_when_daily_loss_streak_is_below_three(self):
        worker = object.__new__(GoldScalperWorker)
        worker.daily_loss_hit = False
        worker.last_risk_check = 999.0
        worker.live_authorized = False
        worker.session_target_hit = True
        worker.session_active = False
        worker.session_started = datetime(2026, 12, 17, tzinfo=timezone.utc)
        worker.session_stop_reason = ""
        worker.last_error = ""
        worker.last_decision = 999.0
        worker.day_start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        worker.last_market_scan = {}
        worker._consecutive_losing_baskets_today = Mock(return_value=2)
        worker.step = Mock()

        account = SimpleNamespace(trade_mode=1, trade_allowed=True, trade_expert=True)
        terminal = SimpleNamespace(connected=True, trade_allowed=True, trade_expert=True, tradeapi_disabled=False)
        with (
            patch.object(worker_module.mt5, "ACCOUNT_TRADE_MODE_REAL", 2, create=True),
            patch.object(worker_module.mt5, "account_info", return_value=account, create=True),
            patch.object(worker_module.mt5, "terminal_info", return_value=terminal, create=True),
        ):
            result = worker.command("start", {})

        self.assertTrue(result["ok"])
        self.assertTrue(worker.session_active)
        self.assertFalse(worker.daily_loss_hit)
        self.assertEqual(worker.session_stop_reason, "")
        self.assertEqual(worker.last_error, "")
        self.assertEqual(worker.last_risk_check, 0.0)
        self.assertTrue(worker.session_started > datetime(2026, 12, 17, tzinfo=timezone.utc))
        worker.step.assert_called_once()


if __name__ == "__main__":
    unittest.main()
