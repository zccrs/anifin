import gzip
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import cleanup_metadata_issues as C


def work(wid, title, *, episodes=0, seasons=None, path=None, year="2020", tmdb=""):
    if seasons is None:
        seasons = [{"season": 1, "episodes": []}]
    if path is None:
        path = f"动漫/2020年-秋季番/{title} ({year})"
    return {
        "id": wid,
        "title": title,
        "year": year,
        "episodes": episodes,
        "path": path,
        "tmdb": tmdb,
        "seasons": seasons,
        "quarters": ["2026年-秋季番"],
        "library": "动漫",
        "groups": [],
        "quality": [],
        "genres": [],
        "plot": "",
        "rating": "",
        "imdb": "",
    }


def season(num, n_eps=0):
    eps = [{"ep": i, "name": f"第{i}集"} for i in range(1, n_eps + 1)]
    return {"season": num, "episodes": eps}


def write_catalog(root: Path, works: list[dict]):
    catalog = {"count": len(works), "works": works}
    (root / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8"), mtime=0)
    )


def read_catalog(root: Path) -> dict:
    return json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()).decode("utf-8"))


class BaseTitleTest(unittest.TestCase):
    def test_season_parsing_and_base_title(self):
        self.assertEqual(C.season_from_title("永生 第二季"), 2)
        self.assertEqual(C.season_from_title("某作品 第三季 第2部分"), 3)
        self.assertIsNone(C.season_from_title("恶女不才 第2部分"))
        self.assertEqual(C.season_from_title("Show Season 3"), 3)
        self.assertEqual(C.season_from_title("Show S04"), 4)
        self.assertEqual(C.base_title("永生 第二季"), "永生")
        self.assertEqual(C.base_title("Show Season 3"), "Show")
        self.assertEqual(C.base_title("非人哉 第三季 第二部分"), "非人哉 第三季 第二部分")
        self.assertEqual(C.base_title("无季号作品"), "无季号作品")


class AnalyzeSafetyTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name) / "builtin_meta"
        self.root.mkdir()
        (self.root / "automation").mkdir()

    def tearDown(self):
        self.td.cleanup()

    def _mk_dirs(self, works):
        for w in works:
            d = self.root / w["path"]
            d.mkdir(parents=True, exist_ok=True)
            (d / "tvshow.nfo").write_text("<tvshow><title>x</title></tvshow>", encoding="utf-8")

    def test_report_categories_and_safe_delete_only_empty_title_mismatch_single_season(self):
        works = [
            # 唯一可自动删除：0 集、单季、标题季号与自身 seasons 冲突
            work("auto1", "极恶老大 第三季", episodes=0, seasons=[season(1, 0)]),
            # 0 集单季但标题无冲突：未开播空壳，不能自动删除
            work("empty_future", "未来新番", episodes=0, seasons=[season(1, 0)]),
            # 0 集多季：即使标题冲突也不能自动删除
            work("multi_empty", "多季空壳 第三季", episodes=0, seasons=[season(1, 0), season(2, 0)]),
            # 多季有分集：正常作品，绝不能删
            work("multi_full", "青之箱", episodes=24,
                 seasons=[season(1, 12), season(2, 12)]),
            # 有分集的标题季号冲突：只进人工，不能自动删除
            work("eps_mismatch", "致不灭的你 第三季", episodes=20,
                 seasons=[season(2, 20)]),
            # 同基础标题、季号重叠、双方都有分集：必须人工合并，不能自动删除
            work("dup_a", "死神", episodes=12, seasons=[season(1, 12)], path="动漫/死神 (2026)"),
            work("dup_b", "死神 第二季", episodes=12, seasons=[season(1, 12)], path="动漫/死神 第二季 (2026)"),
            # 同基础标题但季号不同：合法多季，不算重叠
            work("ok_s1", "合法多季", episodes=12, seasons=[season(1, 12)], path="动漫/合法多季 S1 (2026)"),
            work("ok_s2", "合法多季 第二季", episodes=10, seasons=[season(2, 10)], path="动漫/合法多季 S2 (2026)"),
            # 同基础标题、一方 0 集一方有分集、季号重叠：空壳可安全删除
            work("dup_empty", "空壳兄弟 第二季", episodes=0, seasons=[season(1, 0)], path="动漫/空壳兄弟 第二季 (2026)"),
            work("dup_keep", "空壳兄弟", episodes=12, seasons=[season(1, 12)], path="动漫/空壳兄弟 (2026)"),
            # 0 集但磁盘有 .strm：禁止自动删除（catalog 异常）
            work("disk_strm", "磁盘有集 第二季", episodes=0, seasons=[season(1, 0)], path="动漫/磁盘有集 (2026)"),
            # 未来季度空壳：即使标题冲突也不自动删，留给人工
            work("future_empty", "未来番 第二季", episodes=0, seasons=[season(1, 0)],
                 path="动漫/2099年-冬季番/未来番 第二季 (2099)"),
            # catalog episodes=1 但 seasons 为空：异常条目，不算空壳
            work("anomaly", "异常条目", episodes=1, seasons=[], path="动漫/异常条目 (2026)"),
        ]
        self._mk_dirs(works)
        sdir = self.root / "动漫/磁盘有集 (2026)/Season 01"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "x.strm").write_text("/v/x\n", encoding="utf-8")
        write_catalog(self.root, works)

        _, report = C.build_report(self.root)
        s = report["summary"]
        self.assertEqual(s["works"], len(works))
        self.assertEqual(s["empty_shells"], 6)
        self.assertEqual(s["empty_shells_multi_season"], 1)
        self.assertEqual(s["empty_shells_disk_has_strm"], 1)
        self.assertEqual(s["anomalies"], 1)
        # 安全删除只包含 auto1 和 dup_empty 中的空壳
        safe_ids = {x["id"] for x in report["safe_actions"]["delete"]}
        self.assertEqual(safe_ids, {"auto1", "dup_empty"})
        # 有分集作品 / 多季作品 / 有 strm 条目绝不进入安全删除
        for forbidden in ("multi_full", "multi_empty", "eps_mismatch", "dup_a", "dup_b",
                          "ok_s1", "ok_s2", "dup_keep", "disk_strm", "anomaly", "future_empty"):
            self.assertNotIn(forbidden, safe_ids)
        # 死神重复组：季号重叠且双方有分集 -> 人工
        death = next(g for g in report["duplicate_groups"] if g["base_title"] == "死神")
        self.assertEqual(death["recommendation"], "manual_merge_or_fix_seasons")
        self.assertEqual(death["season_overlap_pairs"][0]["shared_seasons"], [1])
        # 合法多季组：不同季号，推荐 distinct_seasons_ok，无重叠对
        ok = next(g for g in report["duplicate_groups"] if g["base_title"] == "合法多季")
        self.assertEqual(ok["recommendation"], "distinct_seasons_ok")
        self.assertEqual(ok["season_overlap_pairs"], [])
        # 标题季号不一致条目被报告（有分集和不一致的都在里面，但安全删除的可以不算）
        mismatched_titles = {x["title"] for x in report["title_season_mismatches"]}
        self.assertIn("致不灭的你 第三季", mismatched_titles)
        self.assertIn("极恶老大 第三季", mismatched_titles)
        # 人工动作里包含重叠组和有分集标题问题
        reasons = {x.get("reason") for x in report["manual_actions"]}
        self.assertIn("both_sides_have_episodes", reasons)
        self.assertIn("multi_season_empty_shell", reasons)
        self.assertIn("catalog_zero_but_disk_has_strm", reasons)
        self.assertIn("future_quarter_empty_shell", reasons)

    def test_dry_run_is_default_and_does_not_modify_catalog(self):
        works = [work("auto1", "极恶老大 第三季", episodes=0, seasons=[season(1, 0)])]
        self._mk_dirs(works)
        write_catalog(self.root, works)
        before = (self.root / "catalog.json.gz").read_bytes()
        out = io.StringIO()
        with redirect_stdout(out):
            rc = C.main(["--root", str(self.root)])
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "catalog.json.gz").read_bytes(), before)
        self.assertTrue((self.root / "动漫/2020年-秋季番/极恶老大 第三季 (2020)").is_dir())
        self.assertIn("dry-run", out.getvalue())

    def test_apply_backs_up_then_removes_only_safe_empty_shell(self):
        works = [
            work("auto1", "极恶老大 第三季", episodes=0, seasons=[season(1, 0)]),
            work("multi_full", "青之箱", episodes=24, seasons=[season(1, 12), season(2, 12)]),
            work("multi_empty", "多季空壳 第三季", episodes=0, seasons=[season(1, 0), season(2, 0)]),
        ]
        self._mk_dirs(works)
        write_catalog(self.root, works)
        backup_root = Path(self.td.name) / "backup"
        before_bytes = (self.root / "catalog.json.gz").read_bytes()
        report = C.build_report(self.root)[1]
        manifest = C.apply_cleanup(self.root, report, backup_root)

        self.assertEqual(manifest["removed_ids"], ["auto1"])
        self.assertEqual(manifest["moved_dirs"], ["动漫/2020年-秋季番/极恶老大 第三季 (2020)"])
        # 备份先落地：catalog 备份与目录备份都在
        self.assertEqual((backup_root / "catalog.json.gz").read_bytes(), before_bytes)
        self.assertTrue((backup_root / "works/动漫/2020年-秋季番/极恶老大 第三季 (2020)/tvshow.nfo").is_file())
        self.assertTrue((backup_root / "apply-manifest.json").is_file())
        # 原目录移走，安全条目从 catalog 移除
        self.assertFalse((self.root / "动漫/2020年-秋季番/极恶老大 第三季 (2020)").exists())
        cat = read_catalog(self.root)
        ids = {w["id"] for w in cat["works"]}
        self.assertNotIn("auto1", ids)
        self.assertEqual(cat["count"], len(cat["works"]))
        # 多季作品、空的多季作品都保留（不会被误删）
        self.assertIn("multi_full", ids)
        self.assertIn("multi_empty", ids)
        self.assertTrue((self.root / "动漫/2020年-秋季番/青之箱 (2020)").is_dir())
        self.assertTrue((self.root / "动漫/2020年-秋季番/多季空壳 第三季 (2020)").is_dir())

    def test_apply_rejects_multi_season_or_populated_even_if_report_tampered(self):
        works = [
            work("multi_full", "青之箱", episodes=24, seasons=[season(1, 12), season(2, 12)]),
            work("multi_empty", "多季空壳 第三季", episodes=0, seasons=[season(1, 0), season(2, 0)]),
            work("has_eps", "有集作品", episodes=1, seasons=[season(1, 1)]),
            work("future", "未来番 第二季", episodes=0, seasons=[season(1, 0)],
                 path="动漫/2099年-冬季番/未来番 第二季 (2099)"),
        ]
        self._mk_dirs(works)
        write_catalog(self.root, works)
        fake = {"safe_actions": {"delete": [
            {"id": "multi_full"}, {"id": "multi_empty"}, {"id": "has_eps"}, {"id": "future"},
        ]}}
        backup_root = Path(self.td.name) / "backup2"
        manifest = C.apply_cleanup(self.root, fake, backup_root)
        self.assertEqual(manifest["removed_ids"], [])
        self.assertEqual(manifest["removed_count"], 0)
        skipped = {x["id"]: x["skip_reason"] for x in manifest["skipped"]}
        self.assertEqual(skipped["multi_full"], "has_episodes")
        self.assertEqual(skipped["multi_empty"], "multi_season")
        self.assertEqual(skipped["has_eps"], "has_episodes")
        self.assertEqual(skipped["future"], "future_quarter")
        cat = read_catalog(self.root)
        self.assertEqual({w["id"] for w in cat["works"]},
                         {"multi_full", "multi_empty", "has_eps", "future"})
        for w in works:
            self.assertTrue((self.root / w["path"]).is_dir())

    def test_apply_refuses_backup_inside_root_and_unsafe_path(self):
        works = [work("auto1", "极恶老大 第三季", episodes=0, seasons=[season(1, 0)])]
        self._mk_dirs(works)
        write_catalog(self.root, works)
        report = C.build_report(self.root)[1]
        with self.assertRaises(ValueError):
            C.apply_cleanup(self.root, report, self.root / "backup-inside")

        # 路径穿越条目不移动、不删除
        evil = work("evil", "邪恶条目 第三季", episodes=0, seasons=[season(1, 0)],
                    path="../../outside")
        works2 = [evil]
        write_catalog(self.root, works2)
        report2 = C.build_report(self.root)[1]
        manifest = C.apply_cleanup(self.root, report2, Path(self.td.name) / "backup3")
        self.assertEqual(manifest["removed_ids"], [])
        self.assertEqual(manifest["skipped"][0]["skip_reason"], "unsafe_path")
        self.assertEqual({w["id"] for w in read_catalog(self.root)["works"]}, {"evil"})

    def test_stale_state_mappings_reported_read_only(self):
        works = [work("alive", "存活作品", episodes=12, seasons=[season(1, 12)])]
        self._mk_dirs(works)
        write_catalog(self.root, works)
        state = {"subjects": {
            "1": {"work_id": "alive"},
            "2": {"work_id": "deleted-work"},
        }}
        (self.root / "automation/bangumi-state.json").write_text(
            json.dumps(state), encoding="utf-8"
        )
        before = (self.root / "automation/bangumi-state.json").read_bytes()
        _, report = C.build_report(self.root)
        self.assertEqual(report["summary"]["stale_state_mappings"], 1)
        self.assertEqual(report["stale_state_mappings"],
                         [{"subject_id": "2", "work_id": "deleted-work"}])
        # dry-run 完全不碰 state
        C.main(["--root", str(self.root)])
        self.assertEqual((self.root / "automation/bangumi-state.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
