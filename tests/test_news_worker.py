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


if __name__ == "__main__":
    unittest.main()
