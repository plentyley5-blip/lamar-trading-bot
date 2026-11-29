import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from handlers import news_signal as news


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

    def test_t_minus_six_only_returns_countdown(self):
        with patch.object(news, "_now", return_value=self.event_at - timedelta(minutes=6)):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "WAITING_FOR_T_MINUS_5")
        self.assertEqual(result["signal"], "UPCOMING")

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
            "execution_status": "HELD_FOR_POST_NEWS_CONFIRMATION",
            "expires_at": (self.event_at + timedelta(minutes=20)).isoformat(),
            "updated_at": self.event_at.isoformat(),
        }
        with (
            patch.object(news, "_now", return_value=self.event_at + timedelta(minutes=6)),
            patch.object(news, "_load_setup", return_value=original),
            patch.object(news, "_validate_post_news") as validate,
        ):
            result = news.assess_news_lifecycle(
                self.user, self.event, "EURUSD", self.candles, 1
            )
        self.assertEqual(result["setup_status"], "STAGED")
        self.assertEqual(result["post_news_validation"]["status"], "WAITING_FOR_ACTUAL_DATA")
        validate.assert_not_called()

    def test_pending_order_type_matches_bias_and_entry_side(self):
        self.assertEqual(news._order_type("BUY", 1.102, 1.101), "BUY_STOP")
        self.assertEqual(news._order_type("BUY", 1.100, 1.101), "BUY_LIMIT")
        self.assertEqual(news._order_type("SELL", 1.100, 1.101), "SELL_STOP")
        self.assertEqual(news._order_type("SELL", 1.102, 1.101), "SELL_LIMIT")


if __name__ == "__main__":
    unittest.main()
