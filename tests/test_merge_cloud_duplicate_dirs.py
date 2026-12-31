"""重复 {tmdb-ID} 作品目录清理工具单测（规划安全/应用顺序/回读/备份）。

来源：c_2dppd8（c7a5d20/0ee334a/4492a88/a773ab8 重复目录清理与 strm pickcode 修复）。
"""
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

    def add_file(self, parent, fid, name, size, pc=""):
        rec = {"id": str(fid), "name": name, "dir": False, "size": size}
        if pc:
            rec["pc"] = pc
        self.data.setdefault(str(parent), []).append(rec)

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

    def test_discover_records_pickcodes_and_backup_repairs_strm_end_to_end(self):
        a = Fake115()
        a.add_dir("root", "cat", "动漫")
        a.add_dir("cat", "canon", "愚者之夜 (2026)")
        a.add_dir("canon", "cs1", "Season 01")
        a.add_file("cs1", "c1", "愚者之夜 - S01E01.mkv", 100, pc="newpc")
        a.add_dir("cat", "dup", "愚者之夜 (2026) {tmdb-326247}")
        a.add_dir("dup", "ds1", "Season 01")
        a.add_file("ds1", "d1", "愚者之夜 - S01E01.mkv", 100, pc="oldpc")
        found = M.discover(a, "root")
        self.assertEqual(len(found["plans"]), 1)
        plan = found["plans"][0]
        action = next(x for x in plan["actions"]
                      if x["kind"] == "delete_duplicate_file")
        self.assertEqual(action["old_pc"], "oldpc")
        self.assertEqual(action["canonical_pc"], "newpc")
        with tempfile.TemporaryDirectory() as td:
            res = M.apply_plan(a, found["plans"], td)
            self.assertTrue(res["verified"])
            backup = json.loads(Path(res["backup"]).read_text(encoding="utf-8"))
            saved = next(x for x in backup["plans"][0]["actions"]
                         if x["kind"] == "delete_duplicate_file")
            self.assertEqual(saved["old_pc"], "oldpc")
            self.assertEqual(saved["canonical_pc"], "newpc")
            upper = Path(td) / "upper" / "动漫" / "愚者之夜 (2026)" / "Season 01"
            upper.mkdir(parents=True)
            strm = upper / "愚者之夜 - S01E01.strm"
            strm.write_text(
                "http://x/v/115/m~oldpc/%E6%84%9A%E8%80%85%E4%B9%8B%E5%A4%9C%20-%20"
                "S01E01.mkv", encoding="utf-8")
            repair = M.plan_strm_repairs(res["backup"], str(Path(td) / "upper"), a)
            self.assertEqual(len(repair["changes"]), 1)
            self.assertEqual(repair["changes"][0]["new_pc"], "newpc")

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


