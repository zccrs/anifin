import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_ratings_tmdb as B  # noqa: E402

REL = "动漫/2026年-夏季番/测试作品 (2026)"
NFO_BODY = "<episodedetails>\n  <plot>第一集简介</plot>\n</episodedetails>\n"


class EpisodeRatingsRulesTest(unittest.TestCase):
    def test_format_rating_matches_catalog_style(self):
        self.assertEqual(B.format_rating(8.0), "8")
        self.assertEqual(B.format_rating(8.39), "8.4")
        self.assertEqual(B.format_rating(6.74), "6.7")
        self.assertEqual(B.format_rating(10), "10")

    def test_parse_ratings_skips_bad_episode_numbers(self):
        payload = {"episodes": [
            {"episode_number": 2, "air_date": "2026-07-11", "vote_average": 7.25, "vote_count": 9},
            {"episode_number": "x", "vote_average": 8.0, "vote_count": 3},
            {"episode_number": 1, "air_date": "2026-07-04", "vote_average": None, "vote_count": None},
        ]}
        got = B.parse_ratings(payload)
        self.assertEqual([g[0] for g in got], [1, 2])
        self.assertEqual(got[0][2], (0.0, 0))
        self.assertEqual(got[1][2], (7.25, 9))


class TmdbEpisodeRatingsTest(unittest.TestCase):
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

    def _collect(self, meta, detail, seasons, min_votes=B.DEFAULT_MIN_VOTES):
        return B.collect(
            meta, "k", detail_fn=lambda tid: detail,
            season_fn=lambda tid, sn: seasons[sn], workers=1, min_votes=min_votes)

    def test_matches_correct_tmdb_season_by_air_dates(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "rating": ""},
            {"ep": 2, "aired": "2026-07-11", "rating": ""},
        ])
        detail = {"seasons": [
            {"season_number": 1, "air_date": "2021-01-10", "episode_count": 23},
            {"season_number": 3, "air_date": "2026-07-03", "episode_count": 2},
        ]}
        seasons = {
            1: {"episodes": [
                {"episode_number": 1, "air_date": "2021-01-10",
                 "vote_average": 5.0, "vote_count": 80}]},
            3: {"episodes": [
                {"episode_number": 1, "air_date": "2026-07-04",
                 "vote_average": 7.96, "vote_count": 21},
                {"episode_number": 2, "air_date": "2026-07-11",
                 "vote_average": 8.0, "vote_count": 12}]},
        }
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 2)
        self.assertEqual([it["tmdb_season"] for it in res["items"]], [3, 3])
        self.assertEqual([it["rating"] for it in res["items"]], ["8", "8"])
        self.assertEqual([it["votes"] for it in res["items"]], [21, 12])
        self.assertTrue(res["items"][0]["nfo"].endswith("Test - S01E01.nfo"))

    def test_votes_threshold_and_invalid_scores_skipped(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "rating": ""},
            {"ep": 2, "aired": "2026-07-11", "rating": ""},
            {"ep": 3, "aired": "2026-07-18", "rating": ""},
            {"ep": 4, "aired": "2026-07-25", "rating": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-03", "episode_count": 4}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "vote_average": 7.5, "vote_count": 4},
            {"episode_number": 2, "air_date": "2026-07-11", "vote_average": 7.5, "vote_count": 5},
            {"episode_number": 3, "air_date": "2026-07-18", "vote_average": 0.0, "vote_count": 30},
            {"episode_number": 4, "air_date": "2026-07-25", "vote_average": 11.0, "vote_count": 30},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([(it["episode"], it["rating"]) for it in res["items"]], [(2, "7.5")])

    def test_same_date_batch_maps_by_episode_number(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-10-20", "rating": ""},
            {"ep": 2, "aired": "2026-10-20", "rating": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-10-20", "episode_count": 2}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-10-20", "vote_average": 6.0, "vote_count": 10},
            {"episode_number": 2, "air_date": "2026-10-20", "vote_average": 9.0, "vote_count": 10},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([it["rating"] for it in res["items"]], ["6", "9"])

    def test_missing_aired_episode_falls_back_to_episode_number(self):
        meta, _ = self._build([
            {"ep": 1, "aired": "2026-07-04", "rating": "9"},
            {"ep": 2, "aired": "", "rating": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2026-07-03", "episode_count": 2}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2026-07-04", "vote_average": 7.0, "vote_count": 10},
            {"episode_number": 2, "air_date": "2026-07-11", "vote_average": 8.2, "vote_count": 10},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual([(it["episode"], it["rating"]) for it in res["items"]], [(2, "8.2")])

    def test_votes_follow_date_matched_tmdb_episode_not_number(self):
        # catalog 是拆分季（12 集），TMDB 是合并整季（24 集）：靠播出日期对上，
        # votes 必须取匹配到的 TMDB 集（第 13 集），不能按集号取第 1 集。
        meta, _ = self._build([
            {"ep": 1, "aired": "2025-07-04", "rating": ""},
            {"ep": 2, "aired": "2025-07-11", "rating": ""},
        ])
        detail = {"seasons": [{"season_number": 1, "air_date": "2024-10-04", "episode_count": 24}]}
        episodes = [{"episode_number": i, "air_date": "2024-10-04",
                     "vote_average": 6.0, "vote_count": 99} for i in range(1, 13)]
        episodes += [
            {"episode_number": 13, "air_date": "2025-07-04",
             "vote_average": 7.9, "vote_count": 28},
            {"episode_number": 14, "air_date": "2025-07-11",
             "vote_average": 8.3, "vote_count": 29},
        ]
        res = self._collect(meta, detail, {1: {"episodes": episodes}})
        self.assertEqual([(it["episode"], it["rating"], it["votes"]) for it in res["items"]],
                         [(1, "7.9", 28), (2, "8.3", 29)])

    def test_skips_season_without_air_date_evidence(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "rating": ""}])
        detail = {"seasons": [{"season_number": 1, "air_date": "2020-01-01", "episode_count": 1}]}
        seasons = {1: {"episodes": [
            {"episode_number": 1, "air_date": "2020-01-01", "vote_average": 7.0, "vote_count": 99},
        ]}}
        res = self._collect(meta, detail, seasons)
        self.assertEqual(res["count"], 0)

    def test_apply_writes_only_empty_rating_nfo_and_provenance(self):
        meta, catalog = self._build([
            {"ep": 1, "aired": "2026-07-04", "rating": "6"},
            {"ep": 2, "aired": "2026-07-11", "rating": ""},
        ])
        items = [
            {"work": "测试作品", "work_path": REL, "tmdb": "900", "tmdb_season": 1,
             "season": 1, "episode": 1, "rating": "9", "votes": 50},
            {"work": "测试作品", "work_path": REL, "tmdb": "900", "tmdb_season": 1,
             "season": 1, "episode": 2, "rating": "7.7", "votes": 12},
        ]
        stats = B.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 1)
        self.assertEqual(stats["nfo_written"], 1)
        saved = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["rating"], "6")
        self.assertEqual(eps[1]["rating"], "7.7")
        nfo2 = (meta / REL / "Season 01" / "Test - S01E02.nfo").read_text(encoding="utf-8")
        self.assertIn("<rating>7.7</rating>", nfo2)
        self.assertEqual(nfo2.count("<rating>"), 1)
        prov = meta / "provenance" / "tmdb_episode_ratings.json"
        self.assertEqual(B.merge_provenance(prov, items), 2)
        self.assertEqual(B.merge_provenance(prov, items), 0)
        rows = json.loads(prov.read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["tmdb"], 900)
        self.assertEqual(rows[0]["source"], "tmdb")

    def test_existing_nfo_rating_not_overwritten(self):
        meta, catalog = self._build(
            [{"ep": 1, "aired": "2026-07-04", "rating": ""}],
            nfo_body=NFO_BODY + "<rating>9.9</rating>\n")
        items = [{"work": "测试作品", "work_path": REL, "tmdb": "900", "tmdb_season": 1,
                  "season": 1, "episode": 1, "rating": "7.1", "votes": 20}]
        stats = B.apply_all(meta, items, catalog)
        self.assertEqual(stats["updated_fields"], 1)
        self.assertEqual(stats["nfo_written"], 0)
        self.assertEqual(stats["nfo_skipped"].get("nfo_has_rating"), 1)
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<rating>9.9</rating>", nfo)

    def test_nfo_rating_inserted_before_episodedetails_close(self):
        meta, _ = self._build(
            [{"ep": 1, "aired": "2026-07-04", "rating": ""}],
            nfo_body="<episodedetails>\n  <title>无 plot</title>\n</episodedetails>\n")
        nfo = meta / REL / "Season 01" / "Test - S01E01.nfo"
        changed, reason = B.set_nfo_rating(nfo, "7.3")
        self.assertTrue(changed, reason)
        text = nfo.read_text(encoding="utf-8")
        self.assertIn("  <rating>7.3</rating>\n</episodedetails>", text)

    def test_detail_404_ignored_other_errors_reported(self):
        meta, _ = self._build([{"ep": 1, "aired": "2026-07-04", "rating": ""}])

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


if __name__ == "__main__":
    unittest.main()
