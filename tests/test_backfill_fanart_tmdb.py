import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_fanart_tmdb as F

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


def _catalog(works):
    return {"works": works}


class TmdbFanartTest(unittest.TestCase):
    def test_api_key_from_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"tmdb": {"api_key": "k" * 32}}), encoding="utf-8")
            old = os.environ.pop("TMDB_API_KEY", None)
            try:
                self.assertEqual(F.tmdb_api_key(str(cfg)), "k" * 32)
            finally:
                if old is not None:
                    os.environ["TMDB_API_KEY"] = old

    def test_fetch_card_falls_back_to_movie_after_tv_404(self):
        calls = []

        def get_json(url):
            calls.append(url)
            if "/tv/" in url:
                raise RuntimeError("TMDB HTTP 404")
            return {"title": "剧场版", "release_date": "2024-03-01", "backdrop_path": "/b.jpg"}

        card = F.fetch_card("123", "KEY", get_json=get_json)
        self.assertEqual(card["backdrop"], "/b.jpg")
        self.assertEqual(card["year"], "2024")
        self.assertEqual(card["names"], ["剧场版"])
        self.assertEqual(len(calls), 2)

    def test_fetch_card_returns_none_when_both_404(self):
        def get_json(url):
            raise RuntimeError("TMDB HTTP 404")

        self.assertIsNone(F.fetch_card("123", "KEY", get_json=get_json))

    def test_fetch_card_propagates_non_404_error(self):
        def get_json(url):
            raise RuntimeError("TMDB HTTP 500")

        with self.assertRaises(RuntimeError):
            F.fetch_card("123", "KEY", get_json=get_json)

    def test_title_matches_exact_and_strip_season_only(self):
        self.assertTrue(F.title_matches("天穗之咲稻姬", ["天穗之咲稻姬"], "2024", "2024"))
        self.assertTrue(F.title_matches("凡人修仙传 第三季", ["凡人修仙传"], "2023", "2023"))
        # 包含关系不算：避免把外传/日剧版/另一季的海报当成本作
        self.assertFalse(F.title_matches("北斗神拳", ["北斗神拳 拳王军杂兵们的挽歌"], "2026", "2026"))
        self.assertFalse(F.title_matches("时光代理人 第二季", ["时光代理人日剧版"], "2026", "2026"))
        # 年份相差超过 1 年跳过
        self.assertFalse(F.title_matches("某番", ["某番"], "2024", "2019"))

    def test_collect_skips_existing_and_bad_titles(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            works = [
                {"id": "1", "title": "已有图", "year": "2024", "tmdb": "10", "path": "动漫/a"},
                {"id": "2", "title": "无tmdb", "year": "2024", "tmdb": "", "path": "动漫/b"},
                {"id": "3", "title": "目标番", "year": "2024", "tmdb": "30", "path": "动漫/c"},
                {"id": "4", "title": "标题不符", "year": "2024", "tmdb": "40", "path": "动漫/d"},
                {"id": "5", "title": "没有背景图", "year": "2024", "tmdb": "50", "path": "动漫/e"},
            ]
            for w in works:
                (root / w["path"]).mkdir(parents=True)
            (root / "动漫/a/fanart.jpg").write_bytes(JPEG)
            (root / "catalog.json.gz").write_bytes(
                __import__("gzip").compress(json.dumps(_catalog(works), ensure_ascii=False).encode("utf-8")))

            def get_json(url):
                if "/30?" in url:
                    return {"name": "目标番", "first_air_date": "2024-01-01", "backdrop_path": "/c.jpg"}
                if "/40?" in url:
                    return {"name": "完全不同的番", "first_air_date": "2024-01-01", "backdrop_path": "/d.jpg"}
                if "/50?" in url:
                    return {"name": "没有背景图", "first_air_date": "2024-01-01", "backdrop_path": None}
                raise RuntimeError("TMDB HTTP 404")

            plan = F.collect(root, "KEY", get_json=get_json, workers=1)
            self.assertEqual([it["path"] for it in plan["items"]], ["动漫/c"])
            self.assertEqual(plan["items"][0]["backdrop"], "/c.jpg")
            self.assertEqual(plan["works_missing"], 3)
            self.assertEqual(len(plan["skipped_title"]), 1)
            self.assertEqual(len(plan["skipped_nobackdrop"]), 1)

    def test_collect_respects_limit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            works = []
            for i in range(5):
                works.append({"id": str(i), "title": "番%d" % i, "year": "2024",
                              "tmdb": str(100 + i), "path": "动漫/%d" % i})
                (root / works[-1]["path"]).mkdir(parents=True)
            (root / "catalog.json.gz").write_bytes(
                __import__("gzip").compress(json.dumps(_catalog(works), ensure_ascii=False).encode("utf-8")))

            def get_json(url):
                for i in range(5):
                    if "/%d?" % (100 + i) in url:
                        return {"name": "番%d" % i, "first_air_date": "2024-01-01",
                                "backdrop_path": "/%d.jpg" % i}
                raise RuntimeError("TMDB HTTP 404")

            plan = F.collect(root, "KEY", get_json=get_json, limit=2, workers=1)
            self.assertEqual(plan["count"], 2)


    def test_fetch_card_collects_season_years(self):
        def get_json(url):
            return {"name": "王者天下", "first_air_date": "2012-06-04",
                    "backdrop_path": "/b.jpg",
                    "seasons": [{"season_number": 1, "air_date": "2012-06-04"},
                                {"season_number": 5, "air_date": "2024-01-07"},
                                {"season_number": 6, "air_date": None}]}

        card = F.fetch_card("46437", "KEY", get_json=get_json)
        self.assertEqual(card["year"], "2012")
        self.assertEqual(card["years"], ["2012", "2024"])

    def test_card_year_matches_uses_any_season_year(self):
        card = {"year": "2012", "years": ["2012", "2024"]}
        # 分季条目：作品年份是第五季的 2024，首播年 2012 差太远但分季年对得上
        self.assertTrue(F.card_year_matches("2024", card))
        self.assertTrue(F.card_year_matches("2023", card))
        self.assertFalse(F.card_year_matches("2019", card))
        # 老数据没有 years 时回退单个 year
        self.assertTrue(F.card_year_matches("2024", {"year": "2024"}))
        self.assertFalse(F.card_year_matches("2020", {"year": "2024"}))
        # 任一侧缺年份不拦（沿用旧行为）
        self.assertTrue(F.card_year_matches("", card))
        self.assertTrue(F.card_year_matches("2024", {}))

    def test_collect_accepts_season_entry_via_tmdb_season_year(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            works = [{"id": "1", "title": "王者天下 第五季", "year": "2024",
                      "tmdb": "46437", "path": "动漫/a"},
                     {"id": "2", "title": "年份不符番", "year": "2024",
                      "tmdb": "20", "path": "动漫/b"}]
            for w in works:
                (root / w["path"]).mkdir(parents=True)
            (root / "catalog.json.gz").write_bytes(
                __import__("gzip").compress(json.dumps(_catalog(works), ensure_ascii=False).encode("utf-8")))

            def get_json(url):
                if "/46437?" in url:
                    return {"name": "王者天下", "first_air_date": "2012-06-04",
                            "backdrop_path": "/k.jpg",
                            "seasons": [{"air_date": "2012-06-04"}, {"air_date": "2024-01-07"}]}
                if "/20?" in url:
                    return {"name": "年份不符番", "first_air_date": "2010-01-01",
                            "backdrop_path": "/x.jpg",
                            "seasons": [{"air_date": "2010-01-01"}]}
                raise RuntimeError("TMDB HTTP 404")

            plan = F.collect(root, "KEY", get_json=get_json, workers=1)
            self.assertEqual([it["path"] for it in plan["items"]], ["动漫/a"])
            self.assertEqual(len(plan["skipped_year"]), 1)
            self.assertEqual(plan["skipped_year"][0]["title"], "年份不符番")


    def test_fetch_card_collects_alternative_titles(self):
        seen = []

        def get_json(url):
            seen.append(url)
            return {"name": "主标题", "first_air_date": "2024-07-01",
                    "backdrop_path": "/b.jpg",
                    "alternative_titles": {"results": [
                        {"iso_3166_1": "CN", "title": "别名一"},
                        {"iso_3166_1": "TW", "title": "  "},
                        {"iso_3166_1": "JP", "title": "別名二"},
                    ]}}

        card = F.fetch_card("321", "KEY", get_json=get_json)
        self.assertEqual(card["alt_names"], ["别名一", "別名二"])
        self.assertEqual(card["names"], ["主标题"])
        self.assertEqual(len(seen), 1)
        self.assertIn("append_to_response=alternative_titles", seen[0])
        self.assertNotIn("KEY", seen[0].replace("key=KEY", ""))

    def test_fetch_card_reads_movie_alternative_titles(self):
        seen = []

        def get_json(url):
            seen.append(url)
            if "/tv/" in url:
                raise RuntimeError("TMDB HTTP 404")
            return {"title": "剧场版", "release_date": "2020-10-16", "backdrop_path": "/m.jpg",
                    "alternative_titles": {"titles": [{"title": "剧场版 别名"}]}}

        card = F.fetch_card("777", "KEY", get_json=get_json)
        self.assertEqual(card["alt_names"], ["剧场版 别名"])
        self.assertEqual(card["names"], ["剧场版"])
        self.assertTrue(all("append_to_response=alternative_titles" in u for u in seen))

    def test_alt_names_ignores_missing_block(self):
        self.assertEqual(F.alt_names({}), [])
        self.assertEqual(F.alt_names({"alternative_titles": None}), [])
        self.assertEqual(F.alt_names({"alternative_titles": {"results": [None, {"title": ""}]}}), [])

    def test_collect_accepts_alternative_title_match(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            works = [{"id": "1", "title": "别名番", "year": "2024", "tmdb": "60", "path": "动漫/a"},
                     {"id": "2", "title": "完全无关番", "year": "2024", "tmdb": "70", "path": "动漫/b"}]
            for w in works:
                (root / w["path"]).mkdir(parents=True)
            (root / "catalog.json.gz").write_bytes(
                __import__("gzip").compress(json.dumps(_catalog(works), ensure_ascii=False).encode("utf-8")))

            def get_json(url):
                if "/60?" in url:
                    return {"name": "主标题", "first_air_date": "2024-04-01",
                            "backdrop_path": "/a.jpg",
                            "alternative_titles": {"results": [{"title": "别名番"}]}}
                if "/70?" in url:
                    return {"name": "另一个作品", "first_air_date": "2024-04-01",
                            "backdrop_path": "/b.jpg",
                            "alternative_titles": {"results": [{"title": "别的别名"}]}}
                raise RuntimeError("TMDB HTTP 404")

            plan = F.collect(root, "KEY", get_json=get_json, workers=1)
            self.assertEqual([it["path"] for it in plan["items"]], ["动漫/a"])
            self.assertEqual(plan["items"][0]["title_source"], "alt_title")
            self.assertEqual(len(plan["skipped_title"]), 1)

    def test_collect_marks_primary_name_match(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            works = [{"id": "1", "title": "目标番", "year": "2024", "tmdb": "30", "path": "动漫/c"}]
            (root / "动漫/c").mkdir(parents=True)
            (root / "catalog.json.gz").write_bytes(
                __import__("gzip").compress(json.dumps(_catalog(works), ensure_ascii=False).encode("utf-8")))

            def get_json(url):
                if "/30?" in url:
                    return {"name": "目标番", "first_air_date": "2024-01-01",
                            "backdrop_path": "/c.jpg",
                            "alternative_titles": {"results": [{"title": "别番"}]}}
                raise RuntimeError("TMDB HTTP 404")

            plan = F.collect(root, "KEY", get_json=get_json, workers=1)
            self.assertEqual(len(plan["items"]), 1)
            self.assertEqual(plan["items"][0]["title_source"], "name")

    def test_write_provenance_keeps_alt_title_source_only_for_alt(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("a", "b"):
                (root / name).mkdir()
                (root / name / "fanart.jpg").write_bytes(JPEG)
            dest = root / "provenance" / "tmdb_fanart.json"
            F.write_provenance(root, [
                {"path": "a", "tmdb": "60", "backdrop": "/a.jpg", "title_source": "alt_title"},
                {"path": "b", "tmdb": "70", "backdrop": "/b.jpg", "title_source": "name"},
            ])
            rows = {r["path"]: r for r in json.loads(dest.read_text(encoding="utf-8"))}
            self.assertEqual(rows["a"].get("title_source"), "alt_title")
            self.assertNotIn("title_source", rows["b"])


class FanartWriteTest(unittest.TestCase):
    def test_save_writes_jpeg_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            n = F.save_fanart(wd, "u", fetch=lambda u: JPEG)
            self.assertEqual(n, len(JPEG))
            self.assertEqual((wd / "fanart.jpg").read_bytes(), JPEG)
            self.assertEqual(F.save_fanart(wd, "u", fetch=lambda u: JPEG), 0)

    def test_save_rejects_non_jpeg_and_fetch_error(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            self.assertEqual(F.save_fanart(wd, "u", fetch=lambda u: b"<html>"), 0)
            self.assertFalse((wd / "fanart.jpg").exists())

            def boom(u):
                raise RuntimeError("network")

            self.assertEqual(F.save_fanart(wd, "u", fetch=boom), 0)

    def test_apply_items_respects_limit_and_counts(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("a", "b", "c"):
                (root / name).mkdir()
            items = [{"path": "a", "backdrop": "/a.jpg"},
                     {"path": "b", "backdrop": "/b.jpg"},
                     {"path": "c", "backdrop": "/c.jpg"}]
            stats = F.apply_items(root, items, workers=2, limit=2, fetch=lambda u: JPEG)
            self.assertEqual(stats["planned"], 2)
            self.assertEqual(stats["written"], 2)
            self.assertEqual(stats["failed"], 0)
            self.assertEqual(len(list(root.glob("*/fanart.jpg"))), 2)

    def test_apply_items_counts_validation_failure(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a").mkdir()
            items = [{"path": "a", "backdrop": "/a.jpg"}]
            stats = F.apply_items(root, items, workers=1, fetch=lambda u: b"not-jpeg")
            self.assertEqual(stats["written"], 0)
            self.assertEqual(stats["failed"], 1)

    def test_write_provenance_merges_by_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a").mkdir()
            (root / "a/fanart.jpg").write_bytes(JPEG)
            dest = root / "provenance" / "tmdb_fanart.json"
            dest.parent.mkdir()
            dest.write_text(json.dumps([{"path": "old", "tmdb": 1, "backdrop": "/old.jpg"}]),
                            encoding="utf-8")
            n = F.write_provenance(root, [{"path": "a", "tmdb": "30", "backdrop": "/a.jpg"},
                                          {"path": "missing", "tmdb": "31", "backdrop": "/m.jpg"}])
            self.assertEqual(n, 2)
            rows = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual([r["path"] for r in rows], ["a", "old"])
            self.assertEqual(rows[0]["tmdb"], 30)


class FanartBytesTest(unittest.TestCase):
    def test_fetch_bytes_delegates_to_tmdb_http(self):
        with mock.patch.object(F.tmdb_http, "get_bytes", return_value=JPEG) as gb:
            self.assertEqual(F.fetch_bytes("https://image.tmdb.org/t/p/original/b.jpg"), JPEG)
        self.assertEqual(gb.call_args.kwargs.get("max_bytes"), F.MAX_BYTES)
        self.assertEqual(gb.call_args.kwargs.get("attempts"), 3)

    def test_fetch_bytes_too_large_is_runtime_error(self):
        with mock.patch.object(F.tmdb_http, "get_bytes", side_effect=ValueError("image too large")):
            with self.assertRaises(RuntimeError) as cm:
                F.fetch_bytes("https://image.tmdb.org/x.jpg")
        self.assertIn("too large", str(cm.exception))

    def test_fetch_bytes_failure_is_runtime_error(self):
        with mock.patch.object(F.tmdb_http, "get_bytes", side_effect=RuntimeError("image download failed: EOFError")):
            with self.assertRaises(RuntimeError):
                F.fetch_bytes("https://image.tmdb.org/x.jpg")


if __name__ == "__main__":
    unittest.main()
