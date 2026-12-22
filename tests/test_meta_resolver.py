import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import meta_resolver as MR


def fribb_row(tmdb_id, *, season=None, offsets=None, type_="TV", **ids):
    row = {"type": type_, "themoviedb_id": tmdb_id}
    for key in ("anidb_id", "anilist_id", "mal_id", "tvdb_id"):
        if key in ids:
            row[key] = ids[key]
    if season is not None:
        row["season"] = season
    if offsets is not None:
        row["episode_offset"] = offsets
    return row


class MetaResolverTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.fribb = self.base / "fribb_map.json"
        self.bangumi = self.base / "bangumi"
        self.bangumi.mkdir()
        self._write_fribb([])

    def tearDown(self):
        self._tmp.cleanup()

    # -- fixture helpers ---------------------------------------------------
    def _write_fribb(self, tv_rows=None, movie_rows=None):
        data = {
            "meta": {"schema": "fribb_map.v1"},
            "tv": {},
            "movie": {},
        }
        for tid, rows in (tv_rows or {}).items():
            data["tv"][str(tid)] = rows
        for tid, rows in (movie_rows or {}).items():
            data["movie"][str(tid)] = rows
        self.fribb.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def _write_subject(self, bangumi_id, *, targets, rules=None, overrides=None,
                       episodes=None, method="codex", anidb_id=None):
        doc = {
            "schemaVersion": 1,
            "bangumiId": bangumi_id,
            "locked": False,
            "targets": targets,
            "rules": rules or [],
            "overrides": overrides or [],
            "episodes": episodes or [],
            "provenance": {"method": method, "source": "test", "evidence": "test",
                           "verifiedAt": None},
        }
        if anidb_id is not None:
            doc["anidbId"] = anidb_id
        path = self.bangumi / f"{bangumi_id}.json"
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def _resolver(self, *, fribb=True, bangumi=True):
        return MR.MetaResolver(
            fribb_path=self.fribb if fribb else self.base / "missing_fribb.json",
            bangumi_path=self.bangumi if bangumi else self.base / "missing_bangumi",
        )

    # -- unique match ------------------------------------------------------
    def test_tmdb_unique_match_from_both_sources(self):
        self._write_fribb({100: [fribb_row(
            100, season={"tmdb": 1, "tvdb": 1},
            anidb_id=10, anilist_id=20, mal_id=30, tvdb_id=40,
        )]})
        self._write_subject(
            500,
            anidb_id=10,
            targets=[{"type": "tv", "id": 100, "season": 1}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 1, "season": 1, "tmdbId": 100}],
            episodes=[{"id": 9005, "sort": 5, "type": 0}],
        )
        r = self._resolver().resolve(100, 1, 5)
        self.assertEqual(r["status"], "ok")
        self.assertTrue(r["ok"])
        self.assertFalse(r["ambiguous"])
        self.assertEqual(r["reason"], "sources_agree")
        self.assertEqual(r["ids"], {
            "tmdb": 100, "bangumi": 500, "anidb": 10,
            "anilist": 20, "mal": 30, "tvdb": 40,
        })
        self.assertEqual(r["season"], {"tmdb": 1, "tvdb": 1})
        self.assertEqual(r["episode_offset"], 0)
        self.assertEqual(r["episode_offsets"], {"tmdb": 0, "tvdb": 0})
        self.assertEqual(r["source_episode"], 5)
        self.assertEqual(r["bangumi_subject"], 500)
        self.assertEqual(r["bangumi_episode"], {"id": 9005, "sort": 5})
        self.assertEqual(r["sources"]["fribb"]["status"], "ok")
        self.assertEqual(r["sources"]["bangumi_tmdb"]["status"], "ok")
        self.assertEqual(len(r["candidates"]), 2)

    def test_tmdb_unique_match_fribb_only(self):
        self._write_fribb({101: [fribb_row(
            101, season={"tmdb": 1, "tvdb": 2},
            anidb_id=11, anilist_id=21, mal_id=31, tvdb_id=41,
        )]})
        r = self._resolver(bangumi=False).resolve(101, 1, 3)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["reason"], "unique_match")
        self.assertEqual(r["ids"]["tvdb"], 41)
        self.assertEqual(r["ids"]["anidb"], 11)
        self.assertEqual(r["season"], {"tmdb": 1, "tvdb": 2})
        self.assertEqual(r["episode_offset"], 0)
        self.assertEqual(r["source_episode"], 3)
        self.assertIsNone(r["bangumi_subject"])
        self.assertEqual(r["sources"]["bangumi_tmdb"]["status"], "unavailable")

    def test_tmdb_unique_movie_match(self):
        self._write_fribb(
            [],
            movie_rows={102: [fribb_row(
                102, type_="MOVIE", anidb_id=12, anilist_id=22,
                mal_id=32, tvdb_id=42,
            )]},
        )
        r = self._resolver(bangumi=False).resolve(102, media="movie")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["ids"]["tmdb"], 102)
        self.assertEqual(r["ids"]["anidb"], 12)
        self.assertIsNone(r["season"])
        self.assertIsNone(r["episode_offset"])

    # -- season offset / season suggestion ---------------------------------
    def test_season_mapping_suggestion_and_mismatch(self):
        self._write_fribb({200: [fribb_row(
            200, season={"tmdb": 2, "tvdb": 3}, anidb_id=13, tvdb_id=43,
        )]})
        r = self._resolver(bangumi=False).resolve(200, 2)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["season"], {"tmdb": 2, "tvdb": 3})
        self.assertEqual(r["episode_offset"], 0)
        self.assertIsNone(r["source_episode"])

        mismatch = self._resolver(bangumi=False).resolve(200, 1)
        self.assertEqual(mismatch["status"], "unmapped")
        self.assertEqual(mismatch["reason"], "season_mismatch")
        self.assertEqual(mismatch["candidates"], [])

    def test_bangumi_only_season_suggestion(self):
        self._write_subject(
            601,
            anidb_id=14,
            targets=[{"type": "tv", "id": 201, "season": 4}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 13, "season": 4, "tmdbId": 201}],
        )
        r = self._resolver(fribb=False).resolve(201, 4)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["season"], {"tmdb": 4})
        self.assertEqual(r["episode_offset"], 12)
        self.assertEqual(r["ids"], {"tmdb": 201, "bangumi": 601, "anidb": 14})

    # -- episode offset ----------------------------------------------------
    def test_episode_offset_both_sources_agree(self):
        self._write_fribb({300: [fribb_row(
            300, season={"tmdb": 2, "tvdb": 2},
            offsets={"tmdb": 12, "tvdb": 12}, anidb_id=15, tvdb_id=45,
        )]})
        self._write_subject(
            700,
            anidb_id=15,
            targets=[{"type": "tv", "id": 300, "season": 2,
                      "episode": 13, "episodeEnd": 24}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 13, "season": 2, "tmdbId": 300}],
            episodes=[{"id": 7100, "sort": 1, "type": 0}],
        )
        r = self._resolver().resolve(300, 2, 13)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["episode_offset"], 12)
        self.assertEqual(r["episode_offsets"], {"tmdb": 12, "tvdb": 12})
        self.assertEqual(r["source_episode"], 1)
        self.assertEqual(r["bangumi_episode"], {"id": 7100, "sort": 1})

    def test_episode_offset_translation_fribb_only(self):
        self._write_fribb({301: [fribb_row(
            301, season={"tmdb": 2, "tvdb": 2},
            offsets={"tmdb": 12, "tvdb": 12}, anidb_id=16, tvdb_id=46,
        )]})
        resolver = self._resolver(bangumi=False)
        r = resolver.resolve(301, 2, 14)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["episode_offset"], 12)
        self.assertEqual(r["source_episode"], 2)
        # Episode before the offset has no positive source numbering.
        early = resolver.resolve(301, 2, 5)
        self.assertEqual(early["status"], "ok")
        self.assertEqual(early["episode_offset"], 12)
        self.assertIsNone(early["source_episode"])

    def test_episode_offset_bangumi_only(self):
        self._write_subject(
            701,
            anidb_id=17,
            targets=[{"type": "tv", "id": 302, "season": 2}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 13, "season": 2, "tmdbId": 302}],
            episodes=[{"id": 7200, "sort": 1, "type": 0},
                      {"id": 7201, "sort": 2, "type": 0}],
        )
        r = self._resolver(fribb=False).resolve(302, 2, 14)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["ids"], {"tmdb": 302, "bangumi": 701, "anidb": 17})
        self.assertEqual(r["episode_offset"], 12)
        self.assertEqual(r["source_episode"], 2)
        self.assertEqual(r["bangumi_episode"], {"id": 7201, "sort": 2})
        self.assertNotIn("tvdb", r["episode_offsets"])

    # -- ambiguity / low confidence rejection ------------------------------
    def test_fribb_multiple_candidates_is_ambiguous(self):
        self._write_fribb({400: [
            fribb_row(400, season={"tmdb": 1, "tvdb": 1}, anidb_id=21, tvdb_id=51),
            fribb_row(400, season={"tmdb": 1, "tvdb": 1}, anidb_id=22, tvdb_id=52),
        ]})
        r = self._resolver(bangumi=False).resolve(400, 1, 4)
        self.assertEqual(r["status"], "ambiguous")
        self.assertTrue(r["ambiguous"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "multiple_fribb_candidates")
        self.assertEqual(r["ids"], {})
        self.assertIsNone(r["season"])
        self.assertIsNone(r["episode_offset"])
        self.assertIsNone(r["source_episode"])
        self.assertEqual(len(r["candidates"]), 2)
        self.assertEqual(r["sources"]["fribb"]["status"], "ambiguous")

    def test_bangumi_multiple_subjects_is_ambiguous(self):
        for bid, anidb in ((800, 31), (801, 32)):
            self._write_subject(
                bid,
                anidb_id=anidb,
                targets=[{"type": "tv", "id": 500, "season": 1}],
                rules=[{"bangumiType": 0, "start": 1, "end": 12,
                        "episodeStart": 1, "season": 1, "tmdbId": 500}],
            )
        resolver = self._resolver(fribb=False)
        r = resolver.resolve(500, 1, 5)
        self.assertEqual(r["status"], "ambiguous")
        self.assertEqual(r["reason"], "multiple_bangumi_candidates")
        self.assertEqual(r["ids"], {})
        self.assertEqual(len(r["candidates"]), 2)
        season_only = resolver.resolve(500, 1)
        self.assertEqual(season_only["status"], "ambiguous")

    def test_cross_source_offset_conflict_is_ambiguous(self):
        self._write_fribb({600: [fribb_row(
            600, season={"tmdb": 1, "tvdb": 1},
            offsets={"tmdb": 12, "tvdb": 12}, anidb_id=41, tvdb_id=61,
        )]})
        self._write_subject(
            900,
            anidb_id=41,
            targets=[{"type": "tv", "id": 600, "season": 1}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 12, "season": 1, "tmdbId": 600}],
        )
        r = self._resolver().resolve(600, 1, 12)
        self.assertEqual(r["status"], "ambiguous")
        self.assertEqual(r["reason"], "offset_conflict")
        self.assertEqual(r["ids"], {})
        self.assertIsNone(r["episode_offset"])
        self.assertEqual(r["sources"]["fribb"]["status"], "ok")
        self.assertEqual(r["sources"]["bangumi_tmdb"]["status"], "ok")

    def test_cross_source_id_conflict_is_ambiguous(self):
        self._write_fribb({601: [fribb_row(
            601, season={"tmdb": 1, "tvdb": 1}, anidb_id=42, tvdb_id=62,
        )]})
        self._write_subject(
            901,
            anidb_id=43,
            targets=[{"type": "tv", "id": 601, "season": 1}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 1, "season": 1, "tmdbId": 601}],
        )
        r = self._resolver().resolve(601, 1, 2)
        self.assertEqual(r["status"], "ambiguous")
        self.assertEqual(r["reason"], "id_conflict:anidb")

    def test_low_confidence_fribb_seasonless_fallback(self):
        self._write_fribb({700: [fribb_row(
            700, anidb_id=51, tvdb_id=71,
        )]})
        r = self._resolver(bangumi=False).resolve(700, 1, 2)
        self.assertEqual(r["status"], "low_confidence")
        self.assertFalse(r["ok"])
        self.assertEqual(r["ids"], {})
        self.assertIsNone(r["season"])
        self.assertIsNone(r["episode_offset"])
        self.assertEqual(len(r["candidates"]), 1)
        self.assertEqual(r["candidates"][0]["confidence"], "low")

    def test_low_confidence_bangumi_season_only(self):
        self._write_subject(
            1001,
            anidb_id=52,
            targets=[{"type": "tv", "id": 800, "season": 1}],
        )
        resolver = self._resolver(fribb=False)
        r = resolver.resolve(800, 1, 3)
        self.assertEqual(r["status"], "low_confidence")
        self.assertFalse(r["ok"])
        self.assertEqual(r["ids"], {})
        self.assertIsNone(r["season"])
        self.assertEqual(r["candidates"][0]["confidence"], "low")
        season_only = resolver.resolve(800, 1)
        self.assertEqual(season_only["status"], "low_confidence")

    def test_bangumi_rule_outside_episode_is_unmapped(self):
        self._write_subject(
            1002,
            anidb_id=53,
            targets=[{"type": "tv", "id": 801, "season": 1}],
            rules=[{"bangumiType": 0, "start": 1, "end": 12,
                    "episodeStart": 1, "season": 1, "tmdbId": 801}],
        )
        r = self._resolver(fribb=False).resolve(801, 1, 99)
        self.assertEqual(r["status"], "unmapped")
        self.assertEqual(r["reason"], "no_matching_subject")

    def test_override_wins_and_exclusion_blocks_rule(self):
        # Override maps a specific Bangumi episode to S01E07 without any rule.
        self._write_subject(
            1100,
            anidb_id=61,
            targets=[{"type": "tv", "id": 900, "season": 1}],
            episodes=[{"id": 8501, "sort": 1, "type": 0},
                      {"id": 8502, "sort": 2, "type": 0}],
            overrides=[{"bangumiEpisodeId": 8501, "targets": [
                {"type": "tv", "id": 900, "season": 1, "episode": 7},
            ]}],
        )
        r = self._resolver(fribb=False).resolve(900, 1, 7)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["episode_offset"], 6)
        self.assertEqual(r["source_episode"], 1)
        self.assertEqual(r["bangumi_episode"], {"id": 8501, "sort": 1})

        # Rule maps e1..e3, but episode sort=2 has an empty override (excluded).
        self._write_subject(
            1101,
            anidb_id=62,
            targets=[{"type": "tv", "id": 901, "season": 1}],
            rules=[{"bangumiType": 0, "start": 1, "end": 3,
                    "episodeStart": 1, "season": 1, "tmdbId": 901}],
            episodes=[{"id": 8601, "sort": 1, "type": 0},
                      {"id": 8602, "sort": 2, "type": 0},
                      {"id": 8603, "sort": 3, "type": 0}],
            overrides=[{"bangumiEpisodeId": 8602, "targets": []}],
        )
        resolver = self._resolver(fribb=False)
        self.assertEqual(resolver.resolve(901, 1, 2)["status"], "unmapped")
        r1 = resolver.resolve(901, 1, 1)
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r1["bangumi_episode"], {"id": 8601, "sort": 1})

    # -- no mapping / invalid ---------------------------------------------
    def test_no_mapping(self):
        r = self._resolver().resolve(9999, 1, 1)
        self.assertEqual(r["status"], "unmapped")
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "no_fribb_row")
        self.assertEqual(r["candidates"], [])
        self.assertEqual(r["ids"], {})
        self.assertIsNone(r["season"])
        self.assertIsNone(r["episode_offset"])
        self.assertEqual(r["sources"]["fribb"]["status"], "unmapped")
        self.assertEqual(r["sources"]["bangumi_tmdb"]["status"], "unmapped")

    def test_no_sources_and_invalid_queries(self):
        r = self._resolver(fribb=False, bangumi=False).resolve(123, 1, 1)
        self.assertEqual(r["status"], "unmapped")
        self.assertEqual(r["sources"]["fribb"]["status"], "unavailable")
        self.assertEqual(r["sources"]["bangumi_tmdb"]["status"], "unavailable")

        bad_id = self._resolver().resolve(0, 1, 1)
        self.assertEqual(bad_id["status"], "unmapped")
        self.assertEqual(bad_id["reason"], "invalid_tmdb_id")
        bad_season = self._resolver().resolve(100, -1, 1)
        self.assertEqual(bad_season["reason"], "invalid_season")
        bad_episode = self._resolver().resolve(100, 1, 0)
        self.assertEqual(bad_episode["reason"], "invalid_episode")
        bad_media = self._resolver().resolve(100, 1, 1, media="anime")
        self.assertEqual(bad_media["reason"], "invalid_media")

    # -- real repository fribb map compatibility ---------------------------
    def test_repo_fribb_map_is_supported(self):
        resolver = MR.MetaResolver(
            fribb_path=ROOT / "builtin_meta" / "fribb_map.json",
            bangumi_path=ROOT / "__no_bangumi_tmdb__",
        )
        r = resolver.resolve(151, 1, 1)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["ids"]["tmdb"], 151)
        self.assertEqual(r["ids"]["anidb"], 2107)
        self.assertEqual(r["ids"]["tvdb"], 251801)
        self.assertEqual(r["season"], {"tmdb": 1, "tvdb": 1})

        # Several Fribb rows map TMDB 889's season 0 (movie/OVA/ONA): reject.
        amb = resolver.resolve(889, 0, 1)
        self.assertEqual(amb["status"], "ambiguous")
        self.assertGreaterEqual(len(amb["candidates"]), 2)

    # -- compact single-file index (builtin_meta/bangumi_tmdb.json) ---------
    def test_compact_single_file_index_is_supported(self):
        compact = self.base / "bangumi_tmdb.json"
        compact.write_text(json.dumps({
            "100": {"bangumiId": "100",
                    "targets": [{"type": "tv", "id": 100, "season": 1}],
                    "rules": [{"bangumiType": 0, "start": 1, "end": 12,
                               "episodeStart": 1, "season": 1, "tmdbId": 100}]}
        }, ensure_ascii=False), encoding="utf-8")
        resolver = MR.MetaResolver(fribb_path=self.base / "missing_fribb.json",
                                   bangumi_path=compact)
        r = resolver.resolve(100)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(str(r["bangumi_subject"]), "100")

    def test_default_bangumi_path_prefers_compact_file(self):
        root = self.base / "builtin"
        root.mkdir()
        (root / "bangumi_tmdb.json").write_text("{}", encoding="utf-8")
        with patch.object(MR, "_builtin_roots", return_value=[root]), \
             patch.object(MR, "ROOT", self.base), \
             patch.dict("os.environ", {"ANIFIN_BANGUMI_TMDB_DIR": "",
                                      "ANIFIN_BANGUMI_TMDB_PATH": "",
                                      "BANGUMI_TMDB_DIR": ""}):
            self.assertEqual(MR.default_bangumi_path(), root / "bangumi_tmdb.json")


if __name__ == "__main__":
    unittest.main()
