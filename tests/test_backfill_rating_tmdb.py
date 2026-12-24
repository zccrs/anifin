import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_rating_tmdb as B  # noqa: E402

REL = "动漫/2025年-夏季番/测试作品 (2025)"
NFO_EMPTY = (
    '<?xml version="1.0" encoding="utf-8"?>\n<tv>\n'
    "  <title>测试作品</title>\n  <plot>简介</plot>\n  <rating></rating>\n"
    '  <uniqueid type="tmdb" default="true">900</uniqueid>\n'
    "  <tmdbid>900</tmdbid>\n</tv>\n"
)
NFO_RATED = NFO_EMPTY.replace("<rating></rating>", "<rating>7.5</rating>")


def card_tv(names=("测试作品", "テスト作品"), seasons=None, year=2025,
            va=8.389, vc=9, kind="tv"):
    return {"kind": kind, "names": list(names),
            "seasons": seasons if seasons is not None
            else [{"season": 1, "year": 2025, "episodes": 12}],
            "year": year, "vote_average": va, "vote_count": vc}


class RatingFormatTest(unittest.TestCase):
    def test_format_rating_trims_trailing_zero(self):
        self.assertEqual(B.format_rating(8.389), "8.4")
        self.assertEqual(B.format_rating(8.0), "8")
        self.assertEqual(B.format_rating(5.5), "5.5")
        self.assertEqual(B.format_rating("7.95"), "8")

    def test_valid_rating_rejects_out_of_range_and_bad(self):
        self.assertEqual(B.valid_rating(8.3), 8.3)
        self.assertIsNone(B.valid_rating(0))
        self.assertIsNone(B.valid_rating(10.1))
        self.assertIsNone(B.valid_rating(float("nan")))
        self.assertIsNone(B.valid_rating(True))
        self.assertIsNone(B.valid_rating("abc"))
        self.assertIsNone(B.valid_rating(None))


class FetchCardTest(unittest.TestCase):
    def _get(self, kind_404=(), va=8.389, vc=9):
        def get_json(url):
            if "/tv/" in url:
                if "tv" in kind_404:
                    raise RuntimeError("TMDB HTTP 404")
                return {"name": "测试作品", "original_name": "テスト作品",
                        "first_air_date": "2025-07-05",
                        "vote_average": va, "vote_count": vc,
                        "seasons": [{"season_number": 1, "air_date": "2025-07-05",
                                     "episode_count": 12}]}
            if "movie" in kind_404:
                raise RuntimeError("TMDB HTTP 404")
            return {"title": "测试电影", "release_date": "2024-01-01",
                    "vote_average": 6.5, "vote_count": 20}
        return get_json

    def test_tv_card_reads_votes(self):
        card = B.fetch_card("900", "k", get_json=self._get())
        self.assertEqual(card["kind"], "tv")
        self.assertEqual(card["vote_average"], 8.389)
        self.assertEqual(card["vote_count"], 9)
        self.assertEqual(card["year"], 2025)
        self.assertEqual(card["seasons"],
                         [{"season": 1, "year": 2025, "episodes": 12}])

    def test_tv_404_falls_back_to_movie(self):
        card = B.fetch_card("900", "k", get_json=self._get(kind_404=("tv",)))
        self.assertEqual(card["kind"], "movie")
        self.assertEqual(card["vote_average"], 6.5)
        self.assertEqual(card["seasons"], [])

    def test_non_404_error_propagates(self):
        def boom(url):
            raise RuntimeError("TMDB HTTP 500")
        with self.assertRaises(RuntimeError):
            B.fetch_card("900", "k", get_json=boom)

    def test_no_entry_returns_none(self):
        def missing(url):
            raise RuntimeError("TMDB HTTP 404")
        self.assertIsNone(B.fetch_card("900", "k", get_json=missing))


