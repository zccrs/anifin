import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_titles_tmdb as B  # noqa: E402

REL = "动漫/2026年-夏季番/测试作品 (2026)"
NFO_BODY = "<episodedetails>\n  <title>第1集</title>\n</episodedetails>\n"


class TitleRulesTest(unittest.TestCase):
    def test_acceptable_title_chinese_only(self):
        for ok in ("天地有雪", "抢亲少年", "骇人的托洛亚与穷知之箱美斯特鲁・艾库西鲁"):
            self.assertTrue(B.acceptable_title(ok), ok)
        for bad in ("", "   ", "第1集", "Episode 2", "EP.3",
                    "第1話", "Stray Dog Strut", "サイゴの犯罪",
                    "真夏の夜", "x" * (B.MAX_TITLE_LEN + 1)):
            self.assertFalse(B.acceptable_title(bad), bad)

    def test_parse_episodes_skips_bad_numbers(self):
        payload = {"episodes": [
            {"episode_number": 2, "air_date": "2026-07-11", "name": "二号"},
            {"episode_number": "x", "name": "bad"},
            {"episode_number": 1, "air_date": None, "name": "一号"},
        ]}
        got = B.parse_episodes(payload)
        self.assertEqual([g[0] for g in got], [1, 2])
        self.assertEqual(got[0][2], "一号")
        self.assertEqual(got[1][1], "2026-07-11")

    def test_map_missing_titles_skip_existing_real_name(self):
        cat = [(1, "2026-07-04", True), (2, "2026-07-11", False)]
        tmdb = [(1, "2026-07-04", "第一集名"), (2, "2026-07-11", "第二集名")]
        self.assertEqual(B.map_missing_titles(cat, tmdb), {1: "第一集名"})

    def test_map_missing_titles_same_date_equal_count(self):
        cat = [(1, "2026-10-20", True), (2, "2026-10-20", True)]
        tmdb = [(1, "2026-10-20", "甲"), (2, "2026-10-20", "乙")]
        self.assertEqual(B.map_missing_titles(cat, tmdb), {1: "甲", 2: "乙"})

    def test_map_missing_titles_ambiguous_date_without_equal_count(self):
        cat = [(1, "2026-10-20", True), (2, "2026-10-27", True), (3, "", True)]
        tmdb = [(1, "2026-10-20", "甲"), (2, "2026-10-20", "乙")]
        self.assertEqual(B.map_missing_titles(cat, tmdb), {})

    def test_map_missing_titles_missing_aired_falls_back_by_number(self):
        cat = [(1, "2026-07-04", True), (2, "", True)]
        tmdb = [(1, "2026-07-04", "一"), (2, "2026-07-11", "二")]
        self.assertEqual(B.map_missing_titles(cat, tmdb), {1: "一", 2: "二"})

    def test_map_missing_titles_same_date_group_when_season_counts_differ(self):
        cat = [(1, "2024-03-19", True), (2, "2024-03-19", True),
               (3, "2024-03-25", True), (4, "2024-04-02", True)]
        tmdb = [(1, "2024-03-19", "首日甲"), (2, "2024-03-19", "首日乙"),
                (3, "2024-03-25", "三月末"), (4, "2024-04-02", "四月初"),
                (5, "2024-04-09", "多出来的一集")]
        self.assertEqual(B.map_missing_titles(cat, tmdb),
                         {1: "首日甲", 2: "首日乙", 3: "三月末", 4: "四月初"})

    def test_map_missing_titles_same_date_group_size_mismatch_skipped(self):
        cat = [(1, "2024-03-19", True), (2, "2024-03-19", True), (3, "2024-03-19", True)]
        tmdb = [(1, "2024-03-19", "甲"), (2, "2024-03-19", "乙"),
                (3, "2024-03-26", "丙"), (4, "2024-04-02", "丁"),
                (5, "2024-04-09", "戊")]
        self.assertEqual(B.map_missing_titles(cat, tmdb), {})

    def test_map_missing_titles_rejects_placeholder_or_non_chinese(self):
        cat = [(1, "2026-07-04", True), (2, "2026-07-11", True)]
        tmdb = [(1, "2026-07-04", "第 1 集"), (2, "2026-07-11", "Stray Dog Strut")]
        self.assertEqual(B.map_missing_titles(cat, tmdb), {})


