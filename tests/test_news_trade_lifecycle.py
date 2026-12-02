import unittest
from datetime import datetime, timedelta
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

    def test_t_minus_six_returns_countdown_and_separate_zone_review(self):
        with (
            patch.object(news, "_now", return_value=self.event_at - timedelta(minutes=6)),
            patch.object(news, "_load_setup", return_value=None),
            patch.object(news, "_pre_news_zone_snapshot", return_value={
                "key_zones": [{"kind": "DEMAND", "lower": 1.099, "upper": 1.100, "label": "Demand"}],
                "key_zones_status": "AVAILABLE",
            }),
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "WAITING_FOR_T_MINUS_5")
        self.assertEqual(result["signal"], "UPCOMING")
        self.assertEqual(result["key_zones_status"], "AVAILABLE")
        self.assertEqual(result["key_zones"][0]["kind"], "DEMAND")
        self.assertIn("before T-5", result["warning"])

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
                "stage": "PRE_NEWS", "setup_status": "DIRECTIONAL_BIAS_ONLY", "signal": "BUY"
            }) as build,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "DIRECTIONAL_BIAS_ONLY")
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
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "order_type": "NONE",
            "entry": None,
            "stop_loss": None,
            "take_profit_1": None,
            "take_profit_2": None,
            "setup_payload": {"headline": "PRE-NEWS BUY OUTLOOK ONLY"},
            "confirmation_status": None,
            "execution_status": "NOT_QUEUED",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "_ensure_saved_ai_zones", side_effect=lambda user, event, symbol, rows, row: row),
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "DIRECTIONAL_BIAS_ONLY")
        self.assertEqual(result["post_news_validation"]["status"], "WAITING_FOR_ACTUAL_DATA")

    def test_post_news_confirmation_creates_fresh_levels_from_current_m5_structure(self):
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
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "confirmation_status": None,
            "order_type": "NONE",
            "entry": None,
            "stop_loss": None,
            "take_profit_1": None,
            "take_profit_2": None,
            "setup_payload": {"headline": "PRE-NEWS BUY OUTLOOK ONLY"},
            "execution_status": "NOT_QUEUED",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
            "generation_token": "original-token",
        }
        assessment = {
            "signal": "BUY",
            "confidence": 86,
            "setup_qualified": True,
            "confirmed_factors": ["EVENT_REACTION", "PRICE_STRUCTURE", "TREND_ALIGNMENT"],
            "verified_factors": ["EVENT_REACTION", "PRICE_STRUCTURE", "TREND_ALIGNMENT"],
            "conflicting_factors": [],
            "severe_conflict": False,
            "reasons": ["Actual data beat forecast.", "M5 structure and M15 trend aligned."],
        }
        levels = {
            "entry": "1.101", "stop_loss": "1.099",
            "take_profit_1": "1.104", "take_profit_2": "1.106",
            "entry_reached": False, "late_entry": False, "current_price": "1.100",
            "risk_distance": "0.002", "reference_timeframe": "M5",
        }
        saved_state = dict(original)

        def fake_db_request(method, path, payload=None, **kwargs):
            if payload:
                saved_state.update(payload)
            return [dict(saved_state)]

        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "ai_assess", return_value=assessment) as ai,
            patch.object(news, "trade_levels", return_value=levels) as price_levels,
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
        self.assertEqual(result["take_profit_1"], "1.104")
        self.assertEqual(result["take_profit_2"], "1.106")
        self.assertEqual(result["post_news_validation"]["execution_status"], "MANUAL_ONLY")
        self.assertTrue(result["post_news_validation"]["manual_execution_only"])
        self.assertEqual(result["setup_status"], "CONFIRMED")
        ai.assert_called_once()
        price_levels.assert_called_once()

    def test_post_news_can_override_pre_news_bias_only_after_fresh_confirmation(self):
        event = dict(self.event, actual="0.1%")
        original = {
            "id": "55555555-5555-5555-5555-555555555555",
            "user_id": self.user["id"],
            "event_key": news._event_key(event, self.event_at),
            "instrument": "EURUSD",
            "event_currency": "USD",
            "event_title": event["title"],
            "signal": "BUY",
            "confidence": 78,
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "confirmation_status": None,
            "order_type": "NONE",
            "entry": None,
            "stop_loss": None,
            "take_profit_1": None,
            "take_profit_2": None,
            "setup_payload": {"headline": "PRE-NEWS BUY OUTLOOK ONLY"},
            "execution_status": "NOT_QUEUED",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
        }
        assessment = {
            "signal": "SELL",
            "confidence": 90,
            "setup_qualified": True,
            "confirmed_factors": ["EVENT_REACTION", "PRICE_STRUCTURE", "TREND_ALIGNMENT"],
            "verified_factors": ["EVENT_REACTION", "PRICE_STRUCTURE", "TREND_ALIGNMENT"],
            "conflicting_factors": [],
            "severe_conflict": False,
            "reasons": ["Actual data and completed candles confirmed a post-release SELL."],
        }
        levels = {
            "entry": "1.099", "stop_loss": "1.102",
            "take_profit_1": "1.0945", "take_profit_2": "1.0924",
            "entry_reached": False, "late_entry": False, "current_price": "1.100",
            "risk_distance": "0.003", "reference_timeframe": "M5",
        }
        saved_state = dict(original)

        def fake_db_request(method, path, payload=None, **kwargs):
            if payload:
                saved_state.update(payload)
            return [dict(saved_state)]

        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "get_geopolitical_context", return_value={}),
            patch.object(news, "ai_assess", return_value=assessment),
            patch.object(news, "trade_levels", return_value=levels),
            patch.object(news, "_db_request", side_effect=fake_db_request),
        ):
            result = news._validate_post_news(
                self.user["id"], event, "EURUSD", self.candles,
                self.event_at, original
            )
        self.assertEqual(result["setup_status"], "CONFIRMED")
        self.assertEqual(result["signal"], "SELL")
        self.assertEqual(result["entry"], "1.099")
        self.assertEqual(result["stop_loss"], "1.102")

    def test_legacy_pre_news_staged_levels_are_withdrawn(self):
        original = {
            "id": "66666666-6666-6666-6666-666666666666",
            "user_id": self.user["id"],
            "event_key": news._event_key(self.event, self.event_at),
            "instrument": "EURUSD",
            "signal": "BUY",
            "setup_status": "STAGED",
            "entry": 1.101, "stop_loss": 1.099,
            "take_profit_1": 1.103, "take_profit_2": 1.105,
            "order_type": "BUY_STOP",
            "confirmation_payload": {},
            "setup_payload": {"headline": "Old pre-news plan"},
            "updated_at": self.event_at.isoformat(),
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "_patch_setup", return_value=dict(original, setup_status="INVALIDATED",
                  confirmation_status="LEGACY_PRE_NEWS_PLAN_INVALIDATED")),
        ):
            result = news._validate_post_news(
                self.user["id"], self.event, "EURUSD", self.candles,
                self.event_at, original
            )
        self.assertEqual(result["setup_status"], "INVALIDATED")
        self.assertEqual(result["entry"], "")
        self.assertIn("withdrawn", result["warning"].lower())

    def test_stop_level_touch_withdraws_published_levels(self):
        generated = self.event_at + timedelta(minutes=5)
        original = {
            "id": "77777777-7777-7777-7777-777777777777",
            "setup_status": "CONFIRMED", "signal": "BUY",
            "entry": 1.101, "stop_loss": 1.099,
            "take_profit_1": 1.104, "take_profit_2": 1.106,
            "confirmed_at": generated.isoformat(),
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "confirmation_payload": {"generated_at": generated.isoformat()},
            "setup_payload": {"current_price": "1.100"},
        }
        past_rows = [
            {**bar, "time": datetime.fromtimestamp(bar["time"], news.TZ)}
            for bar in self.candles
        ]
        later = dict(past_rows[-1])
        later["time"] = generated + timedelta(minutes=1)
        later.update({"open": 1.100, "high": 1.101, "low": 1.098, "close": 1.099})
        with patch.object(news, "_patch_setup", return_value=dict(
            original, setup_status="INVALIDATED", confirmation_status="STOP_LEVEL_TRADED"
        )) as save:
            result, message = news._monitor_published_setup(original, past_rows + [later])
        self.assertEqual(result["setup_status"], "INVALIDATED")
        self.assertIn("STOP LEVEL TRADED", message)
        save.assert_called_once()


    def test_pre_news_response_displays_wait_and_keeps_bias_as_outlook(self):
        row = {
            "id": "88888888-8888-8888-8888-888888888888",
            "instrument": "EURUSD",
            "signal": "BUY",
            "confidence": 88,
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "order_type": "NONE",
            "entry": None, "stop_loss": None,
            "take_profit_1": None, "take_profit_2": None,
            "setup_payload": {
                "headline": "PRE-NEWS BUY OUTLOOK ONLY",
                "event_bias": "Directional bias — BUY: informational only.",
                "warning": "Not an entry.",
            },
        }
        result = news._setup_response(row, "PRE_NEWS")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["directional_outlook"], "BUY")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["order_type"], "NONE")

    def test_post_news_not_confirmed_displays_wait_not_the_pre_news_bias(self):
        row = {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "instrument": "EURUSD",
            "signal": "BUY",
            "confidence": 88,
            "setup_status": "DIRECTIONAL_BIAS_ONLY",
            "order_type": "NONE",
            "entry": None, "stop_loss": None,
            "take_profit_1": None, "take_profit_2": None,
            "confirmation_status": "NOT_CONFIRMED",
            "setup_payload": {
                "headline": "POST-NEWS WAIT · NO TRADE",
                "event_bias": "No confirmed post-release edge.",
                "warning": "No trade.",
            },
        }
        result = news._setup_response(row, "POST_NEWS")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["directional_outlook"], "")
        self.assertEqual(result["headline"], "POST-NEWS WAIT · NO TRADE")
        self.assertEqual(result["entry"], "")

    def test_invalidated_setup_does_not_keep_displaying_old_sl_or_tp(self):
        row = {
            "id": "99999999-9999-9999-9999-999999999999",
            "instrument": "EURUSD",
            "signal": "SELL",
            "confidence": 90,
            "setup_status": "INVALIDATED",
            "order_type": "SELL_STOP",
            "entry": 1.099, "stop_loss": 1.102,
            "take_profit_1": 1.094, "take_profit_2": 1.092,
            "setup_payload": {"headline": "Old plan withdrawn."},
        }
        result = news._setup_response(row, "POST_NEWS", message="Stop touched.")
        self.assertEqual(result["signal"], "WAIT")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["take_profit_1"], "")
        self.assertEqual(result["take_profit_2"], "")

    def test_pre_news_bias_can_never_qualify_as_a_trade(self):
        result = news.qualify_signal({
            "stage": "PRE_NEWS",
            "signal": "BUY",
            "confidence": 99,
            "verified_factors": ["PRICE_STRUCTURE", "TREND_ALIGNMENT", "MOMENTUM"],
            "severe_conflict": False,
        })
        self.assertFalse(result["setup_qualified"])
        self.assertEqual(result["confirmed_factors"], [])

    def test_post_news_requires_verified_event_reaction(self):
        without_reaction = news.qualify_signal({
            "stage": "POST_NEWS",
            "signal": "BUY",
            "confidence": 90,
            "verified_factors": ["PRICE_STRUCTURE", "TREND_ALIGNMENT"],
            "severe_conflict": False,
        })
        with_reaction = news.qualify_signal({
            "stage": "POST_NEWS",
            "signal": "BUY",
            "confidence": 90,
            "verified_factors": ["PRICE_STRUCTURE", "TREND_ALIGNMENT", "EVENT_REACTION"],
            "severe_conflict": False,
        })
        self.assertFalse(without_reaction["setup_qualified"])
        self.assertTrue(with_reaction["setup_qualified"])

    def test_llm_claims_do_not_count_without_server_verified_factors(self):
        result = news.qualify_signal({
            "stage": "POST_NEWS",
            "signal": "BUY",
            "confidence": 95,
            "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM", "EVENT_REACTION"],
            "verified_factors": [],
            "severe_conflict": False,
        })
        self.assertFalse(result["setup_qualified"])
        self.assertEqual(result["qualification_score"], 0)

    def test_assessment_loader_requests_shared_500_bar_m1_history(self):
        now = datetime.now(news.TZ).replace(second=0, microsecond=0)
        raw = []
        for i in range(500):
            stamp = now - timedelta(minutes=500 - i)
            price = 1.1000 + i * 0.00001
            raw.append({
                "time": stamp.isoformat(),
                "open": price - 0.000005,
                "high": price + 0.00002,
                "low": price - 0.00002,
                "close": price,
            })
        snapshot = {
            "candles": raw,
            "updated_at": now.isoformat(),
            "stale": False,
        }
        with (
            patch.object(news, "read_shared_cache", side_effect=RuntimeError("cache miss")),
            patch.object(news, "claim_shared_cache_refresh", return_value=True),
            patch.object(news, "claim_provider_credits", return_value=1),
            patch.object(news, "_candles", return_value=snapshot) as provider,
            patch.object(news, "write_shared_cache") as cache_write,
        ):
            rows, age = news.load_news_assessment_candles("EURUSD")
        self.assertEqual(len(rows), 500)
        self.assertLessEqual(age, 180)
        provider.assert_called_once_with("EURUSD", "1min", "", outputsize=500)
        cache_write.assert_called_once()

    def test_extended_m1_history_aggregates_into_closed_m5_and_m15_trends(self):
        start = self.event_at - timedelta(minutes=500)
        rows = []
        for i in range(500):
            price = 1.1000 + i * 0.00001
            rows.append({
                "time": start + timedelta(minutes=i),
                "open": price - 0.000005,
                "high": price + 0.00002,
                "low": price - 0.00002,
                "close": price,
            })
        context = news.multi_timeframe_context(rows)
        self.assertGreaterEqual(context["m5_bars"], 90)
        self.assertGreaterEqual(context["m15_bars"], 30)
        self.assertEqual(context["m5_trend"], "BUY")
        self.assertEqual(context["m15_trend"], "BUY")

    def test_pending_order_type_matches_bias_and_entry_side(self):
        self.assertEqual(news._order_type("BUY", 1.102, 1.101), "BUY_STOP")
        self.assertEqual(news._order_type("BUY", 1.100, 1.101), "BUY_LIMIT")
        self.assertEqual(news._order_type("SELL", 1.100, 1.101), "SELL_STOP")
        self.assertEqual(news._order_type("SELL", 1.102, 1.101), "SELL_LIMIT")


if __name__ == "__main__":
    unittest.main()
