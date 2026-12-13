import unittest
from datetime import datetime, timezone, timedelta

from api.premium_access import is_paid_subscription_record, trial_window


class TrialWindowTests(unittest.TestCase):
    def test_trial_active_inside_72_hours(self):
        started = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        now = started + timedelta(hours=71)
        active, parsed_start, expires = trial_window(started.isoformat(), now)
        self.assertTrue(active)
        self.assertEqual(parsed_start, started)
        self.assertEqual(expires, started + timedelta(hours=72))

    def test_trial_expires_at_exactly_72_hours(self):
        started = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        now = started + timedelta(hours=72)
        active, _, expires = trial_window(started.isoformat(), now)
        self.assertFalse(active)
        self.assertEqual(expires, now)

    def test_trial_is_not_active_before_start(self):
        started = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        active, _, _ = trial_window(started.isoformat(), started - timedelta(seconds=1))
        self.assertFalse(active)

    def test_missing_start_fails_closed(self):
        active, started, expires = trial_window(None, datetime.now(timezone.utc))
        self.assertFalse(active)
        self.assertIsNone(started)
        self.assertIsNone(expires)

    def test_pending_checkout_does_not_count_as_paid_history(self):
        self.assertFalse(is_paid_subscription_record({
            "status": "pending", "starts_at": None, "expires_at": None
        }))

    def test_failed_checkout_does_not_count_as_paid_history(self):
        self.assertFalse(is_paid_subscription_record({
            "status": "failed", "starts_at": None, "expires_at": None
        }))

    def test_completed_subscription_period_blocks_trial_fallback(self):
        self.assertTrue(is_paid_subscription_record({
            "status": "active",
            "starts_at": "2026-12-01T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
        }))


if __name__ == "__main__":
    unittest.main()
