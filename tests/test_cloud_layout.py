import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_layout
import engine
import videolayout


class MemoryDrive:
    def __init__(self):
        self.data = {"root": []}
        self.counter = 0
        self.fail_rename = False
        self.fail_after_move = False

    def entries(self, parent):
        return [dict(x) for x in self.data[str(parent)]]

    def mkdir(self, parent, name):
        self.counter += 1
        fid = "dir" + str(self.counter)
        self.data[str(parent)].append({"id": fid, "name": name, "dir": True})
        self.data[fid] = []
        return fid

    def move(self, fid, parent):
        for entries in self.data.values():
            for item in list(entries):
                if item["id"] == fid:
                    entries.remove(item)
                    self.data[str(parent)].append(item)
                    if self.fail_after_move:
                        self.fail_after_move = False
                        raise ValueError("move response lost")
                    return
        raise ValueError("missing")

    def rename(self, fid, name):
        if self.fail_rename:
            raise ValueError("rename failed")
        for entries in self.data.values():
            for item in entries:
                if item["id"] == fid:
                    item["name"] = name
                    return
        raise ValueError("missing")


class CloudLayoutTest(unittest.TestCase):
    work = {"title": "测试番", "year": "2026", "tmdb": "123", "library": "动漫"}
    task = {"season": 2, "ep": 3}

    def test_move_rename_and_retry_after_partial_failure(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "video", "name": "release.mkv", "dir": False})
        items = [{"fid": "video", "pc": "pick", "n": "release.mkv"}]
        d.fail_after_move = True
        with self.assertRaises(ValueError):
            cloud_layout.normalize(d, "root", self.work, self.task, items)
        out = cloud_layout.normalize(d, "root", self.work, self.task, items)
        self.assertEqual(out[0]["n"], "release.mkv")
        self.assertEqual(out[0]["name"], "release.mkv")
        self.assertEqual(out[0]["pc"], "pick")
        self.assertEqual(out[0]["std_path"], "动漫/测试番 (2026) {tmdb-123}/Season 02/release.mkv")
        self.assertEqual(cloud_layout.normalize(d, "root", self.work, self.task, items), out)

    def test_existing_different_filename_does_not_force_standard_rename(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "video", "name": "[G] Show - 03 [1080p].mkv", "dir": False})
        items = [{"fid": "video", "pc": "pick", "n": "[G] Show - 03 [1080p].mkv"}]
        out = cloud_layout.normalize(d, "root", self.work, self.task, items)
        self.assertEqual(out[0]["n"], "[G] Show - 03 [1080p].mkv")
        self.assertEqual(out[0]["std_path"],
                         "动漫/测试番 (2026) {tmdb-123}/Season 02/[G] Show - 03 [1080p].mkv")

    def test_season_pack_is_planned_before_any_move(self):
        d = MemoryDrive()
        items = [{"fid": "1", "n": "S02E01.mkv"}, {"fid": "2", "n": "unknown.mkv"}]
        with self.assertRaises(ValueError):
            cloud_layout.normalize(d, "root", self.work, self.task, items)
        self.assertEqual(d.counter, 0)
        self.assertEqual(videolayout.episode_plan(self.work, self.task,
                         ["S02E01.mkv", "S02E02.mkv"]), [(2, 1), (2, 2)])

    def test_failed_normalization_never_publishes_strm(self):
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "work": "w", "season": 2, "ep": 3, "title": "release"}
        cfg = {"tasks": [task], "follow": []}
        with patch.object(engine.video_store, "completed", return_value=[{"fid": "1", "n": "x.mkv"}]), \
             patch.object(engine.video_store, "cookies", return_value="cookie"), \
             patch.object(engine.video_store, "ensure_115_ready", return_value=True), \
             patch.object(engine.library, "get", return_value=dict(self.work, id="w", path="动漫/test")), \
             patch.object(cloud_layout, "normalize_cloud", side_effect=ValueError("move failed")), \
             patch.object(engine, "_write_strm") as write:
            result = engine.run(cfg, log=lambda *a: None)
        self.assertEqual(result["done"], 0)
        self.assertEqual(len(cfg["tasks"]), 1)
        self.assertIn("_staged_items", cfg["tasks"][0])
        write.assert_not_called()


if __name__ == "__main__":
    unittest.main()
