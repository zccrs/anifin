"""Regression tests for safe Jellyfin full and targeted library refreshes."""
import sys
import urllib.error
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
        with patch.object(jelly, "_req", side_effect=OSError("offline")) as request, \
             patch.object(main, "log") as log:
            result = jelly.refresh_all("http://jelly", "token")

        self.assertFalse(result["ok"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "refresh_library_state_unknown")
        request.assert_called_once_with("http://jelly/ScheduledTasks", "token")
        log.assert_called_once()

    def test_refresh_all_matches_name_only_case_insensitively(self):
        with patch.object(jelly, "_req", return_value=(200, [
                {"Name": "Library Scanning", "State": "rUnNiNg"}])) as request:
            result = jelly.refresh_all("http://jelly", "token")

        self.assertEqual(result["reason"], "refresh_library_running")
        self.assertTrue(result["skipped"])
        request.assert_called_once()

    def test_refresh_all_fails_closed_for_unrecognized_task_responses(self):
        for tasks in (None, {}, 0, "not a task list", [],
                      [{"Key": "OtherTask", "State": "Idle"}]):
            with self.subTest(tasks=tasks), \
                 patch.object(jelly, "_req", return_value=(200, tasks)) as request:
                result = jelly.refresh_all("http://jelly", "token")
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "refresh_library_state_unknown")
            request.assert_called_once_with("http://jelly/ScheduledTasks", "token")

    def test_refresh_all_fails_closed_for_matching_task_without_idle_state(self):
        for task in ({"Key": "RefreshLibrary"},
                     {"Key": "RefreshLibrary", "State": "Queued"}):
            with self.subTest(task=task), \
                 patch.object(jelly, "_req", return_value=(200, [task])) as request:
                result = jelly.refresh_all("http://jelly", "token")
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "refresh_library_state_unknown")
            request.assert_called_once_with("http://jelly/ScheduledTasks", "token")

    def test_refresh_all_fails_closed_on_permission_errors(self):
        for status in (401, 403):
            error = urllib.error.HTTPError("http://jelly/ScheduledTasks", status,
                                           "denied", {}, None)
            with self.subTest(status=status), \
                 patch.object(jelly, "_req", side_effect=error) as request:
                result = jelly.refresh_all("http://jelly", "token")
            self.assertFalse(result["ok"])
            self.assertTrue(result["skipped"])
            self.assertEqual(result["reason"], "refresh_library_state_unknown")
            request.assert_called_once()

    def test_meta_update_prefers_targeted_refresh(self):
        with patch("jf_refresh.flush_now", return_value={"ok": True, "sent": 3}) as local, \
             patch.object(main.jelly, "refresh_all") as full:
            result = main._refresh_jellyfin_after_meta_git_update(
                {"url": "http://jelly", "api_key": "token"}, "v1")

        self.assertEqual(result["sent"], 3)
        local.assert_called_once_with("meta_git_update")
        full.assert_not_called()

    def test_meta_update_skips_full_refresh_without_targeted_paths(self):
        with patch("jf_refresh.flush_now", return_value={"ok": True, "sent": 0}), \
             patch.object(main.jelly, "refresh_all") as full:
            result = main._refresh_jellyfin_after_meta_git_update(
                {"url": "http://jelly", "api_key": "token"}, "v1")

        self.assertTrue(result["ok"])
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "no_targeted_paths")
        full.assert_not_called()

    def test_startup_does_not_accept_unknown_refresh_state_as_ready(self):
        self.assertFalse(main._startup_jelly_refresh_succeeded(
            {"ok": False, "skipped": True,
             "reason": "refresh_library_state_unknown"}))
        self.assertTrue(main._startup_jelly_refresh_succeeded(
            {"ok": True, "skipped": True,
             "reason": "refresh_library_running"}))


if __name__ == "__main__":
    unittest.main()
