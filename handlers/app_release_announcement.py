"""Owner-only endpoint for broadcasting a new LM Analyzer app release."""
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

from api.user_security import (
    extract_bearer_token,
    get_supabase_service_key,
    get_supabase_url,
    is_owner_user,
    verify_access_token,
)
from api.lm_push import notify_user_ids

MAX_BODY_BYTES = 12000
MAX_USER_IDS_PER_PUSH = 200


def _respond(handler, status, payload):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    handler.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    if status != 204:
        handler.wfile.write(raw)


def _read_body(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if length < 1 or length > MAX_BODY_BYTES:
        raise ValueError("Invalid release announcement size.")
    value = json.loads(handler.rfile.read(length).decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Invalid release announcement.")
    return value


def _supabase_request(method, path, payload=None, prefer=None, extra_headers=None):
    base = get_supabase_url()
    key = get_supabase_service_key()
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    if extra_headers:
        headers.update(extra_headers)
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:600]
        raise RuntimeError("Release announcement database request failed (HTTP {}). {}".format(exc.code, detail)) from exc


def _active_user_ids():
    user_ids = set()
    offset = 0
    page_size = 1000
    while True:
        query = urllib.parse.urlencode({
            "select": "user_id",
            "active": "eq.true",
            "order": "user_id.asc",
            "limit": str(page_size),
            "offset": str(offset),
        })
        rows = _supabase_request("GET", "/rest/v1/device_tokens?" + query) or []
        for row in rows if isinstance(rows, list) else []:
            user_id = str(row.get("user_id", "")).strip()
            if user_id:
                user_ids.add(user_id)
        if not isinstance(rows, list) or len(rows) < page_size:
            break
        offset += page_size
    return sorted(user_ids)


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _respond(self, 204, {})

    def do_POST(self):
        try:
            token = extract_bearer_token(self)
            user = verify_access_token(token)
            if not isinstance(user, dict) or not is_owner_user(user):
                _respond(self, 403, {"error": "Only the LM Analyzer owner can send app-release announcements."})
                return
            created_by = str(user.get("id", "")).strip()
            if not created_by:
                _respond(self, 401, {"error": "A valid owner session is required."})
                return

            body = _read_body(self)
            version = str(body.get("version", "")).strip()
            title = str(body.get("title", "")).strip()
            message = str(body.get("body", "")).strip()
            release_url = str(body.get("release_url", "")).strip()
            if not version or len(version) > 40:
                raise ValueError("Enter a valid app version (maximum 40 characters).")
            if not title or len(title) > 100:
                raise ValueError("The release title must contain 1–100 characters.")
            if not message or len(message) > 500:
                raise ValueError("The release message must contain 1–500 characters.")
            if release_url and (not release_url.startswith("https://") or len(release_url) > 500):
                raise ValueError("Release links must be valid HTTPS URLs.")

            existing_query = urllib.parse.urlencode({"version": "eq." + version, "select": "id,status", "limit": "1"})
            existing = _supabase_request("GET", "/rest/v1/lm_app_release_announcements?" + existing_query) or []
            if existing:
                announcement = existing[0]
                existing_status = str(announcement.get("status", "")).lower()
                if existing_status in ("sending", "sent", "partial"):
                    _respond(self, 409, {"error": "An announcement for version {} is already {}.".format(version, existing_status), "existing_status": existing_status})
                    return
                announcement_id = str(announcement.get("id", ""))
                _supabase_request(
                    "PATCH",
                    "/rest/v1/lm_app_release_announcements?id=eq." + urllib.parse.quote(announcement_id, safe=""),
                    {"title": title, "body": message, "release_url": release_url or None,
                     "created_by": created_by, "status": "sending", "devices_sent": 0,
                     "devices_failed": 0, "completed_at": None},
                    prefer="return=minimal",
                )
            else:
                record = _supabase_request(
                    "POST",
                    "/rest/v1/lm_app_release_announcements",
                    {
                        "version": version,
                        "title": title,
                        "body": message,
                        "release_url": release_url or None,
                        "created_by": created_by,
                        "status": "sending",
                    },
                    prefer="return=representation",
                )
                if not isinstance(record, list) or not record:
                    raise RuntimeError("The release announcement record could not be created.")
                announcement = record[0]
                announcement_id = str(announcement.get("id", ""))

            user_ids = _active_user_ids()
            sent = failed = 0
            failure_types = {}
            try:
                for start in range(0, len(user_ids), MAX_USER_IDS_PER_PUSH):
                    batch = user_ids[start:start + MAX_USER_IDS_PER_PUSH]
                    result = notify_user_ids(
                        batch,
                        title,
                        message,
                        {
                            "type": "app_release_announcement",
                            "release_version": version,
                            "announcement_id": announcement_id,
                            "release_url": release_url or "",
                        },
                    ) or {}
                    sent += int(result.get("sent", 0) or 0)
                    failed += int(result.get("failed", 0) or 0)
                    for name, count in (result.get("failure_types") or {}).items():
                        failure_types[name] = failure_types.get(name, 0) + int(count or 0)
            except Exception:
                _supabase_request(
                    "PATCH",
                    "/rest/v1/lm_app_release_announcements?id=eq." + urllib.parse.quote(announcement_id, safe=""),
                    {"status": "failed", "devices_sent": sent, "devices_failed": failed,
                     "completed_at": datetime.now(timezone.utc).isoformat()},
                    prefer="return=minimal",
                )
                raise

            status = "sent" if sent > 0 and failed == 0 else ("partial" if sent > 0 else "failed")
            _supabase_request(
                "PATCH",
                "/rest/v1/lm_app_release_announcements?id=eq." + urllib.parse.quote(announcement_id, safe=""),
                {"status": status, "devices_sent": sent, "devices_failed": failed,
                 "completed_at": datetime.now(timezone.utc).isoformat()},
                prefer="return=minimal",
            )
            _respond(self, 200 if sent > 0 else 502, {
                "success": sent > 0,
                "version": version,
                "status": status,
                "users_with_registered_devices": len(user_ids),
                "devices_sent": sent,
                "devices_failed": failed,
                "failure_types": failure_types,
                "message": "Release announcement sent." if sent > 0 else "No registered devices accepted this release announcement.",
            })
        except ValueError as exc:
            _respond(self, 400, {"error": str(exc)})
        except Exception as exc:
            print("app release announcement failed; error_type={}".format(type(exc).__name__))
            _respond(self, 503, {"error": "App-release announcement could not be delivered. Check Firebase and Supabase server configuration."})

    def log_message(self, *_args):
        return
