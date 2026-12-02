"""Explicit user confirmation for cancelling/closing a tracked chart setup.

The chart AI cannot inspect a broker account. This endpoint lets the signed-in
user confirm that they manually cancelled a pending order or closed an active
position in MT5 before LM Analyzer starts tracking a fresh setup.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler
from datetime import datetime, timezone

from analysis_common import json_response, validate_instrument
from api.user_security import (
    extract_bearer_token,
    get_supabase_service_key,
    get_supabase_url,
    verify_access_token,
)


def _db_request(method, path, payload=None):
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if method in {"POST", "PATCH"}:
        headers["Prefer"] = "return=representation" if method == "PATCH" else "resolution=ignore-duplicates,return=representation"
    data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        print("Chart setup action storage error:", exc.code, detail)
        raise RuntimeError("The saved chart setup could not be updated.") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError("Chart setup storage is temporarily unavailable.") from exc


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        json_response(self, 204, {})

    def do_GET(self):
        try:
            user = verify_access_token(extract_bearer_token(self))
            user_id = str(user.get("id", "")).strip() if isinstance(user, dict) else ""
            if not user_id:
                json_response(self, 401, {"error": "A valid signed-in account is required."})
                return
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            instrument = validate_instrument((params.get("instrument") or [""])[0])
            query = urllib.parse.urlencode({
                "user_id": "eq." + user_id,
                "instrument": "eq." + instrument,
                "select": "*",
                "limit": "1",
            })
            rows = _db_request("GET", "/rest/v1/lm_chart_trade_setups?" + query)
            if not isinstance(rows, list):
                raise RuntimeError("Chart setup storage returned an invalid response.")
            setup = rows[0] if rows else None
            if isinstance(setup, dict) and str(setup.get("status", "")).upper() == "PENDING":
                raw_expiry = str(setup.get("expires_at") or "").strip()
                try:
                    expiry = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    expiry = None
                if expiry is not None and datetime.now(timezone.utc) >= expiry.astimezone(timezone.utc):
                    updated_at = datetime.now(timezone.utc).isoformat()
                    patch_query = urllib.parse.urlencode({
                        "id": "eq." + str(setup.get("id", "")),
                        "updated_at": "eq." + str(setup.get("updated_at", "")),
                        "select": "*",
                    })
                    changed = _db_request("PATCH", "/rest/v1/lm_chart_trade_setups?" + patch_query, {
                        "status": "CANCEL_REQUIRED",
                        "updated_at": updated_at,
                        "revision": int(setup.get("revision") or 1) + 1,
                    })
                    if isinstance(changed, list) and changed:
                        setup = changed[0]
            json_response(self, 200, {
                "instrument": instrument,
                "setup": setup,
            })
        except ValueError as exc:
            json_response(self, 400, {"error": str(exc)})
        except RuntimeError as exc:
            json_response(self, 503, {"error": str(exc)})
        except Exception:
            json_response(self, 500, {"error": "The tracked chart setup could not be loaded."})

    def do_POST(self):
        try:
            user = verify_access_token(extract_bearer_token(self))
            user_id = str(user.get("id", "")).strip() if isinstance(user, dict) else ""
            if not user_id:
                json_response(self, 401, {"error": "A valid signed-in account is required."})
                return

            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 8000:
                json_response(self, 400, {"error": "Invalid setup action request."})
                return
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            instrument = validate_instrument(body.get("instrument"))
            action = str(body.get("action", "")).strip().upper()
            if action not in {"INITIALIZE_CLEAN", "CANCEL_PENDING", "CONFIRM_CLOSED", "DISMISS_RECOMMENDATION", "CONFIRM_TAKEN", "CONFIRM_NO_ACTIVE"}:
                json_response(self, 400, {"error": "Unsupported chart setup action."})
                return

            query = urllib.parse.urlencode({
                "user_id": "eq." + user_id,
                "instrument": "eq." + instrument,
                "select": "*",
                "limit": "1",
            })
            rows = _db_request("GET", "/rest/v1/lm_chart_trade_setups?" + query)
            if not isinstance(rows, list):
                raise RuntimeError("Chart setup storage returned an invalid response.")

            if action == "INITIALIZE_CLEAN":
                if rows:
                    current = rows[0]
                    state = str(current.get("status", "")).upper()
                    if state == "CLEAR":
                        json_response(self, 200, {
                            "status": "confirmed",
                            "instrument": instrument,
                            "setup_status": "CLEAR",
                            "message": "MT5 reconciliation was already completed for this instrument.",
                        })
                    else:
                        json_response(self, 409, {
                            "error": "A tracked setup already exists. Resolve it before initializing a clean baseline."
                        })
                    return
                confirmed_at = datetime.now(timezone.utc).isoformat()
                clean_payload = {
                    "setup_id": str(uuid.uuid4()),
                    "user_id": user_id,
                    "instrument": instrument,
                    "trade_focus": "DAY TRADE",
                    "status": "CLEAR",
                    "direction": "NONE",
                    "order_type": "NONE",
                    "entry": None,
                    "stop_loss": None,
                    "take_profit_1": None,
                    "take_profit_2": None,
                    "expires_at": None,
                    "last_chart_bar_time": "",
                    "last_observed_current_price": None,
                    "last_observed_15m_high": None,
                    "last_observed_15m_low": None,
                    "last_job_nonce": "user-confirmed-clean-" + str(uuid.uuid4()),
                    "revision": 1,
                    "metadata": {
                        "clean_baseline": True,
                        "user_confirmation": {
                            "action": "INITIALIZE_CLEAN",
                            "confirmed_at": confirmed_at,
                            "note": "User confirmed no earlier LM Analyzer pending order or open position remains in MT5 for this instrument.",
                        },
                    },
                }
                created = _db_request(
                    "POST",
                    "/rest/v1/lm_chart_trade_setups?on_conflict=user_id,instrument",
                    clean_payload,
                )
                if not isinstance(created, list) or not created:
                    json_response(self, 409, {
                        "error": "Another request initialized or changed this instrument. Refresh the setup panel before continuing."
                    })
                    return
                json_response(self, 200, {
                    "status": "confirmed",
                    "instrument": instrument,
                    "setup_status": "CLEAR",
                    "message": "MT5 reconciliation saved. No older active LM Analyzer order or position was declared. You may now request a fresh chart setup.",
                })
                return

            if not rows:
                json_response(self, 404, {"error": "No tracked setup exists for this instrument."})
                return
            current = rows[0]
            state = str(current.get("status", "")).upper()

            if action == "CANCEL_PENDING":
                if state not in {"PENDING", "CANCEL_REQUIRED"}:
                    json_response(self, 409, {"error": "This setup is not a pending order. Cancel or confirm that it was never placed in MT5."})
                    return
                next_state = "CANCELLED"
                confirmation = "User confirmed that no active pending order or position remains in MT5."
            elif action == "DISMISS_RECOMMENDATION":
                if state != "RECOMMENDED":
                    json_response(self, 409, {"error": "Only an untaken market recommendation can be dismissed."})
                    return
                next_state = "CANCELLED"
                confirmation = "User confirmed that this market recommendation was not taken."
            elif action == "CONFIRM_TAKEN":
                if state != "RECOMMENDED":
                    json_response(self, 409, {"error": "Only a market recommendation can be confirmed as taken."})
                    return
                next_state = "TRIGGERED"
                confirmation = "User confirmed that they placed the recommended market trade in MT5."
            elif action == "CONFIRM_NO_ACTIVE":
                if state not in {"TRIGGERED", "TARGET1_REACHED", "TARGET2_REACHED", "STOP_CONFIRM_REQUIRED"}:
                    json_response(self, 409, {"error": "This setup is not awaiting confirmation that all broker orders/positions are closed."})
                    return
                next_state = "CLOSED"
                confirmation = "User confirmed that no active order or position remains in MT5."
            else:
                if state not in {"RECOMMENDED", "TRIGGERED", "TARGET1_REACHED", "TARGET2_REACHED", "STOP_CONFIRM_REQUIRED"}:
                    json_response(self, 409, {"error": "This setup is not recorded as an active/reached position."})
                    return
                next_state = "CLOSED"
                confirmation = "User confirmed that the position was closed in MT5."

            metadata = current.get("metadata") if isinstance(current.get("metadata"), dict) else {}
            metadata = dict(metadata)
            metadata["user_confirmation"] = {
                "action": action,
                "confirmed_at": datetime.now(timezone.utc).isoformat(),
            }
            patch_query = urllib.parse.urlencode({
                "id": "eq." + str(current.get("id", "")),
                "updated_at": "eq." + str(current.get("updated_at", "")),
                "select": "id,status,revision",
            })
            updated = _db_request("PATCH", "/rest/v1/lm_chart_trade_setups?" + patch_query, {
                "status": next_state,
                "metadata": metadata,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "revision": int(current.get("revision") or 1) + 1,
            })
            if not isinstance(updated, list) or not updated:
                json_response(self, 409, {"error": "This setup changed during confirmation. Refresh it and try again."})
                return

            json_response(self, 200, {
                "status": "confirmed",
                "instrument": instrument,
                "setup_status": next_state,
                "message": confirmation + " LM Analyzer can now evaluate a distinct new setup on a newer chart.",
            })
        except ValueError as exc:
            json_response(self, 400, {"error": str(exc)})
        except RuntimeError as exc:
            json_response(self, 503, {"error": str(exc)})
        except Exception:
            json_response(self, 500, {"error": "The chart setup action could not be completed."})

    def log_message(self, *_args):
        return
