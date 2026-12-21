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

    def test_disable_transcoding_for_all_users(self):
        before = [{"Id": "a", "Name": "admin", "Policy": {
                     "EnableVideoPlaybackTranscoding": True,
                     "EnableAudioPlaybackTranscoding": True,
                     "ForceRemoteSourceTranscoding": True,
                     "EnableAllFolders": True}},
                  {"Id": "b", "Name": "viewer", "Policy": {
                     "EnableVideoPlaybackTranscoding": False,
                     "EnableAudioPlaybackTranscoding": False,
                     "ForceRemoteSourceTranscoding": False}}]
        after = [{"Id": "a", "Name": "admin", "Policy": dict(
                     before[0]["Policy"], EnableVideoPlaybackTranscoding=False,
                     EnableAudioPlaybackTranscoding=False,
                     ForceRemoteSourceTranscoding=False)}, before[1]]
        calls = []

        def req(url, token, method="GET", body=None):
            calls.append((url, method, body))
            if method == "POST":
                return 204, ""
            return (200, before) if len([c for c in calls if c[1] == "GET"]) == 1 else (200, after)

        with patch.object(jelly, "_req", side_effect=req):
            result = jelly.disable_transcoding("http://jf", "key")
        self.assertTrue(result["ok"])
        self.assertEqual(result["changed"], ["admin"])
        post = next(c for c in calls if c[1] == "POST")
        self.assertEqual(post[0], "http://jf/Users/a/Policy")
        self.assertFalse(post[2]["EnableVideoPlaybackTranscoding"])
        self.assertFalse(post[2]["EnableAudioPlaybackTranscoding"])
        self.assertFalse(post[2]["ForceRemoteSourceTranscoding"])
        self.assertTrue(post[2]["EnableAllFolders"])

    def test_new_user_defaults_to_no_transcoding(self):
        seen = []

        def req(url, token, method="GET", body=None):
            seen.append((url, method, body))
            if url.endswith("/Users/New"):
                return 200, {"Id": "u1", "Name": "viewer", "Policy": {
                    "EnableVideoPlaybackTranscoding": True,
                    "EnableAudioPlaybackTranscoding": True,
                    "ForceRemoteSourceTranscoding": True}}
            return 204, ""

        with patch.object(jelly, "_req", side_effect=req):
            result = jelly.create_user("http://jf", "key", "viewer", "pw")
        self.assertTrue(result["ok"])
        self.assertTrue(result["user"]["id"])
        pol_call = next(c for c in seen if c[0].endswith("/Users/u1/Policy"))
        self.assertFalse(pol_call[2]["EnableVideoPlaybackTranscoding"])
        self.assertFalse(pol_call[2]["EnableAudioPlaybackTranscoding"])
        self.assertFalse(pol_call[2]["ForceRemoteSourceTranscoding"])

    def test_policy_error_fails(self):
        responses = [(200, []), (200, {"Id": "id", "Name": "anifin"}), (204, b"")]
        with patch.object(jelly, "_req", side_effect=responses + [RuntimeError("policy failed")]):
            result = jelly.ensure_admin("http://jf", "key", new_password="test-password")
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
