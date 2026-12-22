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
