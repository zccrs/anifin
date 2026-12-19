import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import jelly


class WizardTests(unittest.TestCase):
    def test_api_key_created_via_jellyfin(self):
        with patch.object(jelly, "_req", side_effect=[
                (200, {"Items": []}), (204, ""),
                (200, {"Items": [{"AppName": "Anifin", "AccessToken": "test-key", "IsActive": False}]})]) as request, \
             patch.object(jelly, "ping", return_value={"ok": True}):
            result = jelly.ensure_api_key("http://jf", "session")
        self.assertEqual(result, {"ok": True, "key": "test-key"})
        self.assertEqual(request.call_args_list[1].args, ("http://jf/Auth/Keys?app=Anifin", "session"))
        self.assertEqual(request.call_args_list[1].kwargs["method"], "POST")

    def test_api_key_reused(self):
        with patch.object(jelly, "_req", return_value=(200, {
                "Items": [{"AppName": "Anifin", "AccessToken": "existing", "IsActive": False}]})) as request, \
             patch.object(jelly, "ping", return_value={"ok": True}):
            result = jelly.ensure_api_key("http://jf", "session")
        self.assertEqual(result["key"], "existing")
        request.assert_called_once()

    def test_first_user_initialized_before_update(self):
        calls = []

        def get(request, **kwargs):
            calls.append(("GET", request.full_url))
            return io.BytesIO(b'{"Name":"Jellyfin"}')

        def post(url, body):
            calls.append(("POST", url))
            return 204, b""

        with patch.object(jelly.urllib.request, "urlopen", side_effect=get), patch.object(jelly, "_post", side_effect=post):
            result = jelly.setup_wizard("http://jf", admin_password="test-password")
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [
            ("GET", "http://jf/Startup/User"),
            ("POST", "http://jf/Startup/Configuration"),
            ("POST", "http://jf/Startup/User"),
            ("POST", "http://jf/Startup/Complete"),
        ])

    def test_missing_admin_readback_fails(self):
        responses = [(200, []), (200, {"Id": "id", "Name": "anifin"}),
                     (204, b""), (204, b""), (200, [])]
        with patch.object(jelly, "_req", side_effect=responses):
            result = jelly.ensure_admin("http://jf", "key", new_password="test-password")
        self.assertFalse(result["ok"])
        self.assertIn("回读", result["error"])

    def test_policy_error_fails(self):
        responses = [(200, []), (200, {"Id": "id", "Name": "anifin"}), (204, b"")]
        with patch.object(jelly, "_req", side_effect=responses + [RuntimeError("policy failed")]):
            result = jelly.ensure_admin("http://jf", "key", new_password="test-password")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