class ClassifyTest(unittest.TestCase):
    def _work(self, **kw):
        w = {"id": "w1", "title": "测试作品", "year": "2025", "tmdb": "900",
             "rating": "", "path": REL}
        w.update(kw)
        return w

    def test_ok_tv(self):
        reason, item = B.classify(self._work(), card_tv())
        self.assertEqual(reason, "ok")
        self.assertEqual(item["rating"], "8.4")
        self.assertEqual(item["votes"], 9)
        self.assertEqual(item["tmdb_type"], "tv")
        self.assertEqual(item["path"], REL)

    def test_ok_movie(self):
        reason, item = B.classify(self._work(), card_tv(kind="movie", va=7.9, vc=38))
        self.assertEqual(reason, "ok")
        self.assertEqual(item["rating"], "7.9")

    def test_title_and_year_guards(self):
        self.assertEqual(B.classify(self._work(title="别的作品"), card_tv())[0],
                         "title_mismatch")
        self.assertEqual(B.classify(self._work(year="2019"), card_tv())[0],
                         "year_mismatch")

    def test_title_prefix_accepted_for_split_seasons(self):
        reason, _ = B.classify(self._work(title="测试作品 第二季"),
                               card_tv(names=("测试作品",)))
        self.assertEqual(reason, "ok")

    def test_below_min_votes_and_bad_rating(self):
        self.assertEqual(B.classify(self._work(), card_tv(vc=4))[0],
                         "below_min_votes")
        self.assertEqual(B.classify(self._work(), card_tv(vc=0))[0],
                         "below_min_votes")
        self.assertEqual(B.classify(self._work(), card_tv(va=0, vc=99))[0],
                         "bad_rating")
        self.assertEqual(B.classify(self._work(), card_tv(va=11, vc=99))[0],
                         "bad_rating")

    def test_min_votes_option(self):
        reason, _ = B.classify(self._work(), card_tv(vc=2), min_votes=1)
        self.assertEqual(reason, "ok")

    def test_no_card(self):
        self.assertEqual(B.classify(self._work(), None)[0], "no_tmdb_entry")


class CollectTest(unittest.TestCase):
    def _setup(self, works):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        meta.mkdir()
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps({"works": works}, ensure_ascii=False).encode()))
        return meta

    def _get(self, mapping):
        def get_json(url):
            if "/tv/" in url or "/movie/" in url:
                tid = url.split("?")[0].rstrip("/").split("/")[-1]
                val = mapping.get(tid)
                if isinstance(val, Exception):
                    raise val
                if val is not None:
                    return val
            raise RuntimeError("TMDB HTTP 404")
        return get_json

    def two_parts(self, **kw):
        return {"id": "w1", "title": "测试作品", "year": "2025", "tmdb": "900",
                "rating": "", "path": REL + kw.get("suffix", ""), **{
                    k: v for k, v in kw.items() if k != "suffix"}}

    def test_skips_rated_and_without_tmdb(self):
        meta = self._setup([
            {"id": "a", "title": "测试作品", "year": "2025", "tmdb": "900",
             "rating": "", "path": REL},
            {"id": "b", "title": "已有评分", "year": "2025", "tmdb": "901",
             "rating": "7.1", "path": REL + "-b"},
            {"id": "c", "title": "无 tmdb", "year": "2025", "tmdb": "",
             "rating": "", "path": REL + "-c"},
        ])
        plan = B.collect(meta, "k", get_json=self._get({"900": {
            "name": "测试作品", "first_air_date": "2025-07-05",
            "vote_average": 8.2, "vote_count": 20,
            "seasons": [{"season_number": 1, "air_date": "2025-07-05",
                         "episode_count": 12}]}}), workers=1)
        self.assertEqual(plan["works_missing"], 1)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["items"][0]["rating"], "8.2")

    def test_counts_skip_reasons_and_errors(self):
        meta = self._setup([
            {"id": "a", "title": "测试作品", "year": "2025", "tmdb": "900",
             "rating": "", "path": REL + "-a"},
            {"id": "b", "title": "别的作品", "year": "2025", "tmdb": "901",
             "rating": "", "path": REL + "-b"},
            {"id": "c", "title": "测试作品", "year": "2025", "tmdb": "902",
             "rating": "", "path": REL + "-c"},
            {"id": "d", "title": "测试作品", "year": "2025", "tmdb": "903",
             "rating": "", "path": REL + "-d"},
        ])
        mapping = {
            "900": {"name": "测试作品", "first_air_date": "2025-07-05",
                    "vote_average": 8.2, "vote_count": 20, "seasons": []},
            "901": {"name": "完全不同的名字", "first_air_date": "2025-07-05",
                    "vote_average": 8.2, "vote_count": 20, "seasons": []},
            "902": RuntimeError("TMDB HTTP 500"),
            "903": {"name": "测试作品", "first_air_date": "2025-07-05",
                    "vote_average": 8.2, "vote_count": 2, "seasons": []},
        }
        plan = B.collect(meta, "k", get_json=self._get(mapping), workers=1)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["skipped"].get("title_mismatch"), 1)
        self.assertEqual(plan["skipped"].get("below_min_votes"), 1)
        self.assertEqual(len(plan["errors"]), 1)

    def test_shared_tmdb_with_existing_rating_is_skipped(self):
        meta = self._setup([
            {"id": "a", "title": "测试作品", "year": "2025", "tmdb": "900",
             "rating": "6.9", "path": REL + "-a"},
            {"id": "b", "title": "测试作品 第二部分", "year": "2025", "tmdb": "900",
             "rating": "", "path": REL + "-b"},
        ])
        plan = B.collect(meta, "k", get_json=self._get({"900": {
            "name": "测试作品", "first_air_date": "2025-07-05",
            "vote_average": 8.4, "vote_count": 9, "seasons": []}}), workers=1)
        self.assertEqual(plan["count"], 0)
        self.assertEqual(plan["skipped"].get("shared_tmdb_rated"), 1)

    def test_limit_caps_items(self):
        works = [{"id": "w%d" % i, "title": "测试作品", "year": "2025",
                  "tmdb": str(900 + i), "rating": "",
                  "path": "%s-%d" % (REL, i)} for i in range(5)]
        meta = self._setup(works)
        mapping = {str(900 + i): {
            "name": "测试作品", "first_air_date": "2025-07-05",
            "vote_average": 7.0, "vote_count": 10, "seasons": []} for i in range(5)}
        plan = B.collect(meta, "k", get_json=self._get(mapping), workers=1, limit=2)
        self.assertEqual(plan["count"], 2)


