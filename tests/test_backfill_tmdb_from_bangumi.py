import gzip
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_tmdb_from_bangumi as B


def _meta(d):
    root = Path(d) / "meta"
    (root / "automation").mkdir(parents=True)
    (root / "动漫" / "甲 (2024)").mkdir(parents=True)
    catalog = {"works": [
        {"id": "w1", "title": "甲 第二季", "year": "2024", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w2", "title": "已有", "year": "2023", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": "999"},
        {"id": "w3", "title": "乙", "year": "2025", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w4", "title": "丙", "year": "2025", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
    ]}
    (root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
    (root / "automation" / "bangumi-state.json").write_text(json.dumps({"subjects": {
        "100": {"work_id": "w1"},
        "101": {"work_id": "w2"},
        "102": {"work_id": "w3"},
        "103": {"work_id": "w4"},
    }}), encoding="utf-8")
    (root / "bangumi_tmdb.json").write_text(json.dumps({
        "100": {"targets": [{"type": "tv", "id": 500, "season": 2},
                            {"type": "tv", "id": 500, "season": 0}]},
        "101": {"targets": [{"type": "tv", "id": 501, "season": 1}]},
        "102": {"targets": [{"type": "tv", "id": 502, "season": 1},
                            {"type": "movie", "id": 503}]},
        "103": {"targets": [{"type": "tv", "id": 504, "season": 1}]},
    }), encoding="utf-8")
    nfo = root / "动漫" / "甲 (2024)" / "tvshow.nfo"
    nfo.write_text('<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>甲</title>\n'
                   '  <rating>6.0</rating>\n  <genre>动画</genre>\n</tv>\n', encoding="utf-8")
    return root


class CollectCandidatesTest(unittest.TestCase):
    def test_collects_only_unique_unmapped_works(self):
        with tempfile.TemporaryDirectory() as d:
            root = _meta(d)
            cat = B.load_catalog(root)
            cands = B.collect_candidates(root, cat)
            by_id = {c["work_id"]: c for c in cands}
            # w1: 同一 (tv,500) 的 season 0/2 去重为唯一映射
            self.assertEqual(by_id["w1"]["tmdb"], "500")
            self.assertEqual(by_id["w1"]["season"], 2)
            # w2 已有 tmdb，跳过；w3 多个不同 target，跳过
            self.assertNotIn("w2", by_id)
            self.assertNotIn("w3", by_id)
            self.assertIn("w4", by_id)


class ValidateCandidateTest(unittest.TestCase):
    def _cand(self, **kw):
        base = {"title": "甲 第二季", "year": "2024", "episodes": 12,
                "kind": "tv", "tmdb": "500", "season": 2}
        base.update(kw)
        return base

    def test_accepts_matching_title_year_episodes(self):
        payload = {"name": "甲", "original_name": "Jia", "first_air_date": "2020-01-01",
                   "seasons": [{"season_number": 2, "air_date": "2024-04-01", "episode_count": 12}]}
        ok, info = B.validate_candidate(self._cand(), payload)
        self.assertTrue(ok)
        self.assertEqual(info["reason"], "ok")

    def test_rejects_title_mismatch(self):
        payload = {"name": "完全无关", "first_air_date": "2020-01-01",
                   "seasons": [{"season_number": 2, "air_date": "2024-04-01", "episode_count": 12}]}
        ok, info = B.validate_candidate(self._cand(), payload)
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "title_mismatch")

    def test_rejects_year_mismatch(self):
        payload = {"name": "甲", "first_air_date": "2020-01-01",
                   "seasons": [{"season_number": 2, "air_date": "2022-04-01", "episode_count": 12}]}
        ok, info = B.validate_candidate(self._cand(), payload)
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "year_mismatch")

    def test_rejects_episode_mismatch(self):
        payload = {"name": "甲", "first_air_date": "2020-01-01",
                   "seasons": [{"season_number": 2, "air_date": "2024-04-01", "episode_count": 13}]}
        ok, info = B.validate_candidate(self._cand(), payload)
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "episode_mismatch")

    def test_rejects_missing_season(self):
        payload = {"name": "甲", "first_air_date": "2024-01-01",
                   "seasons": [{"season_number": 1, "air_date": "2024-01-01", "episode_count": 12}]}
        ok, info = B.validate_candidate(self._cand(), payload)
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "season_missing")

    def test_movie_uses_release_date(self):
        cand = {"title": "甲 剧场版", "year": "2024", "episodes": 1,
                "kind": "movie", "tmdb": "600", "season": None}
        payload = {"title": "甲 剧场版", "release_date": "2024-05-01"}
        ok, _ = B.validate_candidate(cand, payload)
        self.assertTrue(ok)


class ApplyTest(unittest.TestCase):
    def test_apply_updates_catalog_nfo_and_ids(self):
        with tempfile.TemporaryDirectory() as d:
            root = _meta(d)
            catalog = B.load_catalog(root)
            accepted = [{"work_id": "w1", "title": "甲 第二季", "year": "2024",
                         "tmdb": "500", "subject_id": "100"}]
            stats = B.apply(root, accepted, catalog)
            self.assertEqual(stats["catalog_updated"], 1)
            self.assertEqual(stats["nfo_updated"], 1)
            self.assertEqual(stats["tmdb_ids_added"], 1)
            cat2 = B.load_catalog(root)
            w = {x["id"]: x for x in cat2["works"]}
            self.assertEqual(w["w1"]["tmdb"], "500")
            self.assertEqual(w["w2"]["tmdb"], "999")
            ids = json.loads((root / "tmdb_ids.json").read_text(encoding="utf-8"))
            self.assertEqual(ids["w1"]["tmdb"], "500")
            self.assertEqual(ids["w1"]["source"], "bangumi-tmdb")
            nfo = (root / "动漫" / "甲 (2024)" / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>500</tmdbid>", nfo)
            self.assertIn('<uniqueid type="tmdb" default="true">500</uniqueid>', nfo)
            self.assertLess(nfo.index("<tmdbid>"), nfo.index("<genre>"))

    def test_sync_existing_nfo_fills_missing_marker(self):
        with tempfile.TemporaryDirectory() as d:
            root = _meta(d)
            catalog = B.load_catalog(root)
            changed = B.sync_existing_nfo(root, catalog)
            self.assertEqual(changed, ["已有"])
            nfo = (root / "动漫" / "甲 (2024)" / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>999</tmdbid>", nfo)
            self.assertEqual(B.sync_existing_nfo(root, catalog), [])

    def test_apply_skips_work_that_gained_tmdb(self):
        with tempfile.TemporaryDirectory() as d:
            root = _meta(d)
            catalog = B.load_catalog(root)
            for w in catalog["works"]:
                if w["id"] == "w1":
                    w["tmdb"] = "777"
            stats = B.apply(root, [{"work_id": "w1", "title": "甲 第二季", "year": "2024",
                                    "tmdb": "500", "subject_id": "100"}], catalog)
            self.assertEqual(stats["catalog_updated"], 0)


if __name__ == "__main__":
    unittest.main()
