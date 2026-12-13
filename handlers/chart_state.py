"""Per-user LM Chart watchlist, favourites and movable-toolbar preferences."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler

from api.user_security import extract_bearer_token, get_supabase_service_key, get_supabase_url, verify_access_token, is_owner_user
from api.premium_access import has_lm_analyzer_premium_access
from handlers.market_candles import SYMBOLS

TABLE = "lm_chart_user_state"
VALID_SYMBOL = re.compile(r"^[A-Z0-9._-]{3,24}$")
VALID_DRAWINGS = {
    "trendline", "horizontal_line", "ray", "vertical_line", "rectangle",
    "parallel_channel", "fibonacci", "brush", "text", "measure",
    "long_position", "short_position",
}
VALID_POSITIONS = {"bottom", "left", "right"}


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
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raise RuntimeError("LM Chart preferences could not be saved.") from exc
    except Exception as exc:
        raise RuntimeError("LM Chart preferences are temporarily unavailable.") from exc


def _send(h, code, value):
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    h.send_response(code)
    h.send_header("Content-Type", "application/json")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    h.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    if code != 204:
        h.wfile.write(raw)


def _user(h):
    return verify_access_token(extract_bearer_token(h))


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _send(self, 204, {})

    def do_GET(self):
        try:
            user = _user(self)
            uid = urllib.parse.quote(str(user["id"]), safe="")
            rows = _request("GET", "/rest/v1/" + TABLE + "?user_id=eq." + uid + "&select=watchlist_symbols,drawing_favorites,toolbar_position,toolbar_offset_x,toolbar_offset_y,updated_at&limit=1")
            row = rows[0] if isinstance(rows, list) and rows else {}
            _send(self, 200, {
                "watchlist_symbols": row.get("watchlist_symbols") or ["EURUSD","GBPUSD","USDJPY","XAUUSD","BTCUSD","ETHUSD","AUDJPY"],
                "drawing_favorites": row.get("drawing_favorites") or ["trendline","horizontal_line","rectangle","fibonacci"],
                "toolbar_position": row.get("toolbar_position") or "bottom",
                "toolbar_offset_x": row.get("toolbar_offset_x", 0),
                "toolbar_offset_y": row.get("toolbar_offset_y", 0),
                "updated_at": row.get("updated_at"),
            })
        except ValueError as exc:
            _send(self, 401, {"error": str(exc)})
        except Exception as exc:
            _send(self, 503, {"error": str(exc) or "LM Chart preferences are unavailable."})

    def do_POST(self):
        try:
            user = _user(self)
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 32 * 1024:
                raise ValueError("Invalid LM Chart preference request.")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not is_owner_user(user) and not has_lm_analyzer_premium_access(str(user.get("id") or "")):
                _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. View Plans to update your chart workspace.", "code": "subscription_required"})
                return
            symbols = body.get("watchlist_symbols", ["EURUSD","GBPUSD","USDJPY","XAUUSD","BTCUSD","ETHUSD","AUDJPY"])
            drawings = body.get("drawing_favorites", ["trendline","horizontal_line","rectangle","fibonacci"])
            position = str(body.get("toolbar_position") or "bottom")
            if not isinstance(symbols, list) or not 1 <= len(symbols) <= 100:
                raise ValueError("Choose between 1 and 100 watchlist symbols.")
            symbols = list(dict.fromkeys(str(x).strip().upper() for x in symbols))
            if any(not VALID_SYMBOL.fullmatch(x) or x not in SYMBOLS or not SYMBOLS.get(x) for x in symbols):
                raise ValueError("A watchlist symbol is invalid or has no verified market-data mapping.")
            if not isinstance(drawings, list) or len(drawings) > 20:
                raise ValueError("The drawing favourites list is invalid.")
            drawings = list(dict.fromkeys(str(x).strip().lower() for x in drawings))
            if any(x not in VALID_DRAWINGS for x in drawings):
                raise ValueError("A drawing favourite is unsupported.")
            if position not in VALID_POSITIONS:
                raise ValueError("Choose a valid drawing toolbar position.")
            uid = str(user["id"])
            payload = {
                "user_id": uid,
                "watchlist_symbols": symbols,
                "drawing_favorites": drawings,
                "toolbar_position": position,
                "toolbar_offset_x": max(-1000, min(1000, int(body.get("toolbar_offset_x", 0)))),
                "toolbar_offset_y": max(-2000, min(2000, int(body.get("toolbar_offset_y", 0)))),
                "updated_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            rows = _request("POST", "/rest/v1/" + TABLE + "?on_conflict=user_id", payload, prefer="resolution=merge-duplicates,return=representation")
            _send(self, 200, {"success": True, "state": rows[0] if isinstance(rows, list) and rows else payload})
        except ValueError as exc:
            _send(self, 400, {"error": str(exc)})
        except Exception as exc:
            _send(self, 503, {"error": str(exc) or "LM Chart preferences could not be saved."})

    def log_message(self, *_args):
        return
