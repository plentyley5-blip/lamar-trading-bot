import io
import json
import unittest
import urllib.error
from unittest.mock import patch

import analysis_common


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def _http_error(code, message):
    body = json.dumps({"error": {"message": message}}).encode("utf-8")
    return urllib.error.HTTPError(
        "https://generativelanguage.googleapis.com/test",
        code,
        message,
        {"Retry-After": "0"},
        io.BytesIO(body),
    )


class GeminiModelFailoverTests(unittest.TestCase):
    def _call(self):
        return analysis_common.create_background_response(
            instrument="EURUSD",
            trade_focus="SCALP",
            higher_image="data:image/png;base64,QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB",
            lower_image="data:image/png;base64,QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB",
            market_context={"status": "READY"},
        )

    def test_primary_503_switches_to_secondary_gemini_model(self):
        payload = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
        with patch.object(analysis_common, "api_key", return_value="test-gemini-key"):
            with patch.object(
                analysis_common.urllib.request,
                "urlopen",
                side_effect=[
                    _http_error(503, "overloaded"),
                    _http_error(503, "overloaded"),
                    _Response(payload),
                ],
            ) as mocked:
                result = self._call()

        self.assertEqual(result, payload)
        self.assertEqual(mocked.call_count, 3)
        first_url = mocked.call_args_list[0].args[0].full_url
        second_url = mocked.call_args_list[2].args[0].full_url
        self.assertIn("gemini-3.5-flash-lite:generateContent", first_url)
        self.assertIn("gemini-3.1-flash-lite:generateContent", second_url)

    def test_all_gemini_models_unavailable_is_not_reported_as_no_trade(self):
        with patch.object(analysis_common, "api_key", return_value="test-gemini-key"):
            with patch.object(
                analysis_common.urllib.request,
                "urlopen",
                side_effect=[
                    _http_error(503, "overloaded"),
                    _http_error(503, "overloaded"),
                    _http_error(503, "overloaded"),
                    _http_error(503, "overloaded"),
                ],
            ):
                with self.assertRaisesRegex(RuntimeError, "AI_ANALYSIS_UNAVAILABLE") as raised:
                    self._call()

        self.assertIn("no independent AI provider is configured", str(raised.exception))
        self.assertIn("Configure and enable a separately credentialed non-Gemini provider", str(raised.exception))
        self.assertIn("No trade decision was generated", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
