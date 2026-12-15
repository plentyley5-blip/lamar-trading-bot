import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from handlers import news_signal
from handlers import news_worker


class NewsEventReminderTests(unittest.TestCase):
    def _event(self, event_at):
        return {
            "currency": "USD",
            "title": "Consumer Price Index m/m",
            "date": event_at.strftime("%a %d %b %Y"),
            "time": event_at.strftime("%H:%M"),
            "actual": "",
            "forecast": "0.3%",
            "previous": "0.2%",
            "impact": "High",
        }

    def test_future_event_queues_one_hour_and_fifteen_minute_reminders(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=news_worker.LOCAL)
        event = self._event(now + timedelta(minutes=70))
        requests = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "_request",
                         side_effect=lambda method, path, payload=None, **kwargs:
                         requests.append((method, path, payload)) or None),
        ):
            count = news_worker._enqueue_upcoming_event_reminders([event])

        self.assertEqual(count, 2)
        self.assertEqual(len(requests), 1)
        method, path, jobs = requests[0]
        self.assertEqual(method, "POST")
        self.assertIn("lm_news_event_notifications", path)
        self.assertEqual({job["reminder_type"] for job in jobs},
                         {"ONE_HOUR", "FIFTEEN_MINUTES"})
        self.assertEqual(len({(job["event_key"], job["reminder_type"]) for job in jobs}), 2)

    def test_late_calendar_publication_sends_only_the_current_fifteen_minute_reminder(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=news_worker.LOCAL)
        event = self._event(now + timedelta(minutes=10))
        requests = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "_request",
                         side_effect=lambda method, path, payload=None, **kwargs:
                         requests.append((method, path, payload)) or None),
        ):
            count = news_worker._enqueue_upcoming_event_reminders([event])

        self.assertEqual(count, 1)
        job = requests[0][2][0]
        self.assertEqual(job["reminder_type"], "FIFTEEN_MINUTES")
        scheduled_at = datetime.fromisoformat(job["scheduled_at"])
        self.assertEqual(scheduled_at, now.astimezone(timezone.utc))

    def test_signal_reminder_is_marked_sent_after_firebase_accepts_push(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        event_at = now + timedelta(minutes=10)
        event = self._event(event_at.astimezone(news_worker.LOCAL))
        reminder = {
            "id": 22,
            "attempt_count": 1,
            "event_key": "event-key",
            "reminder_type": "FIFTEEN_MINUTES",
            "event_data": event,
        }
        patches = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "_claim_event_reminder", return_value=reminder),
            patch.object(news_worker, "_active_subscriber_ids", return_value=["user-1", "user-2"]),
            patch.object(news_worker, "notify_user_ids",
                         return_value={"sent": 2, "failed": 0}) as notify,
            patch.object(news_worker, "_patch_event_reminder",
                         side_effect=lambda reminder_id, payload: patches.append((reminder_id, payload))),
        ):
            result = news_worker._process_one_event_reminder()

        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["sent"], 2)
        self.assertEqual(patches[0][0], 22)
        self.assertEqual(patches[0][1]["status"], "sent")
        self.assertEqual(patches[0][1]["sent_count"], 2)
        self.assertEqual(notify.call_args.kwargs["data"]["type"],
                         "high_impact_news_event_reminder")

    def test_event_reminder_retries_when_no_registered_device_accepts_push(self):
        now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
        event = self._event((now + timedelta(minutes=20)).astimezone(news_worker.LOCAL))
        reminder = {
            "id": 23, "attempt_count": 1, "event_key": "event-key",
            "reminder_type": "ONE_HOUR", "event_data": event,
        }
        patches = []

        class FrozenDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        with (
            patch.object(news_worker, "datetime", FrozenDateTime),
            patch.object(news_worker, "_claim_event_reminder", return_value=reminder),
            patch.object(news_worker, "_active_subscriber_ids", return_value=[]),
            patch.object(news_worker, "_patch_event_reminder",
                         side_effect=lambda reminder_id, payload: patches.append((reminder_id, payload))),
        ):
            result = news_worker._process_one_event_reminder()

        self.assertEqual(result["status"], "pending")
        self.assertEqual(patches[0][1]["status"], "pending")
        self.assertEqual(
            datetime.fromisoformat(patches[0][1]["scheduled_at"]),
            now + timedelta(minutes=5),
        )

    def test_interactive_validated_signal_pushes_to_the_current_user(self):
        event = {
            "currency": "USD",
            "title": "Consumer Price Index m/m",
            "date": "Tue 01 Dec 2026",
            "time": "12:00",
            "impact": "High",
            "forecast": "0.3%",
            "previous": "0.2%",
        }
        result = {
            "notification_type": "NEW_SIGNAL",
            "instrument": "XAUUSD",
            "signal": "BUY",
            "setup_status": "STAGED",
            "setup_id": "setup-1",
            "entry": "3706.4",
            "stop_loss": "3691.3",
            "take_profit_1": "3729.0",
            "take_profit_2": "3744.1",
            "geopolitical_intelligence": {},
        }
        with patch.object(
            news_signal, "notify_user_ids",
            return_value={"sent": 1, "failed": 0},
        ) as notify:
            dispatch = news_signal._notify_interactive_news_signal(
                {"id": "user-1"}, event, "XAUUSD", result
            )

        self.assertEqual(dispatch["sent"], 1)
        self.assertEqual(notify.call_args.args[0], ["user-1"])
        self.assertEqual(notify.call_args.kwargs["data"]["type"],
                         "high_impact_news_signal")
        self.assertEqual(notify.call_args.kwargs["data"]["notification_kind"],
                         "NEW_SIGNAL")

    def test_interactive_wait_result_does_not_send_a_push(self):
        with patch.object(news_signal, "notify_user_ids") as notify:
            dispatch = news_signal._notify_interactive_news_signal(
                {"id": "user-1"}, {}, "EURUSD",
                {"notification_type": "", "signal": "WAIT"},
            )
        self.assertIsNone(dispatch)
        notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
