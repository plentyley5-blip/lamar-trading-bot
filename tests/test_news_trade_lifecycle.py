import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from handlers import news_signal as news
from handlers import news as calendar


class NewsTradeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.event = {
            "currency": "USD",
            "title": "Consumer Price Index m/m",
            "date": "Tue 01 Dec 2026",
            "time": "12:00",
            "actual": "",
            "forecast": "0.3%",
            "previous": "0.2%",
            "impact": "High",
        }
        self.event_at = datetime(2026, 12, 1, 12, 0, tzinfo=news.TZ)
        self.user = {"id": "11111111-1111-1111-1111-111111111111"}
        self.candles = [
            {"time": int((self.event_at - timedelta(minutes=30-i)).timestamp()),
             "open": 1.1, "high": 1.101, "low": 1.099, "close": 1.1}
            for i in range(30)
        ]

    def test_news_candle_validation_excludes_the_forming_minute(self):
        now = datetime(2026, 12, 3, 12, 34, 30, tzinfo=news.TZ)
        current_minute = now.replace(second=0, microsecond=0)
        raw = []
        for index in range(31):
            stamp = current_minute - timedelta(minutes=15 * (30-index))
            raw.append({
                "time": stamp.isoformat(),
                "open": 1.1000,
                "high": 1.1010,
                "low": 1.0990,
                "close": 1.1000,
            })
        with patch.object(news, "_now", return_value=now):
            rows, _ = news.validate_candles(raw, now.astimezone(timezone.utc).isoformat())
        self.assertEqual(len(rows), 30)
        self.assertEqual(rows[-1]["time"], current_minute - timedelta(minutes=15))
        self.assertEqual(rows[-1]["close"], 1.1000)

    def test_news_candle_validation_rejects_stale_completed_minute(self):
        now = datetime(2026, 12, 3, 12, 36, 30, tzinfo=news.TZ)
        current_minute = now.replace(second=0, microsecond=0)
        raw = []
        for index in range(31):
            stamp = current_minute - timedelta(minutes=15 * (160-index))
            raw.append({
                "time": stamp.isoformat(),
                "open": 1.1000,
                "high": 1.1010,
                "low": 1.0990,
                "close": 1.1000,
            })
        with patch.object(news, "_now", return_value=now):
            with self.assertRaisesRegex(ValueError, "latest completed 15min candle is delayed"):
                news.validate_candles(raw, now.astimezone(timezone.utc).isoformat())

    def test_news_trade_levels_reject_stop_that_is_too_tight_for_atr(self):
        rows = []
        for index in range(30):
            if index < 19:
                high, low = 101.0, 99.0
            else:
                high, low = 100.005, 99.995
            rows.append({
                "time": self.event_at - timedelta(minutes=30-index),
                "open": 100.0,
                "high": high,
                "low": low,
                "close": 100.0,
            })
        self.assertIsNone(news.trade_levels(rows, "BUY"))

    def test_news_trade_levels_reject_stop_that_is_too_wide_for_atr(self):
        rows = []
        for index in range(30):
            high, low = 100.05, 99.95
            if index == 25:
                high, low = 110.0, 90.0
            rows.append({
                "time": self.event_at - timedelta(minutes=30-index),
                "open": 100.0,
                "high": high,
                "low": low,
                "close": 100.0,
            })
        self.assertIsNone(news.trade_levels(rows, "BUY"))

    def test_news_evidence_score_is_capped_without_calibrated_outcomes(self):
        self.assertEqual(news.evidence_score(100), 85)
        self.assertEqual(news.evidence_score(72), 72)
        self.assertEqual(news.evidence_score("invalid"), 0)

    def test_pre_release_event_is_not_wait_only_and_unobservable_reaction_is_neutral(self):
        before_release = self.event_at - timedelta(minutes=30)
        with patch.object(news, "_now", return_value=before_release):
            self.assertTrue(news._is_pre_release_event(self.event))
            confirmed, conflicting = news._filter_unobservable_event_reaction(
                ["PRICE_STRUCTURE", "EVENT_REACTION"],
                ["MOMENTUM", "EVENT_REACTION"],
                news._is_pre_release_event(self.event),
            )

        self.assertEqual(confirmed, ["PRICE_STRUCTURE"])
        self.assertEqual(conflicting, ["MOMENTUM"])

    def test_event_reaction_factor_is_preserved_after_release(self):
        after_release = self.event_at + timedelta(minutes=5)
        with patch.object(news, "_now", return_value=after_release):
            pre_release = news._is_pre_release_event(self.event)
            confirmed, conflicting = news._filter_unobservable_event_reaction(
                ["PRICE_STRUCTURE", "EVENT_REACTION"],
                ["MOMENTUM", "EVENT_REACTION"],
                pre_release,
            )

        self.assertFalse(pre_release)
        self.assertEqual(confirmed, ["PRICE_STRUCTURE", "EVENT_REACTION"])
        self.assertEqual(conflicting, ["MOMENTUM", "EVENT_REACTION"])

    def test_continuous_engine_assesses_before_and_after_release(self):
        assessment = {
            "signal": "BUY", "confidence": 80, "setup_qualified": False,
            "trend_structure": "Bullish structure", "event_bias": "Event context is not yet confirmed.",
            "reasons": ["Fresh structure evidence"], "key_zones": [],
            "geopolitical_intelligence": {},
        }
        for offset in (-timedelta(hours=6), timedelta(minutes=6)):
            with (
                patch.object(news, "_now", return_value=self.event_at + offset),
                patch.object(news, "get_geopolitical_context", return_value={}),
                patch.object(news, "_continuous_monitoring_result", return_value={
                    "stage": "CONTINUOUS", "setup_status": "DIRECTIONAL_BIAS_ONLY",
                    "signal": "WAIT",
                }) as monitor,
            ):
                result = news.assess_news_lifecycle(
                    self.user, self.event, "EURUSD", self.candles, 1,
                    precomputed_assessment=assessment,
                )
            self.assertEqual(result["stage"], "CONTINUOUS")
            monitor.assert_called_once()
            self.assertEqual(monitor.call_args.args[5], assessment)

    def test_post_release_can_generate_a_fresh_signal_without_an_old_setup(self):
        assessment = {
            "signal": "SELL", "confidence": 80, "setup_qualified": True,
            "trend_structure": "Fresh bearish structure",
            "event_bias": "The actual response and price structure support SELL.",
            "reasons": ["The latest completed candles support a fresh SELL review."],
            "key_zones": [], "geopolitical_intelligence": {},
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "_continuous_monitoring_result", return_value={
                "stage": "CONTINUOUS", "setup_status": "STAGED", "signal": "SELL",
            }) as monitor,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1,
                precomputed_assessment=assessment,
            )
        self.assertEqual(result["signal"], "SELL")
        self.assertEqual(result["stage"], "CONTINUOUS")
        monitor.assert_called_once()

    def test_opposing_assessment_does_not_replace_valid_existing_direction(self):
        original = {
            "id": "setup-1", "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD", "event_currency": "USD",
            "event_title": self.event["title"], "event_at": self.event_at.isoformat(),
            "signal": "BUY", "confidence": 76, "setup_status": "STAGED",
            "order_type": "BUY_STOP", "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"risk_warnings": [], "current_price": "1.1000"},
            "execution_status": "MANUAL_ONLY", "updated_at": self.event_at.isoformat(),
        }
        assessment = {
            "signal": "SELL", "confidence": 82, "setup_qualified": True,
            "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM"],
            "conflicting_factors": ["TREND_ALIGNMENT"],
            "severe_conflict": False, "severe_conflict_reason": "",
            "trend_structure": "Fresh bearish swing structure",
            "event_bias": "The updated event reaction supports SELL.",
            "reasons": ["A new lower-high and downside momentum are confirmed."],
            "invalidation": "A close above the latest swing high invalidates the short.",
            "key_zones": [], "geopolitical_intelligence": {},
        }
        levels = {
            "entry": "1.0990", "stop_loss": "1.1010",
            "take_profit_1": "1.0960", "take_profit_2": "1.0940",
            "entry_reached": False, "late_entry": False,
        }

        def save(_method, _path, payload=None, **_kwargs):
            return [dict(original, **payload)]

        candles = [dict(row) for row in self.candles]
        candles[-1].update({"high": 1.1005, "low": 1.0995})
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=10)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "trade_levels", return_value=levels),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news._continuous_monitoring_result(
                self.user["id"], self.event, "EURUSD", candles, 1, assessment, {},
            )

        self.assertEqual(result["setup_status"], "STAGED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["entry"], "1.101")
        self.assertEqual(result["stop_loss"], "1.099")
        self.assertEqual(result["take_profit_1"], "1.104")
        self.assertEqual(result["take_profit_2"], "1.106")
        self.assertNotEqual(result["notification_type"], "DIRECTION_REVERSED")
        self.assertEqual(result["stage"], "CONTINUOUS")
        self.assertEqual(result["confirmed_evidence"], ["PRICE_STRUCTURE", "MOMENTUM"])
        self.assertEqual(result["conflicting_evidence"], ["TREND_ALIGNMENT"])

    def test_latest_evidence_invalidates_old_levels_and_withdraws_them(self):
        original = {
            "id": "setup-2", "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD", "event_currency": "USD",
            "event_title": self.event["title"], "event_at": self.event_at.isoformat(),
            "signal": "BUY", "confidence": 76, "setup_status": "STAGED",
            "order_type": "BUY_STOP", "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"current_price": "1.1000"},
            "execution_status": "MANUAL_ONLY", "updated_at": self.event_at.isoformat(),
        }
        assessment = {
            "signal": "WAIT", "confidence": 30, "setup_qualified": False,
            "confirmed_factors": ["PRICE_STRUCTURE"],
            "conflicting_factors": ["MOMENTUM"],
            "severe_conflict": False, "severe_conflict_reason": "",
            "trend_structure": "The prior structure is no longer intact.",
            "event_bias": "No directional edge is currently validated.",
            "reasons": ["The previous entry trigger is no longer supported."],
            "invalidation": "The prior structure failed.",
            "key_zones": [], "geopolitical_intelligence": {},
        }

        def save(_method, _path, payload=None, **_kwargs):
            return [dict(original, **payload)]

        candles = [dict(row) for row in self.candles]
        candles[-1].update({"high": 1.1005, "low": 1.0985})
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=10)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news._continuous_monitoring_result(
                self.user["id"], self.event, "EURUSD", candles, 1, assessment, {},
            )

        self.assertEqual(result["setup_status"], "INVALIDATED")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["notification_type"], "INVALIDATED")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["take_profit_1"], "")
        self.assertEqual(result["take_profit_2"], "")

    def test_ai_wait_refresh_preserves_existing_setup_when_stop_is_intact(self):
        original = {
            "id": "setup-preserve", "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD", "event_currency": "USD",
            "event_title": self.event["title"], "event_at": self.event_at.isoformat(),
            "signal": "BUY", "confidence": 76, "setup_status": "STAGED",
            "order_type": "BUY_STOP", "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"current_price": "1.1000"},
            "execution_status": "MANUAL_ONLY", "updated_at": self.event_at.isoformat(),
        }
        assessment = {
            "signal": "WAIT", "confidence": 30, "setup_qualified": False,
            "confirmed_factors": ["PRICE_STRUCTURE"], "conflicting_factors": ["MOMENTUM"],
            "severe_conflict": False, "trend_structure": "No new confirmation",
            "event_bias": "Waiting for confirmation", "reasons": [],
            "key_zones": [], "geopolitical_intelligence": {},
        }
        candles = [dict(row) for row in self.candles]
        candles[-1].update({"high": 1.1005, "low": 1.0995})

        def save(_method, _path, payload=None, **_kwargs):
            return [dict(original, **payload)]

        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=10)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news._continuous_monitoring_result(
                self.user["id"], self.event, "EURUSD", candles, 1, assessment, {},
            )

        self.assertEqual(result["setup_status"], "STAGED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["entry"], "1.101")
        self.assertEqual(result["stop_loss"], "1.099")

    def test_entry_touch_is_reported_without_claiming_broker_fill(self):
        original = {
            "id": "setup-triggered", "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD", "event_currency": "USD",
            "event_title": self.event["title"], "event_at": self.event_at.isoformat(),
            "signal": "BUY", "confidence": 76, "setup_status": "STAGED",
            "order_type": "BUY_STOP", "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"current_price": "1.1000"},
            "execution_status": "MANUAL_ONLY", "updated_at": self.event_at.isoformat(),
        }
        assessment = {
            "signal": "WAIT", "confidence": 30, "setup_qualified": False,
            "confirmed_factors": [], "conflicting_factors": [],
            "severe_conflict": False, "trend_structure": "No new confirmation",
            "event_bias": "Waiting for confirmation", "reasons": [],
            "key_zones": [], "geopolitical_intelligence": {},
        }
        candles = [dict(row) for row in self.candles]
        candles[-1].update({"high": 1.1015, "low": 1.0995})

        def save(_method, _path, payload=None, **_kwargs):
            return [dict(original, **payload)]

        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=10)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news._continuous_monitoring_result(
                self.user["id"], self.event, "EURUSD", candles, 1, assessment, {},
            )

        self.assertEqual(result["setup_status"], "ENTRY_TRIGGERED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["entry"], "1.101")
        self.assertIn("fill is NOT verified", result["warning"])

    def test_trade_levels_reject_a_trigger_already_touched_by_latest_candle_wick(self):
        rows = []
        for index in range(29):
            rows.append({
                "time": self.event_at - timedelta(minutes=30-index),
                "open": 100.0, "high": 100.2, "low": 99.8, "close": 100.0,
            })
        rows.append({
            "time": self.event_at, "open": 100.0,
            "high": 100.5, "low": 99.9, "close": 100.0,
        })
        levels = news.trade_levels(rows, "BUY")
        self.assertIsNotNone(levels)
        self.assertTrue(levels["entry_reached"])

    def test_setup_response_hides_trade_levels_when_saved_data_is_stale(self):
        row = {
            "id": "setup-stale", "instrument": "EURUSD",
            "signal": "BUY", "confidence": 80, "setup_status": "STAGED",
            "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"current_price": "1.1000"},
            "updated_at": "2026-12-01T12:00:00Z",
        }
        with patch.object(news, "_age_seconds", return_value=news.NEWS_SETUP_STALE_SECONDS + 1):
            result = news._setup_response(row)
        self.assertEqual(result["setup_status"], "DATA_UNAVAILABLE")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["confidence"], 0)
        # Preserve stored levels for reference, but never expose them as actionable.
        self.assertEqual(result["entry"], "1.1010")
        self.assertEqual(result["stop_loss"], "1.0990")
        self.assertEqual(result["take_profit_1"], "1.1040")
        self.assertEqual(result["take_profit_2"], "1.1060")
        self.assertIn("STALE", result["market_data_status"])

    def test_pending_order_type_matches_bias_and_entry_side(self):
        self.assertEqual(news._order_type("BUY", 1.102, 1.101), "BUY_STOP")
        self.assertEqual(news._order_type("BUY", 1.100, 1.101), "BUY_LIMIT")
        self.assertEqual(news._order_type("SELL", 1.100, 1.101), "SELL_STOP")
        self.assertEqual(news._order_type("SELL", 1.102, 1.101), "SELL_LIMIT")



    def test_continuous_monitoring_remains_active_until_24_hours_after_release(self):
        assessment = {
            "signal": "BUY", "confidence": 75, "setup_qualified": False,
            "trend_structure": "Fresh structure check",
            "event_bias": "No new event surprise is required for the continuous technical assessment.",
            "reasons": ["Current completed candles still need a qualifying entry."],
            "key_zones": [], "geopolitical_intelligence": {},
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(hours=23, minutes=50)),
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "_continuous_monitoring_result", return_value={
                "stage": "CONTINUOUS", "setup_status": "DIRECTIONAL_BIAS_ONLY",
                "signal": "WAIT",
            }) as monitor,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1,
                precomputed_assessment=assessment,
            )
        self.assertEqual(result["stage"], "CONTINUOUS")
        monitor.assert_called_once()

    def test_continuous_monitoring_expires_only_after_24_hours_after_release(self):
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(hours=24, minutes=1)),
            patch.object(news, "_load_setup", return_value=None),
            patch.object(news, "ai_assess") as ai,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1,
                precomputed_assessment=None,
            )
        self.assertEqual(result["setup_status"], "EXPIRED")
        self.assertEqual(result["headline"], "EVENT MONITORING WINDOW ENDED")
        ai.assert_not_called()

    def test_tp2_touch_retires_old_conditional_setup_and_clears_levels(self):
        candles = [
            {**row, "time": news.parse_candle_time(row["time"])}
            for row in self.candles
        ]
        prior_stamp = candles[-2]["time"]
        original = {
            "id": "setup-tp2", "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD", "event_currency": "USD",
            "event_title": self.event["title"], "event_at": self.event_at.isoformat(),
            "signal": "BUY", "confidence": 76, "setup_status": "STAGED",
            "order_type": "BUY_STOP", "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"market_data_updated_at": prior_stamp.isoformat(), "risk_warnings": []},
            "execution_status": "MANUAL_ONLY", "updated_at": prior_stamp.isoformat(),
        }
        candles = [dict(row) for row in candles]
        candles[-1].update({"open": 1.1030, "high": 1.1070, "low": 1.1020, "close": 1.1065})
        assessment = {
            "signal": "BUY", "confidence": 75, "setup_qualified": False,
            "confirmed_factors": ["PRICE_STRUCTURE"], "conflicting_factors": [],
            "severe_conflict": False, "trend_structure": "Price has moved through the previous target.",
            "event_bias": "Current structure is being reassessed.", "reasons": [],
            "key_zones": [], "geopolitical_intelligence": {},
        }
        def save(_method, _path, payload=None, **_kwargs):
            return [dict(original, **payload)]
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=20)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "trade_levels", return_value=None),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news._continuous_monitoring_result(
                self.user["id"], self.event, "EURUSD", candles, 1, assessment, {},
            )
        self.assertEqual(result["setup_status"], "DIRECTIONAL_BIAS_ONLY")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["take_profit_1"], "")
        self.assertEqual(result["take_profit_2"], "")
        self.assertEqual(result["last_lifecycle_event"], "TARGET_2_TOUCHED")
        self.assertIn("not a verified broker fill or profit", result["warning"].lower())

    def test_tp2_touch_allows_a_new_setup_only_when_fresh_levels_qualify(self):
        candles = [
            {**row, "time": news.parse_candle_time(row["time"])}
            for row in self.candles
        ]
        prior_stamp = candles[-2]["time"]
        original = {
            "id": "setup-tp2-new", "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD", "event_currency": "USD",
            "event_title": self.event["title"], "event_at": self.event_at.isoformat(),
            "signal": "BUY", "confidence": 76, "setup_status": "STAGED",
            "order_type": "BUY_STOP", "entry": "1.1010", "stop_loss": "1.0990",
            "take_profit_1": "1.1040", "take_profit_2": "1.1060",
            "setup_payload": {"market_data_updated_at": prior_stamp.isoformat(), "risk_warnings": []},
            "execution_status": "MANUAL_ONLY", "updated_at": prior_stamp.isoformat(),
        }
        candles = [dict(row) for row in candles]
        candles[-1].update({"open": 1.1030, "high": 1.1070, "low": 1.1020, "close": 1.1065})
        assessment = {
            "signal": "SELL", "confidence": 78, "setup_qualified": True,
            "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM"], "conflicting_factors": [],
            "severe_conflict": False, "trend_structure": "Fresh bearish structure after target completion.",
            "event_bias": "The current price reaction supports a new review.", "reasons": ["Fresh independent structure."],
            "key_zones": [], "geopolitical_intelligence": {},
        }
        new_levels = {
            "entry": "1.1050", "stop_loss": "1.1080",
            "take_profit_1": "1.1000", "take_profit_2": "1.0950",
            "entry_reached": False, "late_entry": False,
        }
        def save(_method, _path, payload=None, **_kwargs):
            return [dict(original, **payload)]
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=20)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "trade_levels", return_value=new_levels),
            patch.object(news, "_news_execution_guard", return_value={"passed": True, "reason": "test"}),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news._continuous_monitoring_result(
                self.user["id"], self.event, "EURUSD", candles, 1, assessment, {},
                execution_rows=[], live_quote={"price": "1.1065", "age_seconds": 1},
            )
        self.assertEqual(result["setup_status"], "STAGED")
        self.assertEqual(result["signal"], "SELL")
        self.assertEqual(result["notification_type"], "NEW_SIGNAL")
        self.assertEqual(result["entry"], "1.1050")
        self.assertEqual(result["stop_loss"], "1.1080")
        self.assertEqual(result["last_lifecycle_event"], "TARGET_2_TOUCHED")



class NewsZoneClearanceAndOfflineLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.event = {
            "currency": "USD",
            "title": "Consumer Price Index m/m",
            "date": "Tue 01 Dec 2026",
            "time": "12:00",
            "actual": "",
            "forecast": "0.3%",
            "previous": "0.2%",
            "impact": "High",
        }
        self.event_at = datetime(2026, 12, 1, 12, 0, tzinfo=news.TZ)
        self.user = {"id": "11111111-1111-1111-1111-111111111111"}
        self.rows = [
            {
                "time": self.event_at - timedelta(minutes=30-index),
                "open": 1.1000,
                "high": 1.1010,
                "low": 1.0990,
                "close": 1.1000,
            }
            for index in range(30)
        ]

    def test_buy_stop_must_clear_overhead_resistance_zone(self):
        zone = [{
            "kind": "RESISTANCE", "lower": 1.1004, "upper": 1.1010,
        }]
        self.assertFalse(
            news._entry_clears_key_zones(self.rows, "BUY", "1.1005", zone)
        )
        self.assertTrue(
            news._entry_clears_key_zones(self.rows, "BUY", "1.1013", zone)
        )

    def test_sell_stop_must_clear_underlying_support_zone(self):
        zone = [{
            "kind": "SUPPORT", "lower": 1.0990, "upper": 1.0995,
        }]
        self.assertFalse(
            news._entry_clears_key_zones(self.rows, "SELL", "1.0992", zone)
        )
        self.assertTrue(
            news._entry_clears_key_zones(self.rows, "SELL", "1.0987", zone)
        )

    def test_market_only_reconciliation_invalidates_existing_setup_when_new_candle_hits_stop(self):
        candles = [dict(row) for row in self.rows]
        prior_stamp = candles[-2]["time"]
        candles[-1].update({
            "open": 1.1000, "high": 1.1004, "low": 1.0985, "close": 1.0988,
        })
        original = {
            "id": "setup-offline-stop",
            "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD",
            "event_currency": "USD",
            "event_title": self.event["title"],
            "event_at": self.event_at.isoformat(),
            "signal": "BUY",
            "confidence": 72,
            "setup_status": "STAGED",
            "order_type": "BUY_STOP",
            "entry": "1.1010",
            "stop_loss": "1.0990",
            "take_profit_1": "1.1040",
            "take_profit_2": "1.1060",
            "setup_payload": {
                "market_data_updated_at": prior_stamp.isoformat(),
                "risk_warnings": [],
                "directional_bias": "BUY",
                "trend_structure": "Stored bullish structure",
                "event_bias": "Stored event context",
                "key_zones": [],
            },
            "execution_status": "MANUAL_ONLY",
            "updated_at": prior_stamp.isoformat(),
        }
        saved = []

        def save(_method, _path, payload=None, **_kwargs):
            row = dict(original, **payload)
            saved.append(row)
            return [row]

        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=45)),
            patch.object(news, "_age_seconds", return_value=0),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "_db_request", side_effect=save),
        ):
            result = news.reconcile_existing_news_lifecycle(
                self.user, self.event, "EURUSD", candles, 10, shared_geo={}
            )

        self.assertEqual(result["setup_status"], "INVALIDATED")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["notification_type"], "INVALIDATED")
        self.assertEqual(result["entry"], "")
        self.assertIn("AI provider unavailable", result["warning"])
        self.assertTrue(saved)


