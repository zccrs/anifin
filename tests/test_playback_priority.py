import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import video_events as events
import video_store
import event_checker


class PlaybackPriorityTest(unittest.TestCase):
    def tearDown(self):
        events.playback_ready("work", 2, 7)

    def test_only_requested_episode_is_checked(self):
        events.request_playback("work", 2, 7)
        target = {"work": "work", "season": 2, "ep": 7,
                  "cloud_destination": {"mount_id": "m"}}
        other = {"work": "work", "season": 2, "ep": 8,
                 "cloud_destination": {"mount_id": "m"}}
        cfg = {"tasks": [other, target], "follow": []}
        with patch.object(engine.video_store, "completed", return_value=None) as completed:
            result = engine.run(cfg, log=lambda *a: None, follow_check=False, playback_only=True)
        self.assertTrue(result["ok"])
        completed.assert_called_once_with(cfg, target)
        self.assertIn(other, cfg["tasks"])
        self.assertIn(target, cfg["tasks"])

    def test_requested_cloud_retries_after_two_seconds(self):
        events.request_playback("work", 2, 7)
        task = {"work": "work", "season": 2, "ep": 7, "_115_check_at": 100}
        with patch.object(video_store.time, "time", return_value=103):
            def unavailable(_):
                raise OSError("not ready")
            self.assertFalse(video_store._ensure_cloud_ready(task, "115", "115", ["f"], unavailable))
        self.assertEqual(task["_115_check_at"], 103)
        events.playback_ready("work", 2, 7)
        with patch.object(video_store.time, "time", return_value=106):
            self.assertFalse(video_store._ensure_cloud_ready(task, "115", "115", ["f"], unavailable))
        self.assertEqual(task["_115_check_at"], 103)

    def test_playback_request_yields_follow_scan_at_work_boundary(self):
        cfg = {"tasks": [], "follow": [
            {"id": f"work-{i}", "name": f"work-{i}"} for i in range(6)
        ]}
        visited = []

        def have_by_season(_meta, wid):
            visited.append(wid)
            __import__("time").sleep(0.05)  # stand in for one slow follow inspection
            if wid == "work-0":
                with patch.object(event_checker, "_ensure_worker"):
                    event_checker.request_check("playback", playback_only=True,
                                                follow_check=False, only_work="playback")
                return {}, None
            return {}, None

        event_checker.reset()
        try:
            with patch.object(engine, "_have_by_season", side_effect=have_by_season), \
                    patch.object(engine.video_store, "target_error", return_value=""):
                started = __import__("time").monotonic()
                result = engine.run(cfg, log=lambda *a: None, force=True,
                                    follow_check=True)
                elapsed = __import__("time").monotonic() - started
            self.assertTrue(result["ok"])
            self.assertEqual(visited, ["work-0"])
            self.assertLess(elapsed, 0.2)
            self.assertTrue(event_checker.playback_request_pending())
        finally:
            event_checker.reset()


if __name__ == "__main__":
    unittest.main()
