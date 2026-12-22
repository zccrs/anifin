import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import video_events as events
import video_store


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


if __name__ == "__main__":
    unittest.main()
