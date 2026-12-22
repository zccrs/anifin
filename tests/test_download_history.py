import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_history as dh
import engine


class HistoryTests(unittest.TestCase):
    def test_unidentified_records_and_new_downloads_are_preserved(self):
        history = [{"status": "done", "title": "a"}, {"status": "done", "title": "b"},
                   {"status": "done", "work": "w", "ep": 1, "hash": "old"}]
        tasks = [{"title": "other"}, {"work": "w", "ep": 1, "hash": "new"},
                 {"work": "w", "ep": 1, "hash": "old"}]
        records, remaining = dh.completed_view(history, tasks)
        self.assertEqual(records, history)
        self.assertEqual(remaining, tasks[:2])

    def test_legacy_episode_and_invalid_sizes(self):
        records, tasks = dh.completed_view([{"status": "done", "work": "w", "ep": 1}],
                                          [{"work": "w", "season": 1, "ep": 1}])
        self.assertFalse(tasks)
        for v in (None, "unknown", -5, float("inf")):
            self.assertEqual(engine._byte_count(v), 0)
        self.assertEqual(engine._byte_count("42"), 42)

    def test_torrent_pack_keeps_each_episode(self):
        history = [{"status": "done", "work": "w", "ep": n, "hash": "pack"} for n in (1, 2)]
        tasks = [{"work": "w", "ep": n, "hash": "pack"} for n in (1, 3)]
        records, remaining = dh.completed_view(history, tasks)
        self.assertEqual(len(records), 2)
        self.assertEqual(remaining, tasks[1:])

    def test_stale_queued_falls_back_to_previous_done(self):
        history = [
            {"status": "queued", "work": "w", "season": 1, "ep": 1, "at": 20},
            {"status": "done", "work": "w", "season": 1, "ep": 1, "name": "a.mkv", "at": 10},
        ]
        records, _ = dh.completed_view(history, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "done")

    def test_stale_queued_without_final_state_is_marked_interrupted(self):
        history = [{"status": "queued", "work": "w", "season": 1, "ep": 2, "title": "t", "at": 20}]
        records, _ = dh.completed_view(history, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertIn("中断", records[0]["error"])


class HistoryStateTests(unittest.TestCase):
    def test_latest_state_replaces_duplicate_episode_entries(self):
        history = [
            {"status": "failed", "work": "w", "season": 1, "ep": 1, "error": "late", "at": 20},
            {"status": "done", "work": "w", "season": 1, "ep": 1, "name": "a.mkv", "at": 10},
        ]
        records, _tasks = dh.completed_view(history, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")

    def test_merge_record_keeps_added_and_clears_error(self):
        cur = {"work": "w", "season": 1, "ep": 2, "status": "failed",
               "error": "bad", "title": "第一集", "added": 1, "at": 2}
        dh.merge_record(cur, {"status": "done", "name": "video.mkv",
                              "size_bytes": 42, "title": "release"}, 10)
        self.assertEqual(cur["status"], "done")
        self.assertEqual(cur["added"], 1)
        self.assertEqual(cur["name"], "video.mkv")
        self.assertEqual(cur["size_bytes"], 42)
        self.assertNotIn("error", cur)
