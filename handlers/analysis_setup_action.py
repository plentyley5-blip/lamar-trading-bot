"""Authenticated API for the Analyzer's current chart setup tracker.

The tracker records user-confirmed workflow state, not broker executions.
All broker fills and closes must still be verified in MT5.
"""
import json
import urllib.parse
from http.server import BaseHTTPRequestHandler

from analysis_common import json_response, validate_instrument
from api.user_security import extract_bearer_token, verify_access_token, is_owner_user
from api.premium_access import has_lm_analyzer_premium_access
from handlers.chart_trade_plan import (
    apply_chart_setup_action,
    load_chart_setup_for_ui,
)

MAX_BODY = 8_000
ALLOWED_ACTIONS = {
    "INITIALIZE_CLEAN",
    "CONFIRM_TAKEN",
    "DISMISS_RECOMMENDATION",
    "CANCEL_PENDING",
    "CONFIRM_NO_ACTIVE",
}


def _user(handler):
    token = extract_bearer_token(handler)
    user = verify_access_token(token)
    user_id = str((user or {}).get("id", "")).strip()
    if not user_id:
        raise PermissionError("A valid signed-in session is required.")
    return user_id


def _read_body(handler):
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid request length.") from exc
    if length <= 0 or length > MAX_BODY:
        raise ValueError("The request is empty or too large.")
    try:
        payload = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid request JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid request.")
    return payload


def _instrument(value):
    symbol = str(value or "").strip().upper()
    validate_instrument(symbol)
    return symbol


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        json_response(self, 204, {})

    def do_GET(self):
        try:
            user_id = _user(self)
            params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            instrument = _instrument((params.get("instrument") or [""])[0])
            setup = load_chart_setup_for_ui(user_id, instrument)
            json_response(self, 200, {"setup": setup})
        except PermissionError as exc:
            json_response(self, 401, {"error": str(exc)})
        except ValueError as exc:
            json_response(self, 400, {"error": str(exc)})
        except RuntimeError as exc:
            json_response(self, 503, {"error": str(exc)})
        except Exception as exc:
            print("analysis_setup_action GET failed:", type(exc).__name__)
            json_response(self, 500, {"error": "The current chart setup could not be loaded."})

    def do_POST(self):
        try:
            user = verify_access_token(extract_bearer_token(self))
            user_id = str((user or {}).get("id") or "").strip()
            if not user_id:
                raise PermissionError("A valid signed-in session is required.")
            if not is_owner_user(user) and not has_lm_analyzer_premium_access(user_id):
                json_response(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. View Plans to update chart setup actions.", "code": "subscription_required"})
                return
            payload = _read_body(self)
            instrument = _instrument(payload.get("instrument"))
            action = str(payload.get("action", "")).strip().upper()
            if action not in ALLOWED_ACTIONS:
                raise ValueError("Unsupported chart setup action.")
            result = apply_chart_setup_action(user_id, instrument, action)
            json_response(self, 200, {
                "status": "confirmed",
                "setup_status": result.get("setup_status", "CLEAR"),
                "message": str(result.get("message") or "The chart setup was updated.")[:400],
            })
        except PermissionError as exc:
            json_response(self, 401, {"error": str(exc)})
        except ValueError as exc:
            json_response(self, 400, {"error": str(exc)})
        except RuntimeError as exc:
            json_response(self, 503, {"error": str(exc)})
        except Exception as exc:
            print("analysis_setup_action POST failed:", type(exc).__name__)
            json_response(self, 500, {"error": "The chart setup could not be updated."})

    def log_message(self, *_args):
        return
