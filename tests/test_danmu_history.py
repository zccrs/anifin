import json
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
        self.path = os.path.join(self._tmp.name, "danmu_history.json")
        patcher = patch.object(danmu_history, "PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        danmu_history.reset_state()

    def test_merges_same_task_in_place_and_streams_each_update(self):
        published = []
        off = events.subscribe("danmu.download", published.append)
        self.addCleanup(off)

        first = danmu_history.record("triggered", item_id="a" * 32,
                                     message="播放触发弹幕下载检查")
        second = danmu_history.record("failed", item_id="a" * 32,
                                      series="葬送的芙莉莲", season=1, episode=1,
                                      episode_name="冒险的结束",
                                      site_id="bilibili", comment_id="779775",
                                      message="弹幕下载失败",
                                      error="HTTP 500")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(danmu_history.latest_seq(), 2)
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], first["id"])
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["seq"], 2)
        self.assertEqual(row["provider"], "bilibili:779775")
        self.assertEqual(row["series"], "葬送的芙莉莲")
        self.assertEqual(row["episode"], 1)
        self.assertEqual(row["episode_name"], "冒险的结束")
        self.assertEqual(row["message"], "弹幕下载失败")
        self.assertEqual(row["error"], "HTTP 500")
        self.assertTrue(row["time"])
        self.assertTrue(row["at"])

        # Each update stays a distinct SSE event; earlier snapshots are not
        # mutated by later in-place merges.
        evs = danmu_history.events_after(0)
        self.assertEqual([e["seq"] for e in evs], [1, 2])
        self.assertEqual([e["status"] for e in evs], ["triggered", "failed"])
        self.assertEqual(evs[0]["error"], "")
        self.assertEqual(evs[1]["error"], "HTTP 500")
        self.assertEqual([r["seq"] for r in danmu_history.events_after(1)], [2])
        self.assertEqual(danmu_history.events_after(2), [])
        self.assertEqual([r["status"] for r in published], ["triggered", "failed"])
        self.assertEqual(published[0]["status"], "triggered")

        # A later success clears the previous error but keeps the entry id.
        third = danmu_history.record("saved", item_id="a" * 32,
                                     series="葬送的芙莉莲", season=1, episode=1,
                                     site_id="bilibili", comment_id="779775",
                                     message="弹幕下载成功")
        self.assertEqual(third["id"], first["id"])
        row = danmu_history.records()[0]
        self.assertEqual(row["status"], "saved")
        self.assertEqual(row["error"], "")
        self.assertEqual(row["message"], "弹幕下载成功")
        self.assertEqual(danmu_history.latest_seq(), 3)
        self.assertEqual(len(danmu_history.events_after(0)), 3)

        with patch.object(danmu_history, "_LOADED", False):
            rows = danmu_history.records()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "saved")
            self.assertEqual(rows[0]["id"], first["id"])
            self.assertEqual(danmu_history.latest_seq(), 3)
        danmu_history.reset_state()
        self.assertEqual(danmu_history.records(), [])
        self.assertEqual(danmu_history.latest_seq(), 0)

    def test_newest_updated_first_and_series_fallback_key(self):
        danmu_history.record("triggered", item_id="a" * 32, message="a")
        danmu_history.record("triggered", item_id="b" * 32, message="b")
        self.assertEqual([r["item_id"] for r in danmu_history.records()],
                         ["b" * 32, "a" * 32])
        danmu_history.record("saved", item_id="a" * 32, message="a saved")
        rows = danmu_history.records()
        self.assertEqual([r["item_id"] for r in rows], ["a" * 32, "b" * 32])
        self.assertEqual(rows[0]["status"], "saved")

        # Same work/season/episode without item_id merges too; other episodes
        # stay separate entries.
        danmu_history.record("triggered", series="作品甲", season=2, episode=3,
                             message="开始")
        danmu_history.record("skipped", series="作品甲", season=2, episode=3,
                             reason="exists", message="已有弹幕")
        danmu_history.record("triggered", series="作品甲", season=2, episode=4,
                             message="另一集")
        rows = danmu_history.records()
        self.assertEqual([(r["series"], r["episode"]) for r in rows[:2]],
                         [("作品甲", 4), ("作品甲", 3)])
        self.assertEqual(rows[1]["status"], "skipped")
        self.assertEqual(rows[1]["reason"], "exists")
        self.assertEqual(len(rows), 4)

    def test_old_format_duplicate_records_are_merged_without_losing_data(self):
        old = {
            "seq": 7,
            "records": [
                {"id": "dm-old-1", "seq": 1, "at": 100, "time": "t1",
                 "status": "triggered", "item_id": "a" * 32, "series": "",
                 "season": None, "episode": None, "episode_name": "",
                 "site_id": "", "comment_id": "", "provider": "",
                 "message": "播放触发", "error": "", "reason": ""},
                {"id": "dm-old-2", "seq": 2, "at": 101, "time": "t2",
                 "status": "failed", "item_id": "a" * 32,
                 "series": "葬送的芙莉莲", "season": 1, "episode": 1,
                 "episode_name": "冒险的结束", "site_id": "bilibili",
                 "comment_id": "779775", "provider": "bilibili:779775",
                 "message": "弹幕下载失败", "error": "HTTP 500",
                 "reason": ""},
                {"id": "dm-old-3", "seq": 3, "at": 102, "time": "t3",
                 "status": "saved", "item_id": "b" * 32,
                 "series": "药屋少女的呢喃", "season": 1, "episode": 1,
                 "episode_name": "", "site_id": "danmuapi",
                 "comment_id": "65088", "provider": "danmuapi:65088",
                 "message": "成功", "error": "", "reason": ""},
                {"id": "dm-old-4", "seq": 7, "at": 107, "time": "t7",
                 "status": "queued", "item_id": "a" * 32, "series": "",
                 "season": None, "episode": None, "episode_name": "",
                 "site_id": "danmuapi", "comment_id": "64057",
                 "provider": "danmuapi:64057", "message": "插件排队",
                 "error": "no matching source", "reason": "plugin refresh"},
            ],
        }
        raw = json.dumps(old, ensure_ascii=False)
        Path(self.path).write_text(raw, encoding="utf-8")
        with patch.object(danmu_history, "_LOADED", False):
            rows = danmu_history.records()
        # Loading old data is read-only; existing file content stays intact.
        self.assertEqual(Path(self.path).read_text(encoding="utf-8"), raw)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["item_id"], "a" * 32)
        self.assertEqual(rows[0]["id"], "dm-old-1")
        self.assertEqual(rows[0]["status"], "queued")
        self.assertEqual(rows[0]["message"], "插件排队")
        self.assertEqual(rows[0]["error"], "no matching source")
        self.assertEqual(rows[0]["reason"], "plugin refresh")
        self.assertEqual(rows[0]["series"], "葬送的芙莉莲")
        self.assertEqual(rows[0]["episode"], 1)
        self.assertEqual(rows[0]["provider"], "danmuapi:64057")
        self.assertEqual(rows[1]["item_id"], "b" * 32)
        self.assertEqual(rows[1]["status"], "saved")
        self.assertEqual(danmu_history.latest_seq(), 7)

        danmu_history.record("saved", item_id="a" * 32, message="成功")
        saved = json.loads(Path(self.path).read_text(encoding="utf-8"))
        self.assertEqual(saved["seq"], 8)
        self.assertEqual(len(saved["records"]), 2)
        last = saved["records"][-1]
        self.assertEqual(last["item_id"], "a" * 32)
        self.assertEqual(last["status"], "saved")
        self.assertEqual(last["series"], "葬送的芙莉莲")
        self.assertEqual(last["id"], "dm-old-1")

    def test_old_list_only_format_loads(self):
        old = [
            {"id": "dm-1", "seq": 1, "at": 10, "time": "t1",
             "status": "triggered", "item_id": "c" * 32, "series": "",
             "season": None, "episode": None, "episode_name": "",
             "site_id": "", "comment_id": "", "provider": "",
             "message": "触发", "error": "", "reason": ""},
            {"id": "dm-2", "seq": 2, "at": 11, "time": "t2",
             "status": "saved", "item_id": "c" * 32, "series": "作品乙",
             "season": 1, "episode": 2, "episode_name": "第二集",
             "site_id": "danmuapi", "comment_id": "64057",
             "provider": "danmuapi:64057", "message": "成功",
             "error": "", "reason": ""},
        ]
        Path(self.path).write_text(json.dumps(old, ensure_ascii=False),
                                   encoding="utf-8")
        with patch.object(danmu_history, "_LOADED", False):
            rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "saved")
        self.assertEqual(rows[0]["series"], "作品乙")
        self.assertEqual(rows[0]["episode"], 2)
        self.assertEqual(danmu_history.latest_seq(), 2)

    def test_records_are_bounded(self):
        for _ in range(danmu_history.MAX_RECORDS + 25):
            danmu_history.record("skipped", reason="throttled")
        self.assertEqual(len(danmu_history.records()), danmu_history.MAX_RECORDS)
        self.assertEqual(danmu_history.latest_seq(), danmu_history.MAX_RECORDS + 25)
        self.assertEqual(len(danmu_history.events_after(0)), danmu_history.MAX_EVENTS)


if __name__ == "__main__":
    unittest.main()
