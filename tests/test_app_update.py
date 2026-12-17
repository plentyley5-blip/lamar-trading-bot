import unittest
from unittest.mock import Mock, patch

import handlers.app_update as app_update
from handlers.app_update import (
    PACKAGE_NAME,
    public_manifest,
    validate_release_payload,
)


class AppUpdateValidationTests(unittest.TestCase):
    def valid_payload(self):
        return {
            "package_name": PACKAGE_NAME,
            "version_code": 12,
            "version_name": "2.4.0",
            "min_supported_version_code": 8,
            "force_update": False,
            "release_notes": "Stability and security improvements.",
            "apk_url": "https://cdn.example.com/lm-analyzer.apk",
            "apk_sha256": "a" * 64,
            "apk_size_bytes": 1024,
            "notify_users": False,
        }

    def test_valid_release_is_normalized(self):
        release = validate_release_payload(self.valid_payload())
        self.assertEqual(release["package_name"], PACKAGE_NAME)
        self.assertEqual(release["version_code"], 12)
        self.assertEqual(release["status"], "published")
        self.assertTrue(release["is_active"])

    def test_rejects_fractional_version_code(self):
        body = self.valid_payload()
        body["version_code"] = 12.5
        with self.assertRaises(ValueError):
            validate_release_payload(body)

    def test_rejects_boolean_apk_size(self):
        body = self.valid_payload()
        body["apk_size_bytes"] = True
        with self.assertRaises(ValueError):
            validate_release_payload(body)

    def test_rejects_wrong_package(self):
        body = self.valid_payload()
        body["package_name"] = "com.example.other"
        with self.assertRaises(ValueError):
            validate_release_payload(body)

    def test_rejects_http_apk_url(self):
        body = self.valid_payload()
        body["apk_url"] = "http://cdn.example.com/app.apk"
        with self.assertRaises(ValueError):
            validate_release_payload(body)

    def test_rejects_invalid_checksum(self):
        body = self.valid_payload()
        body["apk_sha256"] = "not-a-checksum"
        with self.assertRaises(ValueError):
            validate_release_payload(body)

    def test_rejects_unsupported_minimum_version(self):
        body = self.valid_payload()
        body["min_supported_version_code"] = 13
        with self.assertRaises(ValueError):
            validate_release_payload(body)

    def test_force_update_for_obsolete_installed_version(self):
        row = {
            "package_name": PACKAGE_NAME,
            "version_code": 12,
            "version_name": "2.4.0",
            "min_supported_version_code": 8,
            "force_update": False,
            "release_notes": "Fixes.",
            "apk_url": "https://cdn.example.com/lm-analyzer.apk",
            "apk_sha256": "a" * 64,
            "apk_size_bytes": 1024,
        }
        manifest = public_manifest(row, 7)
        self.assertTrue(manifest["update_available"])
        self.assertTrue(manifest["force_update"])


    @patch("handlers.app_update._active_user_ids", return_value=["user-1", "user-2"])
    def test_update_push_has_android_update_center_contract(self, active_users):
        from types import ModuleType

        send_push = Mock(return_value={"sent": 2, "failed": 0, "failure_types": {}})
        fake_push_module = ModuleType("api.lm_push")
        fake_push_module.notify_user_ids = send_push
        row = {
            "package_name": PACKAGE_NAME,
            "version_code": 13,
            "version_name": "2.4.1",
            "min_supported_version_code": 9,
            "force_update": True,
        }

        with patch.dict("sys.modules", {"api.lm_push": fake_push_module}):
            result = app_update._notify_release(row)

        self.assertEqual(result["registered_users"], 2)
        self.assertEqual(result["devices_sent"], 2)
        active_users.assert_called_once_with()
        send_push.assert_called_once()
        args = send_push.call_args.args
        self.assertEqual(args[0], ["user-1", "user-2"])
        self.assertEqual(args[1], "LM Analyzer update available")
        self.assertIn("Tap to open LM Analyzer", args[2])
        self.assertEqual(args[3]["type"], "app_update_available")
        self.assertEqual(args[3]["notification_target"], "update_center")
        self.assertEqual(args[3]["update_available"], "true")
        self.assertEqual(args[3]["package_name"], PACKAGE_NAME)
        self.assertEqual(args[3]["release_version_code"], "13")
        self.assertEqual(args[3]["min_supported_version_code"], "9")
        self.assertEqual(args[3]["force_update"], "true")

    def test_no_update_for_current_version(self):
        row = {"version_code": 12, "min_supported_version_code": 1}
        manifest = public_manifest(row, 12)
        self.assertFalse(manifest["update_available"])
        self.assertFalse(manifest["force_update"])


if __name__ == "__main__":
    unittest.main()
