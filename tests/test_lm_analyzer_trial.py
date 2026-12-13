import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import handlers.subscription_access as access
from handlers.analysis_submit import _get_quota
from handlers.auth import _profile_quota


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class SubscriptionAccessTests(unittest.TestCase):
    @patch("handlers.subscription_access.get_supabase_url", return_value="https://example.supabase.co")
    @patch("handlers.subscription_access.get_supabase_service_key", return_value="service-key")
    @patch("handlers.subscription_access.urllib.request.urlopen")
    def test_rpc_sends_user_id_and_returns_trial_entitlement(self, urlopen, _key, _url):
        payload = {
            "access_kind": "trial",
            "premium_access": True,
            "trial_active": True,
            "trial_starts_at": "2026-12-13T12:00:00Z",
            "trial_expires_at": "2026-12-16T12:00:00Z",
        }
        urlopen.return_value = FakeResponse(payload)

        result = access.get_lm_analyzer_entitlement("user-123")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://example.supabase.co/rest/v1/rpc/get_or_start_lm_analyzer_trial")
        self.assertEqual(json.loads(request.data.decode("utf-8")), {"p_user_id": "user-123"})
        self.assertTrue(result["trial_active"])

    @patch("handlers.subscription_access.urllib.request.urlopen")
    def test_rpc_failure_fails_closed(self, urlopen):
        urlopen.side_effect = HTTPError("https://example.supabase.co/rpc", 503, "Unavailable", {}, io.BytesIO(b""))
        with self.assertRaises(RuntimeError):
            access.get_lm_analyzer_entitlement("user-123")

    @patch("handlers.subscription_access.get_lm_analyzer_entitlement")
    def test_access_helper_accepts_active_trial_and_rejects_expired_trial(self, entitlement):
        entitlement.return_value = {"access_kind": "trial", "premium_access": True, "trial_active": True}
        self.assertTrue(access.has_lm_analyzer_access("user-123"))
        entitlement.return_value = {"access_kind": "expired_trial", "premium_access": False, "trial_active": False}
        self.assertFalse(access.has_lm_analyzer_access("user-123"))

    @patch("handlers.subscription_access.get_lm_analyzer_entitlement")
    def test_analysis_quota_is_unlimited_during_trial(self, entitlement):
        entitlement.return_value = {
            "access_kind": "trial",
            "premium_access": True,
            "trial_expires_at": "2026-12-16T12:00:00Z",
        }
        quota = _get_quota("user-123")
        self.assertTrue(quota["allowed"])
        self.assertEqual(quota["quota_type"], "trial")
        self.assertIsNone(quota["limit"])
        self.assertIsNone(quota["remaining"])

    @patch("handlers.subscription_access.get_lm_analyzer_entitlement")
    def test_expired_trial_is_blocked_from_analysis(self, entitlement):
        entitlement.return_value = {
            "access_kind": "expired_trial",
            "premium_access": False,
            "trial_active": False,
        }
        quota = _get_quota("user-123")
        self.assertFalse(quota["allowed"])
        self.assertEqual(quota["reason"], "trial_expired")
        self.assertEqual(quota["quota_type"], "blocked")

    @patch("handlers.auth._quota_rows", return_value=[])
    @patch("handlers.subscription_access.get_lm_analyzer_entitlement")
    def test_paid_monthly_plan_keeps_existing_daily_allowance(self, entitlement, _rows):
        entitlement.return_value = {
            "access_kind": "subscription",
            "premium_access": True,
            "subscription": {
                "plan": "monthly",
                "duration_months": 1,
                "duration_days": 0,
                "starts_at": "2026-12-01T00:00:00Z",
                "expires_at": "2027-01-01T00:00:00Z",
            },
        }
        quota = _profile_quota({"id": "user-123"})
        self.assertEqual(quota["quota_type"], "paid_daily")
        self.assertEqual(quota["daily_limit"], 10)
        self.assertTrue(quota["premium_access"])


if __name__ == "__main__":
    unittest.main()
