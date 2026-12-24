import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import fix_suspicious_aired_tmdb as F  # noqa: E402
import sync_episode_nfo_plots as SY  # noqa: E402


def _nfo(aired=""):
    tag = ("<aired>%s</aired>" % aired) if aired else "<aired></aired>"
    return ("<episodedetails>\n  <title>t</title>\n  %s\n</episodedetails>\n" % tag)


class SuspiciousAiredFixTest(unittest.TestCase):
    def _build(self, episodes, season_no=1, title="测试作品", year=2024,
               nfo_dates=None, tmdb_season_air="2024-01-01"):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        base = Path(d.name)
        meta = base / "meta"
        rel = "动漫/2024年-冬季番/%s (%s)" % (title, year)
        sdir = meta / rel / ("Season %02d" % season_no)
        sdir.mkdir(parents=True)
        for ep in episodes:
            date = (nfo_dates or {}).get(ep["ep"], ep.get("aired", ""))
            (sdir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                _nfo(date), encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": title, "year": str(year), "path": rel,
            "tmdb": "900",
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    def _detail(self, seasons=None):
        return {"name": "测试作品",
                "seasons": seasons or [{"season_number": 1, "episode_count": 2,
                                        "air_date": "2024-01-01"}]}

    def _episodes_old_2019(self):
        return [
            {"ep": 1, "aired": "2019-07-04", "plot": "p", "name": "a"},
            {"ep": 2, "aired": "2019-07-11", "plot": "p", "name": "b"},
        ]

    def test_suspicious_eps_flags_early_year(self):
        work = {"id": "w1", "year": "2024"}
        season = {"season": 1, "episodes": self._episodes_old_2019()}
        self.assertEqual(F.suspicious_eps(work, season), {1, 2})

    def test_season_fix_ok_accepts_valid_tmdb_dates(self):
        meta, _ = self._build(self._episodes_old_2019())
        catalog = F.load_catalog(meta)
        work = catalog["works"][0]
        sus = F.suspicious_eps(work, work["seasons"][0])
        dates = {1: "2024-07-04", 2: "2024-07-11"}
        self.assertIsNone(F.season_fix_ok(work, work["seasons"][0], dates, sus))

    def test_season_fix_ok_rejects_other_conflict(self):
        eps = [{"ep": 1, "aired": "2019-07-04"},
               {"ep": 2, "aired": "2024-07-11"}]
        meta, _ = self._build(eps)
        catalog = F.load_catalog(meta)
        work = catalog["works"][0]
        sus = {1}
        dates = {1: "2024-07-04", 2: "2024-08-01"}
        self.assertEqual(F.season_fix_ok(work, work["seasons"][0], dates, sus),
                         "other_conflict")

    def test_season_fix_ok_rejects_year_outlier_and_nonmonotonic(self):
        meta, _ = self._build(self._episodes_old_2019())
        catalog = F.load_catalog(meta)
        work = catalog["works"][0]
        season = work["seasons"][0]
        sus = {1, 2}
        self.assertEqual(F.season_fix_ok(work, season, {1: "2020-01-01", 2: "2020-01-02"}, sus),
                         "year_mismatch")
        self.assertEqual(F.season_fix_ok(work, season, {1: "2024-07-11", 2: "2024-07-04"}, sus),
                         "not_monotonic")
        self.assertEqual(F.season_fix_ok(work, season, {1: "2024-07-04", 2: "bad"}, sus),
                         "invalid_air_date")
        self.assertEqual(F.season_fix_ok(work, season, {1: "2024-07-04"}, sus),
                         "episode_set_mismatch")

    def test_collect_and_apply_update_catalog_and_nfo(self):
        meta, _ = self._build(self._episodes_old_2019())
        detail = self._detail()
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-07-04"},
            {"episode_number": 2, "air_date": "2024-07-11"},
        ]}}
        res = F.collect(meta, "k", detail_fn=lambda tid: detail,
                        season_fn=lambda tid, sn: seasons[sn], workers=1)
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["items"][0]["old"], "2019-07-04")
        self.assertEqual(res["items"][0]["aired"], "2024-07-04")

        catalog = F.load_catalog(meta)
        stats = F.apply_all(meta, res["items"], catalog)
        self.assertEqual(stats["updated_fields"], 2)
        self.assertEqual(stats["nfo_written"], 2)
        saved = F.load_catalog(meta)
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual([e["aired"] for e in eps], ["2024-07-04", "2024-07-11"])
        nfo = next((meta / "动漫" / "2024年-冬季番" / "测试作品 (2024)" / "Season 01").glob("*.nfo"))
        text = nfo.read_text(encoding="utf-8")
        self.assertIn("<aired>2024-07-04</aired>", text)
        self.assertNotIn("2019-07-04", text)
        self.assertTrue(Path(stats["backup_dir"]).is_dir())
        # 备份在元数据根目录之外
        self.assertNotIn("meta", Path(stats["backup_dir"]).relative_to(meta.parent).parts)

        added = F.merge_provenance(meta / F.PROVENANCE, res["items"])
        self.assertEqual(added, 2)
        # 二次合并去重
        self.assertEqual(F.merge_provenance(meta / F.PROVENANCE, res["items"]), 0)

    def test_apply_restore(self):
        meta, _ = self._build(self._episodes_old_2019())
        catalog = F.load_catalog(meta)
        items = [{"work": "测试作品", "work_path": catalog["works"][0]["path"],
                  "tmdb": "900", "tmdb_season": 1, "season": 1, "episode": 1,
                  "old": "2019-07-04", "aired": "2024-07-04"}]
        stats = F.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 1)
        F.restore(meta, stats["backup_dir"])
        restored = F.load_catalog(meta)
        self.assertEqual(restored["works"][0]["seasons"][0]["episodes"][0]["aired"],
                         "2019-07-04")

    def test_apply_skips_when_value_changed_concurrently(self):
        meta, _ = self._build(self._episodes_old_2019())
        catalog = F.load_catalog(meta)
        items = [{"work": "测试作品", "work_path": catalog["works"][0]["path"],
                  "tmdb": "900", "tmdb_season": 1, "season": 1, "episode": 1,
                  "old": "2019-06-01", "aired": "2024-07-04"}]
        stats = F.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 0)

    def test_collect_skips_non_suspicious_and_title_mismatch(self):
        eps = [{"ep": 1, "aired": "2024-07-04"}, {"ep": 2, "aired": "2024-07-11"}]
        meta, _ = self._build(eps)
        detail = {"name": "完全不同的作品", "seasons": [
            {"season_number": 1, "episode_count": 2, "air_date": "2024-07-04"}]}
        res = F.collect(meta, "k", detail_fn=lambda tid: detail,
                        season_fn=lambda tid, sn: {"episodes": []}, workers=1)
        self.assertEqual(res["count"], 0)
        res2 = F.collect(meta, "k", detail_fn=lambda tid: self._detail(),
                         season_fn=lambda tid, sn: {"episodes": [
                             {"episode_number": 1, "air_date": "2024-07-04"},
                             {"episode_number": 2, "air_date": "2024-07-11"}]},
                         workers=1)
        self.assertEqual(res2["count"], 0)

    def test_alt_title_matches_allows_title_mismatch(self):
        meta, _ = self._build(self._episodes_old_2019())
        detail = {"name": "完全不同的作品", "seasons": [
            {"season_number": 1, "episode_count": 2, "air_date": "2024-01-01"}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-07-04"},
            {"episode_number": 2, "air_date": "2024-07-11"},
        ]}}
        res = F.collect(meta, "k", detail_fn=lambda tid: detail,
                        season_fn=lambda tid, sn: seasons[sn],
                        alt_fn=lambda tid: ["无关别名", "测试作品"],
                        workers=1)
        self.assertEqual(res["count"], 2)
        self.assertEqual([it["aired"] for it in res["items"]],
                         ["2024-07-04", "2024-07-11"])

    def test_alt_title_requires_matching_alt(self):
        meta, _ = self._build(self._episodes_old_2019())
        detail = {"name": "完全不同的作品", "seasons": [
            {"season_number": 1, "episode_count": 2, "air_date": "2024-01-01"}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-07-04"},
            {"episode_number": 2, "air_date": "2024-07-11"},
        ]}}
        res = F.collect(meta, "k", detail_fn=lambda tid: detail,
                        season_fn=lambda tid, sn: seasons[sn],
                        alt_fn=lambda tid: ["完全无关的别名"],
                        workers=1)
        self.assertEqual(res["count"], 0)
        # 别名接口报错不当作通过
        def _boom(tid):
            raise RuntimeError("TMDB HTTP 500")
        res2 = F.collect(meta, "k", detail_fn=lambda tid: detail,
                         season_fn=lambda tid, sn: seasons[sn],
                         alt_fn=_boom, workers=1)
        self.assertEqual(res2["count"], 0)
        self.assertEqual(len(res2["errors"]), 1)

    def test_alt_title_not_fetched_when_main_title_matches(self):
        meta, _ = self._build(self._episodes_old_2019())
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-07-04"},
            {"episode_number": 2, "air_date": "2024-07-11"},
        ]}}
        called = []

        def _alt(tid):
            called.append(tid)
            return []

        res = F.collect(meta, "k", detail_fn=lambda tid: self._detail(),
                        season_fn=lambda tid, sn: seasons[sn],
                        alt_fn=_alt, workers=1)
        self.assertEqual(res["count"], 2)
        self.assertEqual(called, [])

    def test_collect_movie_fallback_when_tv_404(self):
        eps = [{"ep": 1, "aired": "2015-10-08", "plot": "p", "name": "a"}]
        meta, _ = self._build(eps, title="测试电影", year=2023)
        calls = []

        def _detail(tid):
            calls.append(tid)
            raise RuntimeError("TMDB HTTP 404")

        def _movie(tid):
            return {"title": "测试电影", "release_date": "2023-12-29"}

        res = F.collect(meta, "k", detail_fn=_detail, movie_fn=_movie,
                        season_fn=lambda tid, sn: {"episodes": []}, workers=1)
        self.assertEqual(calls, ["900"])
        self.assertEqual(res["count"], 1)
        item = res["items"][0]
        self.assertEqual(item["tmdb_type"], "movie")
        self.assertIsNone(item["tmdb_season"])
        self.assertEqual(item["old"], "2015-10-08")
        self.assertEqual(item["aired"], "2023-12-29")

        catalog = F.load_catalog(meta)
        stats = F.apply_all(meta, res["items"], catalog)
        self.assertEqual(stats["updated_fields"], 1)
        self.assertEqual(stats["nfo_written"], 1)
        saved = F.load_catalog(meta)
        self.assertEqual(saved["works"][0]["seasons"][0]["episodes"][0]["aired"],
                         "2023-12-29")
        self.assertEqual(F.merge_provenance(meta / F.PROVENANCE, res["items"]), 1)

    def test_movie_fallback_requires_strict_evidence(self):
        eps = [{"ep": 1, "aired": "2015-10-08", "plot": "p", "name": "a"}]

        def _detail(tid):
            raise RuntimeError("TMDB HTTP 404")

        # 标题不符 / 年份偏差过大 / 无效日期 / movie 也 404 → 都不纠正
        cases = [
            lambda tid: {"title": "完全不同的作品", "release_date": "2023-12-29"},
            lambda tid: {"title": "测试电影", "release_date": "2015-01-01"},
            lambda tid: {"title": "测试电影", "release_date": ""},
        ]
        for movie_fn in cases:
            meta, _ = self._build(eps, title="测试电影", year=2023)
            res = F.collect(meta, "k", detail_fn=_detail, movie_fn=movie_fn,
                            season_fn=lambda tid, sn: {"episodes": []}, workers=1)
            self.assertEqual(res["count"], 0)

        def _movie_404(tid):
            raise RuntimeError("TMDB HTTP 404")

        meta, _ = self._build(eps, title="测试电影", year=2023)
        res = F.collect(meta, "k", detail_fn=_detail, movie_fn=_movie_404,
                        season_fn=lambda tid, sn: {"episodes": []}, workers=1)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["errors"], [])

        # 多集作品不走 movie 回退
        eps2 = [{"ep": 1, "aired": "2015-10-08"}, {"ep": 2, "aired": "2015-10-15"}]
        meta2, _ = self._build(eps2, title="测试电影", year=2023)
        res2 = F.collect(meta2, "k", detail_fn=_detail,
                         movie_fn=lambda tid: {"title": "测试电影",
                                               "release_date": "2023-12-29"},
                         season_fn=lambda tid, sn: {"episodes": []}, workers=1)
        self.assertEqual(res2["count"], 0)

    def test_alt_title_matches_normalized(self):
        self.assertTrue(F.alt_title_matches("百妖谱·司府篇", ["百妖谱 司府篇"]))
        self.assertTrue(F.alt_title_matches("妖神记 第八季", ["妖神记"]))
        self.assertFalse(F.alt_title_matches("闇芝居 十期", ["闇芝居 十三期"]))


if __name__ == "__main__":
    unittest.main()
