import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_manager
import video_store


class ExistingVideoCloudCompletionTest(unittest.TestCase):
    def test_existing_episode_finishes_stale_batch_without_rechecking_cloud_task(self):
        task = {
            "work": "fe219ed8a707", "season": 1, "ep": 1, "batch": True,
            "episode_range": [1, 12], "title": "[NEST] 愚者之夜 [01-12Fin]",
            "cloud_destination": {"type": "quark", "mount_id": "mq", "task_id": "old"},
            "using_fallback": True,
        }
        work = {"id": task["work"], "title": "愚者之夜", "library": "动漫"}
        result = {"done": 0, "failed": 0}
        history = [{"work": task["work"], "season": 1, "ep": 1,
                    "status": "done", "task_state": "done", "added": 1798540273,
                    "at": 1798540300, "strm": "/existing/S01E01.strm"}]
        cfg = {"history": history}
        with patch.object(download_manager.library, "get", return_value=work), \
             patch.object(download_manager.video_manager.VideoManager, "has_video",
                          return_value=True) as has_video, \
             patch.object(video_store, "completed",
                          side_effect=AssertionError("stale cloud task must be skipped")):
            pending, requeued = download_manager.process_cloud_tasks(
                cfg, [task], "/meta", result,
                lambda entry: download_manager.record_history(history, entry))

        has_video.assert_called_once_with(work, 1, 1)
        self.assertEqual(pending, [])
        self.assertEqual(requeued, [])
        self.assertEqual(result, {"done": 1, "failed": 0})
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "done")
        self.assertEqual(history[0]["task_state"], "done")
        self.assertTrue(history[0]["preexisting"])
        self.assertEqual(history[0]["added"], 1798540273)
        self.assertEqual(history[0]["strm"], "/existing/S01E01.strm")


if __name__ == "__main__":
    unittest.main()
