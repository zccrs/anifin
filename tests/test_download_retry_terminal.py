import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_manager as DM


class DownloadRetryTerminalTests(unittest.TestCase):
    def test_normalization_retry_limit_records_terminal_failure(self):
        task = {"work": "w", "season": 1, "ep": 10}
        result = {"failed": 0}
        records = []
        self.assertFalse(DM._normalization_failed(task, "rename conflict", result, records.append))
        self.assertFalse(DM._normalization_failed(task, "rename conflict", result, records.append))
        self.assertTrue(DM._normalization_failed(task, "rename conflict", result, records.append))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertIn("已重试 3 次", records[0]["error"])

    def test_notify_done_dedupes_same_episode(self):
        work = {"id": "w", "title": "Show", "library": "动漫"}
        task = {"work": "w", "season": 1, "ep": 10, "title": "release"}
        with patch.object(DM.C, "load", return_value={"notifications": [
                {"kind": "download", "work": "w", "season": 1, "ep": 10}]}), \
             patch.object(DM.notify, "push") as push:
            DM.notify_done(work, task)
        push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