class TmdbEpisodeTitlesTest(unittest.TestCase):
    def _build(self, episodes, season_no=1, nfo_body=NFO_BODY):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        work = meta / REL
        season_dir = work / ("Season %02d" % season_no)
        season_dir.mkdir(parents=True)
        for ep in episodes:
            name = "Test - S%02dE%02d.nfo" % (season_no, ep["ep"])
            (season_dir / name).write_text(nfo_body, encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": REL, "tmdb": "900",
            "seasons": [{"season": season_no, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    def _collect(self, meta, detail, seasons):
        return B.collect(
            meta, "k", detail_fn=lambda tid: detail,
            season_fn=lambda tid, sn: seasons[sn], workers=1)

    def test_matches_correct_tmdb_season_by_air_dates(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "name": "第1集"},
            {"ep": 2, "aired": "2026-07-11", "name": "第2集"},
        ])
        detail = {"seasons": [
            {"season_number": 1, "air_date": "2021-01-10", "episode_count": 23},
            {"season_number": 3, "air_date": "2026-07-03", "episode_count": 2},
        ]}
        seasons = {
            1: {"episodes": [
                {"episode_number": 1, "air_date": "2021-01-10", "name": "旧季标题"}]},
            3: {"episodes": [
                {"episode_number": 1, "air_date": "2026-07-04", "name": "启程"},
                {"episode_number": 2, "air_date": "2026-07-11", "name": "归途"}]},
        }
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 2)
        self.assertEqual([it["tmdb_season"] for it in res["items"]], [3, 3])
        self.assertEqual([it["name"] for it in res["items"]], ["启程", "归途"])
        self.assertEqual([it["old"] for it in res["items"]], ["第1集", "第2集"])
        self.assertTrue(res["items"][0]["nfo"].endswith("Test - S01E01.nfo"))

    def test_no_date_anchor_skips_season(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "name": "第1集"},
        ])
        detail = {"seasons": [
            {"season_number": 1, "air_date": "2025-01-01", "episode_count": 1}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2025-01-01", "name": "甲"}]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_skips_works_fixed_by_tmdb_season_offset(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "name": "第1集"}])
        prov = meta / "provenance"
        prov.mkdir(parents=True)
        (prov / "tmdb_season_offset_fixes.json").write_text(
            json.dumps([{"path": REL, "tmdb_season": 0, "season": 1}], ensure_ascii=False),
            encoding="utf-8")
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-04", "episode_count": 1}]}
        seasons = {1: {"episodes": [{"episode_number": 1, "air_date": "2026-07-04", "name": "错季标题"}]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["works"], 0)

    def test_404_detail_is_not_error(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "name": "第1集"}])
        res = B.collect(meta, "k", detail_fn=lambda tid: (_ for _ in ()).throw(
            RuntimeError("TMDB HTTP 404")), season_fn=lambda tid, sn: {}, workers=1)
        self.assertEqual(res["count"], 0)
        self.assertEqual(res["errors"], [])

    def test_apply_writes_catalog_and_nfo_and_provenance(self):
        meta, catalog = self._build([
            {"ep": 1, "aired": "2026-07-04", "name": "第1集"},
            {"ep": 2, "aired": "2026-07-11", "name": "真实旧标题"},
        ])
        detail = {"seasons": [
            {"season_number": 1, "air_date": "2026-07-03", "episode_count": 2}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "name": "启程"},
            {"episode_number": 2, "air_date": "2026-07-11", "name": "归途"}]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([it["episode"] for it in res["items"]], [1])
        rows = []
        stats = B.apply_all(meta, res["items"], catalog, rows)
        self.assertEqual(stats, {"written": 1, "nfo_written": 1})
        # 只改占位的那一集；已有真实标题不动
        cat2 = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = cat2["works"][0]["seasons"][0]["episodes"]
        self.assertEqual([e["name"] for e in eps], ["启程", "真实旧标题"])
        nfo1 = max((meta / REL / "Season 01").glob("*E01.nfo")).read_text(encoding="utf-8")
        self.assertIn("<title>启程</title>", nfo1)
        nfo2 = max((meta / REL / "Season 01").glob("*E02.nfo")).read_text(encoding="utf-8")
        self.assertNotIn("归途", nfo2)
        prov = meta / "provenance" / "tmdb_episode_titles.json"
        added = B.merge_provenance(prov, rows)
        self.assertEqual(added, 1)
        again = B.merge_provenance(prov, rows)
        self.assertEqual(again, 0)
        obj = json.loads(prov.read_text(encoding="utf-8"))
        self.assertEqual(obj[0]["source"], "tmdb")
        self.assertEqual(obj[0]["old"], "第1集")
        self.assertEqual(obj[0]["name"], "启程")
        # 幂等：再次 apply 不应再写
        stats2 = B.apply_all(meta, res["items"], cat2, [])
        self.assertEqual(stats2["written"], 0)

    def test_apply_does_not_touch_nfo_with_real_title(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        work = meta / REL / "Season 01"
        work.mkdir(parents=True)
        nfo = work / "Test - S01E01.nfo"
        nfo.write_text("<episodedetails>\n  <title>已有的标题</title>\n</episodedetails>\n",
                       encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": REL, "tmdb": "900",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "aired": "2026-07-04", "name": "第1集"}]}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        items = [{"work": "测试作品", "work_path": REL, "tmdb": "900",
                  "tmdb_season": 1, "season": 1, "episode": 1,
                  "name": "启程", "old": "第1集", "nfo": str(nfo)}]
        stats = B.apply_all(meta, items, catalog, [])
        self.assertEqual(stats, {"written": 1, "nfo_written": 0})
        self.assertIn("已有的标题", nfo.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
