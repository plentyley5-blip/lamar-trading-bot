import json
import os
import urllib.error
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from http.server import BaseHTTPRequestHandler

from api.user_security import (
    get_supabase_anon_key,
    get_supabase_service_key,
    get_supabase_url,
    is_owner_user,
    verify_access_token,
)


def json_response(handler, status_code, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status_code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except Exception:
        pass


def _request(url, method="GET", payload=None, headers=None, timeout=20):
    body = None
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request_headers["Content-Type"] = "application/json"

    request = urllib.request.Request(
        url,
        data=body,
        headers=request_headers,
        method=method,
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except Exception:
            data = {"error": raw}
        raise RuntimeError(json.dumps(data, ensure_ascii=False)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("The authentication service is temporarily unavailable.") from exc


def _service_headers():
    key = get_supabase_service_key()
    return {
        "apikey": key,
        "Authorization": "Bearer " + key,
    }


def _anon_headers():
    key = get_supabase_anon_key()
    return {
        "apikey": key,
    }


def _is_support_agent(user_id):
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    query = urllib.parse.urlencode({"user_id": "eq." + str(user_id), "select": "user_id", "limit": "1"})
    request = urllib.request.Request(
        base + "/rest/v1/support_agents?" + query,
        headers={"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            rows = json.loads(response.read().decode("utf-8", errors="replace") or "[]")
        return isinstance(rows, list) and bool(rows)
    except Exception:
        return False


def _profile_avatar_url(path):
    path = str(path or "").strip().lstrip("/")
    if not path or not path.startswith("avatars/"):
        return ""
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    encoded_path = urllib.parse.quote(path, safe="/")
    payload = json.dumps({"expiresIn": 86400}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        base + "/storage/v1/object/sign/lm-community-media/" + encoded_path,
        data=payload,
        headers={"apikey": key, "Authorization": "Bearer " + key,
                 "Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
        signed = str(result.get("signedURL") or result.get("signedUrl") or "").strip()
        if signed.startswith(("https://", "http://")):
            return signed
        if signed.startswith("/"):
            return base + (signed if signed.startswith("/storage/v1/") else "/storage/v1" + signed)
        return base + "/storage/v1/" + signed if signed else ""
    except Exception:
        return ""


def _profile_row(user_id):
    url = (
        get_supabase_url()
        + "/rest/v1/profiles?id=eq."
        + urllib.parse.quote(str(user_id), safe="")
        + "&select=id,full_name,email,avatar_path,daily_analysis_count,last_analysis_date,created_at,trial_started_at"
        + "&limit=1"
    )
    data = _request(url, headers=_service_headers())
    if isinstance(data, list) and data:
        return data[0]
    return None


def _ensure_profile(user):
    user_id = str(user.get("id", "")).strip()
    email = str(user.get("email", "")).strip().lower()
    if not user_id or not email:
        raise RuntimeError("The authenticated user is incomplete.")

    existing = _profile_row(user_id)
    if existing:
        return existing

    metadata = user.get("user_metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    full_name = str(metadata.get("full_name", "")).strip() or email.split("@", 1)[0]

    url = get_supabase_url() + "/rest/v1/profiles"
    payload = {
        "id": user_id,
        "full_name": full_name,
        "email": email,
        "daily_analysis_count": 0,
    }
    headers = _service_headers()
    headers["Prefer"] = "return=representation"
    data = _request(url, method="POST", payload=payload, headers=headers)
    if isinstance(data, list) and data:
        return data[0]
    return payload


_KAMPALA = ZoneInfo("Africa/Kampala")
_QUOTA_JOB_STATUSES = "in.%28queued%2Cprocessing%2Ccompleted%29"


def _quota_rows(path):
    url = get_supabase_url() + path
    rows = _request(url, headers=_service_headers())
    if not isinstance(rows, list):
        raise RuntimeError("Analysis quota could not be loaded.")
    return rows


def _profile_quota(user):
    """Return quota data using existing subscriptions and analysis_jobs only."""
    user_id = urllib.parse.quote(str(user.get("id", "")), safe="")
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(_KAMPALA)
    subscriptions = _quota_rows(
        "/rest/v1/subscriptions?user_id=eq." + user_id
        + "&select=plan,duration_months,duration_days,status,starts_at,expires_at,updated_at,created_at&order=expires_at.desc&limit=1000"
    )

    paid_subscriptions = [
        row for row in subscriptions
        if str((row or {}).get("status", "")).strip().lower() not in {"pending", "failed", "rejected", "initiated"}
        and bool((row or {}).get("starts_at") and (row or {}).get("expires_at"))
    ]
    if paid_subscriptions:
        subscriptions = paid_subscriptions
        sub = subscriptions[0] or {}
        try:
            starts = datetime.fromisoformat(str(sub.get("starts_at", "")).replace("Z", "+00:00"))
            expires = datetime.fromisoformat(str(sub.get("expires_at", "")).replace("Z", "+00:00"))
            if starts.tzinfo is None:
                starts = starts.replace(tzinfo=timezone.utc)
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return {"quota_type": "blocked", "used": 0, "daily_limit": 0, "lifetime_limit": None, "remaining": 0, "analysis_allowed": False, "subscription_active": False}

        active = str(sub.get("status", "")).strip().lower() == "active" and starts <= now_utc and expires > now_utc
        if not active:
            return {"quota_type": "blocked", "used": 0, "daily_limit": 0, "lifetime_limit": None, "remaining": 0, "analysis_allowed": False, "subscription_active": False}

        try:
            months = int(sub.get("duration_months") or 0)
        except (TypeError, ValueError):
            months = 0
        plan_name = str(sub.get("plan") or "").strip().lower()
        try:
            days = int(sub.get("duration_days") or 0)
        except (TypeError, ValueError):
            days = 0

        # Keep Profile quota eligibility aligned with analysis_submit.py.
        # Weekly subscriptions are seven-day entitlements with five analyses/day.
        if plan_name in {"weekly", "week"} and days == 7 and months == 0:
            limit = 5
        else:
            limit = {1: 10, 3: 30, 6: 50}.get(months)

        if not limit:
            return {"quota_type": "blocked", "used": 0, "daily_limit": 0, "lifetime_limit": None, "remaining": 0, "analysis_allowed": False, "subscription_active": False}

        start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        end_local = start_local + timedelta(days=1)
        start_utc = start_local.astimezone(timezone.utc).isoformat()
        end_utc = end_local.astimezone(timezone.utc).isoformat()
        jobs = _quota_rows(
            "/rest/v1/analysis_jobs?user_id=eq." + user_id
            + "&status=" + _QUOTA_JOB_STATUSES
            + "&created_at=gte." + urllib.parse.quote(start_utc, safe="")
            + "&created_at=lt." + urllib.parse.quote(end_utc, safe="")
            + "&select=id&limit=1000"
        )
        used = len(jobs)
        return {"quota_type": "paid_daily", "used": used, "daily_limit": limit, "lifetime_limit": None, "remaining": max(0, limit-used), "analysis_allowed": used < limit, "subscription_active": True, "subscription_plan": str(sub.get("plan") or ""), "subscription_expires_at": sub.get("expires_at"), "premium_access": True, "trial_active": False}

    # The former four-analysis lifetime allowance is replaced by one
    # server-timestamped 72-hour premium trial.
    trial_rows = _quota_rows(
        "/rest/v1/profiles?id=eq." + user_id + "&select=trial_started_at&limit=1"
    )
    trial_started = None
    if trial_rows:
        try:
            trial_started = datetime.fromisoformat(str(trial_rows[0].get("trial_started_at") or "").replace("Z", "+00:00"))
            if trial_started.tzinfo is None:
                trial_started = trial_started.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            trial_started = None
    trial_expires = trial_started + timedelta(hours=72) if trial_started else None
    trial_active = bool(trial_started and trial_started <= now_utc < trial_expires)
    if trial_active:
        return {
            "quota_type": "trial_72h", "used": 0, "daily_limit": None,
            "lifetime_limit": None, "remaining": None, "analysis_allowed": True,
            "subscription_active": False, "premium_access": True, "trial_active": True,
            "trial_started_at": trial_started.isoformat().replace("+00:00", "Z"),
            "trial_expires_at": trial_expires.isoformat().replace("+00:00", "Z"),
        }
    return {
        "quota_type": "blocked", "used": 0, "daily_limit": 0,
        "lifetime_limit": None, "remaining": 0, "analysis_allowed": False,
        "subscription_active": False, "premium_access": False, "trial_active": False,
        "trial_started_at": trial_started.isoformat().replace("+00:00", "Z") if trial_started else "",
        "trial_expires_at": trial_expires.isoformat().replace("+00:00", "Z") if trial_expires else "",
    }


def _profile_payload(user, profile):
    owner = is_owner_user(user)
    count = int(profile.get("daily_analysis_count", 0) or 0)
    if owner:
        quota = {"quota_type": "owner_unlimited", "used": None, "daily_limit": None, "lifetime_limit": None, "remaining": None, "analysis_allowed": True, "subscription_active": True, "premium_access": True, "trial_active": False}
    else:
        quota = _profile_quota(user)
        count = int(quota.get("used", 0) or 0)
    return {
        "user": {
            "id": str(user.get("id", "")),
            "email": str(user.get("email", "")),
            "full_name": str(profile.get("full_name", "")),
        },
        "profile": {**profile, "avatar_url": "" if _is_support_agent(str(user.get("id", ""))) else _profile_avatar_url(profile.get("avatar_path"))},
        "is_owner": owner,
        "daily_analysis_count": count,
        "daily_limit": quota.get("daily_limit"),
        "lifetime_limit": quota.get("lifetime_limit"),
        "quota_type": quota.get("quota_type"),
        "used": quota.get("used"),
        "remaining": quota.get("remaining"),
        "analysis_allowed": quota.get("analysis_allowed"),
        "subscription_active": quota.get("subscription_active"),
        "subscription_plan": quota.get("subscription_plan", ""),
        "subscription_expires_at": quota.get("subscription_expires_at", ""),
        "premium_access": quota.get("premium_access", False),
        "trial_active": quota.get("trial_active", False),
        "trial_started_at": quota.get("trial_started_at", ""),
        "trial_expires_at": quota.get("trial_expires_at", ""),
    }


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        json_response(self, 204, {})

    def do_GET(self):
        try:
            user = verify_access_token(self.headers.get("Authorization", "").split(" ", 1)[1] if " " in str(self.headers.get("Authorization", "")) else "")
            profile = _ensure_profile(user)
            json_response(self, 200, _profile_payload(user, profile))
        except ValueError as exc:
            json_response(self, 401, {"error": str(exc)})
        except RuntimeError as exc:
            json_response(self, 503, {"error": str(exc)})
        except Exception:
            json_response(self, 500, {"error": "Profile request failed."})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 128 * 1024:
                json_response(self, 400, {"error": "Invalid request."})
                return
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            action = str(data.get("action", "")).strip().lower()

            if action == "signup":
                email = str(data.get("email", "")).strip().lower()
                password = str(data.get("password", ""))
                full_name = str(data.get("full_name", "")).strip()
                confirm_password = str(data.get("confirm_password", ""))

                if not full_name:
                    raise ValueError("Full name is required.")
                if not email or "@" not in email:
                    raise ValueError("A valid email is required.")
                if len(password) < 6:
                    raise ValueError("Password must contain at least 6 characters.")
                if password != confirm_password:
                    raise ValueError("Passwords do not match.")

                signup_url = get_supabase_url() + "/auth/v1/signup"
                user = _request(
                    signup_url,
                    method="POST",
                    payload={
                        "email": email,
                        "password": password,
                        "data": {"full_name": full_name},
                    },
                    headers=_anon_headers(),
                )

                returned_user = user.get("user") if isinstance(user, dict) else None
                if isinstance(returned_user, dict) and returned_user.get("id"):
                    _ensure_profile(returned_user)

                session = user.get("session") if isinstance(user, dict) else None
                if isinstance(session, dict) and session.get("access_token"):
                    json_response(
                        self,
                        200,
                        {
                            "user": returned_user,
                            "access_token": session.get("access_token"),
                            "refresh_token": session.get("refresh_token", ""),
                        },
                    )
                else:
                    json_response(
                        self,
                        200,
                        {
                            "message": "Account created. Please log in.",
                            "user": returned_user,
                        },
                    )
                return

            if action == "login":
                email = str(data.get("email", "")).strip().lower()
                password = str(data.get("password", ""))
                if not email or not password:
                    raise ValueError("Email and password are required.")

                login_url = get_supabase_url() + "/auth/v1/token?grant_type=password"
                session = _request(
                    login_url,
                    method="POST",
                    payload={"email": email, "password": password},
                    headers=_anon_headers(),
                )
                user = session.get("user")
                if not isinstance(user, dict) or not user.get("id"):
                    raise RuntimeError("Login succeeded without a valid user session.")
                _ensure_profile(user)

                json_response(
                    self,
                    200,
                    {
                        "user": user,
                        "access_token": session.get("access_token", ""),
                        "refresh_token": session.get("refresh_token", ""),
                        "expires_in": session.get("expires_in"),
                    },
                )
                return

            if action == "refresh":
                refresh_token = str(data.get("refresh_token", "")).strip()
                if not refresh_token:
                    raise ValueError("Refresh token is required.")

                refresh_url = get_supabase_url() + "/auth/v1/token?grant_type=refresh_token"
                session = _request(
                    refresh_url,
                    method="POST",
                    payload={"refresh_token": refresh_token},
                    headers=_anon_headers(),
                )
                user = session.get("user")
                if isinstance(user, dict) and user.get("id"):
                    _ensure_profile(user)

                json_response(
                    self,
                    200,
                    {
                        "user": user,
                        "access_token": session.get("access_token", ""),
                        "refresh_token": session.get("refresh_token", refresh_token),
                        "expires_in": session.get("expires_in"),
                    },
                )
                return

            if action == "profile":
                auth = str(self.headers.get("Authorization", ""))
                token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                user = verify_access_token(token)
                profile = _ensure_profile(user)
                json_response(self, 200, _profile_payload(user, profile))
                return

            raise ValueError("Unknown authentication action.")

        except json.JSONDecodeError:
            json_response(self, 400, {"error": "Invalid request JSON."})
        except ValueError as exc:
            json_response(self, 400, {"error": str(exc)})
        except RuntimeError as exc:
            message = str(exc)
            if "Invalid or expired session" in message:
                json_response(self, 401, {"error": message})
            else:
                json_response(self, 503, {"error": message})
        except Exception:
            json_response(self, 500, {"error": "Authentication request failed."})
