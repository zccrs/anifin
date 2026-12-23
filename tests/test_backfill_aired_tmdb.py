import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_aired_tmdb as B  # noqa: E402


class TmdbAiredTest(unittest.TestCase):
    def _build(self, episodes, season_no=1, title="测试作品", year=2026):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        rel = "动漫/2026年-夏季番/%s (%s)" % (title, year)
        work = meta / rel
        season_dir = work / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        for ep in episodes:
            (season_dir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                "<episodedetails/>", encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": title, "year": year, "path": rel, "tmdb": "900",
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    def _collect(self, meta, detail, seasons, key="k", movie_fn=None):
        return B.collect(
            meta, key,
            detail_fn=(detail if callable(detail) else (lambda tid: detail)),
            season_fn=lambda tid, sn: seasons[sn],
            movie_fn=movie_fn,
            workers=1)

    # ---- 标题校验 -------------------------------------------------------
    def test_title_matches_exact_and_season_suffix(self):
        self.assertTrue(B.title_matches("紫川 第二季", {"name": "紫川"}))
        self.assertTrue(B.title_matches("紫川 第二季", {"name": "紫川 第二季"}))
        self.assertTrue(B.title_matches("风姿物语 仙罗篇", {"name": "风姿物语"}))
        self.assertTrue(B.title_matches("Re:Zero", {"name": "Re:ZERO -Starting Life"}))
        self.assertFalse(B.title_matches("狗", {"name": "天狗的厨房"}))
        self.assertFalse(B.title_matches("九", {"name": "九义人"}))
        self.assertFalse(B.title_matches("死神 第二季", {"name": "决斗大师 LOST"}))
        # 包含匹配会放过较长副标题（「完美世界」⊂「完美世界：少年至尊篇 动态漫画」），
        # 但该 TMDB 条目只有 1 集，靠集数/年份的候选季校验在 collect 里拒绝
        self.assertTrue(B.title_matches("完美世界 第四季", {"name": "完美世界：少年至尊篇 动态漫画"}))

    def test_strip_season_suffix(self):
        self.assertEqual(B.strip_season_suffix("紫川 第二季"), "紫川")
        self.assertEqual(B.strip_season_suffix("Foo Season 2"), "Foo")
        self.assertEqual(B.strip_season_suffix("Bar Part 3"), "Bar")
        self.assertEqual(B.strip_season_suffix("Normal Title"), "Normal Title")

    # ---- 候选季与季校验 --------------------------------------------------
    def test_candidate_seasons_filters_year_count_and_specials(self):
        detail = {"seasons": [
            {"season_number": 0, "episode_count": 3, "air_date": "2026-01-01"},
            {"season_number": 1, "episode_count": 3, "air_date": "2024-01-01"},
            {"season_number": 2, "episode_count": 3, "air_date": "2026-07-01"},
            {"season_number": 3, "episode_count": 12, "air_date": "2026-07-01"},
            {"season_number": 4, "episode_count": 3, "air_date": None},
        ]}
        self.assertEqual(B.candidate_seasons(detail, 3, 1, 2026), [2])
        # 特别篇在 catalog 季号 0 时也可被选中
        self.assertEqual(B.candidate_seasons(detail, 3, 0, 2026), [0, 2])

    def test_season_problem_detects_conflicts(self):
        cat = [(1, "2026-07-01", False), (2, "", True), (3, "", True)]
        good = {1: "2026-07-01", 2: "2026-07-08", 3: "2026-07-15"}
        self.assertIsNone(B.season_problem(cat, good, 2026))
        self.assertEqual(B.season_problem(cat, {1: "2026-07-01", 2: "2026-07-08"}, 2026),
                         "episode_set_mismatch")
        self.assertEqual(B.season_problem(cat, {1: "2026-07-01", 2: "2026-07-08", 3: "bad"}, 2026),
                         "invalid_air_date")
        self.assertEqual(B.season_problem(cat, {1: "2026-07-01", 2: "2026-07-22", 3: "2026-07-15"}, 2026),
                         "not_monotonic")
        self.assertEqual(B.season_problem([(1, "", True), (2, "", True), (3, "", True)],
                                          {1: "2028-07-01", 2: "2028-07-08", 3: "2028-07-15"}, 2026),
                         "year_mismatch")
        self.assertEqual(B.season_problem(cat, {1: "2026-07-02", 2: "2026-07-08", 3: "2026-07-15"}, 2026),
                         "aired_conflict")

    # ---- 端到端收集 -----------------------------------------------------
    def test_collect_fills_missing_aired_only(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-01"},
            {"ep": 2, "aired": ""},
            {"ep": 3, "aired": ""},
        ])
        detail = {"name": "测试作品", "seasons": [
            {"season_number": 1, "episode_count": 3, "air_date": "2026-07-01"},
        ]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-01"},
            {"episode_number": 2, "air_date": "2026-07-08"},
            {"episode_number": 3, "air_date": "2026-07-15"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([(it["episode"], it["aired"]) for it in res["items"]],
                         [(2, "2026-07-08"), (3, "2026-07-15")])
        self.assertEqual(res["items"][0]["tmdb_season"], 1)

    def test_collect_skips_ambiguous_candidates(self):
        meta, _ = self._build([{"ep": 1, "aired": ""}])
        detail = {"name": "测试作品", "seasons": [
            {"season_number": 1, "episode_count": 1, "air_date": "2026-01-01"},
            {"season_number": 2, "episode_count": 1, "air_date": "2026-06-01"},
        ]}
        seasons = {1: {"episodes": [{"episode_number": 1, "air_date": "2026-01-01"}]},
                   2: {"episodes": [{"episode_number": 1, "air_date": "2026-06-01"}]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_collect_rejects_title_mismatch_and_conflict(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-02"}])
        detail = {"name": "完全不同的剧名", "seasons": [
            {"season_number": 1, "episode_count": 1, "air_date": "2026-07-01"}]}
        seasons = {1: {"episodes": [{"episode_number": 1, "air_date": "2026-07-01"}]}}
        self.assertEqual(self._collect(meta, detail, seasons)["count"], 0)

        meta2, _ = self._build([{"ep": 1, "aired": "2026-07-02"}, {"ep": 2, "aired": ""}])
        detail2 = {"name": "测试作品", "seasons": [
            {"season_number": 1, "episode_count": 2, "air_date": "2026-07-01"}]}
        seasons2 = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-01"},
            {"episode_number": 2, "air_date": "2026-07-08"},
        ]}}
        self.assertEqual(self._collect(meta2, detail2, seasons2)["count"], 0)

    def test_collect_404_ignored_other_errors_reported(self):
        meta, _ = self._build([{"ep": 1, "aired": ""}])

        def not_found(tid):
            raise RuntimeError("TMDB HTTP 404")

        res = B.collect(meta, "k", detail_fn=not_found,
                        season_fn=lambda tid, sn: {}, workers=1)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["errors"], [])

        def boom(tid):
            raise RuntimeError("TMDB request failed: TimeoutError")

        res = B.collect(meta, "k", detail_fn=boom,
                        season_fn=lambda tid, sn: {}, workers=1)
        self.assertEqual(len(res["errors"]), 1)

    # ---- Movie 回退（TV 404 时的单集作品） -------------------------------
    def _tv_404(self, tid):
        raise RuntimeError("TMDB HTTP 404")

    def test_movie_fallback_fills_single_episode_release_date(self):
        meta, _ = self._build([{"ep": 1, "aired": ""}], title="测试剧场版", year=2026)
        movie = {"title": "测试剧场版", "release_date": "2026-09-01"}
        res = self._collect(meta, self._tv_404, {}, movie_fn=lambda tid: movie)
        self.assertEqual(res["count"], 1)
        it = res["items"][0]
        self.assertEqual((it["episode"], it["aired"]), (1, "2026-09-01"))
        self.assertEqual(it["tmdb_type"], "movie")
        self.assertIsNone(it["tmdb_season"])
        self.assertEqual(res["errors"], [])

    def test_movie_fallback_rejects_title_year_and_bad_date(self):
        meta, _ = self._build([{"ep": 1, "aired": ""}], title="测试剧场版", year=2026)
        for movie in (
            {"title": "完全不同的电影", "release_date": "2026-09-01"},
            {"title": "测试剧场版", "release_date": "2020-09-01"},
            {"title": "测试剧场版", "release_date": ""},
            {"title": "测试剧场版", "release_date": "2026/09/01"},
        ):
            res = self._collect(meta, self._tv_404, {},
                                movie_fn=lambda tid, m=movie: m)
            self.assertEqual(res["count"], 0, movie)
        # 同年 ±1 内接受
        res = self._collect(meta, self._tv_404, {},
                            movie_fn=lambda tid: {"title": "测试剧场版",
                                                 "release_date": "2025-12-31"})
        self.assertEqual(res["count"], 1)

    def test_movie_fallback_skips_multi_episode_work(self):
        meta, _ = self._build([
            {"ep": 1, "aired": ""},
            {"ep": 2, "aired": ""},
        ], title="测试作品", year=2026)
        called = []

        def movie_fn(tid):
            called.append(tid)
            return {"title": "测试作品", "release_date": "2026-09-01"}

        res = self._collect(meta, self._tv_404, {}, movie_fn=movie_fn)
        self.assertEqual(res["count"], 0)
        self.assertEqual(called, [])

    def test_valid_tv_detail_does_not_use_movie_fallback(self):
        meta, _ = self._build([{"ep": 1, "aired": ""}], title="测试作品", year=2026)
        detail = {"name": "测试作品", "seasons": [
            {"season_number": 1, "episode_count": 1, "air_date": "2026-01-01"}]}
        seasons = {1: {"episodes": [{"episode_number": 1, "air_date": "2026-01-01"}]}}

        def movie_fn(tid):
            raise AssertionError("movie fallback should not be called")

        res = self._collect(meta, detail, seasons, movie_fn=movie_fn)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["items"][0]["aired"], "2026-01-01")

    def test_movie_fallback_404_ignored_and_error_reported(self):
        meta, _ = self._build([{"ep": 1, "aired": ""}], title="测试剧场版", year=2026)

        def m404(tid):
            raise RuntimeError("TMDB HTTP 404")

        res = self._collect(meta, self._tv_404, {}, movie_fn=m404)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["errors"], [])

        def boom(tid):
            raise RuntimeError("TMDB request failed: TimeoutError")

        res = self._collect(meta, self._tv_404, {}, movie_fn=boom)
        self.assertEqual(res["count"], 0)
        self.assertEqual(len(res["errors"]), 1)

    # ---- 写回与 provenance -----------------------------------------------
    def test_apply_writes_only_empty_aired_and_provenance_idempotent(self):
        meta, catalog = self._build([
            {"ep": 1, "aired": "2026-07-01"},
            {"ep": 2, "aired": ""},
        ])
        items = [
            {"work": "测试作品", "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
             "tmdb": "900", "tmdb_season": 1, "season": 1, "episode": 1,
             "aired": "2026-08-08"},
            {"work": "测试作品", "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
             "tmdb": "900", "tmdb_season": 1, "season": 1, "episode": 2,
             "aired": "2026-07-08"},
        ]
        stats = B.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 1)
        saved = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["aired"], "2026-07-01")
        self.assertEqual(eps[1]["aired"], "2026-07-08")
        prov = meta / "provenance" / "tmdb_episode_aired.json"
        self.assertEqual(B.merge_provenance(prov, items), 2)
        self.assertEqual(B.merge_provenance(prov, items), 0)
        rows = json.loads(prov.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["tmdb"], 900)
        self.assertEqual(rows[1]["aired"], "2026-07-08")


if __name__ == "__main__":
    unittest.main()
