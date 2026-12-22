import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import cleanup_metadata_issues as C
import plan_metadata_cleanup as P


def _eps(n, aired_year, prefix="第{i}集"):
    return [{"ep": i, "name": prefix.format(i=i), "aired": f"{aired_year}-04-{i:02d}"}
            for i in range(1, n + 1)]


def _season(num, eps):
    return {"season": num, "episodes": eps}


def _work(wid, title, year, path, seasons, episodes=None, library="动漫"):
    if episodes is None:
        episodes = sum(len(s.get("episodes") or []) for s in seasons)
    return {
        "id": wid, "title": title, "year": year, "path": path,
        "episodes": episodes, "seasons": seasons, "library": library,
        "groups": [], "quality": [], "genres": [], "plot": "", "rating": "",
        "tmdb": "", "imdb": "", "quarters": [],
    }


def _write_catalog(root: Path, works):
    (root / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps({"count": len(works), "works": works},
                                 ensure_ascii=False).encode("utf-8"), mtime=0))


class PlanMetadataCleanupTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name) / "builtin_meta"
        self.root.mkdir()

        w_align = _work(
            "a1", "某番 第二季", "2026", "动漫/2026年-春季番/某番 第二季 (2026)",
            [_season(1, _eps(12, "2026"))])
        w_standalone = _work(
            "b2", "独立番 第二季", "2026", "动漫/2026年-春季番/独立番 第二季 (2026)",
            [_season(1, _eps(12, "2026"))])
        w_aired = _work(
            "c3", "串季番 第二季", "2025", "动漫/2025年-秋季番/串季番 第二季 (2025)",
            [_season(1, _eps(9, "2022") + _eps(9, "2024"))])
        w_ov_a = _work(
            "d4", "同系列", "2022", "动漫/2022年-冬季番/同系列 (2022)",
            [_season(1, _eps(12, "2022"))])
        w_ov_b = _work(
            "d5", "同系列 第二季", "2025", "动漫/2025年-冬季番/同系列 第二季 (2025)",
            [_season(1, _eps(12, "2025"))])
        w_dup_a = _work(
            "e6", "重复番", "2023", "动漫/2023年-冬季番/重复番 (2023)",
            [_season(1, [{"ep": i, "name": f"桥段{i}", "aired": f"2023-01-{i:02d}"}
                         for i in range(1, 5)])])
        w_dup_b = _work(
            "e7", "重复番 第二季", "2023", "动漫/2023年-冬季番/重复番 第二季 (2023)",
            [_season(1, [{"ep": i, "name": f"桥段{i}", "aired": f"2023-01-{i:02d}"}
                         for i in range(1, 5)])])
        w_future = _work(
            "f8", "未来番 第二季", "2027", "动漫/2027年-冬季番/未来番 第二季 (2027)",
            [_season(1, [])], episodes=0)
        w_empty = _work(
            "g9", "空壳番", "2020", "动漫/2020年-春季番/空壳番 (2020)",
            [_season(1, [])], episodes=0)

        works = [w_align, w_standalone, w_aired, w_ov_a, w_ov_b,
                 w_dup_a, w_dup_b, w_future, w_empty]
        _write_catalog(self.root, works)

        # align: catalog season=1, sidecar season=2
        d = self.root / w_align["path"]
        (d / "Season 01").mkdir(parents=True)
        (d / "Season 01" / "Show - S01E01.strm").write_text("http://x/1", encoding="utf-8")
        (d / "S02E01.sources.json").write_text(json.dumps({
            "season": 2, "episode": 1,
            "sources": [{"season": 2, "episode": 1, "release_title": "x"}],
        }, ensure_ascii=False), encoding="utf-8")

        # standalone: disk uses Season 01 / S01E01, no sidecar
        d2 = self.root / w_standalone["path"]
        (d2 / "Season 01").mkdir(parents=True)
        (d2 / "Season 01" / "Show2 - S01E01.strm").write_text("http://x/2", encoding="utf-8")

        # aired inconsistent + disk
        d3 = self.root / w_aired["path"]
        (d3 / "Season 01").mkdir(parents=True)
        (d3 / "Season 01" / "Show3 - S01E01.strm").write_text("http://x/3", encoding="utf-8")

        # stale bangumi state
        auto = self.root / "automation"
        auto.mkdir()
        (auto / "bangumi-state.json").write_text(json.dumps({
            "subjects": {"513878": {"work_id": "no-such-work"}}
        }), encoding="utf-8")

    def tearDown(self):
        self.td.cleanup()

    def test_buckets_are_classified(self):
        plan = P.build_plan(self.root)
        c = plan["counts"]
        self.assertEqual(c.get("align_sidecar_to_catalog"), 1)
        self.assertEqual(c.get("aired_dates_inconsistent"), 1)
        self.assertEqual(c.get("standalone_numbering_ok"), 1)
        self.assertEqual(c.get("overlap_distinct_seasons_ok"), 1)
        self.assertEqual(c.get("overlap_suspicious_review"), 1)
        self.assertEqual(c.get("empty_shell_keep_future"), 1)
        self.assertEqual(c.get("empty_shell_review"), 1)
        self.assertEqual(c.get("stale_state_mappings"), 1)

        align = plan["buckets"]["align_sidecar_to_catalog"][0]
        self.assertEqual(align["id"], "a1")
        self.assertEqual(align["evidence"]["sidecar_seasons"], [2])
        self.assertEqual(align["evidence"]["catalog_seasons"], [1])

        susp = plan["buckets"]["overlap_suspicious_review"][0]
        self.assertGreater(susp["evidence"]["aired_overlap"], 0)
        distinct = plan["buckets"]["overlap_distinct_seasons_ok"][0]
        self.assertEqual(distinct["evidence"]["aired_overlap"], 0)

    def test_plan_is_read_only(self):
        cat = self.root / "catalog.json.gz"
        side = self.root / "动漫/2026年-春季番/某番 第二季 (2026)/S02E01.sources.json"
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (cat, side)}
        P.build_plan(self.root)
        for p, (data, mtime) in before.items():
            self.assertEqual(p.read_bytes(), data)
            self.assertEqual(p.stat().st_mtime_ns, mtime)

    def test_markdown_renders_buckets(self):
        plan = P.build_plan(self.root)
        md = P.render_markdown(plan)
        self.assertIn("sidecar 季号冲突", md)
        self.assertIn("某番 第二季", md)
        self.assertIn("同系列不同季", md)
        self.assertIn("align_source_seasons.py", md)


if __name__ == "__main__":
    unittest.main()
