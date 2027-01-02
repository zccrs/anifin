import builtins
import json
import os
import sys
import tempfile
import threading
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

    def test_same_task_status_updates_single_record_in_place(self):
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
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(danmu_history.latest_seq(), 2)
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["provider"], "bilibili:779775")
        self.assertEqual(row["series"], "葬送的芙莉莲")
        self.assertEqual(row["episode_name"], "冒险的结束")
        self.assertEqual(row["error"], "HTTP 500")
        self.assertTrue(row["time"])
        self.assertTrue(row["at"])

        streamed = danmu_history.events_after(0)
        self.assertEqual([r["seq"] for r in streamed], [1, 2])
        self.assertEqual([r["status"] for r in streamed], ["triggered", "failed"])
        self.assertEqual([r["status"] for r in published], ["triggered", "failed"])
        self.assertEqual([r["seq"] for r in danmu_history.events_after(1)], [2])
        self.assertEqual([r["status"] for r in danmu_history.events_after(1)], ["failed"])
        self.assertEqual(danmu_history.events_after(2), [])

        third = danmu_history.record("saved", item_id="a" * 32,
                                     series="葬送的芙莉莲", season=1, episode=1,
                                     site_id="danmuapi", comment_id="64057",
                                     message="弹幕下载成功并写入元数据层")
        self.assertEqual(third["id"], first["id"])
        self.assertEqual(third["status"], "saved")
        self.assertEqual(third["error"], "")
        self.assertEqual(third["provider"], "danmuapi:64057")
        self.assertEqual(len(danmu_history.records()), 1)
        self.assertEqual(danmu_history.latest_seq(), 3)
        self.assertEqual([r["status"] for r in danmu_history.events_after(0)],
                         ["triggered", "failed", "saved"])

        with patch.object(danmu_history, "_LOADED", False):
            rows = danmu_history.records()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], first["id"])
            self.assertEqual(rows[0]["status"], "saved")
            self.assertEqual(rows[0]["provider"], "danmuapi:64057")
            self.assertEqual(danmu_history.latest_seq(), 3)
        danmu_history.reset_state()
        self.assertEqual(danmu_history.records(), [])
        self.assertEqual(danmu_history.latest_seq(), 0)

    def test_episode_without_item_id_merges_and_distinct_tasks_stay_separate(self):
        danmu_history.record("triggered", series="作品", season=1, episode=1)
        danmu_history.record("saved", series="作品", season=1, episode=1,
                             provider="danmuapi:1")
        danmu_history.record("triggered", series="作品", season=1, episode=2)
        rows = danmu_history.records()
        self.assertEqual([(r["episode"], r["status"]) for r in rows],
                         [(2, "triggered"), (1, "saved")])
        self.assertEqual(rows[1]["provider"], "danmuapi:1")

    def test_legacy_file_duplicate_rows_fold_into_latest_state(self):
        legacy = {
            "seq": 7,
            "records": [
                {"id": "dm-old-1", "seq": 1, "at": 10, "time": "t1",
                 "status": "triggered", "item_id": "c" * 32, "series": "",
                 "season": None, "episode": None, "episode_name": "",
                 "site_id": "", "comment_id": "", "provider": "",
                 "message": "播放触发", "error": "", "reason": ""},
                {"id": "dm-old-2", "seq": 2, "at": 20, "time": "t2",
                 "status": "saved", "item_id": "c" * 32, "series": "作品",
                 "season": 1, "episode": 1, "episode_name": "第一集",
                 "site_id": "bilibili", "comment_id": "779775",
                 "provider": "bilibili:779775", "message": "成功",
                 "error": "", "reason": ""},
                {"id": "dm-old-3", "seq": 3, "at": 30, "time": "t3",
                 "status": "skipped", "item_id": "d" * 32, "series": "另一部",
                 "season": 1, "episode": 1, "episode_name": "",
                 "site_id": "", "comment_id": "", "provider": "",
                 "message": "已有弹幕", "error": "", "reason": "exists"},
            ],
        }
        with open(danmu_history.PATH, "w", encoding="utf-8") as stream:
            json.dump(legacy, stream, ensure_ascii=False)
        with patch.object(danmu_history, "_LOADED", False):
            rows = danmu_history.records()
            self.assertEqual(len(rows), 2)
            merged = next(r for r in rows if r["item_id"] == "c" * 32)
            self.assertEqual(merged["id"], "dm-old-1")
            self.assertEqual(merged["status"], "saved")
            self.assertEqual(merged["series"], "作品")
            self.assertEqual(merged["episode"], 1)
            self.assertEqual(merged["provider"], "bilibili:779775")
            self.assertEqual(merged["seq"], 2)
            self.assertEqual(danmu_history.latest_seq(), 7)
            self.assertEqual(danmu_history.events_after(0), [])
            danmu_history.record("failed", item_id="c" * 32,
                                 series="作品", season=1, episode=1,
                                 error="重试失败")
            rows = danmu_history.records()
            self.assertEqual(len(rows), 2)
            merged = next(r for r in rows if r["item_id"] == "c" * 32)
            self.assertEqual(merged["id"], "dm-old-1")
            self.assertEqual(merged["status"], "failed")
            self.assertEqual(merged["seq"], 8)
            self.assertEqual(danmu_history.latest_seq(), 8)

    def test_concurrent_first_load_and_write_keeps_both_records(self):
        legacy = {
            "seq": 1,
            "records": [
                {"id": "dm-old", "seq": 1, "at": 1, "time": "t1",
                 "status": "skipped", "item_id": "o" * 32, "series": "旧任务",
                 "season": 1, "episode": 1, "episode_name": "",
                 "site_id": "", "comment_id": "", "provider": "",
                 "message": "", "error": "", "reason": "exists"},
            ],
        }
        with open(danmu_history.PATH, "w", encoding="utf-8") as stream:
            json.dump(legacy, stream, ensure_ascii=False)
        real_open = builtins.open
        load_started = threading.Event()
        release_load = threading.Event()
        write_done = threading.Event()

        def slow_open(file, *args, **kwargs):
            stream = real_open(file, *args, **kwargs)
            mode = args[0] if args else kwargs.get("mode", "r")
            if str(file) == danmu_history.PATH and "r" in str(mode):
                load_started.set()
                release_load.wait(3)
            return stream

        errors = []

        def reader():
            try:
                danmu_history.records()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def writer():
            try:
                danmu_history.record("saved", item_id="n" * 32, series="新任务",
                                     season=1, episode=1)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                write_done.set()

        with patch.object(danmu_history, "_LOADED", False), \
             patch("builtins.open", side_effect=slow_open):
            t_reader = threading.Thread(target=reader)
            t_reader.start()
            self.assertTrue(load_started.wait(3))
            t_writer = threading.Thread(target=writer)
            t_writer.start()
            write_done.wait(0.3)
            release_load.set()
            t_reader.join(5)
            t_writer.join(5)
        self.assertFalse(t_reader.is_alive())
        self.assertFalse(t_writer.is_alive())
        self.assertEqual(errors, [])
        rows = danmu_history.records()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["item_id"] for r in rows}, {"o" * 32, "n" * 32})
        self.assertEqual(danmu_history.latest_seq(), 2)

    def test_repeated_skip_updates_same_row_without_new_event(self):
        first = danmu_history.record(
            "skipped", item_id="s" * 32, series="魂环", season=1, episode=1,
            episode_name="1輪目", reason="exists", message="已有弹幕 XML，跳过下载")
        seq = danmu_history.latest_seq()
        published = []
        off = events.subscribe("danmu.download", published.append)
        self.addCleanup(off)
        second = danmu_history.record(
            "skipped", item_id="s" * 32, series="魂环", season=1, episode=1,
            episode_name="1輪目", reason="exists", message="已有弹幕 XML，跳过下载")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["seq"], first["seq"])
        self.assertEqual(danmu_history.latest_seq(), seq)
        self.assertEqual(danmu_history.records()[0]["seq"], first["seq"])
        self.assertEqual(published, [])

    def test_skip_metadata_backfill_updates_existing_row(self):
        first = danmu_history.record(
            "skipped", item_id="t" * 32, reason="exists",
            message="已有弹幕 XML，跳过下载")
        self.assertEqual(first["series"], "")
        second = danmu_history.record(
            "skipped", item_id="t" * 32, series="魂环", season=1, episode=1,
            episode_name="1輪目", reason="exists", message="已有弹幕 XML，跳过下载")
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["series"], "魂环")
        self.assertEqual(second["season"], 1)
        self.assertEqual(second["episode"], 1)
        self.assertEqual(second["episode_name"], "1輪目")
        self.assertEqual(danmu_history.latest_seq(), 2)
        third = danmu_history.record(
            "skipped", item_id="t" * 32, series="魂环", season=1, episode=1,
            episode_name="1輪目", reason="exists", message="已有弹幕 XML，跳过下载")
        self.assertEqual(third["seq"], second["seq"])
        self.assertEqual(danmu_history.latest_seq(), 2)

    def test_saved_record_not_downgraded_by_skip(self):
        saved = danmu_history.record(
            "saved", item_id="u" * 32, series="作品", season=1, episode=1,
            provider="danmuapi:1")
        seq = danmu_history.latest_seq()
        skipped = danmu_history.record(
            "skipped", item_id="u" * 32, series="作品", season=1, episode=1,
            reason="exists", message="已有弹幕 XML，跳过下载")
        self.assertEqual(skipped["id"], saved["id"])
        self.assertEqual(skipped["status"], "saved")
        self.assertEqual(skipped["provider"], "danmuapi:1")
        self.assertEqual(skipped["seq"], saved["seq"])
        self.assertEqual(danmu_history.latest_seq(), seq)
        self.assertEqual(danmu_history.records()[0]["status"], "saved")

    def test_legacy_throttled_skips_dropped_on_load(self):
        legacy = {
            "seq": 3,
            "records": [
                {"id": "dm-old-1", "seq": 1, "at": 10, "time": "t1",
                 "status": "skipped", "item_id": "a" * 32, "series": "",
                 "season": None, "episode": None, "episode_name": "",
                 "site_id": "", "comment_id": "", "provider": "",
                 "message": "300 秒内已检查，跳过重复下载", "error": "",
                 "reason": "throttled"},
                {"id": "dm-old-2", "seq": 2, "at": 20, "time": "t2",
                 "status": "failed", "item_id": "b" * 32, "series": "作品",
                 "season": 1, "episode": 1, "episode_name": "",
                 "site_id": "", "comment_id": "", "provider": "",
                 "message": "弹幕下载失败", "error": "no matching source",
                 "reason": ""},
            ],
        }
        with open(danmu_history.PATH, "w", encoding="utf-8") as stream:
            json.dump(legacy, stream, ensure_ascii=False)
        with patch.object(danmu_history, "_LOADED", False):
            rows = danmu_history.records()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["item_id"], "b" * 32)
            self.assertEqual(rows[0]["status"], "failed")
            self.assertEqual(danmu_history.latest_seq(), 3)

    def test_records_are_bounded(self):
        for _ in range(danmu_history.MAX_RECORDS + 25):
            danmu_history.record("skipped", reason="throttled")
        self.assertEqual(len(danmu_history.records()), danmu_history.MAX_RECORDS)
        self.assertEqual(danmu_history.latest_seq(), danmu_history.MAX_RECORDS + 25)
        self.assertEqual(len(danmu_history.events_after(0)), danmu_history.MAX_EVENTS)

    def test_repeated_updates_of_one_task_keep_events_bounded(self):
        for i in range(danmu_history.MAX_EVENTS + 15):
            danmu_history.record("queued" if i % 2 == 0 else "triggered",
                                 item_id="e" * 32, message=str(i))
        self.assertEqual(len(danmu_history.records()), 1)
        self.assertEqual(danmu_history.records()[0]["status"], "queued")
        self.assertEqual(danmu_history.latest_seq(),
                         danmu_history.MAX_EVENTS + 15)
        self.assertEqual(len(danmu_history.events_after(0)), danmu_history.MAX_EVENTS)


if __name__ == "__main__":
    unittest.main()
