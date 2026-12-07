"""OpenAI vision fallback for LM Analyzer when Gemini is temporarily unavailable.

This module uses only the standard library so it can run in Vercel Python functions.
The fallback returns the Gemini candidate shape expected by analysis_common.parse_completed_response.
"""
import json
import os
import urllib.error
import urllib.request


def _error_text(raw):
    try:
        data = json.loads(raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw)
    except Exception:
        return "provider request failed"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error.get("type") or "provider request failed")[:500]
    return "provider request failed"


def create_openai_fallback_response(system_prompt, user_prompt, images, timeout_seconds=18.0):
    """Run the same chart task through a configured OpenAI vision model."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured; no secondary AI provider is available.")

    model = os.environ.get("OPENAI_FALLBACK_MODEL", "gpt-5.4-mini").strip() or "gpt-5.4-mini"
    content = [{"type": "text", "text": str(user_prompt)}]
    for label, data_url in images:
        content.append({"type": "text", "text": str(label)})
        content.append({
            "type": "image_url",
            "image_url": {"url": data_url, "detail": "high"},
        })

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": str(system_prompt)},
            {"role": "user", "content": content},
        ],
        "response_format": {"type": "json_object"},
        "max_completion_tokens": 4200,
    }
    request = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=max(1.0, float(timeout_seconds))) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        try:
            detail = _error_text(exc.read())
        except Exception:
            detail = "provider returned HTTP {}".format(exc.code)
        raise RuntimeError("OpenAI fallback failed (HTTP {}): {}".format(exc.code, detail)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("OpenAI fallback could not be reached: {}".format(str(getattr(exc, "reason", exc))[:300])) from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("OpenAI fallback returned invalid JSON.") from exc

    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise RuntimeError("OpenAI fallback returned no analysis choice.")

    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise RuntimeError("OpenAI fallback returned an invalid analysis message.")
    if message.get("refusal"):
        raise RuntimeError("OpenAI fallback refused the chart-analysis request.")

    text = message.get("content")
    if isinstance(text, list):
        text = "".join(
            str(item.get("text") or "")
            for item in text
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
        )
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("OpenAI fallback returned no analysis text.")

    # Validate JSON here; the shared parser performs the full schema/business validation.
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("OpenAI fallback returned invalid analysis JSON.") from exc

    return {
        "candidates": [{"content": {"parts": [{"text": text}]}}],
        "_lm_analysis_provider": "openai-fallback",
        "_lm_analysis_model": model,
    }
