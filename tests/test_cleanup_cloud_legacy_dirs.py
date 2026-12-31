"""夸克/115 遗留旧目录清理工具单测（显式计划校验/安全删除/备份回读）。

来源：c_8p1koy（夸克旧 {tmdb-ID} 目录改名/去重、115 旧空目录清理；实现提交 69e2b336）。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import cleanup_cloud_legacy_dirs as C


class FakeAdapter:
    def __init__(self, provider, root_cid="root"):
        self.provider = provider
        self._root_cid = root_cid
        self.data = {}
        self.renamed = []
        self.deleted = []

    @property
    def root_cid(self):
        return self._root_cid

    def add_dir(self, parent, cid, name):
        self.data.setdefault(str(parent), []).append(
            {"id": str(cid), "name": name, "dir": True, "size": 0})
        self.data.setdefault(str(cid), [])

    def add_file(self, parent, fid, name, size):
        self.data.setdefault(str(parent), []).append(
            {"id": str(fid), "name": name, "dir": False, "size": size})

    def list(self, parent):
        return [dict(x) for x in self.data.get(str(parent), [])]

    def rename(self, item_id, new_name):
        self.renamed.append((str(item_id), new_name))
        for entries in self.data.values():
            for x in entries:
                if str(x["id"]) == str(item_id):
                    x["name"] = new_name
                    return {"code": 0, "status": 200}
        raise RuntimeError("missing")

    def delete(self, item_id):
        self.deleted.append(str(item_id))
        for entries in self.data.values():
            for x in list(entries):
                if str(x["id"]) == str(item_id):
                    entries.remove(x)
                    return True
        return True


def _quark_rename_adapter():
    a = FakeAdapter("quark")
    a.add_dir("root", "cat", "动漫")
    a.add_dir("cat", "old", "作品 (2026) {tmdb-1}")
    return a


def _duplicate_adapter(old_size=100, canon_size=100, refs=()):
    a = FakeAdapter("quark")
    a.add_dir("root", "cat", "动漫")
    a.add_dir("cat", "old", "冰之城墙 第一季 (2026) {tmdb-283428}")
    a.add_dir("cat", "canon", "冰之城墙 (2026) {tmdb-283428}")
    a.add_dir("old", "olds1", "Season 01")
    a.add_file("olds1", "f_old", "冰之城墙 第一季 - S01E05.mkv", old_size)
    a.add_dir("canon", "cs1", "Season 01")
    a.add_file("cs1", "f_canon", "S01E05.mkv", canon_size)
    return a, list(refs)


class LegacyCleanupPlanTest(unittest.TestCase):
    def test_quark_rename_dry_run_and_apply_readback(self):
        a = _quark_rename_adapter()
        spec = {"category": "动漫", "actions": [{
            "kind": "rename_dir", "fid": "old",
            "expect_name": "作品 (2026) {tmdb-1}", "to": "作品 (2026)"}]}
        plans = C.build_provider_plans(a, "quark", spec, [])
        self.assertTrue(plans[0]["safe"], plans)
        self.assertEqual(a.renamed, [])  # dry-run 不改
        with tempfile.TemporaryDirectory() as td:
            res = C.apply_plans({"quark": a}, plans, td, td)
            self.assertTrue(res["verified"], res)
            self.assertEqual(a.renamed, [("old", "作品 (2026)")])
            self.assertEqual(a.list("cat")[0]["name"], "作品 (2026)")
            backup = json.loads(Path(res["backup"]).read_text(encoding="utf-8"))
            self.assertEqual(backup["kind"], "before_apply")
            self.assertNotIn("cookie", json.dumps(backup).lower())

    def test_quark_rename_blocks_existing_target_or_non_strip_target(self):
        a = _quark_rename_adapter()
        a.add_dir("cat", "tgt", "作品 (2026)")
        spec = {"category": "动漫", "actions": [{
            "kind": "rename_dir", "fid": "old",
            "expect_name": "作品 (2026) {tmdb-1}", "to": "作品 (2026)"}]}
        plans = C.build_provider_plans(a, "quark", spec, [])
        self.assertFalse(plans[0]["safe"])
        self.assertTrue(plans[0]["blocked"])
        self.assertEqual(a.renamed, [])
        # 不能改名成与去后缀无关的名字
        a2 = _quark_rename_adapter()
        spec2 = {"category": "动漫", "actions": [{
            "kind": "rename_dir", "fid": "old",
            "expect_name": "作品 (2026) {tmdb-1}", "to": "别的名字"}]}
        plans2 = C.build_provider_plans(a2, "quark", spec2, [])
        self.assertFalse(plans2[0]["safe"])

    def test_quark_delete_duplicate_dir_only_when_episode_size_matches(self):
        a, refs = _duplicate_adapter()
        spec = {"category": "动漫", "actions": [{
            "kind": "delete_duplicate_dir", "fid": "old",
            "expect_name": "冰之城墙 第一季 (2026) {tmdb-283428}",
            "canonical_fid": "canon",
            "canonical_name": "冰之城墙 (2026) {tmdb-283428}"}]}
        plans = C.build_provider_plans(a, "quark", spec, refs)
        self.assertTrue(plans[0]["safe"], plans)
        with tempfile.TemporaryDirectory() as td:
            res = C.apply_plans({"quark": a}, plans, td, td)
            self.assertTrue(res["verified"], res)
            self.assertEqual([x["id"] for x in a.list("cat")], ["canon"])
            self.assertEqual([x["id"] for x in a.list("cs1")], ["f_canon"])
            # 删除顺序：文件 -> Season -> 工作目录
            self.assertEqual(a.deleted, ["f_old", "olds1", "old"])

    def test_quark_delete_duplicate_blocks_size_or_episode_mismatch_or_strm_ref(self):
        for kwargs in ({"old_size": 101}, {"canon_size": 99}):
            with self.subTest(kwargs=kwargs):
                a, refs = _duplicate_adapter(**kwargs)
                spec = {"category": "动漫", "actions": [{
                    "kind": "delete_duplicate_dir", "fid": "old",
                    "expect_name": "冰之城墙 第一季 (2026) {tmdb-283428}",
                    "canonical_fid": "canon",
                    "canonical_name": "冰之城墙 (2026) {tmdb-283428}"}]}
                plans = C.build_provider_plans(a, "quark", spec, refs)
                self.assertFalse(plans[0]["safe"])
                self.assertEqual(plans[0]["actions"], [])
        a, _ = _duplicate_adapter()
        refs = [{"provider": "quark", "fid": "f_old", "file": "/x.strm", "name": "x"}]
        spec = {"category": "动漫", "actions": [{
            "kind": "delete_duplicate_dir", "fid": "old",
            "expect_name": "冰之城墙 第一季 (2026) {tmdb-283428}",
            "canonical_fid": "canon",
            "canonical_name": "冰之城墙 (2026) {tmdb-283428}"}]}
        plans = C.build_provider_plans(a, "quark", spec, refs)
        self.assertFalse(plans[0]["safe"])
        self.assertTrue(any("strm" in b["reason"] for b in plans[0]["blocked"]))

    def test_115_delete_empty_dir_and_block_nonempty(self):
        a = FakeAdapter("115")
        a.add_dir("root", "cat", "动漫")
        a.add_dir("cat", "old", "冰之城墙 第一季 (2026) {tmdb-283428}")
        a.add_dir("old", "s1", "Season 01")
        spec = {"category": "动漫", "actions": [{
            "kind": "delete_empty_dir", "fid": "old",
            "expect_name": "冰之城墙 第一季 (2026) {tmdb-283428}"}]}
        plans = C.build_provider_plans(a, "115", spec, [])
        self.assertTrue(plans[0]["safe"], plans)
        with tempfile.TemporaryDirectory() as td:
            res = C.apply_plans({"115": a}, plans, td, td)
            self.assertTrue(res["verified"], res)
            self.assertEqual(a.list("cat"), [])
            self.assertEqual(a.deleted, ["s1", "old"])

        b = FakeAdapter("115")
        b.add_dir("root", "cat", "动漫")
        b.add_dir("cat", "old", "冰之城墙 第一季 (2026) {tmdb-283428}")
        b.add_dir("old", "s1", "Season 01")
        b.add_file("s1", "f1", "S01E05.mkv", 100)
        plans = C.build_provider_plans(b, "115", spec, [])
        self.assertFalse(plans[0]["safe"])
        self.assertEqual(plans[0]["actions"], [])

    def test_scan_strm_parses_refs_and_reports_unparseable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s = root / "动漫" / "作品" / "Season 01"
            s.mkdir(parents=True)
            (s / "a.strm").write_text(
                "http://x/v/quark/m~fid1/%E4%BD%9C%E5%93%81.mkv", encoding="utf-8")
            (s / "b.strm").write_text("not-a-url", encoding="utf-8")
            (s / "p.strm").write_text(
                "http://x/v/placeholder/abc/S01E01", encoding="utf-8")
            refs, errors = C.scan_strm(str(root))
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["provider"], "quark")
        self.assertEqual(refs[0]["fid"], "fid1")
        self.assertEqual(len(errors), 1)


if __name__ == "__main__":
    unittest.main()
