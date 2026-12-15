import unittest
from unittest.mock import patch

from handlers import analysis_submit


class AtomicAnalysisQueueTests(unittest.TestCase):
    def test_create_queued_job_uses_atomic_database_rpc(self):
        expected = {
            "accepted": True,
            "job_nonce": "test-nonce",
            "quota_type": "trial",
            "used": 1,
            "remaining": None,
        }
        with patch.object(analysis_submit, "supabase_request", return_value=expected) as request:
            result = analysis_submit.create_queued_job(
                user_id="00000000-0000-0000-0000-000000000001",
                instrument="XAUUSD",
                trade_focus="SCALP",
                higher_timeframe_image="data:image/png;base64,aGVsbG8=",
                lower_timeframe_image="data:image/png;base64,aGVsbG8=",
                is_owner=False,
            )

        self.assertEqual(result, expected)
        args, kwargs = request.call_args
        self.assertEqual(args[0], "POST")
        self.assertEqual(args[1], "/rest/v1/rpc/submit_lm_analysis_job")
        self.assertTrue(args[2]["p_job"]["job_nonce"])
        self.assertFalse(args[2]["p_is_owner"])
        self.assertGreaterEqual(args[2]["p_global_max_concurrent"], 1)
        self.assertLessEqual(args[2]["p_global_max_concurrent"], 10)
        self.assertEqual(kwargs["timeout"], 30)

    def test_owner_flag_is_sent_only_as_a_boolean(self):
        expected = {"accepted": True, "job_nonce": "owner-nonce", "quota_type": "owner_unlimited"}
        with patch.object(analysis_submit, "supabase_request", return_value=expected) as request:
            analysis_submit.create_queued_job(
                user_id="00000000-0000-0000-0000-000000000001",
                instrument="EURUSD",
                trade_focus="INTRADAY",
                higher_timeframe_image="data:image/png;base64,aGVsbG8=",
                lower_timeframe_image="data:image/png;base64,aGVsbG8=",
                is_owner=1,
            )
        self.assertIs(request.call_args.args[2]["p_is_owner"], True)

    def test_invalid_rpc_response_is_rejected(self):
        with patch.object(analysis_submit, "supabase_request", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "invalid reservation response"):
                analysis_submit.create_queued_job(
                    user_id="00000000-0000-0000-0000-000000000001",
                    instrument="EURUSD",
                    trade_focus="INTRADAY",
                    higher_timeframe_image="data:image/png;base64,aGVsbG8=",
                    lower_timeframe_image="data:image/png;base64,aGVsbG8=",
                )


if __name__ == "__main__":
    unittest.main()
