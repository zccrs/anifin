import gzip
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import import_fribb as F


def tv_record(**overrides):
    rec = {
        "type": "TV",
        "anidb_id": 1,
        "anilist_id": 290,
        "mal_id": 290,
        "tvdb_id": 72025,
        "themoviedb_id": {"tv": 26209},
        "season": {"tvdb": 1, "tmdb": 1},
    }
    rec.update(overrides)
    return rec


class ImportFribbTest(unittest.TestCase):
    def test_normalizers(self):
        self.assertEqual(F.as_id(5), 5)
        self.assertEqual(F.as_id(" 7 "), 7)
        self.assertIsNone(F.as_id(0))
        self.assertIsNone(F.as_id("abc"))
        self.assertIsNone(F.as_id(True))
        self.assertIsNone(F.as_id(None))

        self.assertEqual(F.as_season(0), 0)
        self.assertEqual(F.as_season("2"), 2)
        self.assertIsNone(F.as_season(-1))

        self.assertIsNone(F.as_offset(0))
        self.assertEqual(F.as_offset(-3), -3)
        self.assertEqual(F.as_offset("12"), 12)

    def test_project_entry_keeps_only_useful_fields(self):
        rec = tv_record(
            themoviedb_id={"tv": "26209"},
            mal_id="290",
            season={"tvdb": 1, "tmdb": 1},
            episode_offset={"tvdb": 2, "tmdb": 2},
            imdb_id=["tt0286390"],
            kitsu_id=265,
        )
        row = F.project_entry(rec, 26209)
        self.assertEqual(row, {
            "type": "TV",
            "anidb_id": 1,
            "anilist_id": 290,
            "mal_id": 290,
            "tvdb_id": 72025,
            "themoviedb_id": 26209,
            "season": {"tvdb": 1, "tmdb": 1},
            "episode_offset": {"tvdb": 2, "tmdb": 2},
        })
        self.assertNotIn("imdb_id", row)
        self.assertNotIn("kitsu_id", row)

    def test_project_entry_drops_bad_ids_and_zero_offsets(self):
        rec = tv_record(
            themoviedb_id={"tv": 5},
            mal_id=0,
            anilist_id="not-an-id",
            season={"tvdb": "1", "tmdb": 0},
            episode_offset={"tvdb": 0, "tmdb": 0},
        )
        row = F.project_entry(rec, 5)
        self.assertNotIn("mal_id", row)
        self.assertNotIn("anilist_id", row)
        self.assertNotIn("episode_offset", row)
        # season 0 means specials and must be preserved
        self.assertEqual(row["season"], {"tvdb": 1, "tmdb": 0})

    def test_tmdb_targets(self):
        self.assertEqual(F.tmdb_targets({"themoviedb_id": {"tv": 26209}}), [("tv", 26209)])
        self.assertEqual(
            F.tmdb_targets({"themoviedb_id": {"movie": [128, "129", 0, 128]}}),
            [("movie", 128), ("movie", 129)],
        )
        self.assertEqual(F.tmdb_targets({"themoviedb_id": {"movie": 128}}), [("movie", 128)])
        self.assertEqual(F.tmdb_targets({"themoviedb_id": {"tv": "12"}}), [("tv", 12)])
        self.assertEqual(F.tmdb_targets({}), [])
        self.assertEqual(F.tmdb_targets({"anidb_id": 1}), [])

    def test_build_index_separates_tv_and_movie_and_reports_meta(self):
        records = [
            tv_record(themoviedb_id={"tv": 500}),
            tv_record(anidb_id=11, mal_id=101, themoviedb_id={"tv": 500},
                      season={"tvdb": 0, "tmdb": 0},
                      episode_offset={"tvdb": 1, "tmdb": 1}),
            {"type": "MOVIE", "anidb_id": 12, "themoviedb_id": {"movie": [500, 501]}},
            {"type": "OVA", "anidb_id": 13},  # no TMDB id -> skipped
            tv_record(anidb_id=14, themoviedb_id={"tv": "501"}, season=None),
            "not-a-record",  # malformed -> skipped
        ]
        idx = F.build(records, {"source": "fixture"})
        self.assertEqual(idx["meta"]["schema"], F.SCHEMA)
        self.assertEqual(idx["meta"]["source"], "fixture")
        self.assertEqual(idx["meta"]["upstream_rows"], 6)
        self.assertEqual(idx["meta"]["rows"], 4)
        self.assertEqual(idx["meta"]["stored_rows"], 5)
        self.assertEqual(idx["meta"]["skipped_no_tmdb"], 2)
        self.assertEqual(idx["meta"]["duplicates_removed"], 0)
        self.assertEqual(idx["meta"]["tv_ids"], 2)
        self.assertEqual(idx["meta"]["movie_ids"], 2)

        # TMDB 500 exists in both namespaces; they must not collide.
        self.assertEqual(len(idx["tv"]["500"]), 2)
        self.assertEqual([r["themoviedb_id"] for r in idx["movie"]["500"]], [500])
        self.assertEqual(idx["movie"]["501"][0]["themoviedb_id"], 501)
        self.assertEqual(idx["movie"]["500"][0]["type"], "MOVIE")
        self.assertTrue(all(r["type"] == "TV" for r in idx["tv"]["500"]))
        # rows inside a bucket are sorted by season (specials first)
        self.assertEqual([r["season"]["tmdb"] for r in idx["tv"]["500"]], [0, 1])
        self.assertEqual(idx["tv"]["500"][0]["episode_offset"], {"tvdb": 1, "tmdb": 1})
        self.assertEqual(idx["tv"]["501"][0]["anidb_id"], 14)
        self.assertNotIn("season", idx["tv"]["501"][0])
        self.assertEqual(list(idx["tv"].keys()), ["500", "501"])

    def test_build_dedupes_identical_rows(self):
        records = [tv_record(themoviedb_id={"tv": 600})] * 3
        idx = F.build(records)
        self.assertEqual(len(idx["tv"]["600"]), 1)
        self.assertEqual(idx["meta"]["rows"], 3)
        self.assertEqual(idx["meta"]["stored_rows"], 1)
        self.assertEqual(idx["meta"]["duplicates_removed"], 2)

    def test_match_season_exact_and_split_cour_offsets(self):
        idx = F.build([
            tv_record(anidb_id=1, themoviedb_id={"tv": 700}, season={"tmdb": 1, "tvdb": 1}),
            tv_record(anidb_id=2, themoviedb_id={"tv": 700}, season={"tmdb": 1, "tvdb": 1},
                      episode_offset={"tmdb": 12, "tvdb": 12}),
            tv_record(anidb_id=3, themoviedb_id={"tv": 700}, season={"tmdb": 2, "tvdb": 2},
                      episode_offset={"tmdb": 12, "tvdb": 12}),
        ])
        rows = F.lookup(idx, 700)
        self.assertEqual(len(rows), 3)

        cands = F.season_candidates(rows, 1)
        self.assertEqual([r["anidb_id"] for r in cands], [1, 2])
        # base entry (offset 0) wins over the split-cour entry
        base = F.match_season(rows, 1)
        self.assertEqual(base["anidb_id"], 1)
        self.assertEqual(F.episode_offset(base, "tmdb"), 0)

        # later-season entry carries the offset
        later = F.match_season(rows, 2)
        self.assertEqual(later["anidb_id"], 3)
        self.assertEqual(F.episode_offset(later, "tmdb"), 12)
        self.assertEqual(F.episode_offset(later, "tvdb"), 12)
        self.assertIsNone(F.match_season(rows, 3))
        self.assertEqual(F.match_season(rows, "2")["anidb_id"], 3)
        self.assertEqual(F.season_candidates(rows, None), [])
        self.assertEqual(F.episode_offset(None), 0)

    def test_match_season_fallback_rules(self):
        single_no_season = [{"themoviedb_id": 10, "season": {"tvdb": 1}}]
        self.assertEqual(F.match_season(single_no_season, 3), single_no_season[0])
        self.assertEqual(F.season_candidates(single_no_season, 0), single_no_season)

        single_other_season = [{"themoviedb_id": 11, "season": {"tmdb": 1}}]
        self.assertIsNone(F.match_season(single_other_season, 3))

        two_rows = [{"themoviedb_id": 12}, {"themoviedb_id": 12}]
        self.assertEqual(F.season_candidates(two_rows, 1), [])
        self.assertIsNone(F.match_season(two_rows, 1))

    def test_match_season_is_deterministic_for_duplicates(self):
        specials = [
            {"type": "SPECIAL", "anidb_id": 9, "season": {"tmdb": 0}},
            {"type": "SPECIAL", "anidb_id": 3, "season": {"tmdb": 0}},
        ]
        self.assertEqual(F.match_season(specials, 0)["anidb_id"], 3)
        tv_and_special = [
            {"type": "SPECIAL", "anidb_id": 1, "season": {"tmdb": 0}},
            {"type": "TV", "anidb_id": 2, "season": {"tmdb": 0}},
        ]
        self.assertEqual(F.match_season(tv_and_special, 0)["anidb_id"], 2)
        self.assertEqual(len(F.season_candidates(specials, 0)), 2)

    def test_catalog_stats_matches_seasons_and_offsets(self):
        idx = F.build([
            tv_record(anidb_id=1, themoviedb_id={"tv": 100}, season={"tmdb": 1}),
            tv_record(anidb_id=2, themoviedb_id={"tv": 100}, season={"tmdb": 2},
                      episode_offset={"tmdb": 12}),
            {"type": "MOVIE", "anidb_id": 3, "themoviedb_id": {"movie": [128]}},
            tv_record(anidb_id=4, themoviedb_id={"tv": 200}, season=None),
            tv_record(anidb_id=5, themoviedb_id={"tv": 201}, season={"tmdb": 1}),
            tv_record(anidb_id=6, themoviedb_id={"tv": 201}, season={"tmdb": 1},
                      episode_offset={"tmdb": 12, "tvdb": 12}),
        ])
        catalog = {"works": [
            {"title": "w1", "tmdb": "100", "seasons": [{"season": 1}, {"season": 2}]},
            {"title": "w2", "tmdb": "128", "seasons": [{"season": 1}]},
            {"title": "w3", "tmdb": "200", "seasons": [{"season": 1}]},
            {"title": "w4", "tmdb": "999", "seasons": [{"season": 1}, {"season": 2}]},
            {"title": "w5", "tmdb": "", "seasons": [{"season": 1}]},
            {"title": "w6", "tmdb": "100", "seasons": [{"season": 3}]},
            {"title": "w7", "tmdb": "201", "seasons": [{"season": 1}]},
        ]}
        stats = F.catalog_stats(idx, catalog)
        self.assertEqual(stats["works_total"], 7)
        self.assertEqual(stats["works_with_tmdb"], 6)
        self.assertEqual(stats["tmdb_matched_works"], 5)
        self.assertEqual(stats["tmdb_matched_tv"], 4)
        self.assertEqual(stats["tmdb_matched_movie"], 1)
        self.assertEqual(stats["tmdb_unmatched_works"], 2)
        self.assertEqual(stats["seasons_total"], 9)
        self.assertEqual(stats["seasons_matched_exact_unique"], 2)
        self.assertEqual(stats["seasons_matched_ambiguous"], 1)
        self.assertEqual(stats["seasons_matched_fallback"], 2)
        self.assertEqual(stats["seasons_unmatched"], 4)
        self.assertEqual(stats["seasons_matched_rows_total"], 6)
        self.assertEqual(stats["seasons_with_tmdb_offset"], 2)
        self.assertEqual(stats["seasons_with_tvdb_offset"], 1)
        self.assertEqual(stats["works_with_tmdb_offset"], 2)

    def test_offset_stats_counts_seasons_and_multi_season_offsets(self):
        idx = F.build([
            tv_record(themoviedb_id={"tv": 300}, season={"tmdb": 1, "tvdb": 1},
                      episode_offset={"tmdb": 12, "tvdb": 12}),
            tv_record(themoviedb_id={"tv": 300}, season={"tmdb": 2, "tvdb": 2},
                      episode_offset={"tmdb": 12}),
            tv_record(themoviedb_id={"tv": 300}, season={"tmdb": 0, "tvdb": 0},
                      episode_offset={"tmdb": 1}),
            tv_record(themoviedb_id={"tv": 301}, season=None,
                      episode_offset={"tvdb": 3}),
        ])
        stats = F.offset_stats(idx)
        self.assertEqual(stats["rows_with_tmdb_offset"], 3)
        self.assertEqual(stats["rows_with_tvdb_offset"], 2)
        self.assertEqual(stats["rows_with_any_offset"], 4)
        self.assertEqual(stats["multi_season_offset_rows"], 1)
        self.assertEqual(stats["season_0_tmdb_offset_rows"], 1)
        self.assertEqual(stats["tv_series_with_multi_season_offsets"], 1)
        self.assertEqual(stats["by_tmdb_season"], {"0": 1, "1": 1, "2": 1})
        self.assertEqual(stats["by_tvdb_season"], {"1": 1, "unknown": 1})

    def test_ensure_source_uses_existing_file_without_network(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "anime-list-full.json"
            src.write_text("[]", encoding="utf-8")
            with mock.patch.object(F.urllib.request, "urlopen",
                                   side_effect=AssertionError("network used")):
                self.assertEqual(F.ensure_source(src), src)

    def test_cli_apply_and_report(self):
        records = [
            tv_record(anidb_id=1, themoviedb_id={"tv": 100}, season={"tmdb": 1}),
            tv_record(anidb_id=2, themoviedb_id={"tv": 100}, season={"tmdb": 2},
                      episode_offset={"tmdb": 12}),
            {"type": "MOVIE", "anidb_id": 3, "themoviedb_id": {"movie": [128]}},
            {"type": "OVA", "anidb_id": 4},
        ]
        catalog = {"count": 2, "works": [
            {"title": "w1", "tmdb": "100", "seasons": [{"season": 1}, {"season": 2}]},
            {"title": "w2", "tmdb": "999", "seasons": [{"season": 1}]},
        ]}
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = d / "full.json"
            src.write_text(json.dumps(records), encoding="utf-8")
            cat = d / "catalog.json.gz"
            with gzip.open(cat, "wt", encoding="utf-8") as f:
                json.dump(catalog, f)
            out = d / "fribb_map.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = F.main(["--source", str(src), "--out", str(out),
                             "--catalog", str(cat), "--apply", "--report"])
            self.assertEqual(rc, 0)
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["index"]["rows"], 3)
            self.assertEqual(report["catalog"]["tmdb_matched_works"], 1)
            self.assertEqual(report["catalog"]["seasons_matched_exact_unique"], 2)
            self.assertEqual(report["catalog"]["works_with_tmdb_offset"], 1)
            self.assertEqual(report["offset"]["multi_season_offset_rows"], 1)
            self.assertIn("wrote", stderr.getvalue())

            idx = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(idx["meta"]["schema"], F.SCHEMA)
            self.assertEqual(idx["meta"]["stored_rows"], 3)
            self.assertEqual(len(idx["tv"]["100"]), 2)
            self.assertEqual(idx["movie"]["128"][0]["anidb_id"], 3)

    @unittest.skipUnless(F.DEFAULT_OUT.is_file(), "builtin_meta/fribb_map.json not generated")
    def test_generated_map_shape(self):
        idx = json.loads(F.DEFAULT_OUT.read_text(encoding="utf-8"))
        meta = idx["meta"]
        self.assertEqual(meta["schema"], F.SCHEMA)
        self.assertEqual(meta["tv_ids"], len(idx["tv"]))
        self.assertEqual(meta["movie_ids"], len(idx["movie"]))
        stored = sum(len(v) for v in idx["tv"].values()) + sum(len(v) for v in idx["movie"].values())
        self.assertEqual(meta["stored_rows"], stored)
        self.assertEqual(meta["upstream_rows"], meta["rows"] + meta["skipped_no_tmdb"])

        rows = F.lookup(idx, 26209, "tv")
        base = F.match_season(rows, 1)
        self.assertEqual((base["anidb_id"], base["anilist_id"], base["mal_id"]), (1, 290, 290))
        self.assertEqual(base["season"], {"tvdb": 1, "tmdb": 1})
        self.assertEqual(base["themoviedb_id"], 26209)
        self.assertEqual(F.episode_offset(base, "tmdb"), 0)
        specials = F.season_candidates(rows, 0)
        self.assertTrue(any(F.episode_offset(r, "tmdb") == 2 for r in specials))
        self.assertTrue(all(r["season"]["tmdb"] == 0 for r in specials))

    @unittest.skipUnless(
        F.DEFAULT_OUT.is_file() and F.DEFAULT_CATALOG.is_file(),
        "generated fribb map or catalog missing",
    )
    def test_generated_map_matches_catalog(self):
        idx = json.loads(F.DEFAULT_OUT.read_text(encoding="utf-8"))
        catalog = F.load_catalog(F.DEFAULT_CATALOG)
        stats = F.catalog_stats(idx, catalog)
        self.assertGreater(stats["tmdb_matched_works"], 0)
        self.assertGreater(stats["seasons_matched_exact_unique"], 0)
        self.assertGreater(stats["seasons_with_tmdb_offset"], 0)


if __name__ == "__main__":
    unittest.main()
