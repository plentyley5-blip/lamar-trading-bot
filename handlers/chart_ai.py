"""Premium, chart-aware LM AI analysis over server-fetched OHLC candles."""
import json
import math
import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler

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
                    t, p = int(anchor["time"]), float(anchor["price"])
                    if t <= 0 or not math.isfinite(p) or p <= 0:
                        raise ValueError()
                    safe.append({"time": t, "price": p})
                item["anchors"] = safe
            except Exception:
                continue
        result.append(item)
    return result


def _call_gemini(question, symbol, interval, candles, user_drawings=None, indicators=None):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("LM AI is not configured.")
    model = os.getenv("LM_CHART_AI_MODEL", "gemini-3.5-flash-lite").strip()
    url = "https://generativelanguage.googleapis.com/v1beta/models/" + model + ":generateContent"
    prompt = (
        "You are LM AI, a cautious technical chart analyst. Analyse ONLY the supplied OHLC candle data. "
        "Do not invent market prices, indicators, volume, news or order flow. This is decision support, not a guarantee. "
        "Return JSON with keys bias (BUY_BIAS, SELL_BIAS, NEUTRAL), summary, reasoning (array of short strings), "
        "setup_status (POTENTIAL, CONFIRMATION_REQUIRED, NO_TRADE), and drawings (array). "
        "Allowed drawings: {type:'horizontal_line',price,label}; {type:'zone',high,low,label}; "
        "{type:'trendline',anchors:[{time,price},{time,price}],label}; {type:'arrow',anchors:[...],label}; "
        "{type:'text',label}. Use numeric prices copied or derived only from supplied candles. "
        "Do not force a setup. If evidence is insufficient return NEUTRAL and NO_TRADE. "
        "Symbol: " + symbol + "; timeframe: " + interval + ". User request: " + question[:1800]
        + ". Existing chart drawings and selected indicators (treat as user context, not verified market facts): "
        + json.dumps({"drawings": user_drawings or [], "indicators": indicators or []}, separators=(",", ":"))
        + ". OHLC candles (oldest first): " + json.dumps(candles[-100:], separators=(",", ":"))
    )
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.15, "responseMimeType": "application/json"}
    }, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=payload, headers={
        "x-goog-api-key": key, "Content-Type": "application/json", "Accept": "application/json"
    }, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=40) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("LM AI provider returned HTTP " + str(exc.code) + ".") from exc
    except Exception as exc:
        raise RuntimeError("LM AI is temporarily unavailable.") from exc
    text = ""
    for candidate in data.get("candidates", []):
        for part in (candidate.get("content") or {}).get("parts", []):
            text += str(part.get("text") or "")
    try:
        parsed = json.loads(text)
    except Exception as exc:
        raise RuntimeError("LM AI returned an incomplete analysis.") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("LM AI returned an invalid analysis.")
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
            allowed_indicators = {"Bollinger Bands", "EMA", "SMA", "RSI", "MACD", "ATR", "VWAP"}
            indicators = [str(x) for x in (body.get("indicators") or [])[:10] if str(x) in allowed_indicators]
            result = _call_gemini(question, symbol, interval, candles, user_drawings, indicators)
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
