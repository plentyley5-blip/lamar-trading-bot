import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from handlers import analysis_setup_action as endpoint


USER = "11111111-1111-1111-1111-111111111111"


class DummyHandler:
    def __init__(self, body):
        raw = json.dumps(body).encode("utf-8")
        self.headers = {
            "Content-Length": str(len(raw)),
            "Authorization": "Bearer valid-token",
        }
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.path = "/api/router?instrument=EURUSD"
        self.status = None
        self.response_headers = []

    def send_response(self, status):
        self.status = status

    def send_header(self, key, value):
        self.response_headers.append((key, value))

    def end_headers(self):
        pass


def invoke(body, existing_state):
    handler = DummyHandler(body)
    rows = [{
        "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "setup_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
        "user_id": USER,
        "instrument": "EURUSD",
        "status": existing_state,
        "revision": 2,
        "updated_at": "2026-12-02T09:00:00+00:00",
        "metadata": {},
    }]

    def fake_db(method, path, payload=None):
        if method == "GET":
            return rows
        if method == "PATCH":
            rows[0].update(payload)
            return [dict(rows[0])]
        raise AssertionError("Unexpected database method")

    with (
        patch.object(endpoint, "extract_bearer_token", return_value="valid-token"),
        patch.object(endpoint, "verify_access_token", return_value={"id": USER}),
        patch.object(endpoint, "_db_request", side_effect=fake_db),
    ):
        endpoint.handler.do_POST(handler)
    return handler, json.loads(handler.wfile.getvalue().decode("utf-8")), rows[0]


def invoke_initial_clean(existing_rows):
    handler = DummyHandler({"instrument": "EURUSD", "action": "INITIALIZE_CLEAN"})
    rows = existing_rows

    def fake_db(method, path, payload=None):
        if method == "GET":
            return rows
        if method == "POST":
            created = dict(payload or {})
            created.update({
                "id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "updated_at": "2026-12-02T09:10:00+00:00",
            })
            rows.append(created)
            return [created]
        raise AssertionError("Unexpected database method")

    with (
        patch.object(endpoint, "extract_bearer_token", return_value="valid-token"),
        patch.object(endpoint, "verify_access_token", return_value={"id": USER}),
        patch.object(endpoint, "_db_request", side_effect=fake_db),
    ):
        endpoint.handler.do_POST(handler)
    response = json.loads(handler.wfile.getvalue().decode("utf-8"))
    return handler, response, rows


def invoke_get(existing_rows):
    handler = DummyHandler({})
    rows = existing_rows

    def fake_db(method, path, payload=None):
        if method == "GET":
            return rows
        if method == "PATCH":
            rows[0].update(payload or {})
            return [dict(rows[0])]
        raise AssertionError("Unexpected database method")

    with (
        patch.object(endpoint, "extract_bearer_token", return_value="valid-token"),
        patch.object(endpoint, "verify_access_token", return_value={"id": USER}),
        patch.object(endpoint, "_db_request", side_effect=fake_db),
    ):
        endpoint.handler.do_GET(handler)
    return handler, json.loads(handler.wfile.getvalue().decode("utf-8"))


class ChartSetupActionTests(unittest.TestCase):
    def test_get_returns_only_the_signed_in_users_tracked_setup(self):
        row = {"user_id": USER, "instrument": "EURUSD", "status": "PENDING"}
        handler, response = invoke_get([row])
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup"]["status"], "PENDING")
        self.assertEqual(response["instrument"], "EURUSD")

    def test_get_returns_null_when_user_has_no_setup_for_instrument(self):
        handler, response = invoke_get([])
        self.assertEqual(handler.status, 200)
        self.assertIsNone(response["setup"])

    def test_get_marks_expired_pending_order_as_cancel_required(self):
        expiry = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        row = {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "setup_id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "user_id": USER,
            "instrument": "EURUSD",
            "status": "PENDING",
            "expires_at": expiry,
            "revision": 2,
            "updated_at": "2026-12-02T09:00:00+00:00",
            "metadata": {},
        }
        handler, response = invoke_get([row])
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup"]["status"], "CANCEL_REQUIRED")
        self.assertEqual(row["status"], "CANCEL_REQUIRED")
        self.assertEqual(row["revision"], 3)

    def test_initialise_clean_requires_user_confirmation_and_creates_baseline(self):
        handler, response, rows = invoke_initial_clean([])
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "CLEAR")
        self.assertEqual(rows[0]["status"], "CLEAR")
        self.assertEqual(rows[0]["direction"], "NONE")
        self.assertEqual(rows[0]["order_type"], "NONE")
        self.assertTrue(rows[0]["metadata"]["clean_baseline"])

    def test_initialise_clean_does_not_overwrite_an_existing_setup(self):
        existing = [{
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "user_id": USER,
            "instrument": "EURUSD",
            "status": "PENDING",
        }]
        handler, response, rows = invoke_initial_clean(existing)
        self.assertEqual(handler.status, 409)
        self.assertEqual(rows[0]["status"], "PENDING")
        self.assertIn("tracked setup already exists", response["error"])

    def test_cancel_pending_requires_pending_state_and_marks_cancelled(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "CANCEL_PENDING"},
            "PENDING",
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "CANCELLED")
        self.assertEqual(row["status"], "CANCELLED")
        self.assertEqual(row["revision"], 3)

    def test_market_recommendation_can_be_confirmed_as_taken(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "CONFIRM_TAKEN"},
            "RECOMMENDED",
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "TRIGGERED")
        self.assertEqual(row["status"], "TRIGGERED")
        self.assertEqual(row["metadata"]["user_confirmation"]["action"], "CONFIRM_TAKEN")

    def test_dismiss_untaken_market_recommendation(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "DISMISS_RECOMMENDATION"},
            "RECOMMENDED",
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "CANCELLED")
        self.assertEqual(row["metadata"]["user_confirmation"]["action"], "DISMISS_RECOMMENDATION")

    def test_close_confirmation_marks_triggered_position_closed(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "CONFIRM_CLOSED"},
            "TRIGGERED",
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "CLOSED")
        self.assertEqual(row["status"], "CLOSED")

    def test_stop_touch_requires_explicit_no_active_position_confirmation(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "CONFIRM_NO_ACTIVE"},
            "STOP_CONFIRM_REQUIRED",
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "CLOSED")
        self.assertEqual(row["status"], "CLOSED")
        self.assertIn("no active order or position remains", response["message"])

    def test_triggered_setup_requires_explicit_broker_flat_confirmation(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "CONFIRM_NO_ACTIVE"},
            "TRIGGERED",
        )
        self.assertEqual(handler.status, 200)
        self.assertEqual(response["setup_status"], "CLOSED")
        self.assertEqual(row["status"], "CLOSED")
        self.assertIn("no active order or position remains", response["message"])

    def test_close_confirmation_does_not_close_a_pending_order(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "CONFIRM_CLOSED"},
            "PENDING",
        )
        self.assertEqual(handler.status, 409)
        self.assertEqual(row["status"], "PENDING")
        self.assertIn("not recorded as an active/reached position", response["error"])

    def test_dismiss_action_does_not_clear_pending_order(self):
        handler, response, row = invoke(
            {"instrument": "EURUSD", "action": "DISMISS_RECOMMENDATION"},
            "PENDING",
        )
        self.assertEqual(handler.status, 409)
        self.assertEqual(row["status"], "PENDING")

if __name__ == "__main__":
    unittest.main()
