"""Premium, chart-aware LM AI analysis over server-fetched OHLC candles."""
import json
import math
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from datetime import datetime

from analysis_common import GEMINI_MODEL, GEMINI_FALLBACK_MODELS, GEMINI_API_BASE
from api.user_security import extract_bearer_token, is_owner_user, verify_access_token
from api.premium_access import get_lm_analyzer_access
from handlers.market_candles import _candles, SYMBOLS, INTERVALS
from service_cache import claim_provider_credits

SYMBOL_RE = re.compile(r"^[A-Z0-9._-]{3,24}$")
VALID_DRAWING_TYPES = {"horizontal_line", "zone", "trendline", "arrow", "text"}


def _send(h, status, payload):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    h.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    if status != 204:
        h.wfile.write(raw)


def _clean_drawings(value):
    if not isinstance(value, list):
        return []
    result = []
    for row in value[:20]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("type") or "").strip().lower()
        if kind not in VALID_DRAWING_TYPES:
            continue
        item = {"type": kind, "label": str(row.get("label") or "")[:60]}
        if kind == "horizontal_line":
            try:
                price = float(row.get("price"))
                if not math.isfinite(price) or price <= 0:
                    continue
                item["price"] = price
            except (TypeError, ValueError):
                continue
        elif kind == "zone":
            try:
                high, low = float(row.get("high")), float(row.get("low"))
                if not (math.isfinite(high) and math.isfinite(low) and high > low > 0):
                    continue
                item.update({"high": high, "low": low})
            except (TypeError, ValueError):
                continue
        elif kind in ("trendline", "arrow"):
            anchors = row.get("anchors")
            if not isinstance(anchors, list) or len(anchors) != 2:
                continue
            safe = []
            try:
                for anchor in anchors:
                    raw_time = str(anchor.get("time") or "").strip()
                    if not raw_time or len(raw_time) > 40:
                        raise ValueError()
                    try:
                        normalized_time = str(int(raw_time))
                        if int(normalized_time) <= 0:
                            raise ValueError()
                    except ValueError:
                        parsed_time = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                        if parsed_time.tzinfo is None:
                            parsed_time = parsed_time.replace(tzinfo=__import__("datetime").timezone.utc)
                        normalized_time = parsed_time.isoformat().replace("+00:00", "Z")
                    p = float(anchor["price"])
                    if not math.isfinite(p) or p <= 0:
                        raise ValueError()
                    safe.append({"time": normalized_time, "price": p})
                item["anchors"] = safe
            except Exception:
                continue
        result.append(item)
    return result


