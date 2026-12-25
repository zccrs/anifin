import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_plots_tmdb as B  # noqa: E402


class TmdbEpisodePlotsTest(unittest.TestCase):
    def _build(self, episodes, season_no=1):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        rel = "动漫/2026年-夏季番/测试作品 (2026)"
        work = meta / rel
        season_dir = work / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        for ep in episodes:
            (season_dir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                "<episodedetails/>", encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": rel, "tmdb": "900",
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    def _collect(self, meta, detail, seasons, key="k"):
        return B.collect(
            meta, key,
            detail_fn=lambda tid: detail,
            season_fn=lambda tid, sn: seasons[sn],
            workers=1)

    def test_matches_correct_tmdb_season_by_air_dates(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "plot": ""},
            {"ep": 2, "aired": "2026-07-11", "plot": ""},
            {"ep": 3, "aired": "2026-07-18", "plot": ""},
        ])
        detail = {"seasons": [
            {"season_number": 1, "air_date": "2021-01-10", "episode_count": 23},
            {"season_number": 2, "air_date": "2023-07-02", "episode_count": 24},
            {"season_number": 3, "air_date": "2026-07-03", "episode_count": 3},
        ]}
        seasons = {
            1: {"episodes": [{"episode_number": 1, "air_date": "2021-01-10", "overview": "第一季内容"}]},
            2: {"episodes": [{"episode_number": 1, "air_date": "2026-07-04", "overview": "第二季内容"}]},
            3: {"episodes": [
                {"episode_number": 1, "air_date": "2026-07-04", "overview": "第三季第一集简介"},
                {"episode_number": 2, "air_date": "2026-07-11", "overview": "第三季第二集简介"},
                {"episode_number": 3, "air_date": "2026-07-18", "overview": "第三季第三集简介"},
            ]},
        }
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 3)
        self.assertEqual([it["tmdb_season"] for it in res["items"]], [3, 3, 3])
        self.assertEqual([it["plot"] for it in res["items"]],
                         ["第三季第一集简介", "第三季第二集简介", "第三季第三集简介"])
        self.assertTrue(res["items"][0]["nfo"].endswith("Test - S01E01.nfo"))

    def test_skips_non_chinese_and_placeholder_overviews(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "plot": ""},
            {"ep": 2, "aired": "2026-07-11", "plot": ""},
            {"ep": 3, "aired": "2026-07-18", "plot": ""},
            {"ep": 4, "aired": "2026-07-25", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-03", "episode_count": 4}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "overview": "中文简介正常"},
            {"episode_number": 2, "air_date": "2026-07-11", "overview": "Japanese の あらすじ"},
            {"episode_number": 3, "air_date": "2026-07-18", "overview": "English overview only"},
            {"episode_number": 4, "air_date": "2026-07-25",
             "overview": "暂无简介，请添加内容帮助我们完善数据库"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([it["episode"] for it in res["items"]], [1])

    def test_same_date_batch_maps_by_episode_number(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-10-20", "plot": ""},
            {"ep": 2, "aired": "2026-10-20", "plot": ""},
            {"ep": 3, "aired": "2026-10-20", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-10-20", "episode_count": 3}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-10-20", "overview": "同日第一集"},
            {"episode_number": 2, "air_date": "2026-10-20", "overview": "同日第二集"},
            {"episode_number": 3, "air_date": "2026-10-20", "overview": "同日第三集"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([it["plot"] for it in res["items"]], ["同日第一集", "同日第二集", "同日第三集"])

    def test_same_date_group_maps_when_season_counts_differ(self):
        """整季集数不等（TMDB 多出未收录集）时，同日成组且组内集数相等仍按集号顺序对齐。"""
        meta, _ = self._build([
            {"ep": 1, "aired": "2024-03-19", "plot": ""},
            {"ep": 2, "aired": "2024-03-19", "plot": ""},
            {"ep": 3, "aired": "2024-03-25", "plot": ""},
            {"ep": 4, "aired": "2024-04-02", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2024-03-19", "episode_count": 6}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-03-19", "overview": "首日第一集简介"},
            {"episode_number": 2, "air_date": "2024-03-19", "overview": "首日第二集简介"},
            {"episode_number": 3, "air_date": "2024-03-25", "overview": "三月二十五简介"},
            {"episode_number": 4, "air_date": "2024-04-02", "overview": "四月二日简介"},
            {"episode_number": 5, "air_date": "2024-04-09", "overview": "未收录第一集"},
            {"episode_number": 6, "air_date": "2024-04-16", "overview": "未收录第二集"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(
            [(it["episode"], it["plot"]) for it in res["items"]],
            [(1, "首日第一集简介"), (2, "首日第二集简介"),
             (3, "三月二十五简介"), (4, "四月二日简介")])

    def test_same_date_group_size_mismatch_is_skipped(self):
        """同日组内集数不等时宁可不补，也不能错位套用。"""
        meta, _ = self._build([
            {"ep": 1, "aired": "2024-03-19", "plot": ""},
            {"ep": 2, "aired": "2024-03-19", "plot": ""},
            {"ep": 3, "aired": "2024-03-19", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2024-03-19", "episode_count": 5}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-03-19", "overview": "首日第一集简介"},
            {"episode_number": 2, "air_date": "2024-03-19", "overview": "首日第二集简介"},
            {"episode_number": 3, "air_date": "2024-03-26", "overview": "第二周简介"},
            {"episode_number": 4, "air_date": "2024-04-02", "overview": "第三周简介"},
            {"episode_number": 5, "air_date": "2024-04-09", "overview": "第四周简介"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_same_date_group_requires_air_dates(self):
        """catalog 无播出日期且整季集数不等时不猜（组对齐必须有日期）。"""
        meta, _ = self._build([
            {"ep": 1, "aired": "", "plot": ""},
            {"ep": 2, "aired": "", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2024-03-19", "episode_count": 4}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2024-03-19", "overview": "首日第一集简介"},
            {"episode_number": 2, "air_date": "2024-03-19", "overview": "首日第二集简介"},
            {"episode_number": 3, "air_date": "2024-03-26", "overview": "第二周简介"},
            {"episode_number": 4, "air_date": "2024-04-02", "overview": "第三周简介"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_missing_aired_episode_falls_back_to_episode_number(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "plot": "已有简介"},
            {"ep": 2, "aired": "", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-03", "episode_count": 2}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "overview": "第一集简介"},
            {"episode_number": 2, "air_date": "2026-07-11", "overview": "第二集简介"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([(it["episode"], it["plot"]) for it in res["items"]], [(2, "第二集简介")])

    def test_skips_season_without_air_date_evidence(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "plot": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2020-01-01", "episode_count": 1}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2020-01-01", "overview": "无关日期简介"},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_apply_writes_only_empty_plot_and_provenance_is_idempotent(self):
        meta, catalog = self._build([
            {"ep": 1, "aired": "2026-07-04", "plot": "已有简介"},
            {"ep": 2, "aired": "2026-07-11", "plot": ""},
        ])
        items = [
            {"work": "测试作品", "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
             "tmdb": "900", "tmdb_season": 1, "season": 1, "episode": 1, "plot": "不应覆盖"},
            {"work": "测试作品", "work_path": "动漫/2026年-夏季番/测试作品 (2026)",
             "tmdb": "900", "tmdb_season": 1, "season": 1, "episode": 2, "plot": "补上的第二集简介"},
        ]
        stats = B.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 1)
        saved = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["plot"], "已有简介")
        self.assertEqual(eps[1]["plot"], "补上的第二集简介")
        prov = meta / "provenance" / "tmdb_episode_plots.json"
        self.assertEqual(B.merge_provenance(prov, items), 2)
        self.assertEqual(B.merge_provenance(prov, items), 0)
        rows = json.loads(prov.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["tmdb"], 900)

    def test_skips_works_fixed_by_tmdb_season_offset(self):
        rel = "动漫/2026年-夏季番/测试作品 (2026)"
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "plot": ""}])
        prov = meta / "provenance"
        prov.mkdir(parents=True)
        (prov / "tmdb_season_offset_fixes.json").write_text(
            json.dumps([{"path": rel, "tmdb_season": 0, "season": 1}], ensure_ascii=False),
            encoding="utf-8")
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-04", "episode_count": 1}]}
        seasons = {1: {"episodes": [{"episode_number": 1, "air_date": "2026-07-04",
                                     "overview": "错季中文简介"}]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["works"], 0)

    def test_detail_404_ignored_other_errors_reported(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "plot": ""}])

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


class MovieFallbackTest(unittest.TestCase):
    def _build(self, episodes, season_no=1, title="测试作品", year="2026"):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        rel = "动漫/2026年-夏季番/测试作品 (2026)"
        work = meta / rel
        season_dir = work / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        for ep in episodes:
            (season_dir / ("Test - S%02dE%02d.nfo" % (season_no, ep["ep"]))).write_text(
                "<episodedetails/>", encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": title, "path": rel, "tmdb": "900", "year": year,
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    def _collect(self, meta, movie, catalog=None):
        def not_found(tid):
            raise RuntimeError("TMDB HTTP 404")

        return B.collect(
            meta, "k", catalog=catalog, detail_fn=not_found,
            season_fn=lambda tid, sn: {}, movie_fn=lambda tid: movie, workers=1)

    def test_movie_fallback_single_episode(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "plot": ""}])
        res = self._collect(meta, {
            "title": "测试作品", "release_date": "2026-07-01",
            "overview": "单集作品的完整中文剧情简介。",
        })
        self.assertEqual(res["count"], 1)
        it = res["items"][0]
        self.assertEqual(it["tmdb_type"], "movie")
        self.assertIsNone(it["tmdb_season"])
        self.assertEqual(it["plot"], "单集作品的完整中文剧情简介。")
        self.assertTrue(it["nfo"].endswith("S01E01.nfo"))

    def test_movie_fallback_rejects_multiple_episodes(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "plot": ""},
            {"ep": 2, "aired": "2026-07-11", "plot": ""},
        ])
        res = self._collect(meta, {
            "title": "测试作品", "overview": "不应回退到多集作品的中文简介。",
        })
        self.assertEqual(res["count"], 0)

    def test_movie_fallback_title_and_year_guards(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "plot": ""}])
        bad_title = self._collect(meta, {
            "title": "完全不同的作品", "release_date": "2026-07-01",
            "overview": "标题对不上的中文简介内容。",
        })
        self.assertEqual(bad_title["count"], 0)
        bad_year = self._collect(meta, {
            "title": "测试作品", "release_date": "2020-07-01",
            "overview": "年份差超过一年的中文简介。",
        })
        self.assertEqual(bad_year["count"], 0)

    def test_movie_fallback_plot_text_rules(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "plot": ""}])
        for overview in ("English overview only", "", "   "):
            res = self._collect(meta, {
                "title": "测试作品", "release_date": "2026-07-01",
                "overview": overview,
            })
            self.assertEqual(res["count"], 0)

    def test_movie_fallback_errors_and_404(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "plot": ""}])

        def boom(tid):
            raise RuntimeError("TMDB request failed: TimeoutError")

        def not_found(tid):
            raise RuntimeError("TMDB HTTP 404")

        def collect(movie_fn):
            def tv404(tid):
                raise RuntimeError("TMDB HTTP 404")
            return B.collect(meta, "k", detail_fn=tv404,
                             season_fn=lambda tid, sn: {},
                             movie_fn=movie_fn, workers=1)

        res = collect(boom)
        self.assertEqual(res["count"], 0)
        self.assertEqual(len(res["errors"]), 1)
        res = collect(not_found)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["errors"], [])

    def test_movie_provenance_records_type(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        prov = Path(d.name) / "prov.json"
        items = [{"work_path": "动漫/x (2026)", "tmdb": "900", "season": 1,
                  "episode": 1, "tmdb_season": None, "tmdb_type": "movie"}]
        self.assertEqual(B.merge_provenance(prov, items), 1)
        rows = json.loads(prov.read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["tmdb_type"], "movie")
        self.assertIsNone(rows[0]["tmdb_season"])
        self.assertEqual(B.merge_provenance(prov, items), 0)


class PlotTextRulesTest(unittest.TestCase):
    def test_acceptable_plot_rules(self):
        self.assertTrue(B.acceptable_plot("七神之力引来了神域至高者的忌惮。"))
        self.assertFalse(B.acceptable_plot("   "))
        self.assertFalse(B.acceptable_plot("abc"))
        self.assertFalse(B.acceptable_plot("日文のあらすじです"))
        self.assertFalse(B.acceptable_plot("暂无简介，请添加内容帮助我们完善数据库"))


if __name__ == "__main__":
    unittest.main()
