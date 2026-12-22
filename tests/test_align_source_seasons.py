import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import align_source_seasons as A


class AlignSourceSeasonsTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.root = self.base / "builtin_meta"
        self.root.mkdir()
        self.rel = "动漫/2026年-春季番/某番 第二季 (2026)"
        work = {
            "id": "w1", "title": "某番 第二季", "year": "2026", "path": self.rel,
            "episodes": 2, "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(
            json.dumps({"count": 1, "works": [work]}, ensure_ascii=False).encode("utf-8"), mtime=0))
        self.dir = self.root / self.rel
        self.dir.mkdir(parents=True)
        self.f1 = self.dir / "S02E01.sources.json"
        self.f1.write_text(json.dumps({
            "schema": 1, "work_id": "w1", "season": 2, "episode": 1,
            "sources": [{"season": 2, "episode": 1, "release_title": "a"},
                        {"season": 2, "episode": 1, "release_title": "b"}],
        }, ensure_ascii=False), encoding="utf-8")
        self.f2 = self.dir / "S02E02.sources.json"
        self.f2.write_text(json.dumps({
            "schema": 1, "work_id": "w1", "season": 2, "episode": 2,
            "sources": [{"season": 2, "episode": 2, "release_title": "c"}],
        }, ensure_ascii=False), encoding="utf-8")
        self.fb = self.dir / "download_sources.batches.json"
        self.fb.write_text(json.dumps({
            "schema": 1, "work_id": "w1",
            "batches": [{"season": 2, "episode_range": [1, 2], "batch": True}],
        }, ensure_ascii=False), encoding="utf-8")
        self.original = {p: p.read_bytes() for p in (self.f1, self.f2, self.fb)}

    def tearDown(self):
        self.td.cleanup()

    def test_dry_run_plan_does_not_modify(self):
        plan = A.build_plan(self.root, ["w1"])
        self.assertTrue(plan["plans"][0]["ok"])
        self.assertEqual(len(plan["plans"][0]["files"]), 3)
        for p, data in self.original.items():
            self.assertEqual(p.read_bytes(), data)

    def test_apply_aligns_all_season_slots_and_restore(self):
        plan = A.build_plan(self.root, ["w1"])
        backup = self.base / "backup"
        manifest = A.apply_plan(self.root, plan, backup)
        self.assertEqual(len(manifest["files"]), 3)
        for p in (self.f1, self.f2, self.fb):
            obj = json.loads(p.read_text(encoding="utf-8"))
            if "season" in obj:
                self.assertEqual(obj["season"], 1)
            for s in obj.get("sources") or []:
                self.assertEqual(s["season"], 1)
            for s in obj.get("batches") or []:
                self.assertEqual(s["season"], 1)
        mpath = backup / "manifest.json"
        self.assertTrue(mpath.is_file())
        res = A.restore(mpath)
        self.assertEqual(res["count"], 3)
        for p, data in self.original.items():
            self.assertEqual(p.read_bytes(), data)

    def test_refuses_mixed_seasons_and_does_not_partially_apply(self):
        self.f1.write_text(json.dumps({
            "season": 2, "episode": 1,
            "sources": [{"season": 1, "episode": 1}],
        }), encoding="utf-8")
        plan = A.build_plan(self.root, ["w1"])
        p = plan["plans"][0]
        self.assertFalse(p["ok"])
        self.assertEqual(p["skip_reason"], "file_constraints_failed")
        before = {f: f.read_bytes() for f in (self.f1, self.f2, self.fb)}
        manifest = A.apply_plan(self.root, plan, self.base / "backup2")
        self.assertFalse(manifest.get("files"))
        for f, data in before.items():
            self.assertEqual(f.read_bytes(), data)

    def test_refuses_multi_season_work(self):
        work = {"id": "w2", "title": "多季", "path": "动漫/x",
                "seasons": [{"season": 1, "episodes": []}, {"season": 2, "episodes": []}]}
        plan = A.plan_work(self.root, work)
        self.assertFalse(plan["ok"])
        self.assertEqual(plan["skip_reason"], "multi_season_or_empty")

    def test_backup_inside_root_rejected(self):
        plan = A.build_plan(self.root, ["w1"])
        with self.assertRaises(ValueError):
            A.apply_plan(self.root, plan, self.root / "backup-inside")


if __name__ == "__main__":
    unittest.main()
