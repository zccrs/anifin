import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_tmdb_from_anilist as A


TV_DETAIL = {
    "name": "甲 第二季", "original_name": "Jia II", "first_air_date": "2020-01-01",
    "seasons": [
        {"season_number": 0, "air_date": "2024-01-01", "episode_count": 12},
        {"season_number": 2, "air_date": "2025-04-01", "episode_count": 12},
    ],
}


def _fixture(d):
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    work_dir = meta / "动漫" / "甲 (2025)"
    work_dir.mkdir(parents=True)
    catalog = {"works": [
        {"id": "w1", "title": "甲 第二季", "year": "2025", "episodes": 12,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": ""},
        {"id": "w2", "title": "已有", "year": "2023", "episodes": 12,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": "999"},
        {"id": "w3", "title": "年份不符", "year": "2024", "episodes": 12,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": ""},
        {"id": "w4", "title": "集数不符", "year": "2025", "episodes": 24,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": ""},
        {"id": "w5", "title": "歧义作品", "year": "2025", "episodes": 12,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": ""},
        {"id": "w6", "title": "无映射", "year": "2024", "episodes": 10,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": ""},
        {"id": "w7", "title": "年份未知", "year": "", "episodes": 12,
         "path": "动漫/甲 (2025)", "library": "动漫", "tmdb": ""},
    ]}
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
    (meta / "tmdb_ids.json").write_text("{}\n", encoding="utf-8")
    (work_dir / "tvshow.nfo").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>甲 第二季</title>\n'
        '  <originaltitle>Jia II</originaltitle>\n  <genre>动画</genre>\n</tv>\n',
        encoding="utf-8")
    mi = Path(d) / "mi"
    (mi / "anime" / "0").mkdir(parents=True)
    idmap = {
        "9001": {"tmdb": 500, "tmdb_type": "tv"},
        "9002": {"tmdb": None, "tmdb_type": "tv"},
        "9003": {"tmdb": 600, "tmdb_type": "tv"},
        "9004": {"tmdb": 700, "tmdb_type": "tv"},
    }
    (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
    entries = [
        {"anilist": "9001", "titles": ["甲 第二季", "Jia II"],
         "year": 2025, "episodes": 12},
        {"anilist": "9002", "titles": ["无映射"], "year": 2024, "episodes": 10},
        {"anilist": "9003", "titles": ["歧义作品"], "year": 2025, "episodes": 12},
        {"anilist": "9004", "titles": ["歧义作品"], "year": 2025, "episodes": 12},
    ]
    return meta, mi, entries, idmap


class MatchKeyTest(unittest.TestCase):
    def test_normalizes_punct_and_space_but_keeps_season(self):
        self.assertEqual(A.match_key("甲 第二季！"), A.match_key("甲第二季"))
        self.assertNotEqual(A.match_key("甲 第二季"), A.match_key("甲 第一季"))


class CollectTest(unittest.TestCase):
    def test_collects_unique_title_year_episodes_match(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi, entries, idmap = _fixture(d)
            cands = A.collect_candidates(meta, mi, entries=entries, idmap=idmap)
            self.assertEqual([c["work_id"] for c in cands], ["w1"])
            c = cands[0]
            self.assertEqual((c["kind"], c["tmdb"], c["anilist"]), ("tv", "500", "9001"))
            self.assertEqual(c["episodes"], 12)
            self.assertIsNone(c["subject_id"])

    def test_matches_via_nfo_original_title(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi, entries, idmap = _fixture(d)
            entries[0]["titles"] = ["完全另一个中文名", "Jia II"]
            cands = A.collect_candidates(meta, mi, entries=entries, idmap=idmap)
            self.assertEqual([c["work_id"] for c in cands], ["w1"])

    def test_skips_missing_idmap_tmdb_and_ambiguous(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi, entries, idmap = _fixture(d)
            ids = {c["work_id"] for c in A.collect_candidates(
                meta, mi, entries=entries, idmap=idmap)}
            self.assertNotIn("w6", ids)
            self.assertNotIn("w5", ids)
            self.assertNotIn("w7", ids)

    def test_skips_when_already_has_tmdb(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi, entries, idmap = _fixture(d)
            cands = A.collect_candidates(meta, mi, entries=entries, idmap=idmap)
            self.assertNotIn("w2", [c["work_id"] for c in cands])


class SeasonByEpisodesTest(unittest.TestCase):
    PAYLOAD = {"seasons": [
        {"season_number": 0, "episode_count": 12},
        {"season_number": 1, "episode_count": 24},
        {"season_number": 2, "episode_count": 6},
    ]}

    def test_unique_season_by_episode_air_dates(self):
        seasons = {1: {"episodes": [
            {"air_date": "2024-%02d-01" % (i + 1) if i < 12 else "2025-%02d-01" % (i - 11)}
            for i in range(24)]}}
        season, why = A.pick_season_by_episodes(
            self.PAYLOAD, "500", 12, "2025", lambda n: seasons[n])
        self.assertEqual((season, why), (1, "ok"))

    def test_ambiguous_two_seasons_match(self):
        seasons = {
            1: {"episodes": [{"air_date": "2025-01-01"}] * 12},
            2: {"episodes": [{"air_date": "2025-04-01"}] * 12},
        }
        payload = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 12},
        ]}
        season, why = A.pick_season_by_episodes(
            payload, "500", 12, "2025", lambda n: seasons[n])
        self.assertEqual((season, why), (None, "season_ambiguous"))

    def test_no_match(self):
        seasons = {1: {"episodes": [{"air_date": "2024-01-01"}] * 24}}
        season, why = A.pick_season_by_episodes(
            self.PAYLOAD, "500", 12, "2025", lambda n: seasons[n])
        self.assertEqual((season, why), (None, "season_none"))

    def test_skips_season_with_fewer_episodes(self):
        called = []
        def fn(n):
            called.append(n)
            return {"episodes": [{"air_date": "2025-01-01"}] * 6}
        season, why = A.pick_season_by_episodes(
            self.PAYLOAD, "500", 12, "2025", fn)
        self.assertEqual((season, why), (None, "season_none"))
        self.assertEqual(called, [1])


class ScanFallbackTest(unittest.TestCase):
    def test_season_none_falls_back_to_episode_dates(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi, entries, idmap = _fixture(d)
            payload = {
                "name": "甲 第二季", "original_name": "Jia II",
                "seasons": [{"season_number": 1, "air_date": "2024-04-01",
                             "episode_count": 24}],
            }
            season_detail = {"episodes": (
                [{"air_date": "2024-05-01"}] * 12 + [{"air_date": "2025-05-01"}] * 12)}
            catalog, cands, accepted, rejected, errors = A.scan(
                meta, mi, "key",
                detail_fn=lambda c: payload,
                alt_fn=lambda c: [],
                season_fn=lambda c, no: season_detail,
                entries=entries, idmap=idmap)
            self.assertEqual((len(errors), len(rejected)), (0, 0))
            self.assertEqual(len(accepted), 1)
            self.assertEqual(accepted[0]["season"], 1)
            self.assertEqual(accepted[0]["season_source"], "episodes")
            stats = A.M.apply(meta, accepted, catalog, source=A.SOURCE)
            self.assertEqual(stats, {"catalog_updated": 1, "nfo_updated": 1,
                                     "tmdb_ids_added": 1})
            ids = json.loads((meta / "tmdb_ids.json").read_text(encoding="utf-8"))
            self.assertEqual(ids["w1"]["source"], "anilist")
            self.assertEqual(ids["w1"]["anilist"], "9001")
            self.assertNotIn("subject_id", ids["w1"])
            cat2 = A.B.load_catalog(meta)
            self.assertEqual(cat2["works"][0]["tmdb"], "500")
            nfo = (meta / "动漫" / "甲 (2025)" / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>500</tmdbid>", nfo)

    def test_strict_season_match_without_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi, entries, idmap = _fixture(d)
            payload = {
                "name": "甲 第二季", "original_name": "Jia II",
                "seasons": [{"season_number": 2, "air_date": "2025-04-01",
                             "episode_count": 12}],
            }
            called = []
            _, _, accepted, rejected, _ = A.scan(
                meta, mi, "key",
                detail_fn=lambda c: payload,
                alt_fn=lambda c: [],
                season_fn=lambda c, no: called.append(no) or {"episodes": []},
                entries=entries, idmap=idmap)
            self.assertEqual(len(accepted), 1)
            self.assertEqual(accepted[0]["season"], 2)
            self.assertIsNone(accepted[0].get("season_source"))
            self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
