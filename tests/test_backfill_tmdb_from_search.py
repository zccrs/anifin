import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_tmdb_from_search as S  # noqa: E402

TV_DETAIL = {
    "name": "甲 第二季", "original_name": "Jia II", "first_air_date": "2024-04-01",
    "seasons": [
        {"season_number": 0, "air_date": "2024-01-01", "episode_count": 12},
        {"season_number": 1, "air_date": "2022-04-01", "episode_count": 12},
        {"season_number": 2, "air_date": "2024-04-01", "episode_count": 12},
    ],
}
MOVIE_DETAIL = {"title": "甲 剧场版", "original_title": "Jia Movie", "release_date": "2024-08-01"}


def _fixture(d):
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    work_dir = meta / "动漫" / "甲 (2024)"
    (work_dir / "Season 01").mkdir(parents=True)
    (meta / "电影" / "甲 剧场版 (2024)").mkdir(parents=True)
    catalog = {"works": [
        {"id": "w1", "title": "甲 第二季", "year": "2024", "tmdb": "",
         "path": "动漫/甲 (2024)", "library": "动漫", "seasons": [{"season": 1, "episodes": [
             {"ep": i} for i in range(1, 13)]}]},
        {"id": "w2", "title": "甲 剧场版", "year": "2024", "tmdb": "",
         "path": "电影/甲 剧场版 (2024)", "library": "电影", "episodes": 1},
        {"id": "w3", "title": "已有", "year": "2024", "tmdb": "999",
         "path": "动漫/甲 (2024)", "library": "动漫", "episodes": 12},
        {"id": "w4", "title": "无年份", "year": "", "tmdb": "",
         "path": "动漫/甲 (2024)", "library": "动漫", "episodes": 12},
    ]}
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode()))
    (meta / "tmdb_ids.json").write_text(json.dumps({
        "w1": {"tmdb": "500", "title": "甲 第二季", "year": "2024", "source": "search"},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (work_dir / "tvshow.nfo").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<tv>\n  <title>甲 第二季</title>\n'
        '  <originaltitle>Jia II</originaltitle>\n  <rating>6.0</rating>\n'
        '  <genre>动画</genre>\n</tv>\n', encoding="utf-8")
    (work_dir / "Season 01" / "Jia II - S01E01.nfo").write_text("<episodedetails/>", encoding="utf-8")
    (meta / "电影" / "甲 剧场版 (2024)" / "movie.nfo").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n<movie>\n  <title>甲 剧场版</title>\n'
        '  <rating>6.0</rating>\n  <genre>动画</genre>\n</movie>\n', encoding="utf-8")
    return meta


class QueriesTest(unittest.TestCase):
    def test_strip_season(self):
        self.assertEqual(S._strip_season("甲 第二季"), "甲")
        self.assertEqual(S._strip_season("甲 Season 2"), "甲")
        self.assertEqual(S._strip_season("甲"), "甲")

    def test_queries_include_base_and_nfo_original(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            work = {"title": "甲 第二季", "path": "动漫/甲 (2024)", "library": "动漫"}
            qs = S.queries_for(meta, work)
            self.assertEqual(qs[0], "甲 第二季")
            self.assertIn("甲", qs)
            self.assertIn("Jia II", qs)
            self.assertEqual(len(qs), len(set(q.casefold() for q in qs)))

    def test_queries_cap(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            work = {"title": "甲 第二季", "path": "", "library": "动漫"}
            self.assertLessEqual(len(S.queries_for(meta, work)), S.MAX_QUERIES)


class StrictTitleTest(unittest.TestCase):
    def test_short_title_containment_rejected(self):
        self.assertFalse(S._strict_title_match("星 第三季", ["明星大侦探"], True))
        self.assertFalse(S._strict_title_match("猫", ["猫眼三姐妹"], True))

    def test_tv_prefix_containment_allowed(self):
        self.assertTrue(S._strict_title_match("风姿物语 仙罗篇", ["风姿物语"], True))
        self.assertTrue(S._strict_title_match("宝可梦动画图鉴 第六季 云岫寻踪",
                                              ["宝可梦动画图鉴"], True))

    def test_movie_subtitle_variant_rejected(self):
        self.assertFalse(S._strict_title_match(
            "哆啦A梦", ["哆啦A梦：新·大雄的海底鬼岩城"], False))
        self.assertTrue(S._strict_title_match(
            "遮天剧场版 背棺战王腾", ["遮天剧场版：背棺战王腾"], False))

    def test_alt_title_equality(self):
        self.assertFalse(S._strict_title_match("战国千年", ["战千年"], True))
        self.assertTrue(S._strict_title_match("战国千年", ["战国千年"], True))

    def test_fuzzy_threshold(self):
        self.assertTrue(S._strict_title_match("虎x鹤 妖师录", ["虎鹤妖师录"], True))


class CollectTargetsTest(unittest.TestCase):
    def test_only_missing_tmdb_with_year(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            targets = S.collect_targets(meta)
            by_id = {t["work_id"]: t for t in targets}
            self.assertEqual(set(by_id), {"w1", "w2"})
            self.assertEqual(by_id["w1"]["episodes"], 12)
            self.assertEqual(by_id["w2"]["episodes"], 1)


class ScanTest(unittest.TestCase):
    def _run(self, searches, details, limit=0):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            catalog, targets, acc, rej, err = S.scan(
                meta, "KEY", limit=limit, workers=1,
                search_fn=lambda kind, q: searches.get((kind, q), []),
                detail_fn=details,
                alt_fn=lambda kind, tid: [])
            return acc, rej, err

    def test_accepts_unique_match(self):
        acc, rej, err = self._run(
            {("tv", "甲 第二季"): [{"id": 500}], ("tv", "甲"): [{"id": 500}]},
            lambda kind, tid: TV_DETAIL if (kind, tid) == ("tv", "500") else {})
        self.assertEqual(len(acc), 1)
        self.assertEqual(acc[0]["work_id"], "w1")
        self.assertEqual(acc[0]["kind"], "tv")
        self.assertEqual(acc[0]["season"], 2)
        self.assertEqual(acc[0]["query"], "甲 第二季")

    def test_ambiguous_two_ids_skipped(self):
        def details(kind, tid):
            if kind == "tv" and tid == "500":
                return TV_DETAIL
            if kind == "tv" and tid == "501":
                return TV_DETAIL
            return {}
        acc, rej, err = self._run(
            {("tv", "甲 第二季"): [{"id": 500}, {"id": 501}]}, details)
        self.assertEqual(acc, [])
        self.assertEqual([r["reason"] for r in rej if r["work_id"] == "w1"], ["ambiguous"])

    def test_movie_skipped_for_multi_episode_work(self):
        calls = []

        def details(kind, tid):
            calls.append((kind, tid))
            return TV_DETAIL if kind == "tv" else MOVIE_DETAIL
        acc, rej, err = self._run(
            {("movie", "甲 第二季"): [{"id": 700}],
             ("tv", "甲 第二季"): [{"id": 500}]}, details)
        self.assertNotIn(("movie", "700"), calls)
        self.assertEqual([a["kind"] for a in acc], ["tv"])

    def test_same_id_across_queries_deduped(self):
        calls = []

        def details(kind, tid):
            calls.append((kind, tid))
            return TV_DETAIL
        acc, rej, err = self._run(
            {("tv", "甲 第二季"): [{"id": 500}], ("tv", "甲"): [{"id": 500}]}, details)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(acc), 1)

    def test_unexpected_exception_in_search_does_not_abort_batch(self):
        """单部作品的 http.client 异常（如 IncompleteRead）不能击穿整批扫描。"""
        import http.client

        def search(kind, query):
            raise http.client.IncompleteRead(b"")

        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            _catalog, _targets, acc, rej, err = S.scan(
                meta, "KEY", workers=1, search_fn=search,
                detail_fn=lambda k, t: TV_DETAIL, alt_fn=lambda k, t: [])
            self.assertEqual(acc, [])
            self.assertEqual(len(rej), 2)
            self.assertTrue(any("IncompleteRead" in e["error"] for e in err))
            self.assertTrue(all(e["error"].startswith("IncompleteRead") for e in err))

    def test_unexpected_exception_in_detail_does_not_abort_batch(self):
        import http.client

        def details(kind, tid):
            if tid == "500":
                raise http.client.RemoteDisconnected("closed")
            return {}

        acc, rej, err = self._run({("tv", "甲 第二季"): [{"id": 500}]}, details)
        self.assertEqual(acc, [])
        self.assertEqual(len(rej), 2)
        self.assertTrue(any("RemoteDisconnected" in e["error"] for e in err))

    def test_search_error_recorded(self):
        def search(kind, query):
            raise RuntimeError("TMDB request failed: URLError")
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            catalog, targets, acc, rej, err = S.scan(
                meta, "KEY", workers=1, search_fn=search,
                detail_fn=lambda k, t: {}, alt_fn=lambda k, t: [])
            self.assertEqual(acc, [])
            self.assertTrue(err)
            self.assertEqual(len(rej), 2)


class ApplyTest(unittest.TestCase):
    def test_writes_catalog_nfo_and_ids(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            _cat, _targets, acc, rej, err = S.scan(
                meta, "KEY", workers=1,
                search_fn=lambda kind, q: [{"id": 500}] if kind == "tv" and q == "甲 第二季" else [],
                detail_fn=lambda kind, tid: TV_DETAIL, alt_fn=lambda k, t: [])
            catalog = S.B.load_catalog(meta)
            stats = S.apply(meta, acc, catalog)
            self.assertEqual(stats, {"catalog_updated": 1, "nfo_updated": 1, "tmdb_ids_updated": 1})
            cat = S.B.load_catalog(meta)
            w1 = [w for w in cat["works"] if w["id"] == "w1"][0]
            self.assertEqual(w1["tmdb"], "500")
            ids = json.loads((meta / "tmdb_ids.json").read_text(encoding="utf-8"))
            self.assertEqual(ids["w1"]["source"], "tmdb-search")
            self.assertEqual(ids["w1"]["kind"], "tv")
            self.assertEqual(ids["w1"]["query"], "甲 第二季")
            nfo = (meta / "动漫" / "甲 (2024)" / "tvshow.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>500</tmdbid>", nfo)
            self.assertIn('uniqueid type="tmdb"', nfo)
            self.assertLess(nfo.index("<tmdbid>"), nfo.index("<genre>"))
            # 幂等：再跑一遍不再写入
            stats2 = S.apply(meta, acc, S.B.load_catalog(meta))
            self.assertEqual(stats2["catalog_updated"], 0)

    def test_falls_back_to_movie_nfo_when_library_not_film(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            work_dir = meta / "动漫" / "甲 剧场版 (2024)"
            work_dir.mkdir(parents=True)
            (work_dir / "movie.nfo").write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n<movie>\n  <title>甲 剧场版</title>\n'
                '  <rating>6.0</rating>\n  <genre>动画</genre>\n</movie>\n', encoding="utf-8")
            catalog = S.B.load_catalog(meta)
            catalog["works"].append({
                "id": "w9", "title": "甲 剧场版", "year": "2024", "tmdb": "",
                "path": "动漫/甲 剧场版 (2024)", "library": "动漫", "episodes": 1})
            item = {"work_id": "w9", "title": "甲 剧场版", "year": "2024", "tmdb": "600",
                    "kind": "movie", "query": "甲 剧场版", "episodes": 1}
            stats = S.apply(meta, [item], catalog)
            self.assertEqual(stats["nfo_updated"], 1)
            nfo = (work_dir / "movie.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>600</tmdbid>", nfo)

    def test_movie_nfo_path(self):
        with tempfile.TemporaryDirectory() as d:
            meta = _fixture(d)
            catalog = S.B.load_catalog(meta)
            item = {"work_id": "w2", "title": "甲 剧场版", "year": "2024", "tmdb": "600",
                    "kind": "movie", "query": "甲 剧场版", "episodes": 1}
            stats = S.apply(meta, [item], catalog)
            self.assertEqual(stats["nfo_updated"], 1)
            nfo = (meta / "电影" / "甲 剧场版 (2024)" / "movie.nfo").read_text(encoding="utf-8")
            self.assertIn("<tmdbid>600</tmdbid>", nfo)


if __name__ == "__main__":
    unittest.main()
