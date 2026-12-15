import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from handlers import news_signal
from handlers import news_worker


class NewsCandleCacheTests(unittest.TestCase):
    def test_fresh_shared_candles_are_reused_without_provider_call(self):
        now = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)
        candle_payload = {
            "symbol": "GBPUSD",
            "interval": "15min",
            "candles": [{"time": "2026-12-11T06:45:00Z", "open": 1.2,
                         "high": 1.201, "low": 1.199, "close": 1.2005}],
            "updated_at": now.isoformat(),
        }
        cache_row = {"payload": candle_payload, "updated_at": now.isoformat()}

        with (
            patch.object(news_signal, "read_shared_cache", return_value=cache_row),
            patch.object(news_signal, "_age_seconds", return_value=30),
            patch.object(news_signal, "claim_shared_cache_refresh") as claim,
            patch("handlers.market_candles._candles") as provider,
        ):
            result = news_signal.get_news_candles("GBPUSD", "15min", "test-key")

        self.assertEqual(result, candle_payload)
        claim.assert_not_called()
        provider.assert_not_called()


class NewsWorkerQuotaRecoveryTests(unittest.TestCase):
    def test_daily_quota_error_is_scheduled_after_next_utc_midnight(self):
        now = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)
        expires = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        job = {
            "id": 91,
            "attempt_count": 4,
            "expires_at": expires.isoformat(),
        }
        patches = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz else now.replace(tzinfo=None)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "_claim_job", return_value=job),
            patch.object(
                news_worker, "_assess",
                side_effect=RuntimeError(
                    "You have run out of API credits for the day. "
                    "812 API credits were used, with the current limit being 800."
                ),
            ),
            patch.object(news_worker, "_patch_job",
                         side_effect=lambda job_id, payload: patches.append((job_id, payload))),
        ):
            result = news_worker._process_one()

        self.assertEqual(result["status"], "pending")
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][0], 91)
        self.assertEqual(patches[0][1]["status"], "pending")
        retry_at = datetime.fromisoformat(patches[0][1]["due_at"])
        self.assertEqual(retry_at, datetime(2026, 12, 11, 0, 2, tzinfo=timezone.utc))
        self.assertIsNone(patches[0][1]["error"])

    def test_daily_quota_job_is_not_retried_after_its_event_window(self):
        now = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)
        expires = datetime(2026, 12, 10, 23, 0, tzinfo=timezone.utc)
        job = {"id": 92, "attempt_count": 2, "expires_at": expires.isoformat()}
        patches = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now if tz else now.replace(tzinfo=None)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "_claim_job", return_value=job),
            patch.object(news_worker, "_assess",
                         side_effect=RuntimeError("Out of API credits for the day")),
            patch.object(news_worker, "_patch_job",
                         side_effect=lambda job_id, payload: patches.append((job_id, payload))),
        ):
            result = news_worker._process_one()

        self.assertEqual(result["status"], "failed")
        self.assertEqual(patches[0][1]["status"], "failed")


    def test_entry_triggered_push_explicitly_says_broker_fill_is_unverified(self):
        job = {
            "id": 501,
            "event_key": "event-key",
            "event_data": {
                "title": "GDP m/m", "currency": "GBP",
                "date": "Fri 11 Dec 2026", "time": "10:00",
            },
        }
        result = {
            "notification_type": "ENTRY_TRIGGERED",
            "instrument": "GBPAUD",
            "event_title": "GDP m/m",
            "event_currency": "GBP",
            "signal": "BUY",
            "setup_status": "ENTRY_TRIGGERED",
            "setup_id": "setup-501",
            "entry": "2.0000",
            "stop_loss": "1.9950",
            "take_profit_1": "2.0100",
            "take_profit_2": "2.0150",
        }
        with patch.object(news_worker, "notify_user_ids",
                          return_value={"sent": 1, "failed": 0}) as notify:
            sent = news_worker._notify_lifecycle(
                job, {"results": [{"user_id": "user-1", "result": result}]}
            )

        self.assertEqual(sent, 1)
        args = notify.call_args.kwargs
        self.assertIn("ENTRY PRICE TOUCHED", args["title"])
        self.assertIn("FILL UNVERIFIED", args["title"])
        self.assertIn("NOT verified", args["body"])
        self.assertIn("Do not treat this as a pending order", args["body"])
        self.assertEqual(args["data"]["notification_kind"], "ENTRY_TRIGGERED")
        self.assertTrue(args["data"]["manual_execution_only"])

    def test_failed_previous_day_quota_jobs_are_requeued_while_unexpired(self):
        now = datetime(2026, 12, 11, 0, 5, tzinfo=timezone.utc)
        rows = [{"id": 101}, {"id": 102}]
        patches = []

        with (
            patch.object(news_worker, "_request", return_value=rows) as request,
            patch.object(news_worker, "_patch_job",
                         side_effect=lambda job_id, payload: patches.append((job_id, payload))),
        ):
            count = news_worker._recover_daily_quota_jobs(now)

        self.assertEqual(count, 2)
        self.assertEqual([item[0] for item in patches], [101, 102])
        for _, payload in patches:
            self.assertEqual(payload["status"], "pending")
            self.assertEqual(payload["due_at"], now.isoformat())
            self.assertEqual(payload["attempt_count"], 0)
            self.assertIsNone(payload["error"])
            self.assertIsNone(payload["locked_at"])
        query = request.call_args.args[1]
        self.assertIn("API+credits+for+the+day", query)
        self.assertIn("status=eq.failed", query)



    def test_old_completed_event_job_is_reactivated_and_extended_to_24_hours(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=news_worker.LOCAL)
        event_at = now - timedelta(hours=4)
        event = {
            "currency": "USD",
            "title": "Consumer Price Index m/m",
            "date": event_at.strftime("%a %d %b %Y"),
            "time": event_at.strftime("%H:%M"),
            "actual": "0.2%",
            "forecast": "0.3%",
            "previous": "0.1%",
            "impact": "High",
        }
        old_expiry = (event_at + timedelta(hours=3)).astimezone(timezone.utc)
        existing = {
            "id": 7001,
            "status": "completed",
            "event_data": event,
            "expires_at": old_expiry.isoformat(),
        }
        patches = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        def request(method, _path, payload=None, **_kwargs):
            if method == "POST":
                return None
            if method == "GET":
                return [existing]
            raise AssertionError("Unexpected queue request method: " + method)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "fetch_calendar", return_value=[event]),
            patch.object(news_worker, "_request", side_effect=request),
            patch.object(news_worker, "_patch_job",
                         side_effect=lambda job_id, payload: patches.append((job_id, payload))),
        ):
            queued = news_worker._enqueue_upcoming_events()

        self.assertEqual(queued, len(news_worker._instruments("USD")))
        self.assertEqual(len(patches), 1)
        self.assertEqual(patches[0][0], 7001)
        payload = patches[0][1]
        self.assertEqual(payload["status"], "pending")
        self.assertEqual(payload["attempt_count"], 0)
        self.assertIsNone(payload["error"])
        new_expiry = datetime.fromisoformat(payload["expires_at"])
        self.assertEqual(new_expiry, (event_at + timedelta(hours=24)).astimezone(timezone.utc))


if __name__ == "__main__":
    unittest.main()
