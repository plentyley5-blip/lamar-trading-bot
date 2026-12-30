import io
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

import analysis_common
from handlers import analysis_status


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
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": ""}):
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
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": ""}):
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

        self.assertIn("OpenAI skipped: OPENAI_API_KEY is not configured", str(raised.exception))
        self.assertIn("No trade decision was generated", str(raised.exception))


    def test_openai_vision_fallback_runs_after_all_gemini_models_fail(self):
        openai_payload = {
            "choices": [{
                "message": {
                    "content": json.dumps({"signal": "NO TRADE", "setup_status": "NO_SETUP"})
                }
            }]
        }
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": "test-openai-key"}):
            with patch.object(analysis_common, "api_key", return_value="test-gemini-key"):
                with patch.object(
                    analysis_common.urllib.request,
                    "urlopen",
                    side_effect=[
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _Response(openai_payload),
                    ],
                ) as mocked:
                    result = self._call()

        self.assertEqual(result["candidates"][0]["content"]["parts"][0]["text"], openai_payload["choices"][0]["message"]["content"])
        self.assertEqual(mocked.call_count, 5)
        openai_request = mocked.call_args_list[-1].args[0]
        self.assertEqual(openai_request.full_url, "https://api.openai.com/v1/chat/completions")
        request_body = json.loads(openai_request.data.decode("utf-8"))
        self.assertEqual(request_body["model"], "gpt-6.1-terra")
        self.assertEqual(request_body["response_format"]["type"], "json_schema")
        self.assertTrue(any(part.get("type") == "image_url" for part in request_body["messages"][1]["content"]))

    def test_deprecated_openai_model_falls_back_to_current_vision_model(self):
        openai_payload = {
            "choices": [{
                "message": {
                    "content": json.dumps({"signal": "NO TRADE", "setup_status": "NO_SETUP"})
                }
            }]
        }
        stale_model_error = urllib.error.HTTPError(
            "https://api.openai.com/v1/chat/completions",
            404,
            "model not found",
            {},
            io.BytesIO(json.dumps({
                "error": {
                    "code": "model_not_found",
                    "message": "The model gpt-5-mini has been deprecated."
                }
            }).encode("utf-8")),
        )
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "test-gemini-key",
            "OPENAI_API_KEY": "test-openai-key",
            "OPENAI_ANALYSIS_MODEL": "gpt-5-mini",
        }):
            with patch.object(analysis_common, "api_key", return_value="test-gemini-key"):
                with patch.object(
                    analysis_common.urllib.request,
                    "urlopen",
                    side_effect=[
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        stale_model_error,
                        _Response(openai_payload),
                    ],
                ) as mocked:
                    result = self._call()

        self.assertEqual(
            result["candidates"][0]["content"]["parts"][0]["text"],
            openai_payload["choices"][0]["message"]["content"],
        )
        self.assertEqual(mocked.call_count, 6)
        stale_request = mocked.call_args_list[-2].args[0]
        working_request = mocked.call_args_list[-1].args[0]
        self.assertEqual(json.loads(stale_request.data.decode("utf-8"))["model"], "gpt-5-mini")
        self.assertEqual(json.loads(working_request.data.decode("utf-8"))["model"], "gpt-6.1-terra")

    def test_gemini_model_specific_quota_error_continues_to_next_model(self):
        gemini_payload = {
            "candidates": [{
                "content": {"parts": [{"text": json.dumps({"signal": "BUY"})}]
                }
            }]
        }
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "test-gemini-key",
            "OPENAI_API_KEY": "test-openai-key",
        }):
            with patch.object(analysis_common, "api_key", return_value="test-gemini-key"):
                with patch.object(
                    analysis_common.urllib.request,
                    "urlopen",
                    side_effect=[
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(429, "You exceeded your current quota. Check billing details."),
                        _Response(gemini_payload),
                    ],
                ) as mocked:
                    result = self._call()

        self.assertEqual(
            result["candidates"][0]["content"]["parts"][0]["text"],
            gemini_payload["candidates"][0]["content"]["parts"][0]["text"],
        )
        self.assertEqual(mocked.call_count, 4)
        self.assertIn(
            "gemini-3.1-flash-lite:generateContent",
            mocked.call_args_list[2].args[0].full_url,
        )
        self.assertIn(
            "gemini-3.8-flash:generateContent",
            mocked.call_args_list[3].args[0].full_url,
        )

    def test_openai_fallback_works_when_gemini_key_is_missing(self):
        openai_payload = {
            "choices": [{"message": {"content": json.dumps({"signal": "NO TRADE"})}}]
        }
        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "OPENAI_API_KEY": "test-openai-key"}):
            with patch.object(
                analysis_common.urllib.request,
                "urlopen",
                return_value=_Response(openai_payload),
            ) as mocked:
                result = self._call()
        self.assertEqual(result["candidates"][0]["content"]["parts"][0]["text"], openai_payload["choices"][0]["message"]["content"])
        self.assertEqual(mocked.call_count, 1)

    def test_openai_quota_exhaustion_is_reported_without_retries(self):
        body = json.dumps({
            "error": {
                "code": "insufficient_quota",
                "type": "insufficient_quota",
                "message": "You exceeded your current quota."
            }
        }).encode("utf-8")
        quota_error = urllib.error.HTTPError(
            "https://api.openai.com/v1/chat/completions",
            429,
            "quota exceeded",
            {},
            io.BytesIO(body),
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": "test-openai-key"}):
            with patch.object(analysis_common, "api_key", return_value="test-gemini-key"):
                with patch.object(
                    analysis_common.urllib.request,
                    "urlopen",
                    side_effect=[
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        _http_error(503, "overloaded"),
                        quota_error,
                    ],
                ) as mocked:
                    with self.assertRaisesRegex(RuntimeError, "AI_ANALYSIS_UNAVAILABLE") as raised:
                        self._call()
        self.assertIn("OpenAI HTTP 429", str(raised.exception))
        self.assertIn("quota/credits exhausted", str(raised.exception))
        self.assertEqual(mocked.call_count, 5)


    def test_gemini_read_timeout_tries_next_gemini_model_before_openai(self):
        gemini_payload = {"candidates": [{"content": {"parts": [{"text": "gemini recovered"}]}}]}
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": "test-openai-key"}):
            with patch.object(
                analysis_common.urllib.request,
                "urlopen",
                side_effect=[TimeoutError("read timed out"), _Response(gemini_payload)],
            ) as mocked:
                result = self._call()
        self.assertEqual(result, gemini_payload)
        self.assertEqual(mocked.call_count, 2)
        self.assertIn("gemini-3.1-flash-lite:generateContent", mocked.call_args_list[1].args[0].full_url)
        self.assertGreaterEqual(mocked.call_args_list[0].kwargs["timeout"], 12.0)

    def test_all_gemini_read_timeouts_still_try_independent_provider(self):
        openai_payload = {
            "choices": [{"message": {"content": json.dumps({"signal": "NO TRADE"})}}]
        }
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-gemini-key", "OPENAI_API_KEY": "test-openai-key"}):
            with patch.object(
                analysis_common.urllib.request,
                "urlopen",
                side_effect=[
                    TimeoutError("read timed out"),
                    TimeoutError("read timed out"),
                    TimeoutError("read timed out"),
                    _Response(openai_payload),
                ],
            ) as mocked:
                result = self._call()
        self.assertEqual(result["candidates"][0]["content"]["parts"][0]["text"], openai_payload["choices"][0]["message"]["content"])
        self.assertEqual(mocked.call_count, 4)
        self.assertEqual(mocked.call_args_list[-1].args[0].full_url, "https://api.openai.com/v1/chat/completions")

    def test_customer_status_hides_raw_provider_error_details(self):
        message = analysis_status._public_failure_message(
            "AI_ANALYSIS_UNAVAILABLE: Gemini HTTP 503; OpenAI HTTP 429 insufficient_quota"
        )
        self.assertIn("couldn't complete this analysis", message)
        self.assertIn("failed attempt was not counted", message)
        self.assertNotIn("Gemini HTTP", message)
        self.assertNotIn("insufficient_quota", message)


if __name__ == "__main__":
    unittest.main()