class ApplyTest(unittest.TestCase):
    def _setup(self, nfo_text=NFO_EMPTY, rating=""):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        work_dir = meta / REL
        work_dir.mkdir(parents=True)
        (work_dir / "tvshow.nfo").write_text(nfo_text, encoding="utf-8")
        (meta / "catalog.json.gz").write_bytes(gzip.compress(json.dumps({"works": [{
            "id": "w1", "title": "测试作品", "year": "2025", "tmdb": "900",
            "rating": rating, "path": REL,
        }]}, ensure_ascii=False).encode()))
        return meta

    def _item(self, rating="8.4"):
        return {"work_id": "w1", "title": "测试作品", "year": "2025", "path": REL,
                "tmdb": "900", "tmdb_type": "tv", "rating": rating,
                "votes": 9, "source": "tmdb"}

    def test_apply_writes_catalog_nfo_and_provenance(self):
        meta = self._setup()
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_written"], 1)
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(cat["works"][0]["rating"], "8.4")
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("<rating>8.4</rating>", nfo)
        added = B.merge_provenance(meta / B.PROVENANCE, stats["applied"])
        self.assertEqual(added, 1)
        rows = json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["rating"], "8.4")
        self.assertEqual(rows[0]["tmdb"], 900)
        self.assertEqual(rows[0]["votes"], 9)
        self.assertEqual(rows[0]["field"], "rating")

    def test_apply_is_idempotent(self):
        meta = self._setup()
        B.apply_items(meta, [self._item()])
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 0)
        self.assertEqual(B.merge_provenance(meta / B.PROVENANCE, stats["applied"]), 0)

    def test_existing_rating_not_overwritten(self):
        meta = self._setup(rating="6.9")
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 0)
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(cat["works"][0]["rating"], "6.9")

    def test_nfo_with_existing_rating_untouched(self):
        meta = self._setup(nfo_text=NFO_RATED)
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_written"], 0)
        self.assertEqual(stats["nfo_skipped"].get("nfo_has_rating"), 1)
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("<rating>7.5</rating>", nfo)
        self.assertNotIn("<rating>8.4</rating>", nfo)

    def test_missing_nfo_still_updates_catalog(self):
        meta = self._setup()
        (meta / REL / "tvshow.nfo").unlink()
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_skipped"].get("no_nfo"), 1)

    def test_provenance_dedupes_by_path(self):
        meta = self._setup()
        B.merge_provenance(meta / B.PROVENANCE, [self._item()])
        B.merge_provenance(meta / B.PROVENANCE, [self._item()])
        rows = json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 1)


if __name__ == "__main__":
    unittest.main()
