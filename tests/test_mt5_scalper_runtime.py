import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handlers.mt5_trader import _runtime_state


class MT5ScalperRuntimeStateTests(unittest.TestCase):
    @patch("handlers.mt5_trader._db_request")
    def test_autonomous_scalper_gold_deal_is_recorded_without_signal_job(self, db_request):
        from handlers.mt5_trader import _record_deal
        db_request.return_value = None
        device = {
            "id": "device-1", "user_id": "user-1",
            "account_login": 123456, "broker_server": "Live-Server",
        }
        body = {
            "strategy": "gold_scalper", "magic_number": 26112701,
            "deal_ticket": 501, "position_id": 601,
            "deal_time_epoch": 1790000000, "symbol": "XAUUSDm",
            "deal_entry": "DEAL_ENTRY_OUT", "deal_type": "DEAL_TYPE_SELL",
            "volume": 0.01, "price": 2300.0, "profit": 0.25,
            "commission": -0.01, "swap": 0,
        }
        result = _record_deal(device, body)
        self.assertEqual(result, {"saved": True, "duplicate": False})
        self.assertEqual(db_request.call_count, 1)
        payload = db_request.call_args.args[2]
        self.assertEqual(payload["symbol"], "XAUUSDm")
        self.assertEqual(payload["device_id"], "device-1")

    @patch("handlers.mt5_trader._db_request")
    def test_autonomous_scalper_rejects_non_gold_deals(self, db_request):
        from handlers.mt5_trader import _record_deal, RequestError
        device = {
            "id": "device-1", "user_id": "user-1",
            "account_login": 123456, "broker_server": "Live-Server",
        }
        body = {
            "strategy": "gold_scalper", "magic_number": 26112701,
            "deal_ticket": 501, "position_id": 601,
            "deal_time_epoch": 1790000000, "symbol": "EURUSD",
            "volume": 0.01, "price": 1.1, "profit": 0.25,
            "commission": -0.01, "swap": 0,
        }
        with self.assertRaises(RequestError):
            _record_deal(device, body)
        db_request.assert_not_called()

    def test_stopped_session_blocks_new_entries(self):
        with patch.dict(os.environ, {"LM_MT5_LIVE_TRADING_ENABLED": "true"}):
            state = _runtime_state({"auto_trade_enabled": False, "account_mode": "real"})
        self.assertEqual(state, "STATE|AUTO_DISABLED|LIVE=0\n")

    def test_demo_session_can_run_without_enabling_live_trading(self):
        with patch.dict(os.environ, {"LM_MT5_LIVE_TRADING_ENABLED": "false"}):
            state = _runtime_state({"auto_trade_enabled": True, "account_mode": "demo"})
        self.assertEqual(state, "STATE|ACTIVE|LIVE=0\n")

    def test_real_account_is_blocked_until_server_live_authorization(self):
        with patch.dict(os.environ, {"LM_MT5_LIVE_TRADING_ENABLED": "false"}):
            state = _runtime_state({"auto_trade_enabled": True, "account_mode": "real"})
        self.assertEqual(state, "STATE|LIVE_BLOCKED|LIVE=0\n")

    def test_real_account_runs_only_after_server_live_authorization(self):
        with patch.dict(os.environ, {"LM_MT5_LIVE_TRADING_ENABLED": "true"}):
            state = _runtime_state({"auto_trade_enabled": True, "account_mode": "real"})
        self.assertEqual(state, "STATE|ACTIVE|LIVE=1\n")

    def test_unknown_account_mode_is_blocked(self):
        with patch.dict(os.environ, {"LM_MT5_LIVE_TRADING_ENABLED": "true"}):
            state = _runtime_state({"auto_trade_enabled": True, "account_mode": "unknown"})
        self.assertEqual(state, "STATE|ACCOUNT_MODE_BLOCKED|LIVE=0\n")


if __name__ == "__main__":
    unittest.main()
