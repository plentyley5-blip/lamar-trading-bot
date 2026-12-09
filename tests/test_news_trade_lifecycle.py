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

    def test_pre_news_builder_holds_a_valid_plan_until_post_news_confirmation(self):
        levels = {
            "entry": "1.1010",
            "stop_loss": "1.0990",
            "take_profit_1": "1.1040",
            "take_profit_2": "1.1060",
            "order_type": "BUY_LIMIT",
            "entry_reached": False,
            "late_entry": False,
            "current_price": "1.1000",
        }
        outlook = {
            "signal": "BUY",
            "confidence": 99,
            "setup_qualified": True,
            "trend_structure": "Bullish structure",
            "event_bias": "Directional bias — BUY",
            "reasons": ["Structure supports the bias."],
            "invalidation": "Close below 1.0990",
            "key_zones": [],
            "geopolitical_intelligence": {},
        }
        claim = {"id": "claim-1", "generation_token": "token-1"}
        saved = {}

        def save(_claim, values):
            saved.update(values)
            return {
                "id": "setup-1",
                "signal": values["signal"],
                "confidence": values["confidence"],
                "setup_status": values["setup_status"],
                "order_type": values["order_type"],
                "entry": values["entry"],
                "stop_loss": values["stop_loss"],
                "take_profit_1": values["take_profit_1"],
                "take_profit_2": values["take_profit_2"],
                "setup_payload": values["setup_payload"],
                "execution_status": values["execution_status"],
                "expires_at": values["expires_at"],
            }

        with (
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "ai_assess", return_value=outlook),
            patch.object(news, "trade_limit_levels", return_value=levels),
            patch.object(news, "_complete_setup", side_effect=save),
        ):
            result = news._build_pre_news_setup(
                self.user["id"], self.event, "EURUSD", self.candles,
                self.event_at, claim,
            )

        self.assertEqual(result["setup_status"], "STAGED")
        self.assertEqual(result["execution_status"], "MANUAL_ONLY")
        self.assertIn("not a guaranteed fill", result["warning"])
        self.assertIn("Cancel if price reaches entry", result["warning"])
        self.assertEqual(result["confidence"], 85)

    def test_pre_news_builder_does_not_stage_late_or_already_touched_entries(self):
        for levels in (
            {"entry": "1.1010", "stop_loss": "1.0990", "take_profit_1": "1.1040",
             "take_profit_2": "1.1060", "entry_reached": True, "late_entry": False},
            {"entry": "1.1010", "stop_loss": "1.0990", "take_profit_1": "1.1040",
             "take_profit_2": "1.1060", "entry_reached": False, "late_entry": True},
        ):
            outlook = {
                "signal": "BUY", "confidence": 80, "setup_qualified": True,
                "trend_structure": "Bullish structure", "event_bias": "Directional bias — BUY",
                "reasons": [], "invalidation": "Close below support",
                "key_zones": [], "geopolitical_intelligence": {},
            }
            saved = {}
            def save(_claim, values):
                saved.update(values)
                return {
                    "id": "setup-2", "signal": values["signal"], "confidence": values["confidence"],
                    "setup_status": values["setup_status"], "order_type": values["order_type"],
                    "setup_payload": values["setup_payload"], "execution_status": values["execution_status"],
                    "expires_at": values["expires_at"],
                }
            with (
                patch.object(news, "get_geopolitical_context", return_value={}),
                patch.object(news, "ai_assess", return_value=outlook),
                patch.object(news, "trade_limit_levels", return_value=levels),
                patch.object(news, "_complete_setup", side_effect=save),
            ):
                result = news._build_pre_news_setup(
                    self.user["id"], self.event, "EURUSD", self.candles,
                    self.event_at, {"id": "claim-2", "generation_token": "token-2"},
                )
            self.assertEqual(result["setup_status"], "DIRECTIONAL_BIAS_ONLY")
            self.assertEqual(result["order_type"], "NONE")
            self.assertFalse(result["entry"])
            self.assertEqual(result["execution_status"], "NOT_QUEUED")

    def test_post_news_wick_touch_invalidates_entry_even_when_close_retraces(self):
        trigger = 1.1010
        post_event = [{
            "time": int((self.event_at + timedelta(minutes=1)).timestamp()),
            "open": 1.1000,
            "high": 1.1015,
            "low": 1.0998,
            "close": 1.1002,
        }]
        self.assertTrue(news._entry_was_touched_since(
            "BUY_STOP", trigger, post_event, self.event_at
        ))

    def test_t_minus_six_inside_final_hour_builds_selected_setup(self):
        claim = {"id": "22222222-2222-2222-2222-222222222222",
                 "user_id": self.user["id"], "event_key": news._event_key(self.event, self.event_at),
                 "instrument": "EURUSD", "generation_token": "generation-token"}
        with (
            patch.object(news, "_now", return_value=self.event_at - timedelta(minutes=6)),
            patch.object(news, "_load_setup", return_value=None),
            patch.object(news, "_begin_setup", return_value=(claim, True)) as begin,
            patch.object(news, "_build_pre_news_setup", return_value={
                "stage": "PRE_NEWS", "setup_status": "STAGED", "signal": "BUY"
            }) as build,
        ):
            result = news.assess_news_lifecycle(self.user, self.event, "EURUSD", self.candles, 1)
        self.assertEqual(result["setup_status"], "STAGED")
        begin.assert_called_once()
        build.assert_called_once()

    def test_t_minus_five_claims_and_builds_one_pre_news_setup(self):
        claim = {
            "id": "22222222-2222-2222-2222-222222222222",
            "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD",
            "generation_token": "generation-token",
        }
        with (
            patch.object(news, "_now", return_value=self.event_at - timedelta(minutes=5)),
            patch.object(news, "_load_setup", return_value=None),
            patch.object(news, "_begin_setup", return_value=(claim, True)) as begin,
            patch.object(news, "_build_pre_news_setup", return_value={
                "stage": "PRE_NEWS", "setup_status": "STAGED", "signal": "BUY"
            }) as build,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "STAGED")
        begin.assert_called_once()
        build.assert_called_once()

    def test_post_news_without_original_setup_never_creates_replacement(self):
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "_load_setup", return_value=None),
            patch.object(news, "ai_assess") as ai,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "PRE_NEWS_SETUP_MISSED")
        ai.assert_not_called()

    def test_post_news_waits_for_actual_and_keeps_original_setup(self):
        original = {
            "id": "33333333-3333-3333-3333-333333333333",
            "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD",
            "signal": "BUY",
            "confidence": 78,
            "setup_status": "STAGED",
            "order_type": "BUY_STOP",
            "entry": 1.101,
            "stop_loss": 1.099,
            "take_profit_1": 1.103,
            "take_profit_2": 1.105,
            "setup_payload": {"headline": "PRE-NEWS BUY PENDING ORDER"},
            "confirmation_status": None,
            "execution_status": "MANUAL_ONLY",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "_load_setup", return_value=original),
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "STAGED")
        self.assertEqual(result["post_news_validation"]["status"], "WAITING_FOR_INITIAL_REACTION")

    def test_post_news_confirmation_confirms_original_setup_without_broker_execution_or_repricing(self):
        event = dict(self.event, actual="0.4%")
        original = {
            "id": "44444444-4444-4444-4444-444444444444",
            "user_id": self.user["id"],
            "event_key": news._event_key(event, self.event_at),
            "instrument": "EURUSD",
            "event_currency": "USD",
            "event_title": event["title"],
            "signal": "BUY",
            "confidence": 81,
            "setup_status": "STAGED",
            "confirmation_status": None,
            "order_type": "BUY_STOP",
            "entry": 1.1010,
            "stop_loss": 1.0990,
            "take_profit_1": 1.1030,
            "take_profit_2": 1.1050,
            "setup_payload": {"headline": "PRE-NEWS BUY PENDING ORDER"},
            "execution_status": "HELD_FOR_POST_NEWS_CONFIRMATION",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
            "generation_token": "original-token",
        }
        assessment = {
            "signal": "BUY",
            "confidence": 86,
            "setup_qualified": True,
            "confirmed_factors": ["EVENT_REACTION", "PRICE_STRUCTURE"],
            "conflicting_factors": [],
            "severe_conflict": False,
            "reasons": ["Actual data beat forecast.", "Price held above the release breakout."],
        }
        saved_state = dict(original)

        def fake_db_request(method, path, payload=None, **kwargs):
            if payload:
                saved_state.update(payload)
            return [dict(saved_state, setup_status="CONFIRMED", confirmation_status="CONFIRMED")]

        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "ai_assess", return_value=assessment) as ai,
            patch.object(news, "trade_levels") as reprice,
            patch.object(news, "_db_request", side_effect=fake_db_request),
        ):
            result = news._validate_post_news(
                self.user["id"], event, "EURUSD", self.candles,
                self.event_at, original
            )
        self.assertEqual(result["setup_status"], "CONFIRMED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["entry"], "1.101")
        self.assertEqual(result["stop_loss"], "1.099")
        self.assertEqual(result["take_profit_1"], "1.103")
        self.assertEqual(result["take_profit_2"], "1.105")
        self.assertEqual(result["post_news_validation"]["execution_status"], "MANUAL_ONLY")
        self.assertTrue(result["post_news_validation"]["manual_execution_only"])
        ai.assert_called_once()
        reprice.assert_not_called()

    def test_opposite_post_news_direction_invalidates_without_reverse_order(self):
        event = dict(self.event, actual="0.1%")
        original = {
            "id": "55555555-5555-5555-5555-555555555555",
            "user_id": self.user["id"],
            "event_key": news._event_key(event, self.event_at),
            "instrument": "EURUSD",
            "signal": "BUY",
            "confidence": 78,
            "setup_status": "STAGED",
            "confirmation_status": None,
            "order_type": "BUY_STOP",
            "entry": 1.1010,
            "stop_loss": 1.0990,
            "take_profit_1": 1.1030,
            "take_profit_2": 1.1050,
            "setup_payload": {"headline": "PRE-NEWS BUY PENDING ORDER"},
            "execution_status": "HELD_FOR_POST_NEWS_CONFIRMATION",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
        }
        assessment = {
            "signal": "SELL",
            "confidence": 90,
            "setup_qualified": True,
            "confirmed_factors": ["EVENT_REACTION", "PRICE_STRUCTURE"],
            "conflicting_factors": ["PRE_NEWS_BIAS"],
            "severe_conflict": True,
            "reasons": ["Actual data and the price reaction contradicted the pre-news BUY."],
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "ai_assess", return_value=assessment),
            patch.object(news, "_db_request", return_value=[dict(original, setup_status="INVALIDATED", confirmation_status="INVALIDATED")]),
        ):
            result = news._validate_post_news(
                self.user["id"], event, "EURUSD", self.candles,
                self.event_at, original
            )
        self.assertEqual(result["setup_status"], "INVALIDATED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["entry"], "1.101")

    def test_pending_order_type_matches_bias_and_entry_side(self):
        self.assertEqual(news._order_type("BUY", 1.102, 1.101), "BUY_STOP")
        self.assertEqual(news._order_type("BUY", 1.100, 1.101), "BUY_LIMIT")
        self.assertEqual(news._order_type("SELL", 1.100, 1.101), "SELL_STOP")
        self.assertEqual(news._order_type("SELL", 1.102, 1.101), "SELL_LIMIT")


if __name__ == "__main__":
    unittest.main()
