import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_tmdb_from_ids as T  # noqa: E402

TV_DETAIL = {
    "name": "甲 第二季", "original_name": "Jia II", "first_air_date": "2020-01-01",
    "seasons": [
        {"season_number": 0, "air_date": "2024-01-01", "episode_count": 12},
        {"season_number": 1, "air_date": "2022-04-01", "episode_count": 12},
        {"season_number": 2, "air_date": "2024-04-01", "episode_count": 12},
    ],
}
MOVIE_DETAIL = {"title": "甲 剧场版", "original_title": "Jia Movie", "release_date": "2024-08-01"}
TV_FOR_700 = {
    "name": "甲 第四季", "original_name": "Jia IV", "first_air_date": "2024-01-05",
    "seasons": [{"season_number": 1, "air_date": "2024-01-05", "episode_count": 10}],
}
# TMDB 把两季合并成一条（S1=24 集，2024+2025 各 12 集），同类目没有集数相等的单季
TV_MERGED = {
    "name": "甲 合并", "original_name": "Jia Merged", "first_air_date": "2024-01-05",
    "seasons": [{"season_number": 1, "air_date": "2024-01-05", "episode_count": 24}],
}


def _season_merged(no):
    """S1 里 12 集落在 2024、12 集落在 2025。"""
    if no != 1:
        return {}
    eps = [{"episode_number": i, "air_date": "2024-%02d-05" % ((i % 12) + 1)} for i in range(1, 13)]
    eps += [{"episode_number": i, "air_date": "2025-%02d-05" % ((i % 12) + 1)} for i in range(13, 25)]
    return {"season_number": 1, "episodes": eps}


def _season_ambig(no):
    """两季都能按播出年份凑出 12 集 -> 歧义。"""
    eps = [{"episode_number": i, "air_date": "2024-%02d-05" % ((i % 12) + 1)} for i in range(1, 13)]
    return {"season_number": no, "episodes": eps}


