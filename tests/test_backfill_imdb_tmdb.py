import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_imdb_tmdb as B  # noqa: E402

REL = "动漫/2025年-夏季番/测试作品 (2025)"
NFO_WITH_GENRE = (
    "<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<tv>\n"
    "  <title>测试作品</title>\n  <rating>7.1</rating>\n"
    "  <uniqueid type=\"tmdb\" default=\"true\">900</uniqueid>\n"
    "  <tmdbid>900</tmdbid>\n  <genre>动画</genre>\n</tv>\n"
)
NFO_NO_GENRE = "<tv>\n  <title>测试作品</title>\n</tv>\n"


def card_tv(imdb="tt1234567", names=("测试作品", "テスト作品"), seasons=None, year=2025):
    return {"kind": "tv", "names": list(names), "imdb": imdb,
            "seasons": seasons if seasons is not None
            else [{"season": 1, "year": 2025, "episodes": 12}],
            "year": year}


def card_movie(imdb="tt7654321", names=("测试电影",), year=2024):
    return {"kind": "movie", "names": list(names), "imdb": imdb,
            "seasons": [], "year": year}


def raw_tv(name="测试作品", original="テスト作品", first_air="2025-07-05",
           imdb="tt1234567", seasons=None):
    payload = {
        "name": name, "original_name": original, "first_air_date": first_air,
        "seasons": seasons if seasons is not None
        else [{"season_number": 1, "air_date": "2025-07-05", "episode_count": 12}],
    }
    if imdb is not None:
        payload["external_ids"] = {"imdb_id": imdb}
    else:
        payload["external_ids"] = {}
    return payload


def raw_movie(title="测试电影", release="2024-01-01", imdb="tt7654321"):
    payload = {"title": title, "release_date": release}
    if imdb is not None:
        payload["imdb_id"] = imdb
    return payload


class GuardRulesTest(unittest.TestCase):
    def test_title_exact_and_prefix_accepted(self):
        self.assertTrue(B.title_ok("测试作品", ["测试作品", "テスト"]))
        self.assertTrue(B.title_ok("测试作品 第二季", ["测试作品"]))
        self.assertTrue(B.title_ok("石纪元 科学与未来", ["石纪元"]))

    def test_title_unrelated_or_empty_rejected(self):
        self.assertFalse(B.title_ok("完全不同的作品", ["测试作品"]))
        self.assertFalse(B.title_ok("", ["测试作品"]))
        self.assertFalse(B.title_ok("测试作品", []))

    def test_year_guard_tv_accepts_any_season_within_one_year(self):
        self.assertTrue(B.year_guard("2026", card_tv(year=2024)))
        self.assertTrue(B.year_guard("2025", card_tv(
            seasons=[{"season": 1, "year": 2020, "episodes": 12},
                     {"season": 2, "year": 2025, "episodes": 12}], year=2020)))

    def test_year_guard_rejects_too_far_and_missing(self):
        self.assertFalse(B.year_guard("2026", card_tv(year=2018, seasons=[])))
        self.assertFalse(B.year_guard("", card_tv()))
        self.assertFalse(B.year_guard("2025", card_tv(seasons=[], year=None)))

    def test_year_guard_movie_uses_release_year(self):
        self.assertTrue(B.year_guard("2024", card_movie(year=2024)))
        self.assertFalse(B.year_guard("2021", card_movie(year=2024)))
        self.assertFalse(B.year_guard("2024", card_movie(year=None)))