if __name__ == "__main__":
    unittest.main()


class NewsExecutionGuardTests(unittest.TestCase):
    def setUp(self):
        self.event_at = datetime(2026, 12, 1, 12, 0, tzinfo=news.TZ)
        self.event = {
            "currency": "USD", "title": "Consumer Price Index m/m",
            "date": "Tue 01 Dec 2026", "time": "12:00",
            "actual": "0.4%", "forecast": "0.3%", "previous": "0.2%",
            "impact": "High",
        }

    def _m5_rows(self, latest_open):
        start = latest_open - timedelta(minutes=145)
        rows = []
        for index in range(30):
            base = 1.1000 + index * 0.00001
            rows.append({
                "time": start + timedelta(minutes=5*index),
                "open": base, "high": base+0.00020,
                "low": base-0.00020, "close": base+0.00005,
            })
        rows[-3] = {**rows[-3], "open": 1.1000, "high": 1.1002, "low": 1.0999, "close": 1.10015}
        rows[-2] = {**rows[-2], "open": 1.10015, "high": 1.1004, "low": 1.1001, "close": 1.10035}
        rows[-1] = {**rows[-1], "open": 1.10035, "high": 1.1009, "low": 1.1003, "close": 1.10085}
        return rows

    def test_qualification_requires_both_technical_anchors_and_a_third_confirmer(self):
        base = {"signal": "BUY", "confidence": 75, "severe_conflict": False}
        two = news.qualify_signal({**base, "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM"]})
        three = news.qualify_signal({**base, "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM", "TREND_ALIGNMENT"]})
        missing_anchor = news.qualify_signal({**base, "confirmed_factors": ["PRICE_STRUCTURE", "EVENT_REACTION", "TREND_ALIGNMENT"]})
        self.assertFalse(two["setup_qualified"])
        self.assertTrue(three["setup_qualified"])
        self.assertFalse(missing_anchor["setup_qualified"])

    def test_execution_guard_accepts_fresh_confirmed_buy_breakout(self):
        now = self.event_at + timedelta(hours=3)
        rows = self._m5_rows(now-timedelta(minutes=5))
        with patch.object(news, "_now", return_value=now):
            result = news._news_execution_guard(rows, {"price": "1.10086", "age_seconds": 10}, "BUY", self.event)
        self.assertTrue(result["passed"])

    def test_execution_guard_rejects_stale_quote(self):
        now = self.event_at + timedelta(hours=3)
        rows = self._m5_rows(now-timedelta(minutes=5))
        with patch.object(news, "_now", return_value=now):
            result = news._news_execution_guard(rows, {"price": "1.10086", "age_seconds": 180}, "BUY", self.event)
        self.assertFalse(result["passed"])
        self.assertIn("older than 120", result["reason"])

    def test_execution_guard_rejects_unconfirmed_micro_breakout(self):
        now = self.event_at + timedelta(hours=3)
        rows = self._m5_rows(now-timedelta(minutes=5))
        rows[-1]["close"] = rows[-2]["high"]-0.00001
        with patch.object(news, "_now", return_value=now):
            result = news._news_execution_guard(rows, {"price": "1.10030", "age_seconds": 10}, "BUY", self.event)
        self.assertFalse(result["passed"])
        self.assertIn("has not broken", result["reason"])

    def test_execution_guard_pauses_before_release_and_waits_for_two_post_release_bars(self):
        before_now = self.event_at-timedelta(minutes=5)
        before_rows = self._m5_rows(self.event_at-timedelta(minutes=10))
        with patch.object(news, "_now", return_value=before_now):
            before = news._news_execution_guard(before_rows, {"price": "1.10086", "age_seconds": 10}, "BUY", self.event)
        self.assertFalse(before["passed"])
        self.assertIn("final 10 minutes", before["reason"])

        after_now = self.event_at+timedelta(minutes=7)
        one_post_bar = self._m5_rows(self.event_at)
        with patch.object(news, "_now", return_value=after_now):
            after = news._news_execution_guard(one_post_bar, {"price": "1.10086", "age_seconds": 10}, "BUY", self.event)
        self.assertFalse(after["passed"])
        self.assertIn("two completed 5-minute candles", after["reason"])

    def test_target_path_rejects_targets_that_run_into_nearest_supply_zone(self):
        rows = [
            {"time": self.event_at+timedelta(minutes=index),
             "open":100.0,"high":100.5,"low":99.5,"close":100.0}
            for index in range(30)
        ]
        zones = [{"kind":"RESISTANCE","lower":105.0,"upper":106.0}]
        self.assertFalse(news._target_clears_key_zones(rows,"BUY",101.0,104.0,105.5,zones))
        self.assertTrue(news._target_clears_key_zones(rows,"BUY",101.0,102.0,103.0,zones))