def _fixture(d):
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    (meta / "动漫" / "甲 (2024)").mkdir(parents=True)
    (meta / "电影" / "甲 剧场版 (2024)").mkdir(parents=True)
    catalog = {"works": [
        {"id": "w1", "title": "甲 第二季", "year": "2024", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w2", "title": "甲 剧场版", "year": "2024", "episodes": 1,
         "path": "电影/甲 剧场版 (2024)", "library": "电影", "tmdb": ""},
        {"id": "w3", "title": "已有", "year": "2024", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": "999"},
        {"id": "w4", "title": "非数字", "year": "2024", "episodes": 12,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w5", "title": "甲 第四季", "year": "2024", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
        {"id": "w6", "title": "无候选", "year": "2024", "episodes": 10,
         "path": "动漫/甲 (2024)", "library": "动漫", "tmdb": ""},
    ]}
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
    (meta / "automation" / "bangumi-state.json").write_text("{}", encoding="utf-8")
    (meta / "tmdb_ids.json").write_text(json.dumps({
        "w1": {"tmdb": "500", "title": "甲 第二季", "year": "2024", "source": "search", "cands": ["500"]},
        "w2": {"tmdb": "600", "title": "甲 剧场版", "year": "2024", "source": "search_orig"},
        "w3": {"tmdb": "999", "title": "已有", "year": "2024", "source": "existing"},
        "w4": {"tmdb": "", "title": "非数字", "year": "2024", "source": "fail"},
        "w5": {"tmdb": "700", "title": "甲 第四季", "year": "2024", "source": "search"},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    tv_nfo = meta / "动漫" / "甲 (2024)" / "tvshow.nfo"
    tv_nfo.write_text('<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>甲</title>\n'
                      '  <rating>6.0</rating>\n  <genre>动画</genre>\n</tv>\n', encoding="utf-8")
    mv_nfo = meta / "电影" / "甲 剧场版 (2024)" / "movie.nfo"
    mv_nfo.write_text('<?xml version="1.0" encoding="utf-8"?>\n<movie>\n  <title>甲 剧场版</title>\n'
                      '  <rating>6.0</rating>\n  <genre>动画</genre>\n</movie>\n', encoding="utf-8")
    return meta


def _detail(kind, tid):
    if tid == "500":
        if kind == "tv":
            return TV_DETAIL
        raise RuntimeError("TMDB HTTP 404")
    if tid == "600":
        if kind == "movie":
            return MOVIE_DETAIL
        raise RuntimeError("TMDB HTTP 404")
    if tid == "700":
        # TV 与 Movie 都命中同名同年的条目 -> 歧义
        if kind == "tv":
            return TV_FOR_700
        return {"title": "甲 第四季", "release_date": "2024-07-01"}
    raise RuntimeError("TMDB HTTP 404")


class CollectCandidatesTest(unittest.TestCase):
    def test_collects_only_unmapped_with_numeric_id(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            cands = T.collect_candidates(meta)
            by_id = {c["work_id"]: c for c in cands}
            self.assertEqual(set(by_id), {"w1", "w2", "w5"})
            self.assertEqual(by_id["w1"]["tmdb"], "500")
            self.assertEqual(by_id["w1"]["episodes"], 12)
            self.assertEqual(by_id["w1"]["source"], "search")
            self.assertEqual(by_id["w2"]["path"], "电影/甲 剧场版 (2024)")
            # w3 已有 tmdb；w4 候选不是数字；w6 无条目
            for wid in ("w3", "w4", "w6"):
                self.assertNotIn(wid, by_id)


class EvaluateTest(unittest.TestCase):
    def _cand(self, **kw):
        base = {"work_id": "w1", "title": "甲 第二季", "year": "2024",
                "episodes": 12, "path": "动漫/甲 (2024)", "tmdb": "500", "source": "search"}
        base.update(kw)
        return base

    def test_accepts_tv_when_movie_404(self):
        acc, rej, err = T.evaluate(self._cand(), _detail, lambda k, t: [])
        self.assertIsNone(rej)
        self.assertIsNone(err)
        self.assertEqual(acc["kind"], "tv")
        self.assertEqual(acc["season"], 2)

    def test_accepts_movie_when_tv_404(self):
        cand = self._cand(work_id="w2", title="甲 剧场版", tmdb="600", episodes=1)
        acc, rej, err = T.evaluate(cand, _detail, lambda k, t: [])
        self.assertEqual(acc["kind"], "movie")
        self.assertIsNone(acc["season"])

    def test_ambiguous_kind_skipped(self):
        cand = self._cand(work_id="w5", title="甲 第四季", tmdb="700", episodes=10)
        acc, rej, err = T.evaluate(cand, _detail, lambda k, t: [])
        self.assertIsNone(acc)
        self.assertEqual(rej["reason"], "ambiguous_kind")

    def test_not_found_when_both_404(self):
        cand = self._cand(work_id="w9", tmdb="123456")
        acc, rej, err = T.evaluate(cand, _detail, lambda k, t: [])
        self.assertIsNone(acc)
        self.assertEqual(rej["reason"], "not_found")

    def test_transport_error_recorded_as_error(self):
        def boom(kind, tid):
            raise RuntimeError("TMDB request failed: URLError")
        cand = self._cand(work_id="w9", tmdb="123456")
        acc, rej, err = T.evaluate(cand, boom, lambda k, t: [])
        self.assertIsNone(acc)
        self.assertIsNotNone(err)

    def test_title_mismatch_rejected(self):
        cand = self._cand(title="完全无关的名字", tmdb="500")
        acc, rej, err = T.evaluate(cand, _detail, lambda k, t: [])
        self.assertIsNone(acc)
        self.assertEqual(rej["reason"], "title_mismatch")

    def test_alt_titles_used_when_base_title_differs(self):
        cand = self._cand(title="别名名字", tmdb="500")
        acc, rej, err = T.evaluate(cand, _detail, lambda k, t: ["别名名字"])
        self.assertIsNotNone(acc)
        self.assertEqual(acc["title_source"], "alt")

    def test_episode_air_date_fallback_accepts_merged_season(self):
        cand = self._cand(work_id="w7", title="甲 合并", tmdb="800", episodes=12, year="2024")
        acc, rej, err = T.evaluate(cand, lambda k, t: TV_MERGED if k == "tv" else _detail(k, t),
                                   lambda k, t: [], lambda tid, no: _season_merged(no))
        self.assertIsNone(rej)
        self.assertEqual(acc["kind"], "tv")
        self.assertEqual(acc["season"], 1)
        self.assertEqual(acc["season_source"], "episodes")

    def test_episode_fallback_only_for_tv_season_none(self):
        # 年份对不上（2026）时回退也凑不出集数 -> 仍拒绝，不写 season_source
        cand = self._cand(work_id="w7", title="甲 合并", tmdb="800", episodes=12, year="2026")
        acc, rej, err = T.evaluate(cand, lambda k, t: TV_MERGED if k == "tv" else _detail(k, t),
                                   lambda k, t: [], lambda tid, no: _season_merged(no))
        self.assertIsNone(acc)
        self.assertIsNone(rej.get("season_source"))
        # 标题不匹配等其它原因不触发回退
        cand2 = self._cand(title="完全无关的名字", tmdb="500")
        calls = []
        acc2, rej2, _ = T.evaluate(cand2, _detail, lambda k, t: [],
                                   lambda tid, no: calls.append(no) or {})
        self.assertIsNone(acc2)
        self.assertEqual(calls, [])

    def test_episode_fallback_ambiguous_stays_rejected(self):
        cand = self._cand(work_id="w8", title="甲 合并", tmdb="800", episodes=12, year="2024")
        merged = {"name": "甲 合并", "original_name": "Jia Merged", "first_air_date": "2024-01-05",
                  "seasons": [{"season_number": 1, "air_date": "2024-01-05", "episode_count": 24},
                              {"season_number": 2, "air_date": "2024-06-01", "episode_count": 24}]}
        acc, rej, err = T.evaluate(cand, lambda k, t: merged if k == "tv" else _detail(k, t),
                                   lambda k, t: [], lambda tid, no: _season_ambig(no))
        self.assertIsNone(acc)
        self.assertIsNotNone(rej)

    def test_year_must_match_exactly(self):
        cand = self._cand(year="2025")
        acc, rej, err = T.evaluate(cand, _detail, lambda k, t: [])
        self.assertIsNone(acc)
        self.assertEqual(rej["reason"], "season_none")


class ScanApplyTest(unittest.TestCase):
    def test_scan_and_apply_write_catalog_ids_nfo(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            catalog, cands, accepted, rejected, errors = T.scan(
                meta, "key", detail_fn=_detail, alt_fn=lambda k, t: [])
            self.assertEqual(len(errors), 0)
            self.assertEqual({a["work_id"] for a in accepted}, {"w1", "w2"})
            self.assertEqual([r["work_id"] for r in rejected], ["w5"])
            stats = T.apply(meta, accepted, catalog)
            self.assertEqual(stats, {"catalog_updated": 2, "nfo_updated": 2,
                                     "tmdb_ids_updated": 2})
            cat2 = T.B.load_catalog(meta)
            works = {w["id"]: w for w in cat2["works"]}
            self.assertEqual(works["w1"]["tmdb"], "500")
            self.assertEqual(works["w2"]["tmdb"], "600")
            self.assertEqual(works["w3"]["tmdb"], "999")
            ids = json.loads((meta / "tmdb_ids.json").read_text(encoding="utf-8"))
            self.assertEqual(ids["w1"]["tmdb"], "500")
            self.assertEqual(ids["w1"]["source"], "validated")
            self.assertEqual(ids["w1"]["kind"], "tv")
            self.assertEqual(ids["w1"]["cands"], ["500"])  # 原有字段保留
            self.assertEqual(ids["w2"]["kind"], "movie")
            self.assertEqual(ids["w3"]["source"], "existing")
            tv_nfo = (meta / "动漫" / "甲 (2024)" / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>500</tmdbid>", tv_nfo)
            self.assertIn('<uniqueid type="tmdb" default="true">500</uniqueid>', tv_nfo)
            self.assertLess(tv_nfo.index("<tmdbid>"), tv_nfo.index("<genre>"))
            mv_nfo = (meta / "电影" / "甲 剧场版 (2024)" / "movie.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>600</tmdbid>", mv_nfo)
            # 幂等：已写 tmdb 的作品不再是候选
            remaining = {c["work_id"] for c in T.collect_candidates(meta)}
            self.assertEqual(remaining, {"w5"})
            stats2 = T.apply(meta, accepted, cat2)
            self.assertEqual(stats2["catalog_updated"], 0)

    def test_scan_counts_transport_errors(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)

            def boom(kind, tid):
                raise RuntimeError("TMDB request failed: URLError")
            _, _, accepted, rejected, errors = T.scan(
                meta, "key", detail_fn=boom, alt_fn=lambda k, t: [])
            self.assertEqual(accepted, [])
            self.assertEqual(len(errors), 3)


if __name__ == "__main__":
    unittest.main()
