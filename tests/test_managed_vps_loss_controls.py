"""Regression tests for MT5 Gold scalper session loss controls."""
import importlib
import sys
import types
import unittest
from unittest.mock import Mock

# The managed worker only needs the MetaTrader5 bridge when connecting to a
# terminal. A lightweight module stub lets these control-flow tests run on CI.
if "MetaTrader5" not in sys.modules:
    sys.modules["MetaTrader5"] = types.ModuleType("MetaTrader5")

worker_module = importlib.import_module("managed_vps.worker")
GoldScalperWorker = worker_module.GoldScalperWorker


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
        self.assertEqual(worker.last_market_scan["consecutive_losing_baskets"], 0)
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


if __name__ == "__main__":
    unittest.main()
