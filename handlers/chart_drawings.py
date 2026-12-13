"""User-owned LM Chart drawing persistence with server-side entitlement checks."""
import json
import re
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

from api.user_security import (
    extract_bearer_token, get_supabase_service_key, get_supabase_url,
    is_owner_user, verify_access_token,
)
from api.premium_access import has_lm_analyzer_premium_access
from handlers.market_candles import SYMBOLS, INTERVALS

ALLOWED_TYPES = {
    "trendline", "horizontal_line", "ray", "rectangle", "parallel_channel",
    "fibonacci", "brush", "text", "measure", "long_position", "short_position",
    "zone", "arrow",
}
SYMBOL_RE = re.compile(r"^[A-Z0-9._-]{3,24}$")


def _request(method, path, payload=None, prefer=""):
    key = get_supabase_service_key()
    headers = {"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    req = urllib.request.Request(get_supabase_url().rstrip("/") + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else None
    except Exception as exc:
        raise RuntimeError("LM Chart drawings could not be saved or loaded.") from exc


def _send(h, status, payload):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    h.send_response(status)
    h.send_header("Content-Type", "application/json")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    h.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    if status != 204:
        h.wfile.write(raw)


def _user(h):
    user = verify_access_token(extract_bearer_token(h))
    if not isinstance(user, dict) or not user.get("id"):
        raise ValueError("A valid signed-in session is required.")
    return user


def _premium(user):
    return is_owner_user(user) or has_lm_analyzer_premium_access(str(user.get("id") or ""))


def _valid_anchor(value):
    if not isinstance(value, dict):
        return None
    try:
        price = float(value.get("price"))
        time_value = str(value.get("time") or "").strip()
        if not time_value or len(time_value) > 40 or not (price > 0 and price < 1e12):
            return None
        return {"time": time_value, "price": price}
    except (TypeError, ValueError):
        return None


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _send(self, 204, {})

    def do_GET(self):
        try:
            user = _user(self)
            from urllib.parse import parse_qs, urlsplit
            params = parse_qs(urlsplit(self.path).query)
            symbol = str((params.get("symbol") or [""])[0]).strip().upper()
            timeframe = str((params.get("timeframe") or [""])[0]).strip().lower()
            query = {"user_id": "eq." + str(user["id"]), "select": "id,symbol,timeframe,drawing_type,created_by,anchors,style,created_at,updated_at", "order": "created_at.asc", "limit": "500"}
            if symbol:
                if symbol not in SYMBOLS or not SYMBOLS.get(symbol):
                    raise ValueError("Unsupported market symbol.")
                query["symbol"] = "eq." + symbol
            if timeframe:
                if timeframe not in INTERVALS:
                    raise ValueError("Unsupported chart timeframe.")
                query["timeframe"] = "eq." + timeframe
            rows = _request("GET", "/rest/v1/lm_chart_drawings?" + urllib.parse.urlencode(query))
            _send(self, 200, {"drawings": rows if isinstance(rows, list) else []})
        except ValueError as exc:
            _send(self, 401, {"error": str(exc)})
        except Exception as exc:
            _send(self, 503, {"error": str(exc) or "LM Chart drawings are unavailable."})

    def do_POST(self):
        try:
            user = _user(self)
            if not _premium(user):
                _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. View Plans to save chart drawings.", "code": "subscription_required"})
                return
            size = int(self.headers.get("Content-Length", "0") or "0")
            if size <= 0 or size > 24 * 1024:
                raise ValueError("Invalid drawing request.")
            body = json.loads(self.rfile.read(size).decode("utf-8"))
            symbol = str(body.get("symbol") or "").strip().upper()
            timeframe = str(body.get("timeframe") or "").strip().lower()
            kind = str(body.get("drawing_type") or "").strip().lower()
            created_by = str(body.get("created_by") or "user").strip().lower()
            if symbol not in SYMBOLS or not SYMBOLS.get(symbol) or not SYMBOL_RE.fullmatch(symbol):
                raise ValueError("This instrument has no verified market-data mapping.")
            if timeframe not in INTERVALS:
                raise ValueError("Unsupported chart timeframe.")
            if kind not in ALLOWED_TYPES or created_by not in {"user", "lm_ai"}:
                raise ValueError("Unsupported chart drawing type.")
            anchors_raw = body.get("anchors") or []
            if not isinstance(anchors_raw, list) or len(anchors_raw) > 20:
                raise ValueError("Invalid drawing anchors.")
            anchors = [_valid_anchor(item) for item in anchors_raw]
            if any(item is None for item in anchors):
                raise ValueError("A drawing anchor is invalid.")
            if kind in {"trendline", "ray", "rectangle", "parallel_channel", "fibonacci", "measure", "arrow", "brush", "long_position", "short_position"} and len(anchors) < 2:
                raise ValueError("This drawing requires two chart anchors.")
            style = body.get("style") or {}
            if not isinstance(style, dict):
                raise ValueError("Invalid drawing style.")
            style = {str(k)[:40]: v for k, v in list(style.items())[:20] if isinstance(v, (str, int, float, bool))}
            payload = {
                "user_id": str(user["id"]), "symbol": symbol, "timeframe": timeframe,
                "drawing_type": kind, "created_by": created_by, "anchors": anchors,
                "style": style,
            }
            rows = _request("POST", "/rest/v1/lm_chart_drawings", payload, prefer="return=representation")
            if not isinstance(rows, list) or not rows:
                raise RuntimeError("The drawing was not saved.")
            _send(self, 201, {"success": True, "drawing": rows[0]})
        except ValueError as exc:
            _send(self, 400, {"error": str(exc)})
        except Exception as exc:
            _send(self, 503, {"error": str(exc) or "The chart drawing could not be saved."})

    def do_DELETE(self):
        try:
            user = _user(self)
            if not _premium(user):
                _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. View Plans to manage chart drawings.", "code": "subscription_required"})
                return
            from urllib.parse import parse_qs, urlsplit
            params = parse_qs(urlsplit(self.path).query)
            drawing_id = str((params.get("id") or [""])[0]).strip()
            if not drawing_id:
                raise ValueError("A drawing id is required.")
            query = urllib.parse.urlencode({"id": "eq." + drawing_id, "user_id": "eq." + str(user["id"]), "select": "id"})
            rows = _request("DELETE", "/rest/v1/lm_chart_drawings?" + query, prefer="return=representation")
            _send(self, 200, {"deleted": bool(rows), "id": drawing_id})
        except ValueError as exc:
            _send(self, 400, {"error": str(exc)})
        except Exception as exc:
            _send(self, 503, {"error": str(exc) or "The chart drawing could not be deleted."})

    def log_message(self, *_args):
        return