class StrmPointerRepairTest(unittest.TestCase):
    def test_repairs_115_pickcode_of_deleted_duplicate_and_skips_quark(self):
        a = Fake115()
        a.data["canon"] = [
            {"id": "cs1", "name": "Season 01", "dir": True, "size": 0}]
        a.data["cs1"] = [
            {"id": "c1", "name": "愚者之夜 - S01E01 - NEST - 1080p.mkv",
             "dir": False, "size": 100, "pc": "newpc"}]
        with tempfile.TemporaryDirectory() as td:
            backup = Path(td) / "before.json"
            backup.write_text(json.dumps({"plans": [{
                "canonical": {"id": "canon", "name": "愚者之夜 (2026)"},
                "actions": [{"kind": "delete_duplicate_file",
                             "name": "愚者之夜 - S01E01 - NEST - 1080p.mkv",
                             "size": 100, "old_pc": "oldpc",
                             "canonical_fid": "c1"}],
            }]}, ensure_ascii=False), encoding="utf-8")
            upper = Path(td) / "upper"
            season = upper / "动漫" / "愚者之夜 (2026)" / "Season 01"
            season.mkdir(parents=True)
            strm = season / "愚者之夜 - S01E01 - NEST - 1080p.strm"
            strm.write_text(
                "http://x/v/115/m0~oldpc/%E6%84%9A%E8%80%85%E4%B9%8B%E5%A4%9C%20-%20"
                "S01E01%20-%20NEST%20-%201080p.mkv", encoding="utf-8")
            qstrm = season / "愚者之夜 - S01E01.strm"
            qstrm.write_text(
                "http://x/v/quark/mq~oldpc/%E6%84%9A%E8%80%85%E4%B9%8B%E5%A4%9C%20-%20"
                "S01E01.mkv", encoding="utf-8")
            plan = M.plan_strm_repairs(str(backup), str(upper), a)
            self.assertEqual(len(plan["changes"]), 1)
            self.assertEqual(plan["changes"][0]["old_pc"], "oldpc")
            self.assertEqual(plan["changes"][0]["new_pc"], "newpc")
            with tempfile.TemporaryDirectory() as bd:
                res = M.apply_strm_repairs(plan["changes"], bd)
                self.assertTrue(res["verified"], res)
                self.assertIn("/v/115/m0~newpc/", strm.read_text(encoding="utf-8"))
                self.assertIn("/v/quark/mq~oldpc/", qstrm.read_text(encoding="utf-8"))
                self.assertTrue(Path(res["backup"]).is_file())
            # Re-plan finds nothing left to change.
            self.assertEqual(
                M.plan_strm_repairs(str(backup), str(upper), a)["changes"], [])

    def test_same_filename_across_works_matches_by_recorded_old_pickcode_only(self):
        a = Fake115()
        a.data["canon1"] = [{"id": "s1", "name": "Season 01", "dir": True, "size": 0}]
        a.data["s1"] = [{"id": "c1", "name": "作品 - S01E01.mkv",
                         "dir": False, "size": 100, "pc": "new1"}]
        a.data["canon2"] = [{"id": "s2", "name": "Season 01", "dir": True, "size": 0}]
        a.data["s2"] = [{"id": "c2", "name": "作品 - S01E01.mkv",
                         "dir": False, "size": 100, "pc": "new2"}]
        with tempfile.TemporaryDirectory() as td:
            backup = Path(td) / "before.json"
            backup.write_text(json.dumps({"plans": [
                {"canonical": {"id": "canon1"},
                 "actions": [{"kind": "delete_duplicate_file",
                              "name": "作品 - S01E01.mkv", "size": 100,
                              "old_pc": "old1", "canonical_fid": "c1"}]},
                {"canonical": {"id": "canon2"},
                 "actions": [{"kind": "delete_duplicate_file",
                              "name": "作品 - S01E01.mkv", "size": 100,
                              "old_pc": "old2", "canonical_fid": "c2"}]},
            ]}, ensure_ascii=False), encoding="utf-8")
            upper = Path(td) / "upper"
            season = upper / "动漫" / "作品 (2026)" / "Season 01"
            season.mkdir(parents=True)
            f2 = season / "ep2.strm"
            f2.write_text("http://x/v/115/m~old2/%E4%BD%9C%E5%93%81%20-%20S01E01.mkv",
                          encoding="utf-8")
            f1 = season / "ep1.strm"
            f1.write_text("http://x/v/115/m~old1/%E4%BD%9C%E5%93%81%20-%20S01E01.mkv",
                          encoding="utf-8")
            plan = M.plan_strm_repairs(str(backup), str(upper), a)
            self.assertEqual(len(plan["changes"]), 2)
            by_file = {c["file"]: c for c in plan["changes"]}
            self.assertEqual(by_file[str(f2)]["new_pc"], "new2")
            self.assertEqual(by_file[str(f1)]["new_pc"], "new1")

    def test_backup_without_old_pickcode_blocks_instead_of_guessing(self):
        a = Fake115()
        a.data["canon"] = [{"id": "s1", "name": "Season 01", "dir": True, "size": 0}]
        a.data["s1"] = [{"id": "c1", "name": "作品 - S01E01.mkv",
                         "dir": False, "size": 100, "pc": "new1"}]
        with tempfile.TemporaryDirectory() as td:
            backup = Path(td) / "before.json"
            backup.write_text(json.dumps({"plans": [{
                "canonical": {"id": "canon"},
                "actions": [{"kind": "delete_duplicate_file",
                             "name": "作品 - S01E01.mkv", "size": 100,
                             "canonical_fid": "c1"}]}]}, ensure_ascii=False),
                encoding="utf-8")
            upper = Path(td) / "upper"
            season = upper / "动漫" / "作品 (2026)" / "Season 01"
            season.mkdir(parents=True)
            (season / "ep1.strm").write_text(
                "http://x/v/115/m~old1/%E4%BD%9C%E5%93%81%20-%20S01E01.mkv",
                encoding="utf-8")
            plan = M.plan_strm_repairs(str(backup), str(upper), a)
            self.assertEqual(plan["changes"], [])
            self.assertTrue(plan["issues"])

    def test_apply_mixed_safe_and_blocked_only_deletes_safe(self):
        a = _fixture()
        a.add_dir("cat", "solo_can", "只有旧目录 (2026)")
        a.add_dir("cat", "solo", "只有旧目录 (2026) {tmdb-9}")
        a.add_dir("solo_can", "sc1", "Season 01")
        a.add_dir("solo", "ss1", "Season 01")
        a.add_file("ss1", "s1", "x.mkv", 1)
        found = M.discover(a, "root")
        self.assertEqual(sum(1 for p in found["plans"] if p.get("safe")), 1)
        self.assertEqual(sum(1 for p in found["plans"] if not p.get("safe")), 1)
        with tempfile.TemporaryDirectory() as td:
            res = M.apply_plan(a, found["plans"], td)
        self.assertTrue(res["verified"])
        self.assertEqual(res["failed"], [])
        self.assertIn("s1", [x["id"] for x in a.data["ss1"]])
        self.assertNotIn("dup", [x["id"] for x in a.data["cat"]])
        self.assertIn("solo", [x["id"] for x in a.data["cat"]])


if __name__ == "__main__":
    unittest.main()
