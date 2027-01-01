import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import danmu_history
import events


class DanmuHistoryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        path = os.path.join(self._tmp.name, "danmu_history.json")
        patcher = patch.object(danmu_history, "PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        danmu_history.reset_state()

    def test_records_persist_and_stream_in_order(self):
        published = []
        off = events.subscribe("danmu.download", published.append)
        self.addCleanup(off)

        first = danmu_history.record("triggered", item_id="a" * 32,
                                     message="播放触发弹幕下载检查")
        second = danmu_history.record("failed", item_id="a" * 32,
                                      series="葬送的芙莉莲", season=1, episode=1,
                                      episode_name="冒险的结束",
                                      site_id="bilibili", comment_id="779775",
                                      error="HTTP 500")
        self.assertEqual(danmu_history.latest_seq(), 2)
        self.assertEqual([r["status"] for r in danmu_history.records()],
                         ["failed", "triggered"])
        self.assertEqual(second["provider"], "bilibili:779775")
        self.assertEqual(second["series"], "葬送的芙莉莲")
        self.assertTrue(second["time"])
        self.assertTrue(second["at"])
        self.assertEqual([r["seq"] for r in danmu_history.events_after(1)], [2])
        self.assertEqual([r["seq"] for r in danmu_history.events_after(2)], [])
        self.assertEqual([r["seq"] for r in published], [1, 2])

        with patch.object(danmu_history, "_LOADED", False):
            self.assertEqual([r["status"] for r in danmu_history.records()],
                             ["failed", "triggered"])
            self.assertEqual(danmu_history.latest_seq(), 2)
        danmu_history.reset_state()
        self.assertEqual(danmu_history.records(), [])
        self.assertEqual(danmu_history.latest_seq(), 0)

    def test_records_are_bounded(self):
        for _ in range(danmu_history.MAX_RECORDS + 25):
            danmu_history.record("skipped", reason="throttled")
        self.assertEqual(len(danmu_history.records()), danmu_history.MAX_RECORDS)
        self.assertEqual(danmu_history.latest_seq(), danmu_history.MAX_RECORDS + 25)
        self.assertEqual(len(danmu_history.events_after(0)), danmu_history.MAX_EVENTS)


if __name__ == "__main__":
    unittest.main()