class FetchCardTest(unittest.TestCase):
    def _get(self, kind_404=()):
        def get_json(url):
            if "/tv/" in url:
                if "tv" in kind_404:
                    raise RuntimeError("TMDB HTTP 404")
                return {"name": "测试作品", "original_name": "テスト作品",
                        "first_air_date": "2025-07-05",
                        "external_ids": {"imdb_id": "tt1234567"},
                        "seasons": [{"season_number": 1, "air_date": "2025-07-05",
                                     "episode_count": 12}]}
            if "movie" in kind_404:
                raise RuntimeError("TMDB HTTP 404")
            return {"title": "测试电影", "release_date": "2024-01-01",
                    "imdb_id": "tt7654321"}
        return get_json

    def test_tv_detail_reads_external_ids(self):
        card = B.fetch_card("900", "k", get_json=self._get())
        self.assertEqual(card["kind"], "tv")
        self.assertEqual(card["imdb"], "tt1234567")
        self.assertEqual(card["year"], 2025)
        self.assertEqual(card["seasons"], [{"season": 1, "year": 2025, "episodes": 12}])
        self.assertIn("测试作品", card["names"])

    def test_tv_404_falls_back_to_movie(self):
        card = B.fetch_card("900", "k", get_json=self._get(kind_404=("tv",)))
        self.assertEqual(card["kind"], "movie")
        self.assertEqual(card["imdb"], "tt7654321")
        self.assertEqual(card["seasons"], [])

    def test_non_404_error_propagates(self):
        def boom(url):
            raise RuntimeError("TMDB HTTP 500")
        with self.assertRaises(RuntimeError):
            B.fetch_card("900", "k", get_json=boom)

    def test_missing_imdb_returns_empty(self):
        def get_json(url):
            return {"name": "测试作品", "first_air_date": "2025-07-05",
                    "external_ids": {}, "seasons": []}
        self.assertEqual(B.fetch_card("900", "k", get_json=get_json)["imdb"], "")

    def test_requests_alternative_titles_and_reads_alt_names(self):
        seen = []

        def get_json(url):
            seen.append(url)
            return {"name": "测试作品", "original_name": "テスト作品",
                    "first_air_date": "2025-07-05",
                    "external_ids": {"imdb_id": "tt1234567"},
                    "alternative_titles": {"results": [
                        {"iso_3166_1": "CN", "title": "别名作品", "type": ""},
                        {"iso_3166_1": "US", "title": "   ", "type": ""},
                    ]},
                    "seasons": [{"season_number": 1, "air_date": "2025-07-05"}]}

        card = B.fetch_card("900", "k", get_json=get_json)
        self.assertTrue(seen and "append_to_response=external_ids,alternative_titles" in seen[0])
        self.assertEqual(card["alt_names"], ["别名作品"])

    def test_movie_alt_names_from_titles(self):
        def get_json(url):
            if "/tv/" in url:
                raise RuntimeError("TMDB HTTP 404")
            return {"title": "测试电影", "release_date": "2024-01-01",
                    "imdb_id": "tt7654321",
                    "alternative_titles": {"titles": [
                        {"iso_3166_1": "CN", "title": "别名电影"}]}}

        card = B.fetch_card("900", "k", get_json=get_json)
        self.assertEqual(card["kind"], "movie")
        self.assertEqual(card["alt_names"], ["别名电影"])


class ClassifyTest(unittest.TestCase):
    def _work(self, **kw):
        w = {"id": "w1", "title": "测试作品", "year": "2025", "tmdb": "900",
             "imdb": "", "episodes": 12, "path": REL}
        w.update(kw)
        return w

    def test_ok(self):
        reason, item = B.classify(self._work(), card_tv())
        self.assertEqual(reason, "ok")
        self.assertEqual(item["imdb"], "tt1234567")
        self.assertEqual(item["tmdb_type"], "tv")
        self.assertEqual(item["path"], REL)

    def test_title_mismatch(self):
        self.assertEqual(B.classify(self._work(title="别的作品"), card_tv())[0],
                         "title_mismatch")

    def test_year_mismatch(self):
        self.assertEqual(B.classify(self._work(year="2019"), card_tv())[0],
                         "year_mismatch")

    def test_no_imdb(self):
        self.assertEqual(B.classify(self._work(), card_tv(imdb=""))[0], "no_imdb")

    def test_bad_imdb_id(self):
        self.assertEqual(B.classify(self._work(), card_tv(imdb="nm123"))[0], "bad_imdb_id")

    def test_alias_title_accepted_and_marked(self):
        card = card_tv()
        card["alt_names"] = ["别名作品", "测试作品 别名"]
        reason, item = B.classify(self._work(title="别名作品"), card)
        self.assertEqual(reason, "ok")
        self.assertEqual(item["title_source"], "alt_title")
        self.assertEqual(item["imdb"], "tt1234567")

    def test_primary_name_marks_name_source(self):
        reason, item = B.classify(self._work(), card_tv())
        self.assertEqual(reason, "ok")
        self.assertEqual(item["title_source"], "name")

    def test_alias_prefix_only_still_rejected(self):
        card = card_tv(names=("原版名称",))
        card["alt_names"] = ["测试作品"]
        reason, _ = B.classify(self._work(title="测试作品外传"), card)
        self.assertEqual(reason, "title_mismatch")

    def test_unrelated_alias_rejected(self):
        card = card_tv()
        card["alt_names"] = ["完全无关的别名"]
        reason, _ = B.classify(self._work(title="别名作品"), card)
        self.assertEqual(reason, "title_mismatch")

    def test_alias_requires_year_guard(self):
        card = card_tv(year=2015, seasons=[{"season": 1, "year": 2015, "episodes": 12}])
        card["alt_names"] = ["别名作品"]
        reason, _ = B.classify(self._work(title="别名作品", year="2025"), card)
        self.assertEqual(reason, "year_mismatch")


