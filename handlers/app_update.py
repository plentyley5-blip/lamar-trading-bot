"""Public LM Analyzer APK update manifest and owner-only release publisher.

The endpoint never accepts an APK upload. The owner hosts the signed APK at an
HTTPS URL, then publishes its URL, SHA-256, package/version metadata here.
"""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlsplit

from api.user_security import (
    extract_bearer_token,
    get_supabase_service_key,
    get_supabase_url,
    is_owner_user,
    verify_access_token,
)

PACKAGE_NAME = "com.lamanalyzer.app"
MAX_BODY_BYTES = 20000
MAX_APK_BYTES = 250 * 1024 * 1024
MAX_USER_IDS_PER_PUSH = 200
SHA256_RE = re.compile(r"^[a-fA-F0-9]{64}$")


def _respond(handler, status, payload):
    raw = b"" if status == 204 else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store, max-age=0")
    handler.send_header("Pragma", "no-cache")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    if status != 204:
        handler.wfile.write(raw)


def _read_body(handler):
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid request size.") from exc
    if length < 1 or length > MAX_BODY_BYTES:
        raise ValueError("Invalid update release request size.")
    try:
        value = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("The update release request must be valid JSON.") from exc
    if not isinstance(value, dict):
        raise ValueError("The update release request must be a JSON object.")
    return value


def _supabase_request(method, path, payload=None, prefer=None):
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
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError("Update database request failed (HTTP {}). {}".format(exc.code, detail)) from exc


def _whole_number(value, label):
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(label + " must be a whole number.")
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value.strip()):
        raise ValueError(label + " must be a whole number.")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(label + " must be a whole number.") from exc


