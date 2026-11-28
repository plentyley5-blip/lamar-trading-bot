"""Website-only Relworx mobile-money checkout for LM Analyzer.

Android subscriptions remain on Google Play Billing. This handler only creates
and verifies website payment orders, then activates the shared subscription row.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from http.server import BaseHTTPRequestHandler

from api.user_security import (
    extract_bearer_token,
    get_supabase_service_key,
    get_supabase_url,
    verify_access_token,
)


RELWORX_API_BASE = "https://payments.relworx.com/api"
RELWORX_ACCEPT = "application/vnd.relworx.v2"
DEFAULT_USD_TO_UGX = Decimal("4315.39")

# Prices are the existing website plan prices. Relworx Uganda mobile money
# collects UGX, so the server converts using RELWORX_USD_TO_UGX_RATE and rounds
# UP to the next UGX 100 to avoid under-collecting due to fractional shillings.
PLANS = {
    "weekly": {
        "name": "Weekly", "usd": Decimal("9.23"),
        "duration_months": 0, "duration_days": 7,
    },
    "monthly": {
        "name": "Monthly", "usd": Decimal("25.21"),
        "duration_months": 1, "duration_days": 0,
    },
    "three_months": {
        "name": "3 Months", "usd": Decimal("63.69"),
        "duration_months": 3, "duration_days": 0,
    },
    "six_months": {
        "name": "6 Months", "usd": Decimal("127.38"),
        "duration_months": 6, "duration_days": 0,
    },
}
PLAN_ALIASES = {
    "weekly": "weekly",
    "monthly": "monthly",
    "1_month": "monthly",
    "three_months": "three_months",
    "3_months": "three_months",
    "six_months": "six_months",
    "6_months": "six_months",
}
SIGNED_FIELDS = ("customer_reference", "internal_reference", "status")


def send_json(handler, status, payload):
    body = b"" if status == 204 else json.dumps(
        payload, separators=(",", ":")
    ).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Relworx-Signature")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if body:
        handler.wfile.write(body)


def query_params(handler):
    return urllib.parse.parse_qs(
        urllib.parse.urlparse(handler.path).query,
        keep_blank_values=True,
    )


def read_body(handler):
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length < 1 or length > 64 * 1024:
        raise ValueError("Invalid request body.")
    raw = handler.rfile.read(length)
    content_type = str(handler.headers.get("Content-Type", "")).lower()
    if "application/json" in content_type:
        data = json.loads(raw.decode("utf-8"))
    else:
        data = {
            key: values[-1] if values else ""
            for key, values in urllib.parse.parse_qs(
                raw.decode("utf-8"), keep_blank_values=True
            ).items()
        }
    if not isinstance(data, dict):
        raise ValueError("Invalid request body.")
    return data


def supabase_request(path, method="GET", payload=None, prefer=None):
    base = get_supabase_url().rstrip("/")
    key = get_supabase_service_key().strip()
    if not base.startswith("https://") or not key:
        raise RuntimeError("Supabase service configuration is missing.")
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    data = None
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        base + "/rest/v1/" + path.lstrip("/"),
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw else {}
            return response.status, parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"message": raw[:300]}
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Supabase is temporarily unavailable.") from exc


def supabase_rest(path, method="GET", payload=None, prefer=None):
    status, result = supabase_request(path, method, payload, prefer)
    if status not in (200, 201, 204):
        raise RuntimeError("The payment record could not be saved.")
    return result


def normalize_msisdn(value):
    raw = re.sub(r"[\s().-]", "", str(value or ""))
    if raw.startswith("00"):
        raw = "+" + raw[2:]
    elif raw.startswith("0"):
        raw = "+256" + raw[1:]
    elif raw.startswith("256"):
        raw = "+" + raw
    if not re.fullmatch(r"\+2567\d{8}", raw):
        raise ValueError("Enter a valid Uganda MTN or Airtel number, for example +256 7XX XXX XXX.")
    return raw


def plan_amount_ugx(plan):
    raw_rate = os.getenv("RELWORX_USD_TO_UGX_RATE", str(DEFAULT_USD_TO_UGX)).strip()
    try:
        rate = Decimal(raw_rate)
    except InvalidOperation:
        raise RuntimeError("RELWORX_USD_TO_UGX_RATE is invalid.") from None
    if rate <= 0 or rate > Decimal("100000"):
        raise RuntimeError("RELWORX_USD_TO_UGX_RATE is outside the allowed range.")
    exact = plan["usd"] * rate
    return int((exact / Decimal("100")).to_integral_value(rounding=ROUND_CEILING) * Decimal("100"))


def relworx_config():
    api_key = os.getenv("RELWORX_API_KEY", "").strip()
    account_no = os.getenv("RELWORX_ACCOUNT_NO", "").strip()
    if not api_key or not account_no:
        raise RuntimeError("Relworx API credentials are not configured in Vercel.")
    return api_key, account_no


class RelworxTransportError(RuntimeError):
    """The provider request timed out or could not establish a connection."""


class RelworxAPIError(RuntimeError):
    """Safe, structured upstream API failure; never includes request credentials."""
    def __init__(self, status, message):
        self.upstream_status = int(status)
        self.safe_message = str(message or "Relworx rejected the request.")[:240]
        super().__init__(self.safe_message)


def relworx_api(path, method="GET", payload=None):
    api_key, _account_no = relworx_config()
    headers = {
        "Authorization": "Bearer " + api_key,
        "Accept": RELWORX_ACCEPT,
        "Content-Type": "application/json",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        RELWORX_API_BASE + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            raw = response.read().decode("utf-8", errors="replace")
            result = json.loads(raw) if raw else {}
            if not isinstance(result, dict):
                raise RuntimeError("Relworx returned an invalid response.")
            return result
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            result = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            result = {}
        message = result.get("message") or result.get("error") or "Relworx rejected the payment request."
        # Log only the upstream status and a bounded provider message. Never log
        # authorization headers, API keys, phone numbers, or payment payloads.
        safe_message = re.sub(r"[\\r\\n\\t]+", " ", str(message))[:240]
        print("RELWORX_UPSTREAM_ERROR status=%s message=%s" % (exc.code, safe_message))
        raise RelworxAPIError(exc.code, safe_message) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        print("RELWORX_TRANSPORT_ERROR type=%s" % type(exc).__name__)
        raise RelworxTransportError("Relworx did not respond before the connection timed out.") from exc


def create_payment_order(user_id, plan_key, plan, amount_ugx, merchant_reference):
    payload = {
        "user_id": user_id,
        "plan": plan["name"],
        "amount_ugx": amount_ugx,
        "amount": amount_ugx,
        "currency": "UGX",
        "duration_months": plan["duration_months"],
        "duration_days": plan["duration_days"],
        "merchant_reference": merchant_reference,
        "payment_provider": "Relworx",
        "status": "pending",
    }
    rows = supabase_rest(
        "payment_orders",
        method="POST",
        payload=payload,
        prefer="return=representation",
    )
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("The website payment order was not saved.")
    return rows[0]


def update_order(merchant_reference, payload):
    query = urllib.parse.urlencode({
        "merchant_reference": "eq." + merchant_reference,
        "payment_provider": "eq.Relworx",
        "status": "eq.pending",
    })
    return supabase_rest(
        "payment_orders?" + query,
        method="PATCH",
        payload=payload,
        prefer="return=minimal",
    )


def find_order(merchant_reference, user_id=None):
    filters = {
        "merchant_reference": "eq." + merchant_reference,
        "payment_provider": "eq.Relworx",
        "select": (
            "id,user_id,plan,amount,amount_ugx,currency,duration_months,"
            "duration_days,status,merchant_reference,relworx_internal_reference"
        ),
        "limit": "1",
    }
    if user_id:
        filters["user_id"] = "eq." + user_id
    rows = supabase_rest("payment_orders?" + urllib.parse.urlencode(filters))
    if not isinstance(rows, list):
        raise RuntimeError("The payment order lookup failed.")
    return rows[0] if rows else None


def get_relworx_status(internal_reference):
    _api_key, account_no = relworx_config()
    query = urllib.parse.urlencode({
        "internal_reference": internal_reference,
        "account_no": account_no,
    })
    return relworx_api("/mobile-money/check-request-status?" + query)


def status_value(payment):
    return str(
        payment.get("status") or payment.get("request_status") or ""
    ).strip().lower()


def fail_order(order, new_status="failed"):
    if new_status not in ("failed", "reversed"):
        new_status = "failed"
    update_order(order["merchant_reference"], {"status": new_status})


def activate_verified_payment(order, payment):
    returned_customer = str(payment.get("customer_reference") or "").strip()
    returned_internal = str(payment.get("internal_reference") or "").strip()
    if returned_customer != order["merchant_reference"]:
        raise ValueError("Relworx customer reference does not match the order.")
    if returned_internal != order.get("relworx_internal_reference"):
        raise ValueError("Relworx internal reference does not match the order.")

    try:
        paid_amount = Decimal(str(payment.get("amount")))
        expected_amount = Decimal(str(order.get("amount")))
    except (InvalidOperation, TypeError):
        raise ValueError("Relworx returned an invalid payment amount.") from None

    currency = str(payment.get("currency") or "").strip().upper()
    if paid_amount != expected_amount or currency != "UGX" or str(order.get("currency")).upper() != "UGX":
        raise ValueError("The verified Relworx amount or currency does not match this order.")

    confirmation = str(
        payment.get("provider_transaction_id")
        or payment.get("transaction_id")
        or returned_internal
    ).strip()

    result = supabase_rest(
        "rpc/complete_relworx_payment",
        method="POST",
        payload={
            "p_merchant_reference": order["merchant_reference"],
            "p_internal_reference": returned_internal,
            "p_amount": str(paid_amount),
            "p_currency": currency,
            "p_confirmation_code": confirmation,
        },
    )
    if not isinstance(result, dict):
        raise RuntimeError("The website subscription activation returned an unexpected response.")
    activation_status = result.get("status")
    if activation_status not in ("completed", "already_completed"):
        raise RuntimeError("The verified payment could not activate the subscription.")
    return activation_status


def verify_webhook_signature(handler, payload):
    secret = os.getenv("RELWORX_WEBHOOK_SECRET", "").strip()
    callback_url = os.getenv("RELWORX_WEBHOOK_URL", "").strip()
    if not secret:
        raise RuntimeError("RELWORX_WEBHOOK_SECRET is missing from Vercel.")
    if not callback_url.startswith("https://"):
        raise RuntimeError("RELWORX_WEBHOOK_URL must be the exact HTTPS callback URL configured in Relworx.")

    header = str(handler.headers.get("Relworx-Signature", "")).strip()
    fields = {}
    for item in header.split(","):
        key, separator, value = item.strip().partition("=")
        if separator:
            fields[key.strip()] = value.strip()
    timestamp = fields.get("t", "")
    received = fields.get("v", "")
    if not timestamp.isdigit() or not received:
        return False
    if abs(time.time() - int(timestamp)) > 600:
        return False

    signed_values = {
        key: str(payload.get(key, ""))
        for key in SIGNED_FIELDS
    }
    if not all(signed_values.values()):
        return False
    signed_text = callback_url + timestamp + "".join(
        key + signed_values[key] for key in sorted(SIGNED_FIELDS)
    )
    digest = hmac.new(
        secret.encode("utf-8"),
        signed_text.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    candidates = (
        digest.hex(),
        base64.b64encode(digest).decode("ascii"),
    )
    return any(hmac.compare_digest(candidate, received) for candidate in candidates)


def handle_create(handler):
    try:
        token = extract_bearer_token(handler)
        user = verify_access_token(token)
    except ValueError as exc:
        return send_json(handler, 401, {"error": str(exc)[:240]})
    if not isinstance(user, dict) or not user.get("id"):
        return send_json(handler, 401, {"error": "Please sign in again."})

    data = read_body(handler)
    requested_plan = str(data.get("plan") or "").strip().lower()
    plan_key = PLAN_ALIASES.get(requested_plan)
    if not plan_key:
        return send_json(handler, 400, {"error": "Choose a valid LM Analyzer subscription plan."})

    msisdn = normalize_msisdn(data.get("msisdn"))
    plan = PLANS[plan_key]
    amount_ugx = plan_amount_ugx(plan)
    if amount_ugx < 500 or amount_ugx > 5_000_000:
        return send_json(handler, 400, {"error": "This plan amount is outside Relworx Uganda's supported range."})

    _api_key, account_no = relworx_config()
    merchant_reference = "LM-" + uuid.uuid4().hex
    order = create_payment_order(
        str(user["id"]), plan_key, plan, amount_ugx, merchant_reference
    )

    try:
        result = relworx_api(
            "/mobile-money/request-payment",
            method="POST",
            payload={
                "account_no": account_no,
                "reference": merchant_reference,
                "msisdn": msisdn,
                "currency": "UGX",
                "amount": amount_ugx,
                "description": "LM Analyzer - " + plan["name"] + " website subscription",
            },
        )
        internal_reference = str(result.get("internal_reference") or "").strip()
        if result.get("success") is not True or not internal_reference:
            raise RuntimeError(str(result.get("message") or "Relworx did not accept the payment request.")[:240])

        update_order(
            merchant_reference,
            {"relworx_internal_reference": internal_reference},
        )
    except RelworxTransportError:
        # A timed-out POST is ambiguous: Relworx may have accepted the request
        # even though its response never reached us. Never mark it failed or
        # blindly submit a second charge. Reconcile by our unique customer ref.
        recovered = {}
        try:
            recovered = get_relworx_status(merchant_reference)
        except Exception:
            pass
        recovered_internal = str(recovered.get("internal_reference") or "").strip()
        if recovered_internal:
            update_order(
                merchant_reference,
                {"relworx_internal_reference": recovered_internal},
            )
            return send_json(handler, 200, {
                "success": True, "status": "pending",
                "customer_reference": merchant_reference,
                "internal_reference": recovered_internal,
                "message": "Relworx accepted the request. Approve the payment prompt on your phone and check its status.",
            })
        return send_json(handler, 202, {
            "success": True, "status": "pending",
            "customer_reference": merchant_reference,
            "message": "Relworx did not return a confirmation in time. We are safely checking this request. Do not submit another payment for this plan yet.",
        })
    except Exception:
        try:
            update_order(merchant_reference, {"status": "failed"})
        except Exception:
            pass
        raise

    return send_json(handler, 200, {
        "success": True,
        "status": "pending",
        "plan": plan["name"],
        "currency": "UGX",
        "amount_ugx": amount_ugx,
        "customer_reference": merchant_reference,
        "internal_reference": internal_reference,
        "message": "Relworx has sent a payment approval prompt to your phone. Approve it, then check the payment status here.",
    })


def handle_status(handler, params):
    try:
        token = extract_bearer_token(handler)
        user = verify_access_token(token)
    except ValueError as exc:
        return send_json(handler, 401, {"error": str(exc)[:240]})
    if not isinstance(user, dict) or not user.get("id"):
        return send_json(handler, 401, {"error": "Please sign in again."})

    customer_reference = str(
        (params.get("customer_reference") or [""])[0]
    ).strip()
    if not customer_reference or len(customer_reference) > 40:
        return send_json(handler, 400, {"error": "Payment reference is missing or invalid."})

    order = find_order(customer_reference, str(user["id"]))
    if not order:
        return send_json(handler, 404, {"error": "This payment order was not found for your account."})
    if order.get("status") == "completed":
        return send_json(handler, 200, {"success": True, "status": "completed", "active": True})
    if order.get("status") != "pending":
        return send_json(handler, 200, {"success": True, "status": order.get("status", "failed"), "active": False})
    internal_reference = str(order.get("relworx_internal_reference") or "").strip()
    if not internal_reference:
        # Relworx can accept a request-payment POST even when our connection
        # times out before its response arrives. Its status endpoint also accepts
        # the merchant/customer reference, so reconcile without creating a new charge.
        try:
            recovered = get_relworx_status(customer_reference)
        except RelworxTransportError:
            return send_json(handler, 200, {
                "success": True, "status": "pending", "active": False,
                "message": "Relworx is still responding slowly. This payment request remains under verification; do not pay again.",
            })
        recovered_internal = str(recovered.get("internal_reference") or "").strip()
        if not recovered_internal:
            return send_json(handler, 200, {
                "success": True, "status": "pending", "active": False,
                "message": "Relworx has not confirmed this request yet. We will keep checking safely.",
            })
        internal_reference = recovered_internal
        update_order(customer_reference, {"relworx_internal_reference": internal_reference})
        order["relworx_internal_reference"] = internal_reference

    payment = get_relworx_status(internal_reference)
    returned_state = status_value(payment)

    if returned_state in ("success", "successful", "completed"):
        activation_status = activate_verified_payment(order, payment)
        return send_json(handler, 200, {
            "success": True,
            "status": "completed",
            "active": True,
            "activation": activation_status,
        })
    if returned_state in ("failed", "failure", "cancelled", "canceled", "reversed", "invalid"):
        new_status = "reversed" if returned_state == "reversed" else "failed"
        fail_order(order, new_status)
        return send_json(handler, 200, {"success": True, "status": new_status, "active": False})

    return send_json(handler, 200, {
        "success": True,
        "status": "pending",
        "active": False,
        "message": "Payment is still pending. Approve the prompt on your phone and check again.",
    })


def handle_webhook(handler):
    payload = read_body(handler)
    if not verify_webhook_signature(handler, payload):
        return send_json(handler, 401, {"error": "Invalid Relworx webhook signature."})

    customer_reference = str(payload.get("customer_reference") or "").strip()
    internal_reference = str(payload.get("internal_reference") or "").strip()
    state = str(payload.get("status") or "").strip().lower()
    if not customer_reference or not internal_reference:
        return send_json(handler, 400, {"error": "Relworx webhook is missing its payment references."})

    order = find_order(customer_reference)
    if not order:
        return send_json(handler, 503, {"error": "Payment order is not available yet. Relworx may retry this webhook."})
    if order.get("status") == "completed":
        return send_json(handler, 200, {"success": True, "status": "already_completed"})
    if order.get("status") != "pending":
        return send_json(handler, 200, {"success": True, "status": "not_pending"})
    saved_internal_reference = str(order.get("relworx_internal_reference") or "").strip()
    if not saved_internal_reference:
        # Relworx can call the webhook immediately after accepting the request,
        # before the create handler has saved its internal reference. A 503
        # tells Relworx to retry after the order update commits.
        return send_json(handler, 503, {"error": "Payment request is still being finalized. Please retry this webhook."})
    if internal_reference != saved_internal_reference:
        return send_json(handler, 401, {"error": "Relworx internal reference does not match the saved order."})

    if state in ("failed", "failure", "cancelled", "canceled", "reversed", "invalid"):
        fail_order(order, "reversed" if state == "reversed" else "failed")
        return send_json(handler, 200, {"success": True, "status": "failed"})
    if state not in ("success", "successful", "completed"):
        return send_json(handler, 200, {"success": True, "status": "pending"})

    # Do not trust amount/currency from the webhook alone. Fetch the transaction
    # directly from Relworx, then compare it to our immutable saved order.
    payment = get_relworx_status(internal_reference)
    if status_value(payment) not in ("success", "successful", "completed"):
        return send_json(handler, 503, {"error": "Relworx has not yet confirmed the transaction status."})
    activation_status = activate_verified_payment(order, payment)
    return send_json(handler, 200, {"success": True, "status": activation_status})


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        return send_json(self, 204, {})

    def do_GET(self):
        params = query_params(self)
        action = (params.get("action") or [""])[0].lower()
        if action == "status":
            try:
                return handle_status(self, params)
            except ValueError as exc:
                return send_json(self, 400, {"error": str(exc)[:240]})
            except RuntimeError as exc:
                return send_json(self, 503, {"error": str(exc)[:240]})
            except Exception:
                return send_json(self, 500, {"error": "Payment status could not be checked."})
        return send_json(self, 400, {"error": "Unknown Relworx action."})

    def do_POST(self):
        params = query_params(self)
        action = (params.get("action") or ["create"])[0].lower()
        try:
            if action == "webhook":
                return handle_webhook(self)
            if action == "create":
                return handle_create(self)
            return send_json(self, 400, {"error": "Unknown Relworx action."})
        except ValueError as exc:
            return send_json(self, 400, {"error": str(exc)[:240]})
        except RelworxAPIError as exc:
            # Preserve a meaningful upstream status for diagnostics. 502 means
            # our backend reached Relworx but Relworx rejected/failed the call.
            return send_json(self, 502, {
                "error": "Relworx API error: " + exc.safe_message,
                "upstream_status": exc.upstream_status,
            })
        except RuntimeError as exc:
            return send_json(self, 503, {"error": str(exc)[:240]})
        except Exception as exc:
            print("RELWORX_HANDLER_ERROR type=%s" % type(exc).__name__)
            return send_json(self, 500, {"error": "Relworx payment could not be processed."})

    def log_message(self, *_args):
        return