class CollectTest(unittest.TestCase):
    def _setup(self, works):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        meta.mkdir()
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps({"works": works}, ensure_ascii=False).encode())
        )
        return meta

    def _get(self, mapping):
        """mapping: {tmdb_id: raw payload 或 Exception}；tv/movie 同 id 时都返回该 payload。"""
        def get_json(url):
            path = url.split("?")[0]
            for key, val in mapping.items():
                if path.endswith("/%s/%s" % ("tv", key)) or path.endswith("/%s/%s" % ("movie", key)):
                    if isinstance(val, Exception):
                        raise val
                    return val
            raise RuntimeError("TMDB HTTP 404")
        return get_json

    def test_skips_works_with_imdb_or_without_tmdb(self):
        meta = self._setup([
            {"id": "a", "title": "测试作品", "year": "2025", "tmdb": "900", "imdb": "",
             "path": REL},
            {"id": "b", "title": "已有 imdb", "year": "2025", "tmdb": "901",
             "imdb": "tt9999999", "path": REL},
            {"id": "c", "title": "无 tmdb", "year": "2025", "tmdb": "", "imdb": "",
             "path": REL},
        ])
        plan = B.collect(meta, "k", get_json=self._get({"900": raw_tv()}), workers=1)
        self.assertEqual(plan["works_missing"], 1)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["items"][0]["imdb"], "tt1234567")

    def test_counts_skip_reasons_and_errors(self):
        meta = self._setup([
            {"id": "a", "title": "测试作品", "year": "2025", "tmdb": "900",
             "imdb": "", "path": REL},
            {"id": "b", "title": "别的作品", "year": "2025", "tmdb": "901",
             "imdb": "", "path": REL},
            {"id": "c", "title": "测试作品", "year": "2025", "tmdb": "902",
             "imdb": "", "path": REL},
        ])
        mapping = {
            "900": raw_tv(),
            "901": raw_tv(name="别的完全不同的名字", original="別の作品"),
            "902": RuntimeError("TMDB HTTP 500"),
        }
        plan = B.collect(meta, "k", get_json=self._get(mapping), workers=1)
        self.assertEqual(plan["count"], 1)
        self.assertEqual(plan["skipped"].get("title_mismatch"), 1)
        self.assertEqual(len(plan["errors"]), 1)

    def test_limit_caps_items(self):
        works = [{"id": "w%d" % i, "title": "测试作品", "year": "2025", "tmdb": "900",
                  "imdb": "", "path": "%s-%d" % (REL, i)} for i in range(5)]
        meta = self._setup(works)
        plan = B.collect(meta, "k", get_json=self._get({"900": raw_tv()}),
                         workers=1, limit=2)
        self.assertEqual(plan["count"], 2)