def validate_release_payload(body):
    package_name = str(body.get("package_name") or PACKAGE_NAME).strip()
    if package_name != PACKAGE_NAME:
        raise ValueError("The package name must be " + PACKAGE_NAME + ".")

    version_code = _whole_number(body.get("version_code"), "Version code")
    min_supported = _whole_number(body.get("min_supported_version_code", 1), "Minimum supported version code")
    apk_size = _whole_number(body.get("apk_size_bytes"), "APK size")

    if version_code < 1 or version_code > 2147483647:
        raise ValueError("Version code must be between 1 and 2147483647.")
    if min_supported < 1 or min_supported > version_code:
        raise ValueError("Minimum supported version code must be between 1 and the release version code.")
    if apk_size < 1 or apk_size > MAX_APK_BYTES:
        raise ValueError("APK size must be between 1 byte and 250 MB.")

    version_name = str(body.get("version_name") or "").strip()
    if not version_name or len(version_name) > 40:
        raise ValueError("Enter a version name containing 1–40 characters.")

    apk_url = str(body.get("apk_url") or "").strip()
    parsed = urlsplit(apk_url)
    if (
        len(apk_url) > 2000
        or parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("The APK URL must be a valid HTTPS URL.")

    apk_sha256 = str(body.get("apk_sha256") or "").strip().lower()
    if not SHA256_RE.fullmatch(apk_sha256):
        raise ValueError("Enter the APK's 64-character SHA-256 checksum.")

    release_notes = str(body.get("release_notes") or "").strip()
    if not release_notes or len(release_notes) > 3000:
        raise ValueError("Release notes must contain 1–3000 characters.")

    force_update = body.get("force_update", False)
    notify_users = body.get("notify_users", False)
    if not isinstance(force_update, bool) or not isinstance(notify_users, bool):
        raise ValueError("force_update and notify_users must be true or false.")

    return {
        "package_name": PACKAGE_NAME,
        "version_code": version_code,
        "version_name": version_name,
        "min_supported_version_code": min_supported,
        "force_update": force_update,
        "release_notes": release_notes,
        "apk_url": apk_url,
        "apk_sha256": apk_sha256,
        "apk_size_bytes": apk_size,
        "status": "published",
        "is_active": True,
    }


def public_manifest(row, current_version_code):
    latest_code = int(row.get("version_code") or 0)
    minimum_code = int(row.get("min_supported_version_code") or 1)
    update_available = latest_code > current_version_code
    return {
        "package_name": row.get("package_name") or PACKAGE_NAME,
        "version_code": latest_code,
        "version_name": row.get("version_name") or "",
        "min_supported_version_code": minimum_code,
        "force_update": bool(row.get("force_update")) or current_version_code < minimum_code,
        "release_notes": row.get("release_notes") or "",
        "apk_url": row.get("apk_url") or "",
        "apk_sha256": row.get("apk_sha256") or "",
        "apk_size_bytes": int(row.get("apk_size_bytes") or 0),
        "published_at": row.get("published_at"),
        "update_available": update_available,
    }


def _active_user_ids():
    ids = set()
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
            user_id = str(row.get("user_id") or "").strip()
            if user_id:
                ids.add(user_id)
        if not isinstance(rows, list) or len(rows) < page_size:
            break
        offset += page_size
    return sorted(ids)


def _notify_release(row):
    from api.lm_push import notify_user_ids

    user_ids = _active_user_ids()
    sent = failed = 0
    failures = {}
    for start in range(0, len(user_ids), MAX_USER_IDS_PER_PUSH):
        result = notify_user_ids(
            user_ids[start:start + MAX_USER_IDS_PER_PUSH],
            "LM Analyzer update available",
            "Version {} is ready. Tap to open LM Analyzer and install the verified update.".format(row["version_name"]),
            {
                "type": "app_update_available",
                "notification_target": "update_center",
                "update_available": "true",
                "package_name": row.get("package_name") or PACKAGE_NAME,
                "release_version": row["version_name"],
                "release_version_code": str(row["version_code"]),
                "min_supported_version_code": str(row.get("min_supported_version_code") or 1),
                "force_update": str(bool(row.get("force_update", False))).lower(),
            },
        ) or {}
        sent += int(result.get("sent", 0) or 0)
        failed += int(result.get("failed", 0) or 0)
        for name, count in (result.get("failure_types") or {}).items():
            failures[name] = failures.get(name, 0) + int(count or 0)
    return {
        "registered_users": len(user_ids),
        "devices_sent": sent,
        "devices_failed": failed,
        "failure_types": failures,
    }


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _respond(self, 204, {})

    def do_GET(self):
        try:
            query = urllib.parse.parse_qs(urlsplit(self.path).query)
            package_name = str((query.get("package_name") or [PACKAGE_NAME])[0]).strip()
            if package_name != PACKAGE_NAME:
                _respond(self, 400, {"error": "Unsupported application package."})
                return
            try:
                current_code = int((query.get("version_code") or ["0"])[0])
            except (TypeError, ValueError):
                _respond(self, 400, {"error": "version_code must be a whole number."})
                return
            if current_code < 0:
                _respond(self, 400, {"error": "version_code cannot be negative."})
                return

            params = urllib.parse.urlencode({
                "select": "package_name,version_code,version_name,min_supported_version_code,force_update,release_notes,apk_url,apk_sha256,apk_size_bytes,published_at",
                "status": "eq.published",
                "is_active": "eq.true",
                "order": "version_code.desc",
                "limit": "1",
            })
            rows = _supabase_request("GET", "/rest/v1/lm_app_updates?" + params) or []
            if not isinstance(rows, list) or not rows:
                _respond(self, 200, {"success": True, "update_available": False, "update": None})
                return
            manifest = public_manifest(rows[0], current_code)
            _respond(self, 200, {
                "success": True,
                "update_available": manifest["update_available"],
                "update": manifest,
            })
        except Exception as exc:
            print("app update check failed; error_type={}".format(type(exc).__name__))
            _respond(self, 503, {"success": False, "error": "The update service is temporarily unavailable."})

    def do_POST(self):
        try:
            user = verify_access_token(extract_bearer_token(self))
            if not isinstance(user, dict) or not is_owner_user(user):
                _respond(self, 403, {"error": "Only the LM Analyzer owner can publish app updates."})
                return
            created_by = str(user.get("id") or "").strip()
            if not created_by:
                _respond(self, 401, {"error": "A valid owner session is required."})
                return

            body = _read_body(self)
            release = validate_release_payload(body)

            latest_query = urllib.parse.urlencode({
                "select": "version_code",
                "status": "eq.published",
                "is_active": "eq.true",
                "order": "version_code.desc",
                "limit": "1",
            })
            latest = _supabase_request("GET", "/rest/v1/lm_app_updates?" + latest_query) or []
            if latest and release["version_code"] <= int(latest[0].get("version_code") or 0):
                _respond(self, 409, {"error": "The new version code must be higher than the currently published release."})
                return

            release["created_by"] = created_by
            release["published_at"] = datetime.now(timezone.utc).isoformat()
            record = _supabase_request(
                "POST",
                "/rest/v1/lm_app_updates",
                release,
                prefer="return=representation",
            )
            if not isinstance(record, list) or not record:
                raise RuntimeError("The update release record could not be created.")
            saved = record[0]

            # Retire prior active rows only after the new release is safely stored.
            saved_id = str(saved.get("id") or "")
            retire_warning = None
            if saved_id:
                try:
                    _supabase_request(
                        "PATCH",
                        "/rest/v1/lm_app_updates?id=neq." + urllib.parse.quote(saved_id, safe="") + "&is_active=eq.true",
                        {"is_active": False, "status": "retired"},
                        prefer="return=minimal",
                    )
                except Exception as exc:
                    # The newly published, higher version remains the latest manifest.
                    # Report the cleanup warning without misreporting a saved release as failed.
                    retire_warning = "Prior release cleanup failed ({})".format(type(exc).__name__)

            notification = {"requested": bool(body.get("notify_users", False))}
            if notification["requested"]:
                try:
                    notification.update(_notify_release(saved))
                except Exception as exc:
                    notification.update({
                        "success": False,
                        "error": "Release published, but push delivery failed ({})".format(type(exc).__name__),
                    })
            else:
                notification["message"] = "Push notification was not requested."

            _respond(self, 201, {
                "success": True,
                "message": "LM Analyzer update published.",
                "release": {
                    "package_name": saved.get("package_name", PACKAGE_NAME),
                    "version_code": saved.get("version_code"),
                    "version_name": saved.get("version_name"),
                    "force_update": saved.get("force_update"),
                    "apk_sha256": saved.get("apk_sha256"),
                    "apk_size_bytes": saved.get("apk_size_bytes"),
                },
                "notification": notification,
                "warning": retire_warning,
            })
        except ValueError as exc:
            _respond(self, 400, {"error": str(exc)})
        except Exception as exc:
            print("app update publish failed; error_type={}".format(type(exc).__name__))
            _respond(self, 503, {"error": "The update could not be published. Check the update table and server configuration."})

    def log_message(self, *_args):
        return
