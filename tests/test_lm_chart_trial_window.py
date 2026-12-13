import unittest
from datetime import datetime, timezone, timedelta


def trial_is_active(started_at, now):
    if started_at is None:
        return False
    return started_at <= now < started_at + timedelta(hours=72)


class TrialWindowTests(unittest.TestCase):
    def test_trial_active_inside_72_hours(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        self.assertTrue(trial_is_active(now - timedelta(hours=71), now))

    def test_trial_expires_at_72_hours(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        self.assertFalse(trial_is_active(now - timedelta(hours=72), now))

    def test_future_start_does_not_activate_trial(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        self.assertFalse(trial_is_active(now + timedelta(minutes=5), now))

    def test_missing_start_fails_closed(self):
        now = datetime.now(timezone.utc)
        self.assertFalse(trial_is_active(None, now))


if __name__ == "__main__":
    unittest.main()
