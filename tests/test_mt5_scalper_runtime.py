import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handlers.mt5_trader import _runtime_state


class MT5ScalperRuntimeStateTests(unittest.TestCase):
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
