"""LM Analyzer native community feed and publishing API.

Deploy as api/community.py in the existing Vercel Python API project.
GET  /api/community  -> latest published posts (signed-in users)
POST /api/community -> publish a text post (active subscribers or owner)
DELETE /api/community -> remove a post (author or owner)
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

try:
    from api.lm_push import notify_user_ids
except Exception:
    def notify_user_ids(*args, **kwargs):
        return {"sent": 0, "failed": 0, "unavailable": True}

from api.user_security import (
    extract_bearer_token,
    get_supabase_service_key,
    get_supabase_url,
    is_owner_user,
    verify_access_token,
)
from api.premium_access import has_lm_analyzer_premium_access

MAX_BODY_BYTES = 2_150_000
MAX_POST_LENGTH = 5_000
MAX_COMMUNITY_IMAGE_BYTES = 1_500_000
COMMUNITY_STORAGE_BUCKET = "lm-community-media"
FEED_LIMIT = 50


def _send(handler, status, payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    if status != 204:
        handler.wfile.write(raw)


def _read_body(handler):
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid Content-Length.") from exc
    if length <= 0 or length > MAX_BODY_BYTES:
        raise ValueError("Request body is empty or too large.")
    try:
        body = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON request.") from exc
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    return body


def _supabase(method, path, payload=None, prefer=None):
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    data = None if payload is None else json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    request = urllib.request.Request(
        base + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", errors="replace")
            if not raw:
                return None
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        # Keep backend/service-role details out of public responses and logs.
        raise RuntimeError("Community database request failed (HTTP {}).".format(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Community database is temporarily unavailable.") from exc


def _follow_rows_for_ids(ids):
    """Fetch follow edges with simple PostgREST filters, avoiding fragile OR expressions."""
    clean_ids = list(dict.fromkeys(str(value).strip() for value in ids if str(value).strip()))
    if not clean_ids:
        return []
    in_values = ",".join(clean_ids)
    found = {}
    for column in ("follower_id", "following_id"):
        params = urllib.parse.urlencode({column: "in.({})".format(in_values), "select": "follower_id,following_id", "limit": "5000"})
        rows = _supabase("GET", "/rest/v1/community_follows?" + params)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    found[(str(row.get("follower_id", "")), str(row.get("following_id", "")))] = row
    return list(found.values())


def _follow_rows_for_user(user_id):
    """Fetch incoming and outgoing follows separately; avoid PostgREST OR filters."""
    found = {}
    for column in ("follower_id", "following_id"):
        params = urllib.parse.urlencode({column: "eq." + str(user_id), "select": "follower_id,following_id", "limit": "5000"})
        rows = _supabase("GET", "/rest/v1/community_follows?" + params)
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    found[(str(row.get("follower_id", "")), str(row.get("following_id", "")))] = row
    return list(found.values())


def _authenticate(handler):
    token = extract_bearer_token(handler)
    user = verify_access_token(token)
    if not isinstance(user, dict) or not user.get("id"):
        raise ValueError("A valid signed-in session is required.")
    return user


def _has_active_subscription(user_id):
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    params = urllib.parse.urlencode({
        "user_id": "eq." + str(user_id),
        "status": "eq.active",
        "starts_at": "lte." + now,
        "expires_at": "gt." + now,
        "select": "user_id",
        "order": "expires_at.desc",
        "limit": "1",
    })
    rows = _supabase("GET", "/rest/v1/subscriptions?" + params)
    return isinstance(rows, list) and bool(rows)



def _verified_rows(user_ids):
    if not user_ids:
        return {}
    query = urllib.parse.urlencode({"user_id": "in.({})".format(",".join(user_ids)), "select": "user_id,reason,verified_at"})
    rows = _supabase("GET", "/rest/v1/community_verified_users?" + query)
    return {str(r.get("user_id")): r for r in rows if isinstance(r, dict)} if isinstance(rows, list) else {}


def _award_verified(user_id, reason):
    _supabase("POST", "/rest/v1/community_verified_users", {"user_id": user_id, "reason": reason}, prefer="resolution=ignore-duplicates,return=minimal")

def _support_agent_ids(user_ids):
    ids = list(dict.fromkeys(str(value).strip() for value in user_ids if value))
    if not ids:
        return set()
    query = urllib.parse.urlencode({"user_id": "in.({})".format(",".join(ids)), "select": "user_id"})
    try:
        rows = _supabase("GET", "/rest/v1/support_agents?" + query)
        return {str(row.get("user_id")) for row in rows if isinstance(row, dict)} if isinstance(rows, list) else set()
    except Exception:
        return set()


def _profile_avatar_url(path):
    try:
        return _signed_community_image_url(path, expires_in=86400) if path else ""
    except Exception:
        return ""


def _attach_member_profiles(member_ids, viewer_id=""):
    """Return real public profile data and server-derived follow/badge state."""
    ids = list(dict.fromkeys(str(value).strip() for value in member_ids if value and str(value).strip()))
    if not ids:
        return []
    in_values = ",".join(ids)
    profile_query = urllib.parse.urlencode({
        "id": "in.({})".format(in_values),
        "select": "id,full_name,avatar_path",
    })
    profile_rows = _supabase("GET", "/rest/v1/profiles?" + profile_query)
    profile_rows = profile_rows if isinstance(profile_rows, list) else []
    profiles = {
        str(row.get("id")): str(row.get("full_name") or "LM Analyzer member").strip()
        for row in profile_rows if isinstance(row, dict)
    }

    relation_rows = _follow_rows_for_ids(ids)
    follower_counts, following_counts = {}, {}
    for relation in relation_rows:
        follower = str(relation.get("follower_id", ""))
        following = str(relation.get("following_id", ""))
        if following:
            follower_counts[following] = follower_counts.get(following, 0) + 1
        if follower:
            following_counts[follower] = following_counts.get(follower, 0) + 1

    verified = _verified_rows(ids)
    agent_ids = _support_agent_ids(ids)
    avatar_paths = {str(row.get("id")): str(row.get("avatar_path") or "") for row in profile_rows if isinstance(row, dict)}
    for member_id in ids:
        if member_id not in verified and follower_counts.get(member_id, 0) >= 500 and _has_active_subscription(member_id):
            _award_verified(member_id, "500_followers")
    verified = _verified_rows(ids)
    viewer_follows = {
        str(relation.get("following_id", "")) for relation in relation_rows
        if str(relation.get("follower_id", "")) == str(viewer_id)
    }
    result = []
    for member_id in ids:
        if member_id not in profiles:
            continue
        result.append({
            "user_id": member_id,
            "full_name": profiles.get(member_id) or "LM Analyzer member",
            "avatar_url": _profile_avatar_url(avatar_paths.get(member_id, "")),
            "is_verified": member_id in verified,
            "verification_reason": str(verified.get(member_id, {}).get("reason", "")),
            "follower_count": follower_counts.get(member_id, 0),
            "following_count": following_counts.get(member_id, 0),
            "is_following": member_id in viewer_follows and member_id != str(viewer_id),
            "is_self": member_id == str(viewer_id),
        })
    return result


def _attach_author_profiles(posts, viewer_id=""):
    """Attach public names and real follow statistics to community posts."""
    if not isinstance(posts, list) or not posts:
        return posts if isinstance(posts, list) else []
    ids = list(dict.fromkeys(
        str(row.get("user_id", "")).strip()
        for row in posts
        if isinstance(row, dict) and row.get("user_id")
    ))
    if not ids:
        return posts
    # Supabase/PostgREST in-filter. UUID values are validated by the database;
    # only IDs taken from stored community rows are included.
    in_values = ",".join(ids)
    query = urllib.parse.urlencode({
        "id": "in.({})".format(in_values),
        "select": "id,full_name",
    })
    profiles = _supabase("GET", "/rest/v1/profiles?" + query)
    profile_rows = profiles if isinstance(profiles, list) else []
    names = {str(row.get("id")): str(row.get("full_name", "")).strip() for row in profile_rows if isinstance(row, dict)}
    avatar_paths = {str(row.get("id")): str(row.get("avatar_path") or "") for row in profile_rows if isinstance(row, dict)}
    agent_ids = _support_agent_ids(ids)
    # Read real follow rows once for the authors shown in this feed.
    follow_rows = _follow_rows_for_ids(ids)
    follower_counts = {}
    following_counts = {}
    for relation in follow_rows:
        target = str(relation.get("following_id", ""))
        follower_counts[target] = follower_counts.get(target, 0) + 1
        source = str(relation.get("follower_id", ""))
        following_counts[source] = following_counts.get(source, 0) + 1
    # Verified badge is server-derived: owner, or active subscriber with 500+ real followers.
    verified = _verified_rows(ids)
    for author_id in ids:
        if author_id not in verified and follower_counts.get(author_id, 0) >= 500 and _has_active_subscription(author_id):
            _award_verified(author_id, "500_followers")
    verified = _verified_rows(ids)
    following_now = {
        str(row.get("following_id", "")) for row in follow_rows
        if str(row.get("follower_id", "")) == str(viewer_id)
    }
    result = []
    for post in posts:
        if not isinstance(post, dict):
            result.append(post)
            continue
        item = dict(post)
        author_id = str(item.get("user_id", ""))
        item["author_name"] = names.get(author_id) or "LM Analyzer member"
        item["author_avatar_url"] = _profile_avatar_url(avatar_paths.get(author_id, ""))
        item["follower_count"] = follower_counts.get(author_id, 0)
        item["following_count"] = following_counts.get(author_id, 0)
        item["is_following"] = author_id in following_now and author_id != str(viewer_id)
        badge = verified.get(author_id, {})
        item["is_verified"] = bool(badge)
        item["verification_reason"] = str(badge.get("reason", ""))
        result.append(item)
    return result


def _attach_post_engagement(posts, viewer_id):
    """Attach persistent unique-view, like and comment counts to each post."""
    if not isinstance(posts, list) or not posts:
        return posts if isinstance(posts, list) else []
    ids = list(dict.fromkeys(str(row.get("id", "")).strip() for row in posts if isinstance(row, dict) and row.get("id")))
    if not ids:
        return posts
    in_values = ",".join(ids)
    def rows_for(table, columns):
        query = urllib.parse.urlencode({"post_id": "in.({})".format(in_values), "select": columns})
        result = _supabase("GET", "/rest/v1/{}?{}".format(table, query))
        return result if isinstance(result, list) else []
    likes = rows_for("community_post_likes", "post_id,user_id")
    comments = rows_for("community_comments", "post_id,id,user_id,body,created_at")
    views = rows_for("community_post_views", "post_id,user_id")
    like_counts, comment_counts, view_counts = {}, {}, {}
    liked_by_viewer = set()
    for row in likes:
        pid = str(row.get("post_id", ""))
        like_counts[pid] = like_counts.get(pid, 0) + 1
        if str(row.get("user_id", "")) == str(viewer_id):
            liked_by_viewer.add(pid)
    for row in comments:
        pid = str(row.get("post_id", ""))
        comment_counts[pid] = comment_counts.get(pid, 0) + 1
    for row in views:
        pid = str(row.get("post_id", ""))
        view_counts[pid] = view_counts.get(pid, 0) + 1
    out = []
    for row in posts:
        item = dict(row)
        pid = str(item.get("id", ""))
        item["like_count"] = like_counts.get(pid, 0)
        item["comment_count"] = comment_counts.get(pid, 0)
        item["view_count"] = view_counts.get(pid, 0)
        item["is_liked"] = pid in liked_by_viewer
        out.append(item)
    return out


def _attach_comment_authors(comments):
    ids = list(dict.fromkeys(str(row.get("user_id", "")) for row in comments if isinstance(row, dict) and row.get("user_id")))
    if not ids:
        return comments
    query = urllib.parse.urlencode({"id": "in.({})".format(",".join(ids)), "select": "id,full_name,avatar_path"})
    profiles = _supabase("GET", "/rest/v1/profiles?" + query)
    profile_rows = profiles if isinstance(profiles, list) else []
    names = {str(r.get("id")): str(r.get("full_name") or "").strip() for r in profile_rows if isinstance(r, dict)}
    avatar_paths = {str(r.get("id")): str(r.get("avatar_path") or "") for r in profile_rows if isinstance(r, dict)}
    agent_ids = _support_agent_ids(ids)
    result = []
    for row in comments:
        item = dict(row)
        author_id = str(item.get("user_id", ""))
        item["author_name"] = names.get(author_id) or "LM Analyzer member"
        item["author_avatar_url"] = _profile_avatar_url(avatar_paths.get(author_id, ""))
        result.append(item)
    return result


def _registered_member_count():
    """Count real LM Analyzer profiles without relying on a capped page size."""
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    query = urllib.parse.urlencode({"select": "id", "limit": "1"})
    request = urllib.request.Request(
        base + "/rest/v1/profiles?" + query,
        headers={
            "apikey": key,
            "Authorization": "Bearer " + key,
            "Accept": "application/json",
            "Prefer": "count=exact",
            "Range": "0-0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            content_range = response.headers.get("Content-Range", "")
            match = re.search(r"/(\d+|\*)$", content_range)
            if match and match.group(1) != "*":
                return int(match.group(1))
            raw = response.read().decode("utf-8", errors="replace")
            rows = json.loads(raw) if raw else []
            if isinstance(rows, list):
                return len(rows)
            raise RuntimeError("Community member count was not returned.")
    except urllib.error.HTTPError as exc:
        raise RuntimeError("Community member count is temporarily unavailable (HTTP {}).".format(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Community member count is temporarily unavailable.") from exc


def _ensure_community_storage_bucket():
    """Create the additive public-media bucket once, using the server-only key."""
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    payload = json.dumps({
        "id": COMMUNITY_STORAGE_BUCKET,
        "name": COMMUNITY_STORAGE_BUCKET,
        "public": False,
        "file_size_limit": MAX_COMMUNITY_IMAGE_BYTES,
        "allowed_mime_types": ["image/jpeg", "image/png", "image/webp"],
    }, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        base + "/storage/v1/bucket",
        data=payload,
        headers={
            "apikey": key,
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        # Supabase Storage deployments have returned both 400 and 409 for an
        # already-existing bucket. Confirm that it really exists before treating
        # either response as an idempotent create.
        if exc.code not in (400, 409):
            raise RuntimeError("Community image storage could not be prepared (HTTP {}).".format(exc.code)) from exc
        inspect = urllib.request.Request(
            base + "/storage/v1/bucket/" + COMMUNITY_STORAGE_BUCKET,
            headers={"apikey": key, "Authorization": "Bearer " + key, "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(inspect, timeout=15) as response:
                existing = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
        except Exception as inspect_error:
            raise RuntimeError("Existing community image storage could not be verified.") from inspect_error
        if isinstance(existing, dict) and existing.get("public") is True:
            update = urllib.request.Request(
                base + "/storage/v1/bucket/" + COMMUNITY_STORAGE_BUCKET,
                data=json.dumps({"public": False}, separators=(",", ":")).encode("utf-8"),
                headers={
                    "apikey": key,
                    "Authorization": "Bearer " + key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="PUT",
            )
            try:
                with urllib.request.urlopen(update, timeout=15) as response:
                    response.read()
            except Exception as update_error:
                raise RuntimeError("Community image storage could not be changed to private access.") from update_error


def _upload_community_image(user_id, image_data_url, avatar=False, profile_avatar=False):
    """Validate an Android-compressed image and upload it to the public community bucket."""
    value = str(image_data_url or "").strip()
    match = re.fullmatch(r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/=]+)", value)
    if not match:
        raise ValueError("Choose a valid JPG, PNG, or WebP image.")
    content_type, encoded = match.groups()
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ValueError("The selected image could not be decoded.") from exc
    if not image_bytes or len(image_bytes) > MAX_COMMUNITY_IMAGE_BYTES:
        raise ValueError("Community images must be 1.5 MB or smaller after compression.")
    valid_signature = (
        (content_type == "image/jpeg" and image_bytes.startswith(b"\xff\xd8\xff")) or
        (content_type == "image/png" and image_bytes.startswith(b"\x89PNG\r\n\x1a\n")) or
        (content_type == "image/webp" and len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP")
    )
    if not valid_signature:
        raise ValueError("The selected file is not a valid supported image.")
    extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[content_type]
    if avatar:
        if content_type != "image/jpeg":
            raise ValueError("The community avatar must be a JPEG image.")
        object_path = "official/channel-avatar.jpg"
    elif profile_avatar:
        object_path = "avatars/{}/profile.{}".format(user_id, extension)
    else:
        object_path = "members/{}/{}.{}".format(user_id, uuid.uuid4().hex, extension)
    _ensure_community_storage_bucket()
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    encoded_path = urllib.parse.quote(object_path, safe="/")
    request = urllib.request.Request(
        base + "/storage/v1/object/{}/{}".format(COMMUNITY_STORAGE_BUCKET, encoded_path),
        data=image_bytes,
        headers={
            "apikey": key,
            "Authorization": "Bearer " + key,
            "Content-Type": content_type,
            "x-upsert": "true" if (avatar or profile_avatar) else "false",
            "Cache-Control": "public, max-age=31536000" if not (avatar or profile_avatar) else "public, max-age=300",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        raw_detail = exc.read().decode("utf-8", errors="replace")
        error_code = ""
        error_message = ""
        try:
            detail_obj = json.loads(raw_detail) if raw_detail else {}
            error_code = str(detail_obj.get("code") or "").strip()
            error_message = str(detail_obj.get("message") or "").strip()
        except (TypeError, ValueError):
            pass
        # Supabase Storage error codes/messages are safe diagnostics; strip
        # control characters and cap length so no raw response or credentials
        # can leak into the app.
        safe_detail = re.sub(r"[^A-Za-z0-9 _.,()/:-]", "", error_message)[:90].strip()
        suffix = (" " + error_code) if error_code else ""
        if safe_detail:
            suffix += ": " + safe_detail
        raise RuntimeError("Community image upload failed (HTTP {}{}).".format(exc.code, suffix)) from exc
    # Store a bucket-relative object path. The feed API signs it only
    # after authenticating a registered LM Analyzer member.
    return object_path


def _signed_community_image_url(object_path, expires_in=86400):
    """Create a short-lived read URL for an authenticated community member."""
    path = str(object_path or "").strip().lstrip("/")
    if not path or path.startswith(("http://", "https://")):
        return path
    if not (path.startswith("members/") or path.startswith("official/") or path.startswith("avatars/")):
        return ""
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key()
    encoded_path = urllib.parse.quote(path, safe="/")
    payload = json.dumps({"expiresIn": int(expires_in)}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        base + "/storage/v1/object/sign/{}/{}".format(COMMUNITY_STORAGE_BUCKET, encoded_path),
        data=payload,
        headers={
            "apikey": key,
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
        signed_url = str(result.get("signedURL") or result.get("signedUrl") or "").strip()
        if not signed_url:
            raise RuntimeError("Storage did not return a signed image link.")
        if signed_url.startswith("https://") or signed_url.startswith("http://"):
            return signed_url
        if signed_url.startswith("/storage/v1/"):
            return base + signed_url
        if signed_url.startswith("/"):
            return base + "/storage/v1" + signed_url
        return base + "/storage/v1/" + signed_url
    except urllib.error.HTTPError as exc:
        raise RuntimeError("Community image could not be prepared for viewing (HTTP {}).".format(exc.code)) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Community image could not be prepared for viewing.") from exc


def _attach_community_post_images(posts):
    """Replace private object paths with short-lived signed URLs on response only."""
    if not isinstance(posts, list):
        return []
    result = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        item = dict(post)
        image_path = str(item.get("image_url") or "").strip()
        if image_path and not image_path.startswith(("http://", "https://")):
            try:
                item["image_url"] = _signed_community_image_url(image_path)
            except Exception:
                # A broken/missing image must not take down the member feed.
                item["image_url"] = ""
        result.append(item)
    return result


def _community_avatar_url():
    try:
        return _signed_community_image_url("official/channel-avatar.jpg", expires_in=86400)
    except Exception:
        return ""



def _query_post_id(handler):
    values = urllib.parse.parse_qs(
        urllib.parse.urlparse(handler.path).query, keep_blank_values=False
    )
    post_id = (values.get("post_id") or [""])[0].strip()
    if not post_id or len(post_id) > 64:
        raise ValueError("A valid post_id query parameter is required.")
    return post_id


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        _send(self, 204, {})

    def do_GET(self):
        try:
            user = _authenticate(self)
            query_args = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            action = (query_args.get("action") or [""])[0].strip().lower()
            if action == "meta":
                member_count = _registered_member_count()
                _send(self, 200, {
                    "member_count": member_count,
                    "avatar_url": _community_avatar_url(),
                    "description": "Official space for LM Analyzer traders to share chart ideas, trade images, lessons and questions.",
                })
                return
            if action == "profile":
                target_id = ((query_args.get("user_id") or [""])[0].strip() or str(user.get("id", "")).strip())
                if not target_id or len(target_id) > 64:
                    raise ValueError("A valid user_id is required.")

                # The follow table is the source of truth for these two counts.
                # Query it first; optional profile/post/badge lookups must not block counts.
                relations = _follow_rows_for_user(target_id)
                followers = sum(1 for r in relations if str(r.get("following_id")) == target_id)
                following = sum(1 for r in relations if str(r.get("follower_id")) == target_id)
                is_following = any(str(r.get("follower_id")) == str(user["id"]) and str(r.get("following_id")) == target_id for r in relations)

                profile = {}
                authored_posts = []
                badge = {}
                try:
                    profile_query = urllib.parse.urlencode({"id": "eq." + target_id, "select": "id,full_name,avatar_path", "limit": "1"})
                    profile_rows = _supabase("GET", "/rest/v1/profiles?" + profile_query)
                    profile = profile_rows[0] if isinstance(profile_rows, list) and profile_rows else {}
                except Exception as exc:
                    print("community optional profile lookup failed; type={}; error={!r}".format(type(exc).__name__, str(exc)))
                try:
                    posts_query = urllib.parse.urlencode({"user_id": "eq." + target_id, "status": "eq.published", "select": "id,user_id,body,created_at", "order": "created_at.desc", "limit": str(FEED_LIMIT)})
                    authored_posts = _supabase("GET", "/rest/v1/community_posts?" + posts_query)
                    authored_posts = authored_posts if isinstance(authored_posts, list) else []
                except Exception as exc:
                    print("community optional posts lookup failed; type={}; error={!r}".format(type(exc).__name__, str(exc)))
                try:
                    if target_id == str(user["id"]) and is_owner_user(user):
                        _award_verified(target_id, "owner")
                    verified = _verified_rows([target_id])
                    if target_id not in verified and followers >= 500 and _has_active_subscription(target_id):
                        _award_verified(target_id, "500_followers")
                        verified = _verified_rows([target_id])
                    badge = verified.get(target_id, {})
                except Exception as exc:
                    print("community optional badge lookup failed; type={}; error={!r}".format(type(exc).__name__, str(exc)))

                agent_ids = _support_agent_ids([target_id])
                avatar_url = _profile_avatar_url(profile.get("avatar_path"))
                _send(self, 200, {"profile": {"id": target_id, "full_name": str(profile.get("full_name") or "LM Analyzer member"), "avatar_url": avatar_url, "followers": followers, "following": following, "posts_count": len(authored_posts), "is_following": is_following, "is_self": target_id == str(user["id"]), "is_verified": bool(badge), "verification_reason": str(badge.get("reason", ""))}, "posts": authored_posts})
                return
            if action == "members":
                direction = (query_args.get("direction") or [""])[0].strip().lower()
                if direction not in ("followers", "following"):
                    raise ValueError("A valid direction (followers or following) is required.")
                target_id = ((query_args.get("user_id") or [""])[0].strip() or str(user["id"]))
                if not target_id or len(target_id) > 64:
                    raise ValueError("A valid user_id is required.")
                column = "following_id" if direction == "followers" else "follower_id"
                params = urllib.parse.urlencode({
                    column: "eq." + target_id,
                    "select": "follower_id,following_id",
                    "limit": "1000",
                })
                relations = _supabase("GET", "/rest/v1/community_follows?" + params)
                relations = relations if isinstance(relations, list) else []
                member_ids = []
                for relation in relations:
                    candidate = str(relation.get("follower_id" if direction == "followers" else "following_id", ""))
                    if candidate and candidate != target_id and candidate not in member_ids:
                        member_ids.append(candidate)
                members = _attach_member_profiles(member_ids, str(user["id"]))
                _send(self, 200, {"members": members, "direction": direction, "user_id": target_id, "count": len(members), "limit": 1000})
                return
            if action == "comments":
                post_id = (query_args.get("post_id") or [""])[0].strip()
                if not post_id or len(post_id) > 64:
                    raise ValueError("A valid post_id is required.")
                comment_query = urllib.parse.urlencode({"post_id": "eq." + post_id, "select": "id,post_id,user_id,body,created_at", "order": "created_at.asc", "limit": "200"})
                comment_rows = _supabase("GET", "/rest/v1/community_comments?" + comment_query)
                comment_rows = comment_rows if isinstance(comment_rows, list) else []
                _send(self, 200, {"comments": _attach_comment_authors(comment_rows)})
                return
            params = urllib.parse.urlencode({
                "status": "eq.published",
                "select": "id,user_id,body,image_url,created_at,updated_at",
                "order": "created_at.desc",
                "limit": str(FEED_LIMIT),
            })
            rows = _supabase("GET", "/rest/v1/community_posts?" + params)
            rows = rows if isinstance(rows, list) else []
            # A viewer is counted once per post; the database unique key prevents refreshes inflating views.
            if rows:
                view_rows = [{"post_id": str(row["id"]), "user_id": str(user["id"])} for row in rows if row.get("id")]
                if view_rows:
                    _supabase("POST", "/rest/v1/community_post_views?on_conflict=post_id%2Cuser_id", view_rows, prefer="resolution=ignore-duplicates,return=minimal")
            owner = is_owner_user(user)
            if owner:
                _award_verified(str(user["id"]), "owner")
            rows = _attach_community_post_images(rows)
            rows = _attach_author_profiles(rows, str(user["id"]))
            rows = _attach_post_engagement(rows, str(user["id"]))
            can_post = owner or has_lm_analyzer_premium_access(str(user["id"]))
            _send(self, 200, {"posts": rows, "user_id": str(user["id"]), "can_post": can_post})
        except ValueError as exc:
            _send(self, 401, {"error": str(exc)})
        except RuntimeError as exc:
            # Log only the sanitized database/API status; never log request headers or tokens.
            print("community GET failed; action={!r}; error={!r}".format(action if "action" in locals() else "", str(exc)))
            if "action" in locals() and action in ("profile", "members"):
                safe_detail = str(exc)
                if "HTTP " in safe_detail and len(safe_detail) < 120 and "\n" not in safe_detail:
                    message = "Community follow data is temporarily unavailable (" + safe_detail + ")."
                else:
                    message = "Community follow data is temporarily unavailable. Please retry shortly."
            else:
                message = "Community is temporarily unavailable."
            _send(self, 503, {"error": message})
        except Exception as exc:
            # Avoid logging tokens, request bodies, or private post content.
            print("community GET unexpected failure; action={!r}; type={}; error={!r}".format(action if "action" in locals() else "", type(exc).__name__, str(exc)))
            message = "Community profile could not be loaded. Check the Vercel function log for the sanitized error." if "action" in locals() and action in ("profile", "members") else "Could not load community posts."
            _send(self, 500, {"error": message})

    def do_POST(self):
        try:
            user = _authenticate(self)
            user_id = str(user["id"])
            body = _read_body(self)
            action = str(body.get("action", "publish")).strip().lower()
            if action == "profile_avatar":
                # All authenticated members, including support agents, can edit
                # their own profile picture. The official channel avatar is separate.
                avatar_path = _upload_community_image(user_id, body.get("image_data_url"), profile_avatar=True)
                _supabase("PATCH", "/rest/v1/profiles?id=eq." + urllib.parse.quote(user_id, safe=""),
                          {"avatar_path": avatar_path}, prefer="return=minimal")
                _send(self, 200, {"success": True, "avatar_url": _profile_avatar_url(avatar_path)})
                return
            if action == "channel_avatar":
                if not is_owner_user(user):
                    _send(self, 403, {"error": "Only the LM Analyzer admin can change the community avatar."})
                    return
                avatar_path = _upload_community_image(
                    user_id, body.get("image_data_url"), avatar=True
                )
                avatar_url = _signed_community_image_url(avatar_path)
                _send(self, 200, {"success": True, "avatar_url": avatar_url})
                return
            if action in ("like", "unlike", "comment"):
                if not is_owner_user(user) and not has_lm_analyzer_premium_access(user_id):
                    _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. Community is read-only until you subscribe.", "code": "subscription_required"})
                    return
                post_id = str(body.get("post_id", "")).strip()
                if not post_id or len(post_id) > 64:
                    raise ValueError("A valid post_id is required.")
                # Ensure interactions can only target a published post.
                post_query = urllib.parse.urlencode({"id": "eq." + post_id, "status": "eq.published", "select": "id", "limit": "1"})
                post_rows = _supabase("GET", "/rest/v1/community_posts?" + post_query)
                if not isinstance(post_rows, list) or not post_rows:
                    _send(self, 404, {"error": "Post not found."})
                    return
                if action == "like":
                    _supabase("POST", "/rest/v1/community_post_likes?on_conflict=post_id%2Cuser_id", {"post_id": post_id, "user_id": user_id}, prefer="resolution=ignore-duplicates,return=minimal")
                    _send(self, 200, {"success": True, "liked": True, "post_id": post_id})
                elif action == "unlike":
                    like_query = urllib.parse.urlencode({"post_id": "eq." + post_id, "user_id": "eq." + user_id})
                    _supabase("DELETE", "/rest/v1/community_post_likes?" + like_query, prefer="return=minimal")
                    _send(self, 200, {"success": True, "liked": False, "post_id": post_id})
                else:
                    if not is_owner_user(user) and not has_lm_analyzer_premium_access(user_id):
                        _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. View Plans to continue.", "code": "subscription_required"})
                        return
                    comment_text = str(body.get("body", "")).strip()
                    if not comment_text:
                        raise ValueError("Write a comment before sending.")
                    if len(comment_text) > 2000:
                        raise ValueError("Comments must be 2,000 characters or fewer.")
                    result = _supabase("POST", "/rest/v1/community_comments", {"post_id": post_id, "user_id": user_id, "body": comment_text}, prefer="return=representation")
                    comment = result[0] if isinstance(result, list) and result else None
                    if not comment:
                        _send(self, 500, {"error": "Comment could not be saved."})
                        return
                    _send(self, 201, {"success": True, "comment": _attach_comment_authors([comment])[0]})
                return
            if action in ("follow", "unfollow"):
                if not is_owner_user(user) and not has_lm_analyzer_premium_access(user_id):
                    _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. Community is read-only until you subscribe.", "code": "subscription_required"})
                    return
                target_id = str(body.get("target_user_id", "")).strip()
                if not target_id or len(target_id) > 64:
                    raise ValueError("A valid target_user_id is required.")
                if target_id == user_id:
                    raise ValueError("You cannot follow your own profile.")
                if action == "follow":
                    _supabase("POST", "/rest/v1/community_follows", {"follower_id": user_id, "following_id": target_id}, prefer="resolution=ignore-duplicates,return=minimal")
                    _send(self, 200, {"success": True, "following": True, "target_user_id": target_id})
                else:
                    params = urllib.parse.urlencode({"follower_id": "eq." + user_id, "following_id": "eq." + target_id})
                    _supabase("DELETE", "/rest/v1/community_follows?" + params, prefer="return=minimal")
                    _send(self, 200, {"success": True, "following": False, "target_user_id": target_id})
                return
            owner = is_owner_user(user)
            if not owner and not has_lm_analyzer_premium_access(user_id):
                _send(self, 403, {
                    "error": "An active LM Analyzer subscription is required to publish community posts.",
                    "code": "subscription_required",
                })
                return

            text = str(body.get("body", "")).strip()
            if len(text) > MAX_POST_LENGTH:
                raise ValueError("Posts must be 5,000 characters or fewer.")
            image_data_url = body.get("image_data_url")
            image_url = ""
            if image_data_url is not None and str(image_data_url).strip():
                image_url = _upload_community_image(user_id, image_data_url, avatar=False)
            if not text and not image_url:
                raise ValueError("Write a message or attach an image before sending.")

            post_payload = {
                "user_id": user_id,
                "body": text,
                "status": "published",
            }
            if image_url:
                post_payload["image_url"] = image_url
            result = _supabase(
                "POST",
                "/rest/v1/community_posts",
                post_payload,
                prefer="return=representation",
            )
            post = result[0] if isinstance(result, list) and result else None
            if not post:
                _send(self, 500, {"error": "The post could not be saved."})
                return
            # The post is already saved. Push failures must never undo publishing.
            push_summary = {"sent": 0, "failed": 0}
            try:
                follower_query = urllib.parse.urlencode({
                    "following_id": "eq." + user_id,
                    "select": "follower_id",
                    "limit": "1000",
                })
                follower_rows = _supabase("GET", "/rest/v1/community_follows?" + follower_query)
                follower_ids = list(dict.fromkeys(
                    str(row.get("follower_id", "")).strip()
                    for row in (follower_rows if isinstance(follower_rows, list) else [])
                    if isinstance(row, dict) and row.get("follower_id")
                ))
                if follower_ids:
                    author_rows = _supabase("GET", "/rest/v1/profiles?" + urllib.parse.urlencode({
                        "id": "eq." + user_id, "select": "full_name", "limit": "1"
                    }))
                    author_name = (str(author_rows[0].get("full_name") or "LM Analyzer member")
                                   if isinstance(author_rows, list) and author_rows else "LM Analyzer member")
                    push_summary = notify_user_ids(
                        follower_ids,
                        title="New community post",
                        body=author_name + ": " + (" ".join(text.split())[:95] if text else "shared a trade image"),
                        data={"type": "community_post", "post_id": str(post.get("id", ""))},
                    ) or push_summary
            except Exception as push_error:
                # Do not log credentials, access tokens, or post content.
                print("community push delivery failed; error_type={}".format(type(push_error).__name__))
            enriched = _attach_community_post_images([post])
            enriched = _attach_author_profiles(enriched, user_id)
            _send(self, 201, {
                "post": enriched[0] if enriched else post,
                "notifications": {
                    "sent": int(push_summary.get("sent", 0)),
                    "failed": int(push_summary.get("failed", 0)),
                },
            })
        except ValueError as exc:
            message = str(exc)
            status = 401 if ("session" in message.lower() or "bearer" in message.lower() or "token" in message.lower()) else 400
            _send(self, status, {"error": message})
        except RuntimeError as exc:
            # RuntimeError messages in this module contain only sanitized
            # service names/status codes, never bearer tokens or request data.
            message = str(exc).strip()
            _send(self, 503, {
                "error": message[:220] if message else "Community publishing is temporarily unavailable."
            })
        except Exception as exc:
            print("community POST unexpected failure; type={}".format(type(exc).__name__))
            _send(self, 500, {"error": "The post could not be published."})

    def do_DELETE(self):
        try:
            user = _authenticate(self)
            if not is_owner_user(user) and not has_lm_analyzer_premium_access(str(user["id"])):
                _send(self, 403, {"error": "Your LM Analyzer trial or subscription has expired. Community is read-only until you subscribe.", "code": "subscription_required"})
                return
            post_id = _query_post_id(self)
            owner = is_owner_user(user)
            params = {
                "id": "eq." + post_id,
                "select": "id,user_id",
            }
            if not owner:
                params["user_id"] = "eq." + str(user["id"])
            query = urllib.parse.urlencode(params)
            result = _supabase(
                "DELETE",
                "/rest/v1/community_posts?" + query,
                prefer="return=representation",
            )
            if not isinstance(result, list) or not result:
                _send(self, 404, {"error": "Post not found or you do not have permission to delete it."})
                return
            _send(self, 200, {"deleted": True, "post_id": post_id})
        except ValueError as exc:
            _send(self, 401, {"error": str(exc)})
        except RuntimeError:
            _send(self, 503, {"error": "Community moderation is temporarily unavailable."})
        except Exception:
            _send(self, 500, {"error": "Could not delete the post."})

    def log_message(self, fmt, *args):
        # Avoid logging bearer tokens, request bodies, or private post content.
        return
