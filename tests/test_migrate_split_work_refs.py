import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "app"))
import migrate_split_work_refs as M
import download_history as DH


def _works():
    return [
        {
            "id": "s1", "title": "测试作品 第一季",
            "path": "动漫/2026年-春季番/测试作品 (2026)", "library": "动漫",
            "series_id": "sid-1", "season_number": 1, "season_label": "第一季",
            "series_title": "测试作品",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
        },
        {
            "id": "s2", "title": "测试作品 第二季",
            "path": "动漫/2026年-秋季番/测试作品 第二季 (2026)", "library": "动漫",
            "series_id": "sid-1", "season_number": 2, "season_label": "第二季",
            "series_title": "测试作品",
            "seasons": [{"season": 2, "episodes": [{"ep": 1}]}],
        },
    ]


def _config():
    return {
        "follow": [{
            "id": "s1", "name": "测试作品", "channels": ["mikan"],
            "added": 100, "seasons": [1, 2],
            "season_baselines": {"1": 10, "2": 20},
            "source_groups": {"1": "GroupA", "2": "GroupB"},
            "baseline_ep": 10,
        }],
        "tasks": [{
            "work": "s1", "rel": "动漫/2026年-春季番/测试作品 (2026)",
            "library": "动漫", "season": 2, "ep": 3, "hash": "abc",
            "layout": {"title": "测试作品", "year": "2026", "tmdb": "1", "library": "动漫"},
        }],
        "history": [
            {"work": "s1", "work_name": "测试作品", "season": 1, "ep": 1,
             "status": "done", "at": 10},
            {"work": "s1", "work_name": "测试作品", "season": 2, "ep": 1,
             "status": "done", "at": 20},
            {"work": "dead-id", "work_name": "测试作品", "season": 2, "ep": 2,
             "status": "failed", "error": "x", "at": 30},
            {"work": "other", "work_name": "无关作品", "season": 1, "ep": 1,
             "status": "done", "at": 5},
        ],
        "source_prefs": {
            "s1": {
                "1": {"source": "mikan", "group": "GroupA"},
                "2": {"source": "dmhy", "group": "GroupB"},
            }
        },
    }


class MigrateConfigTests(unittest.TestCase):
    def test_maps_split_work_ids_and_preserves_series_grouping(self):
        cfg = _config()
        original = json.loads(json.dumps(cfg))
        new_cfg, report = M.migrate_config(cfg, _works())
        self.assertEqual(cfg, original)  # input untouched
        self.assertTrue(report["changed"])

        # follow 按季拆成两个单季作品，来源/基线按季保留
        follow = {item["id"]: item for item in new_cfg["follow"]}
        self.assertEqual(set(follow), {"s1", "s2"})
        self.assertEqual(follow["s1"]["seasons"], [1])
        self.assertEqual(follow["s2"]["seasons"], [2])
        self.assertEqual(follow["s2"]["name"], "测试作品 第二季")
        self.assertEqual(follow["s1"]["source_groups"], {"1": "GroupA"})
        self.assertEqual(follow["s2"]["source_groups"], {"2": "GroupB"})
        self.assertEqual(follow["s1"]["season_baselines"], {"1": 10})
        self.assertEqual(follow["s2"]["season_baselines"], {"2": 20})
        self.assertEqual(follow["s1"]["series_id"], "sid-1")
        self.assertEqual(follow["s2"]["season_number"], 2)

        # task 指向拆分后的第二季，rel/layout 同步新路径和标题
        task = new_cfg["tasks"][0]
        self.assertEqual(task["work"], "s2")
        self.assertEqual(task["rel"], "动漫/2026年-秋季番/测试作品 第二季 (2026)")
        self.assertEqual(task["layout"]["title"], "测试作品 第二季")
        self.assertEqual(task["series_id"], "sid-1")
        self.assertEqual(task["season_number"], 2)

        # history 旧 id 按季映射，缺失 id 按标题+季映射，无关记录不动
        h1, h2, h3, h4 = new_cfg["history"]
        self.assertEqual((h1["work"], h1["series_id"], h1["season_number"]), ("s1", "sid-1", 1))
        self.assertEqual((h2["work"], h2["series_id"], h2["season_number"]), ("s2", "sid-1", 2))
        self.assertEqual(h2["work_name"], "测试作品 第二季")
        self.assertEqual((h3["work"], h3["series_id"], h3["season_number"]), ("s2", "sid-1", 2))
        self.assertEqual(h4, original["history"][3])

        # source_prefs 按季迁移到对应单季 work
        self.assertEqual(set(new_cfg["source_prefs"]), {"s1", "s2"})
        self.assertEqual(new_cfg["source_prefs"]["s1"], {"1": {"source": "mikan", "group": "GroupA"}})
        self.assertEqual(new_cfg["source_prefs"]["s2"], {"2": {"source": "dmhy", "group": "GroupB"}})

    def test_migration_is_idempotent(self):
        new_cfg, report = M.migrate_config(_config(), _works())
        again, report2 = M.migrate_config(new_cfg, _works())
        self.assertEqual(again, new_cfg)
        self.assertFalse(report2["changed"])
        for section in ("follow", "tasks", "history", "source_prefs"):
            self.assertEqual(report2[section]["changed"], 0)


