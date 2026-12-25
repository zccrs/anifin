import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from fix_cross_work_episode_copy import (  # noqa: E402
    apply_nfo,
    plan,
    apply_plan,
    format_rating,
    plan_pair,
    plot_ok,
    season_relevant,
    slice_for_year,
)


def work(wid, title, year, tmdb, episodes, season=1):
    return {
        "id": wid, "title": title, "year": year, "tmdb": tmdb, "path": "动漫/x/" + title,
        "seasons": [{"season": season, "episodes": episodes}],
    }


def eps(names):
    """names: list of (name, aired)"""
    return [{"ep": i + 1, "name": n, "aired": a, "plot": "", "rating": "", "thumb": ""}
            for i, (n, a) in enumerate(names)]


def pool(rows):
    """rows: list of (season, ep, aired, name)"""
    return [{"tmdb_season": s, "tmdb_episode": e, "aired": a, "name": n,
             "plot": "中文简介内容足够长", "vote_average": 8.0, "vote_count": 20,
             "still": "/s%s%s.jpg" % (s, e)} for s, e, a, n in rows]


class SliceTests(unittest.TestCase):
    def test_slice_filters_by_year_and_sorts(self):
        p = pool([(1, 1, "2024-10-04", "A"), (1, 13, "2025-07-04", "B"),
                  (1, 2, "2024-10-11", "C")])
        self.assertEqual([e["name"] for e in slice_for_year(p, "2024")], ["A", "C"])
        self.assertEqual([e["name"] for e in slice_for_year(p, 2025)], ["B"])
        self.assertEqual(slice_for_year(p, "2026"), [])

    def test_season_relevant_filters_far_seasons(self):
        self.assertFalse(season_relevant({"air_date": "1996-01-08", "episode_count": 12}, ["2024", "2025"]))
        self.assertTrue(season_relevant({"air_date": "2024-10-04", "episode_count": 24}, ["2024", "2025"]))
        self.assertFalse(season_relevant({"air_date": "2027-01-10", "episode_count": 12}, ["2024", "2025"]))
        self.assertTrue(season_relevant({"air_date": None, "episode_count": 12}, ["2024"]))
        self.assertTrue(season_relevant({"air_date": "2024-10-04", "episode_count": 12}, None))

    def test_format_rating_and_plot_guard(self):
        self.assertEqual(format_rating(8.0, 20), "8")
        self.assertEqual(format_rating(8.36, 20), "8.4")
        self.assertEqual(format_rating(8.0, 2), "")       # 票数不足
        self.assertEqual(format_rating("x", 20), "")
        self.assertTrue(plot_ok("这是一个足够长的中文简介内容"))
        self.assertFalse(plot_ok("This is an English overview only"))
        self.assertFalse(plot_ok("短"))
        self.assertFalse(plot_ok("漢字とかながまじっている日本語のあらすじ"))


class PlanTests(unittest.TestCase):
    def setUp(self):
        # TMDB 把两季合并成 1 个 24 集的季
        self.pool = pool([(1, i, "2024-01-%02d" % i, "S1-%02d" % i) for i in range(1, 13)]
                         + [(1, i, "2025-07-%02d" % (i - 12), "S2-%02d" % (i - 12))
                            for i in range(13, 25)])
        self.copied = eps([("S2-%02d" % i, "2025-07-%02d" % i) for i in range(1, 13)])

    def test_fixes_the_side_holding_the_other_half(self):
        a = work("w1", "X 第一季", "2024", "999", json.loads(json.dumps(self.copied)))
        b = work("w2", "X 第二季", "2025", "999", json.loads(json.dumps(self.copied)))
        res = plan_pair(a, b, self.pool)
        self.assertEqual(res["status"], "fix")
        self.assertEqual(res["work_id"], "w1")
        self.assertEqual([r["name"] for r in res["rows"]][:3], ["S1-01", "S1-02", "S1-03"])
        self.assertEqual(res["rows"][0]["aired"], "2024-01-01")

    def test_in_sync_pair_is_skipped(self):
        good1 = eps([("S1-%02d" % i, "2024-01-%02d" % i) for i in range(1, 13)])
        good2 = eps([("S2-%02d" % i, "2025-07-%02d" % i) for i in range(1, 13)])
        a = work("w1", "X 第一季", "2024", "999", good1)
        b = work("w2", "X 第二季", "2025", "999", good2)
        self.assertEqual(plan_pair(a, b, self.pool)["status"], "in_sync")

    def test_non_identical_pair_is_skipped(self):
        a = work("w1", "X 第一季", "2024", "999",
                 eps([("S1-%02d" % i, "2024-01-%02d" % i) for i in range(1, 13)]))
        b = work("w2", "X 第二季", "2025", "999",
                 eps([("随便-%02d" % i, "2025-07-%02d" % i) for i in range(1, 13)]))
        self.assertEqual(plan_pair(a, b, self.pool)["status"], "not_identical")

    def test_slice_size_mismatch_is_skipped(self):
        a = work("w1", "X 第一季", "2024", "999", json.loads(json.dumps(self.copied))[:6])
        b = work("w2", "X 第二季", "2025", "999", json.loads(json.dumps(self.copied)))
        res = plan_pair(a, b, self.pool)
        self.assertEqual(res["status"], "not_identical")

    def test_same_year_pair_is_skipped(self):
        a = work("w1", "X 第一季", "2024", "999", json.loads(json.dumps(self.copied)))
        b = work("w2", "X 第二季", "2024", "999", json.loads(json.dumps(self.copied)))
        self.assertEqual(plan_pair(a, b, self.pool)["status"], "same_year")

    def test_overlapping_slices_are_skipped(self):
        merged = pool([(1, i, "2024-01-%02d" % i, "S-%02d" % i) for i in range(1, 13)])
        a = work("w1", "X 第一季", "2024", "999", json.loads(json.dumps(self.copied)))
        b = work("w2", "X 第二季", "2025", "999", json.loads(json.dumps(self.copied)))
        res = plan_pair(a, b, merged)
        self.assertEqual(res["status"], "slice_size:2025:0!=12")