def _call_chart_ai(question, symbol, interval, candles, user_drawings=None, indicators=None):
    """Use the existing LM Analyzer Gemini model chain and independent OpenAI fallback."""
    prompt = (
        "You are LM AI, a cautious technical chart analyst. Analyse ONLY the supplied OHLC candle data. "
        "Do not invent market prices, indicators, volume, news or order flow. This is decision support, not a guarantee. "
        "Return one JSON object with keys bias (BUY_BIAS, SELL_BIAS, NEUTRAL), summary, reasoning (array of short strings), "
        "setup_status (POTENTIAL, CONFIRMATION_REQUIRED, NO_TRADE), and drawings (array). "
        "Allowed drawings: {type:'horizontal_line',price,label}; {type:'zone',high,low,label}; "
        "{type:'trendline',anchors:[{time,price},{time,price}],label}; {type:'arrow',anchors:[...],label}; "
        "{type:'text',label}. Use numeric prices copied or derived only from supplied candles. "
        "Do not force a setup. If evidence is insufficient return NEUTRAL and NO_TRADE. "
        "Every proposed level must be justified by the supplied candles. "
        "Symbol: " + symbol + "; timeframe: " + interval + ". User request: " + question[:1800]
        + ". Existing chart drawings and selected indicators (context only, not verified market facts): "
        + json.dumps({"drawings": user_drawings or [], "indicators": indicators or []}, separators=(",", ":"))
        + ". OHLC candles (oldest first): " + json.dumps(candles[-100:], separators=(",", ":"))
    )
    failures = []
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    parsed = None

    if gemini_key:
        model_chain = []
        for model in (GEMINI_MODEL,) + tuple(GEMINI_FALLBACK_MODELS):
            if model and model not in model_chain:
                model_chain.append(model)
        for model in model_chain:
            url = GEMINI_API_BASE + model + ":generateContent"
            payload = json.dumps({
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.15,
                    "responseMimeType": "application/json",
                    "maxOutputTokens": 4096
                }
            }, separators=(",", ":")).encode("utf-8")
            request = urllib.request.Request(url, data=payload, headers={
                "x-goog-api-key": gemini_key,
                "Content-Type": "application/json",
                "Accept": "application/json"
            }, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=8) as response:
                    data = json.loads(response.read().decode("utf-8", errors="replace"))
                pieces = []
                for candidate in data.get("candidates", []):
                    for part in (candidate.get("content") or {}).get("parts", []):
                        if isinstance(part.get("text"), str):
                            pieces.append(part["text"])
                raw = "\\n".join(pieces).strip()
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        break
                parsed = None
                failures.append("Gemini " + model + " returned no valid JSON.")
            except urllib.error.HTTPError as exc:
                failures.append("Gemini " + model + " HTTP " + str(exc.code))
            except (urllib.error.URLError, TimeoutError) as exc:
                failures.append("Gemini " + model + " timeout/network: " + str(getattr(exc, "reason", exc))[:120])
            except (ValueError, TypeError, KeyError) as exc:
                parsed = None
                failures.append("Gemini " + model + " invalid response: " + str(exc)[:120])
    else:
        failures.append("Gemini skipped: GEMINI_API_KEY is not configured.")

    if parsed is None and openai_key:
        model = os.getenv("OPENAI_ANALYSIS_MODEL", "gpt-5-mini").strip() or "gpt-5-mini"
        payload = json.dumps({
            "model": model,
            "messages": [
                {"role": "system", "content": "You are LM AI, a cautious technical chart analyst. Follow the supplied OHLC-only constraints. Return only JSON, no Markdown."},
                {"role": "user", "content": prompt}
            ],
            "response_format": {"type": "json_object"},
            "max_completion_tokens": 4096
        }, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request("https://api.openai.com/v1/chat/completions", data=payload, headers={
            "Authorization": "Bearer " + openai_key,
            "Content-Type": "application/json",
            "Accept": "application/json"
        }, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8", errors="replace"))
            choices = data.get("choices") or []
            content = (choices[0].get("message") or {}).get("content") if choices else ""
            parsed = json.loads(content) if isinstance(content, str) and content.strip() else None
            if not isinstance(parsed, dict):
                raise RuntimeError("OpenAI returned no valid chart analysis JSON.")
        except Exception as exc:
            failures.append("OpenAI fallback failed: " + str(exc)[:180])
            parsed = None
    elif parsed is None:
        failures.append("OpenAI skipped: OPENAI_API_KEY is not configured.")

    if not isinstance(parsed, dict):
        raise RuntimeError("LM AI providers could not complete the chart analysis. " + " | ".join(failures[-6:]))

    bias = str(parsed.get("bias") or "NEUTRAL").upper()
    if bias not in {"BUY_BIAS", "SELL_BIAS", "NEUTRAL"}:
        bias = "NEUTRAL"
    status = str(parsed.get("setup_status") or "NO_TRADE").upper()
    if status not in {"POTENTIAL", "CONFIRMATION_REQUIRED", "NO_TRADE"}:
        status = "NO_TRADE"
    return {
        "bias": bias,
        "summary": str(parsed.get("summary") or "Insufficient evidence for a directional conclusion.")[:1200],
        "reasoning": [str(x)[:300] for x in (parsed.get("reasoning") or [])[:8] if str(x).strip()],
        "setup_status": status,
        "drawings": _clean_drawings(parsed.get("drawings")),
        "symbol": symbol,
        "timeframe": interval,
        "data_source": "Twelve Data",
        "candle_count": len(candles),
        "manual_execution_only": True,
        "provider_failures": failures[-4:],
    }


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _send(self, 204, {})

    def do_POST(self):
        try:
            user = verify_access_token(extract_bearer_token(self))
            uid = str(user.get("id") or "")
            if not is_owner_user(user):
                access = get_lm_analyzer_access(uid)
                if not access.get("premium_access"):
                    _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. View Plans to continue.", "reason": "subscription_required"})
                    return
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 32 * 1024:
                raise ValueError("Invalid LM AI chart request.")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            symbol = str(body.get("symbol") or "").strip().upper()
            interval = str(body.get("interval") or "15min").strip().lower()
            question = str(body.get("question") or "Analyse the current chart.").strip()
            if not SYMBOL_RE.fullmatch(symbol) or symbol not in SYMBOLS:
                raise ValueError("This instrument does not have a verified LM market-data mapping.")
            if interval not in INTERVALS:
                raise ValueError("Unsupported chart timeframe.")
            api_key = os.getenv("TWELVE_DATA_API_KEY", "").strip()
            if not api_key:
                raise RuntimeError("Live market data is not configured.")
            if claim_provider_credits(1, credit_limit=8, window_seconds=60) < 1:
                _send(self, 429, {"error": "The shared market-data refresh allowance is busy. Please retry shortly."})
                return
            source = _candles(symbol, INTERVALS[interval], api_key)
            candles = source.get("candles") or []
            if len(candles) < 20:
                raise RuntimeError("There is not enough verified candle history to analyse this chart.")
            user_drawings = _clean_drawings(body.get("user_drawings"))
            allowed_indicators = {"Bollinger Bands", "EMA", "EMA (20)", "SMA", "SMA (20)", "RSI", "MACD", "ATR", "VWAP"}
            indicators = [str(x) for x in (body.get("indicators") or [])[:10] if str(x) in allowed_indicators]
            result = _call_chart_ai(question, symbol, interval, candles, user_drawings, indicators)
            result["market_data_updated_at"] = source.get("updated_at")
            _send(self, 200, result)
        except ValueError as exc:
            _send(self, 400, {"error": str(exc)})
        except RuntimeError as exc:
            _send(self, 503, {"error": str(exc)})
        except Exception:
            _send(self, 500, {"error": "LM AI chart analysis could not be completed."})

    def log_message(self, *_args):
        return
