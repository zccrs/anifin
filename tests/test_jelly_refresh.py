"""Regression tests for safe Jellyfin full and targeted library refreshes."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import jelly
import main


class JellyRefreshTest(unittest.TestCase):
    def setUp(self):
        jelly._refresh_last.clear()

    def tearDown(self):
        jelly._refresh_last.clear()

    def test_refresh_all_skips_running_refresh_library_task(self):
        responses = []

        def request(url, token, method="GET", body=None, timeout=None):
            responses.append((url, method))
            if url.endswith("/ScheduledTasks"):
                return 200, [{"Key": "RefreshLibrary", "State": "Running"}]
            return 204, ""

        with patch.object(jelly, "_req", side_effect=request):
            result = jelly.refresh_all("http://jelly", "token")

        self.assertEqual(result["reason"], "refresh_library_running")
        self.assertTrue(result["skipped"])
        self.assertEqual(responses, [("http://jelly/ScheduledTasks", "GET")])

    def test_refresh_all_posts_when_scan_is_idle(self):
        calls = []

        def request(url, token, method="GET", body=None, timeout=None):
            calls.append((url, method))
            if url.endswith("/ScheduledTasks"):
                return 200, [{"Key": "RefreshLibrary", "State": "Idle"}]
            return 204, ""

        with patch.object(jelly, "_req", side_effect=request):
            result = jelly.refresh_all("http://jelly", "token")

        self.assertTrue(result["ok"])
        self.assertEqual(calls, [("http://jelly/ScheduledTasks", "GET"),
                                 ("http://jelly/Library/Refresh", "POST")])

    def test_refresh_all_fails_closed_when_task_state_cannot_be_read(self):
        with patch.object(jelly, "_req", side_effect=OSError("offline")) as request:
            result = jelly.refresh_all("http://jelly", "token")

        self.assertFalse(result["ok"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "refresh_library_state_unknown")
        request.assert_called_once_with("http://jelly/ScheduledTasks", "token")

    def test_meta_update_prefers_targeted_refresh(self):
        with patch("jf_refresh.flush_now", return_value={"ok": True, "sent": 3}) as local, \
             patch.object(main.jelly, "refresh_all") as full:
            result = main._refresh_jellyfin_after_meta_git_update(
                {"url": "http://jelly", "api_key": "token"}, "v1")

        self.assertEqual(result["sent"], 3)
        local.assert_called_once_with("meta_git_update")
        full.assert_not_called()

    def test_meta_update_falls_back_to_guarded_full_refresh_without_paths(self):
        with patch("jf_refresh.flush_now", return_value={"ok": True, "sent": 0}), \
             patch.object(main.jelly, "refresh_all", return_value={"ok": True}) as full:
            result = main._refresh_jellyfin_after_meta_git_update(
                {"url": "http://jelly", "api_key": "token"}, "v1")

        self.assertTrue(result["ok"])
        full.assert_called_once_with("http://jelly", "token")


if __name__ == "__main__":
    unittest.main()