class ApplyTest(unittest.TestCase):
    def _setup(self, nfo_text=NFO_WITH_GENRE):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        work_dir = meta / REL
        work_dir.mkdir(parents=True)
        (work_dir / "tvshow.nfo").write_text(nfo_text, encoding="utf-8")
        (meta / "catalog.json.gz").write_bytes(gzip.compress(json.dumps({"works": [{
            "id": "w1", "title": "测试作品", "year": "2025", "tmdb": "900",
            "imdb": "", "path": REL,
        }]}, ensure_ascii=False).encode()))
        return meta

    def _item(self, imdb="tt1234567"):
        return {"work_id": "w1", "title": "测试作品", "year": "2025", "path": REL,
                "tmdb": "900", "tmdb_type": "tv", "imdb": imdb, "source": "tmdb"}

    def test_apply_writes_catalog_nfo_and_provenance(self):
        meta = self._setup()
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_written"], 1)
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(cat["works"][0]["imdb"], "tt1234567")
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn('  <uniqueid type="imdb">tt1234567</uniqueid>\n'
                      '  <imdbid>tt1234567</imdbid>\n', nfo)
        # imdb 区块写在 <genre> 之前，tmdb 行之后
        self.assertLess(nfo.index("<tmdbid>900</tmdbid>"), nfo.index("<imdbid>"))
        self.assertLess(nfo.index("<imdbid>"), nfo.index("<genre>"))
        added = B.merge_provenance(meta / B.PROVENANCE, stats["applied"])
        self.assertEqual(added, 1)
        rows = json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["imdb"], "tt1234567")
        self.assertEqual(rows[0]["tmdb"], 900)

    def test_apply_is_idempotent(self):
        meta = self._setup()
        B.apply_items(meta, [self._item()])
        again = B.apply_items(meta, [self._item()])
        self.assertEqual(again["catalog"], 0)
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertEqual(nfo.count("<imdbid>"), 1)
        prov = meta / B.PROVENANCE
        self.assertEqual(B.merge_provenance(prov, [self._item()]), 1)
        self.assertEqual(B.merge_provenance(prov, [self._item()]), 0)

    def test_nfo_without_genre_inserts_before_closing_tag(self):
        meta = self._setup(nfo_text=NFO_NO_GENRE)
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["nfo_written"], 1)
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertLess(nfo.index("<imdbid>"), nfo.index("</tv>"))

    def test_existing_nfo_imdb_not_duplicated(self):
        nfo_text = NFO_WITH_GENRE.replace(
            "  <genre>", '  <imdbid>tt1111111</imdbid>\n  <genre>')
        meta = self._setup(nfo_text=nfo_text)
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_written"], 0)
        self.assertEqual(stats["nfo_skipped"].get("has_imdb"), 1)
        nfo = (meta / REL / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertEqual(nfo.count("<imdbid>"), 1)

    def test_work_without_nfo_still_updates_catalog(self):
        meta = self._setup()
        (meta / REL / "tvshow.nfo").unlink()
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 1)
        self.assertEqual(stats["nfo_skipped"].get("no_nfo"), 1)

    def test_provenance_marks_alias_rows_only(self):
        meta = self._setup()
        item = self._item()
        item["title_source"] = "alt_title"
        stats = B.apply_items(meta, [item])
        added = B.merge_provenance(meta / B.PROVENANCE, stats["applied"])
        self.assertEqual(added, 1)
        rows = json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(rows[0]["title_source"], "alt_title")
        # 主名命中的行不带 title_source，且与旧格式一致可幂等
        name_item = self._item(imdb="tt1234567")
        name_item["path"] = REL + "-2"
        self.assertEqual(B.merge_provenance(meta / B.PROVENANCE, [name_item]), 1)
        rows = json.loads((meta / B.PROVENANCE).read_text(encoding="utf-8"))
        by_path = {r["path"]: r for r in rows}
        self.assertNotIn("title_source", by_path[REL + "-2"])
        self.assertEqual(by_path[REL]["title_source"], "alt_title")

    def test_existing_catalog_imdb_not_overwritten(self):
        meta = self._setup()
        cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        cat["works"][0]["imdb"] = "tt0000001"
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(cat, ensure_ascii=False).encode()))
        stats = B.apply_items(meta, [self._item()])
        self.assertEqual(stats["catalog"], 0)
        now = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        self.assertEqual(now["works"][0]["imdb"], "tt0000001")


if __name__ == "__main__":
    unittest.main()