class PlanTransportTests(unittest.TestCase):
    def setUp(self):
        import fix_cross_work_episode_copy as mod
        self.mod = mod
        self.tmp = tempfile.TemporaryDirectory()
        self._cache = mod.POOL_CACHE_DIR
        mod.POOL_CACHE_DIR = Path(self.tmp.name)

    def tearDown(self):
        self.mod.POOL_CACHE_DIR = self._cache
        self.tmp.cleanup()

    def test_plan_uses_injected_transport_and_reports_fix(self):
        calls = []

        def fake_get(url):
            calls.append(url)
            if "/season/" in url:
                return {"episodes": [
                    {"episode_number": i, "air_date": "2024-01-%02d" % i,
                     "name": "S1-%02d" % i, "overview": "中文简介内容足够长",
                     "vote_average": 8.0, "vote_count": 20, "still_path": "/a.jpg"}
                    for i in range(1, 13)] + [
                    {"episode_number": i, "air_date": "2025-07-%02d" % (i - 12),
                     "name": "S2-%02d" % (i - 12), "overview": "中文简介内容足够长",
                     "vote_average": 8.0, "vote_count": 20, "still_path": "/b.jpg"}
                    for i in range(13, 25)]}
            return {"seasons": [{"season_number": 1, "episode_count": 24,
                                 "air_date": "2024-01-01"}]}

        copied = eps([("S2-%02d" % i, "2025-07-%02d" % i) for i in range(1, 13)])
        catalog = {"works": [
            work("w1", "X 第一季", "2024", "999", json.loads(json.dumps(copied))),
            work("w2", "X 第二季", "2025", "999", json.loads(json.dumps(copied))),
        ]}
        res = plan(catalog, "k", get_json=fake_get, workers=1)
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["items"][0]["work_id"], "w1")
        self.assertEqual(res["episodes"], 12)
        self.assertTrue(any("/tv/999" in c for c in calls))


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "动漫" / "x" / "X 第一季" / "Season 01").mkdir(parents=True)
        nfo = self.root / "动漫" / "x" / "X 第一季" / "Season 01" / "X - S01E01.nfo"
        nfo.write_text("<?xml version=\"1.0\"?>\n<episodedetails>\n  <title>旧标题</title>\n"
                       "  <aired>2025-07-01</aired>\n  <plot></plot>\n</episodedetails>\n",
                       encoding="utf-8")
        catalog = {"count": 1, "works": [
            work("w1", "X 第一季", "2024", "999", [
                {"ep": 1, "name": "旧标题", "aired": "2025-07-01", "plot": "",
                 "rating": "", "thumb": ""}])]}
        raw = json.dumps(catalog, ensure_ascii=False).encode("utf-8")
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(raw, mtime=0))

    def tearDown(self):
        self.tmp.cleanup()

    def test_apply_writes_catalog_nfo_thumb_and_provenance(self):
        item = {"work_id": "w1", "work": "X 第一季", "path": "动漫/x/X 第一季",
                "year": "2024", "season": 1, "tmdb": "999",
                "rows": [{"ep": 1, "old_name": "旧标题", "old_aired": "2025-07-01",
                          "name": "新标题", "aired": "2024-01-01", "plot": "中文简介内容足够长",
                          "rating": "8.4", "still": "/abc.jpg", "tmdb_season": 1,
                          "tmdb_episode": 1}]}
        wrote = {}

        def downloader(still):
            wrote["still"] = still
            return b"fake-image"

        def converter(data, dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

        stats = apply_plan(self.root, {"items": [item]}, download_fn=downloader,
                           convert_fn=converter)
        self.assertEqual(stats["episodes"], 1)
        self.assertEqual(stats["nfo"], 1)
        self.assertEqual(stats["thumbs"], 1)
        cat = json.loads(gzip.decompress((self.root / "catalog.json.gz").read_bytes()))
        ep = cat["works"][0]["seasons"][0]["episodes"][0]
        self.assertEqual((ep["name"], ep["aired"], ep["rating"]), ("新标题", "2024-01-01", "8.4"))
        self.assertEqual(ep["thumb"], "Season 01/w1-S01E01-xy.webp")
        self.assertTrue((self.root / "动漫/x/X 第一季/Season 01/w1-S01E01-xy.webp").is_file())
        nfo = (self.root / "动漫/x/X 第一季/Season 01/X - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>新标题</title>", nfo)
        self.assertIn("<aired>2024-01-01</aired>", nfo)
        self.assertIn("<rating>8.4</rating>", nfo)
        prov = json.loads((self.root / "provenance" / "cross_work_episode_copy_fixes.json")
                          .read_text(encoding="utf-8"))
        self.assertEqual(len(prov), 1)
        self.assertEqual(prov[0]["aired"], "2024-01-01")

    def test_apply_nfo_escapes_and_keeps_bom(self):
        p = self.root / "a.nfo"
        p.write_bytes(b"\xef\xbb\xbf<episodedetails><title>x</title></episodedetails>")
        changed = apply_nfo(p, {"name": "A & B<C>", "aired": "2024-02-02",
                                "plot": "", "rating": ""})
        self.assertTrue(changed)
        text = p.read_bytes().decode("utf-8-sig")
        self.assertIn("<title>A &amp; B&lt;C&gt;</title>", text)
        self.assertIn("<aired>2024-02-02</aired>", text)


if __name__ == "__main__":
    unittest.main()
