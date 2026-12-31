"""重复 {tmdb-ID} 作品目录清理工具单测（规划安全/应用顺序/回读/备份）。"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import merge_cloud_duplicate_dirs as M


class Fake115:
    provider = "115"

    def __init__(self):
        self.data = {}
        self.deleted = []

    def add_dir(self, parent, cid, name):
        self.data.setdefault(str(parent), []).append(
            {"id": str(cid), "name": name, "dir": True, "size": 0})
        self.data.setdefault(str(cid), [])

    def add_file(self, parent, fid, name, size):
        self.data.setdefault(str(parent), []).append(
            {"id": str(fid), "name": name, "dir": False, "size": size})

    def list(self, parent):
        return [dict(x) for x in self.data.get(str(parent), [])]

    def delete(self, item_id):
        self.deleted.append(str(item_id))
        for entries in self.data.values():
            for item in list(entries):
                if str(item["id"]) == str(item_id):
                    entries.remove(item)


def _fixture(mutate_dup=None):
    a = Fake115()
    a.add_dir("root", "cat", "动漫")
    a.add_dir("cat", "canon", "愚者之夜 (2026)")
    a.add_dir("canon", "cs1", "Season 01")
    a.add_file("cs1", "c1", "愚者之夜 - S01E01.mkv", 100)
    a.add_file("cs1", "c2", "愚者之夜 - S01E02.mkv", 200)
    a.add_dir("cat", "dup", "愚者之夜 (2026) {tmdb-326247}")
    a.add_dir("dup", "ds1", "Season 01")
    a.add_file("ds1", "d1", "愚者之夜 - S01E01.mkv", 100)
    a.add_file("ds1", "d2", "愚者之夜 - S01E02.mkv", 200)
    if mutate_dup:
        mutate_dup(a)
    return a


class DuplicateDirPlanTest(unittest.TestCase):
    def test_discover_finds_only_pairs_with_canonical_sibling(self):
        a = _fixture()
        a.add_dir("cat", "solo", "只有旧目录 (2026) {tmdb-9}")
        a.add_dir("solo", "ss1", "Season 01")
        a.add_file("ss1", "s1", "x.mkv", 1)
        found = M.discover(a, "root")
        self.assertEqual(len(found["plans"]), 1)
        plan = found["plans"][0]
        self.assertTrue(plan["safe"])
        self.assertEqual(plan["canonical"]["id"], "canon")
        self.assertEqual(plan["dup"]["id"], "dup")
        kinds = [x["kind"] for x in plan["actions"]]
        self.assertEqual(kinds.count("delete_duplicate_file"), 2)
        self.assertEqual(kinds.count("delete_empty_dir"), 1)
        self.assertEqual(kinds.count("delete_empty_work_dir"), 1)

    def test_missing_or_size_mismatched_file_blocks_whole_pair(self):
        def extra(a):
            a.add_file("ds1", "dx", "愚者之夜 - S01E03.mkv", 300)

        def diff(a):
            a.data["ds1"][0]["size"] = 999

        for mutate in (extra, diff):
            with self.subTest(mutate=mutate.__name__):
                a = _fixture(mutate)
                found = M.discover(a, "root")
                plan = found["plans"][0]
                self.assertFalse(plan["safe"])
                self.assertEqual(plan["actions"], [])
                self.assertTrue(plan["blocked"])

    def test_apply_deletes_duplicates_bottom_up_and_verifies(self):
        a = _fixture()
        found = M.discover(a, "root")
        with tempfile.TemporaryDirectory() as td:
            res = M.apply_plan(a, found["plans"], td)
            self.assertTrue(res["verified"], res)
            self.assertEqual(len(res["failed"]), 0)
            self.assertEqual(a.data["canon"], [
                {"id": "cs1", "name": "Season 01", "dir": True, "size": 0}])
            self.assertEqual(len(a.data["cs1"]), 2)
            self.assertNotIn("dup", [x["id"] for x in a.data["cat"]])
            # Dup files deleted before their parent season/work dirs.
            self.assertLess(a.deleted.index("d1"), a.deleted.index("ds1"))
            self.assertLess(a.deleted.index("ds1"), a.deleted.index("dup"))
            backup = json.loads(Path(res["backup"]).read_text(encoding="utf-8"))
            self.assertEqual(backup["kind"], "before_apply")
            self.assertNotIn("cookie", json.dumps(backup).lower())

    def test_apply_plan_is_idempotent_when_already_removed(self):
        a = _fixture()
        found = M.discover(a, "root")
        with tempfile.TemporaryDirectory() as td:
            first = M.apply_plan(a, found["plans"], td)
            second = M.apply_plan(a, found["plans"], td)
        self.assertTrue(first["verified"])
        self.assertTrue(second["verified"])
        self.assertEqual(second["applied"], [])
        self.assertTrue(second["skipped"])


if __name__ == "__main__":
    unittest.main()
