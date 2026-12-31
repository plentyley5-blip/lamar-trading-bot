import unittest
from unittest.mock import patch

from handlers import live_market_worker


class LiveMarketCacheWarmTests(unittest.TestCase):
    def test_scanner_writes_fresh_candles_to_shared_chart_cache(self):
        candles = {
            "symbol": "EURUSD",
            "interval": "5min",
            "candles": [{"time": "2026-12-31 12:00:00", "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15}],
            "provider": "Twelve Data",
        }

        with patch.object(live_market_worker, "_rpc", return_value=0), \
             patch.object(live_market_worker, "claim_provider_credits", return_value=1), \
             patch.object(live_market_worker, "_candles", return_value=candles), \
             patch.object(live_market_worker, "write_shared_cache") as write_cache, \
             patch.object(live_market_worker, "_evaluate", return_value=None):
            result = live_market_worker._process_one()

        self.assertTrue(result["scanned"])
        write_cache.assert_called_once_with("market_candles_EURUSD_5min", candles)


if __name__ == "__main__":
    unittest.main()
