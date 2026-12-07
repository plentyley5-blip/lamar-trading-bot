import json
import os
import unittest
from unittest.mock import patch

from ai_provider_fallback import create_openai_fallback_response


class _FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class OpenAIFallbackTests(unittest.TestCase):
    def test_vision_fallback_returns_gemini_compatible_candidate(self):
        payload = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "signal": "BUY",
                        "setup_status": "WAITING",
                        "order_type": "LIMIT",
                    })
                }
            }]
        }
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-secret", "OPENAI_FALLBACK_MODEL": "gpt-5.4-mini"}):
            with patch("ai_provider_fallback.urllib.request.urlopen", return_value=_FakeResponse(payload)) as mocked:
                result = create_openai_fallback_response(
                    "System instructions",
                    "Analyze the charts",
                    [
                        ("4H chart", "data:image/png;base64,aGVsbG8="),
                        ("15M chart", "data:image/png;base64,d29ybGQ="),
                    ],
                )

        self.assertEqual(result["_lm_analysis_provider"], "openai-fallback")
        self.assertEqual(result["_lm_analysis_model"], "gpt-5.4-mini")
        parsed = json.loads(result["candidates"][0]["content"]["parts"][0]["text"])
        self.assertEqual(parsed["signal"], "BUY")

        request = mocked.call_args.args[0]
        request_body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(request.full_url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(request_body["model"], "gpt-5.4-mini")
        self.assertEqual(request_body["response_format"]["type"], "json_object")
        user_content = request_body["messages"][1]["content"]
        self.assertEqual(sum(1 for item in user_content if item["type"] == "image_url"), 2)

    def test_missing_openai_key_fails_clearly(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "OPENAI_API_KEY is not configured"):
                create_openai_fallback_response("system", "user", [])


if __name__ == "__main__":
    unittest.main()