class MigrateCliTests(unittest.TestCase):
    def _setup(self, td):
        root = Path(td)
        meta = root / "builtin_meta"
        meta.mkdir()
        (meta / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(
            {"works": _works()}, ensure_ascii=False).encode("utf-8")))
        cfg = root / "config.json"
        cfg.write_text(json.dumps(_config(), ensure_ascii=False, indent=1), encoding="utf-8")
        return meta, cfg

    def test_dry_run_does_not_touch_config(self):
        with tempfile.TemporaryDirectory() as td:
            meta, cfg = self._setup(td)
            before = cfg.read_bytes()
            code = M.main(["--config", str(cfg), "--meta-root", str(meta)])
            self.assertEqual(code, 0)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertEqual([p.name for p in cfg.parent.iterdir()
                              if p.name.startswith("work-refs-migrate-backup-")], [])

    def test_apply_backs_up_writes_idempotently_and_restores(self):
        with tempfile.TemporaryDirectory() as td:
            meta, cfg = self._setup(td)
            before = cfg.read_bytes()
            code = M.main(["--config", str(cfg), "--meta-root", str(meta), "--apply"])
            self.assertEqual(code, 0)
            backups = [p for p in cfg.parent.iterdir()
                       if p.name.startswith("work-refs-migrate-backup-")]
            self.assertEqual(len(backups), 1)
            backup = backups[0]
            self.assertEqual((backup / "config.json").read_bytes(), before)
            manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["sha256_before"], M._sha256(backup / "config.json"))
            self.assertTrue(manifest["report"]["changed"])

            migrated = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual({x["id"] for x in migrated["follow"]}, {"s1", "s2"})
            self.assertEqual(migrated["tasks"][0]["work"], "s2")

            # 第二次运行：幂等，不新增备份、不改文件
            after_first = cfg.read_bytes()
            code = M.main(["--config", str(cfg), "--meta-root", str(meta), "--apply"])
            self.assertEqual(code, 0)
            self.assertEqual(cfg.read_bytes(), after_first)
            backups_again = [p for p in cfg.parent.iterdir()
                             if p.name.startswith("work-refs-migrate-backup-")]
            self.assertEqual(len(backups_again), 1)

            # 恢复备份
            code = M.main(["--restore", str(backup / "manifest.json")])
            self.assertEqual(code, 0)
            self.assertEqual(cfg.read_bytes(), before)

    def test_unresolved_records_are_left_unchanged(self):
        cfg = {"history": [{"work": "missing", "work_name": "不存在的作品",
                            "season": 9, "ep": 1, "status": "done"}]}
        new_cfg, report = M.migrate_config(cfg, _works())
        self.assertFalse(report["changed"])
        self.assertEqual(new_cfg, cfg)


if __name__ == "__main__":
    unittest.main()
