import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from service_cache import SharedCacheError
from handlers.news_signal import normalize_key_zones, _ensure_saved_ai_zones, _continuous_zone_snapshot
from handlers.market_candles import INTERVALS


class NewsChartZoneTests(unittest.TestCase):
    def setUp(self):
        # A deterministic OHLC window with a bounded price range and positive ATR.
        self.rows = []
        for index in range(60):
            base = 100.0 + (0.25 if index % 2 else -0.25)
            self.rows.append({
                "open": base,
                "high": base + 0.5,
                "low": base - 0.5,
                "close": base + (0.1 if index % 2 else -0.1),
            })

    def test_keeps_only_observed_and_distinct_zones(self):
        zones = normalize_key_zones([
            {"kind": "SUPPORT", "lower": 99.3, "upper": 99.7,
             "label": "Intraday support", "reason": "Repeated lows"},
            {"kind": "DEMAND", "lower": 99.35, "upper": 99.65,
             "label": "Duplicate demand", "reason": "Same reaction area"},
            {"kind": "RESISTANCE", "lower": 100.2, "upper": 100.6,
             "label": "Intraday resistance", "reason": "Repeated highs"},
            {"kind": "SUPPLY", "lower": 80.0, "upper": 80.2,
             "label": "Unobserved", "reason": "Outside supplied candles"},
        ], self.rows)

        self.assertEqual(len(zones), 2)
        self.assertEqual(zones[0]["kind"], "SUPPORT")
        self.assertEqual(zones[1]["kind"], "RESISTANCE")

    def test_rejects_non_finite_invalid_and_overwide_zones(self):
        zones = normalize_key_zones([
            {"kind": "SUPPORT", "lower": float("nan"), "upper": 99.5},
            {"kind": "SUPPORT", "lower": 99.5, "upper": 99.4},
            {"kind": "RESISTANCE", "lower": 99.0, "upper": 102.0},
            {"kind": "UNKNOWN", "lower": 100.0, "upper": 100.2},
        ], self.rows)
        self.assertEqual(zones, [])

    def test_keeps_all_distinct_valid_zones_up_to_twelve(self):
        raw = [
            {"kind": kind, "lower": lower, "upper": upper,
             "label": kind + str(index), "reason": "Observed reaction"}
            for index, (kind, lower, upper) in enumerate([
                ("SUPPORT", 99.27, 99.30),
                ("RESISTANCE", 99.37, 99.40),
                ("DEMAND", 99.47, 99.50),
                ("SUPPLY", 99.57, 99.60),
                ("SUPPORT", 99.67, 99.70),
                ("RESISTANCE", 99.77, 99.80),
                ("DEMAND", 99.87, 99.90),
                ("SUPPLY", 99.97, 100.00),
                ("SUPPORT", 100.07, 100.10),
                ("RESISTANCE", 100.17, 100.20),
                ("DEMAND", 100.27, 100.30),
                ("SUPPLY", 100.37, 100.40),
                ("SUPPORT", 100.47, 100.50),
            ])
        ]
        zones = normalize_key_zones(raw, self.rows)
        self.assertEqual(len(zones), 12)
        self.assertEqual(zones[-1]["label"], "SUPPLY11")

    def test_backfill_adds_zones_without_changing_locked_trade_decision(self):
        original = {
            "id": "setup-1",
            "event_key": "event-1",
            "instrument": "EURUSD",
            "updated_at": "2026-11-29T12:00:00Z",
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "signal": "BUY",
            "entry": None,
            "stop_loss": None,
            "setup_payload": {
                "signal": "BUY",
                "current_price": "1.1000",
                "key_zones": [],
                "headline": "PRE-NEWS BUY BIAS",
            },
        }
        checked_stamp = "2026-11-30T09:00:00Z"

        def fake_db_request(method, path, payload=None, prefer=None):
            if "key_zones_checked_at" in payload["setup_payload"] and "key_zones" not in payload["setup_payload"]:
                return [dict(original, updated_at=checked_stamp, setup_payload=payload["setup_payload"])]
            return [dict(original, updated_at="2026-11-30T09:00:01Z", setup_payload=payload["setup_payload"])]

        zone = {"kind": "DEMAND", "lower": 1.0990, "upper": 1.1000, "label": "Demand"}
        with patch("handlers.news_signal._db_request", side_effect=fake_db_request), patch(
            "handlers.news_signal.ai_assess",
            return_value={"signal": "SELL", "entry": 1.0980, "key_zones": [zone]},
        ) as mocked_ai:
            result = _ensure_saved_ai_zones(
                "user-1", {"currency": "USD"}, "EURUSD", self.rows, original
            )

        self.assertEqual(result["setup_payload"]["key_zones"], [zone])
        self.assertEqual(result["setup_payload"]["key_zones_status"], "AVAILABLE")
        self.assertEqual(result["setup_payload"]["signal"], "BUY")
        self.assertEqual(result["setup_status"], "DIRECTIONAL_BIAS_ONLY")
        self.assertEqual(result["signal"], "BUY")
        self.assertIsNone(result["entry"])
        mocked_ai.assert_called_once()

    def test_zone_backfill_failure_is_reported_as_unavailable_not_no_zones(self):
        original = {
            "id": "setup-3",
            "event_key": "event-3",
            "instrument": "EURUSD",
            "updated_at": "2026-11-29T12:00:00Z",
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "signal": "BUY",
            "setup_payload": {"signal": "BUY", "key_zones": []},
        }
        def fake_db_request(method, path, payload=None, prefer=None):
            return [dict(original, updated_at=payload["updated_at"], setup_payload=payload["setup_payload"])]

        with patch("handlers.news_signal._db_request", side_effect=fake_db_request), patch(
            "handlers.news_signal.ai_assess", side_effect=RuntimeError("model unavailable")
        ):
            result = _ensure_saved_ai_zones(
                "user-1", {"currency": "USD"}, "EURUSD", self.rows, original
            )

        self.assertEqual(result["setup_payload"]["key_zones"], [])
        self.assertEqual(result["setup_payload"]["key_zones_status"], "UNAVAILABLE")
        self.assertEqual(result["signal"], "BUY")
    def test_saved_empty_zones_are_throttled_for_three_minutes(self):
        original = {
            "id": "setup-2",
            "event_key": "event-2",
            "instrument": "EURUSD",
            "updated_at": "2026-11-30T09:00:00Z",
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "setup_payload": {"key_zones": [], "key_zones_checked_at": "2099-01-01T00:00:00Z"},
        }
        with patch("handlers.news_signal.ai_assess") as mocked_ai:
            result = _ensure_saved_ai_zones(
                "user-1", {"currency": "USD"}, "EURUSD", self.rows, original
            )
        self.assertIs(result, original)
        mocked_ai.assert_not_called()


    def test_continuous_zone_analysis_uses_fresh_shared_cache(self):
        zone = {"kind": "SUPPLY", "lower": 100.2, "upper": 100.4, "label": "Supply"}
        cached = {
            "payload": {"key_zones": [zone], "key_zones_status": "AVAILABLE"},
            "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        with patch("handlers.news_signal.read_shared_cache", return_value=cached), patch(
            "handlers.news_signal.claim_shared_cache_refresh"
        ) as mocked_claim, patch(
            "handlers.news_signal.ai_assess"
        ) as mocked_ai:
            result = _continuous_zone_snapshot({"currency": "USD", "title": "CPI", "date": "Mon 30 Nov 2026", "time": "15:30"}, "EURUSD", self.rows)
        self.assertEqual(result["key_zones"], [zone])
        self.assertEqual(result["key_zones_status"], "AVAILABLE")
        mocked_claim.assert_not_called()
        mocked_ai.assert_not_called()

    def test_continuous_zone_analysis_generates_zone_only_and_caches_result(self):
        zone = {"kind": "DEMAND", "lower": 99.6, "upper": 99.8, "label": "Demand"}
        with patch("handlers.news_signal.read_shared_cache", side_effect=SharedCacheError("missing")), patch(
            "handlers.news_signal.claim_shared_cache_refresh", return_value=True
        ), patch(
            "handlers.news_signal.ai_assess", return_value={"signal": "WAIT", "key_zones": [zone]}
        ) as mocked_ai, patch(
            "handlers.news_signal.write_shared_cache"
        ) as mocked_write:
            result = _continuous_zone_snapshot({"currency": "USD", "title": "CPI", "date": "Mon 30 Nov 2026", "time": "15:30"}, "EURUSD", self.rows)
        self.assertEqual(result["key_zones"], [zone])
        self.assertEqual(result["key_zones_status"], "AVAILABLE")
        self.assertEqual(mocked_ai.call_args.args[2], "ZONE_ONLY")
        mocked_write.assert_called_once()

    def test_continuous_zone_analysis_reports_analyzing_when_another_refresh_holds_lock(self):
        with patch("handlers.news_signal.read_shared_cache", side_effect=SharedCacheError("missing")), patch(
            "handlers.news_signal.claim_shared_cache_refresh", return_value=False
        ), patch(
            "handlers.news_signal.ai_assess"
        ) as mocked_ai:
            result = _continuous_zone_snapshot({"currency": "USD", "title": "CPI", "date": "Mon 30 Nov 2026", "time": "15:30"}, "EURUSD", self.rows)
        self.assertEqual(result["key_zones_status"], "ANALYSING")
        mocked_ai.assert_not_called()

    def test_terminal_timeframes_include_m30_and_daily(self):
        self.assertEqual(INTERVALS.get("30min"), "30min")
        self.assertEqual(INTERVALS.get("1day"), "1day")


if __name__ == "__main__":
    unittest.main()
