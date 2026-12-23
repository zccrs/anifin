import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_tmdb_from_media_index as M


def _fixture(d):
    """meta 根 + media-index 数据目录（id-map.json）。"""
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    (meta / "动漫" / "甲 (2024)").mkdir(parents=True)
    catalog = {"works": [
        {"id": "w1", "title": "甲 第二季", "year": "2024", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w2", "title": "已有", "year": "2023", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": "999"},
        {"id": "w3", "title": "多映射", "year": "2025", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w4", "title": "无编号", "year": "2025", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w5", "title": "无主题", "year": "2025", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
    ]}
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
    (meta / "automation" / "bangumi-state.json").write_text(json.dumps({"subjects": {
        "100": {"work_id": "w1"},
        "101": {"work_id": "w2"},
        "102": {"work_id": "w3"},
        "103": {"work_id": "w4"},
    }}), encoding="utf-8")
    (meta / "tmdb_ids.json").write_text(json.dumps({
        "w2": {"tmdb": "999", "title": "已有", "year": "2023", "source": "bangumi-tmdb"}
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    nfo = meta / "动漫" / "甲 (2024)" / "tvshow.nfo"
    nfo.write_text('<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>甲</title>\n'
                   '  <rating>6.0</rating>\n  <genre>动画</genre>\n</tv>\n', encoding="utf-8")
    mi = Path(d) / "mi"
    mi.mkdir()
    idmap = {
        "9001": {"bangumi": 100, "tmdb": 500, "tmdb_type": "tv", "confidence": "MAPPED"},
        "9002": {"bangumi": 101, "tmdb": 501, "tmdb_type": "tv"},
        "9003": {"bangumi": 102, "tmdb": 502, "tmdb_type": "tv"},
        "9004": {"bangumi": 102, "tmdb": 503, "tmdb_type": "tv"},
        "9005": {"bangumi": 103, "tmdb": None, "tmdb_type": "tv"},
    }
    (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
    return meta, mi


TV_DETAIL = {
    "name": "甲 第二季", "original_name": "Jia II", "first_air_date": "2020-01-01",
    "seasons": [
        {"season_number": 0, "air_date": "2024-01-01", "episode_count": 12},
        {"season_number": 1, "air_date": "2022-04-01", "episode_count": 12},
        {"season_number": 2, "air_date": "2024-04-01", "episode_count": 12},
    ],
}


class CollectCandidatesTest(unittest.TestCase):
    def test_collects_only_unique_unmapped_works(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            cands = M.collect_candidates(meta, mi)
            by_id = {c["work_id"]: c for c in cands}
            self.assertEqual(set(by_id), {"w1"})
            self.assertEqual(by_id["w1"]["tmdb"], "500")
            self.assertEqual(by_id["w1"]["kind"], "tv")
            self.assertEqual(by_id["w1"]["anilist"], "9001")
            self.assertEqual(by_id["w1"]["episodes"], 12)
            # w2 已有 tmdb；w3 两个不同映射跳过；w4 tmdb 为空跳过；w5 无 subject 跳过
            for wid in ("w2", "w3", "w4", "w5"):
                self.assertNotIn(wid, by_id)

    def test_work_episodes_falls_back_to_seasons(self):
        work = {"episodes": 0, "seasons": [{"episodes": [{"ep": 1}, {"ep": 2}]}]}
        self.assertEqual(M.work_episodes(work), 2)
        self.assertEqual(M.work_episodes({"episodes": 12}), 12)


class PickSeasonTest(unittest.TestCase):
    def test_requires_exact_year_and_episode_count(self):
        self.assertEqual(M.pick_season(TV_DETAIL, 12, "2024"), (2, "ok"))

    def test_rejects_near_year_off_by_one(self):
        # 2025 不能匹配 2024 的季（避免 王者天下 第六季 → S5 的错配）
        self.assertEqual(M.pick_season(TV_DETAIL, 12, "2025"), (None, "season_none"))

    def test_rejects_episode_count_mismatch(self):
        self.assertEqual(M.pick_season(TV_DETAIL, 13, "2024"), (None, "season_none"))

    def test_ignores_specials_season_zero(self):
        payload = {"seasons": [
            {"season_number": 0, "air_date": "2024-01-01", "episode_count": 12},
            {"season_number": 1, "air_date": "2024-04-01", "episode_count": 12},
        ]}
        self.assertEqual(M.pick_season(payload, 12, "2024"), (1, "ok"))

    def test_ambiguous_same_year_seasons(self):
        payload = {"seasons": [
            {"season_number": 1, "air_date": "2024-01-01", "episode_count": 12},
            {"season_number": 2, "air_date": "2024-07-01", "episode_count": 12},
        ]}
        self.assertEqual(M.pick_season(payload, 12, "2024"), (None, "season_ambiguous"))


class ValidateTest(unittest.TestCase):
    def _cand(self, **kw):
        base = {"title": "甲 第二季", "year": "2024", "episodes": 12,
                "kind": "tv", "tmdb": "500"}
        base.update(kw)
        return base

    def test_accepts_base_title_match(self):
        ok, info = M.validate(self._cand(), TV_DETAIL, [])
        self.assertTrue(ok)
        self.assertEqual(info["season"], 2)
        self.assertEqual(info["title_source"], "base")

    def test_accepts_alternative_title_match(self):
        payload = dict(TV_DETAIL, name="完全无关", original_name="Jia II")
        ok, info = M.validate(self._cand(title="别名标题"), payload, ["别名标题"])
        self.assertTrue(ok)
        self.assertEqual(info["title_source"], "alt")
        self.assertGreaterEqual(info["title_ratio"], 0.85)

    def test_rejects_title_mismatch(self):
        payload = dict(TV_DETAIL, name="完全无关", original_name="Unrelated")
        ok, info = M.validate(self._cand(), payload, ["别的名字"])
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "title_mismatch")

    def test_rejects_season_none(self):
        ok, info = M.validate(self._cand(year="2025"), TV_DETAIL, [])
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "season_none")

    def test_movie_requires_same_release_year(self):
        cand = {"title": "甲 剧场版", "year": "2024", "episodes": 1,
                "kind": "movie", "tmdb": "600"}
        ok, _ = M.validate(cand, {"title": "甲 剧场版", "release_date": "2024-05-01"}, [])
        self.assertTrue(ok)
        ok, info = M.validate(cand, {"title": "甲 剧场版", "release_date": "2022-05-01"}, [])
        self.assertFalse(ok)
        self.assertEqual(info["reason"], "year_mismatch")

    def test_fetch_alt_titles_supports_both_shapes(self):
        tv = M.fetch_alt_titles("tv", "1", "k", lambda url: {
            "results": [{"iso_3166_1": "CN", "title": "中文名"}]})
        self.assertEqual(tv, ["中文名"])
        mv = M.fetch_alt_titles("movie", "1", "k", lambda url: {
            "titles": [{"iso_3166_1": "CN", "title": "电影名"}]})
        self.assertEqual(mv, ["电影名"])


class ScanApplyTest(unittest.TestCase):
    def test_scan_and_apply_write_catalog_ids_nfo(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            catalog, cands, accepted, rejected, errors = M.scan(
                meta, mi, "key",
                detail_fn=lambda c: TV_DETAIL,
                alt_fn=lambda c: [])
            self.assertEqual(len(errors), 0)
            self.assertEqual(len(accepted), 1)
            self.assertEqual(accepted[0]["season"], 2)
            stats = M.apply(meta, accepted, catalog)
            self.assertEqual(stats, {"catalog_updated": 1, "nfo_updated": 1,
                                     "tmdb_ids_added": 1})
            cat2 = M.B.load_catalog(meta)
            works = {w["id"]: w for w in cat2["works"]}
            self.assertEqual(works["w1"]["tmdb"], "500")
            self.assertEqual(works["w2"]["tmdb"], "999")
            ids = json.loads((meta / "tmdb_ids.json").read_text(encoding="utf-8"))
            self.assertEqual(ids["w1"]["tmdb"], "500")
            self.assertEqual(ids["w1"]["source"], "media-index")
            self.assertEqual(ids["w2"]["source"], "bangumi-tmdb")
            nfo = (meta / "动漫" / "甲 (2024)" / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>500</tmdbid>", nfo)
            self.assertIn('<uniqueid type="tmdb" default="true">500</uniqueid>', nfo)
            self.assertLess(nfo.index("<tmdbid>"), nfo.index("<genre>"))
            # 幂等：再跑一遍 collect 不应再产生候选
            self.assertEqual(M.collect_candidates(meta, mi), [])

    def test_apply_overwrites_mismatched_tmdb_ids(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            ids_path = meta / "tmdb_ids.json"
            rows = json.loads(ids_path.read_text(encoding="utf-8"))
            rows["w1"] = {"tmdb": "111", "title": "甲 第二季", "year": "2024",
                          "source": "search"}
            ids_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            catalog, _, accepted, _, _ = M.scan(
                meta, mi, "key", detail_fn=lambda c: TV_DETAIL, alt_fn=lambda c: [])
            stats = M.apply(meta, accepted, catalog)
            self.assertEqual(stats["tmdb_ids_added"], 1)
            ids = json.loads(ids_path.read_text(encoding="utf-8"))
            self.assertEqual(ids["w1"]["tmdb"], "500")
            self.assertEqual(ids["w1"]["source"], "media-index")

    def test_scan_reports_alt_fetch_failure_as_title_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            payload = dict(TV_DETAIL, name="完全无关", original_name="Unrelated")

            def boom(c):
                raise RuntimeError("TMDB HTTP 500")
            _, _, accepted, rejected, errors = M.scan(
                meta, mi, "key", detail_fn=lambda c: payload, alt_fn=boom)
            self.assertEqual(accepted, [])
            self.assertEqual(len(errors), 0)
            self.assertEqual(rejected[0]["reason"], "title_mismatch")

    def test_scan_counts_detail_errors(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)

            def boom(c):
                raise RuntimeError("TMDB request failed: URLError")
            _, _, accepted, rejected, errors = M.scan(meta, mi, "key", detail_fn=boom)
            self.assertEqual(accepted, [])
            self.assertEqual(len(errors), 1)


if __name__ == "__main__":
    unittest.main()
