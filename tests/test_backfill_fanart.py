import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_fanart as F

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


class FanartMatchTest(unittest.TestCase):
    def _detail(self, **kw):
        d = {"ids": {"anilist": 100}, "titles": {"romaji": "Test Show 2nd Season"},
             "bangumi": {"name_cn": "测试番 第二季", "name": "测试番"},
             "season_year": 2024, "episodes": 12,
             "images": {"banner": "https://img/banner.jpg"}}
        d.update(kw)
        return d

    def _work(self, **kw):
        w = {"id": "w1", "title": "测试番 第二季", "year": "2024", "path": "动漫/测试番",
             "seasons": [{"season": 2, "episodes": [{"ep": i, "aired": "2024-01-01"} for i in range(12)]}]}
        w.update(kw)
        return w

    def test_strict_match_accepts_title_year_episode(self):
        m = F.strict_match(self._work(), self._work()["seasons"][0], [(100, self._detail())])
        self.assertEqual(m, (100, "https://img/banner.jpg"))

    def test_strict_match_rejects_wrong_year_or_episode(self):
        d = self._detail(season_year=2020)
        self.assertIsNone(F.strict_match(self._work(), self._work()["seasons"][0], [(100, d)]))
        d = self._detail(episodes=13)
        self.assertIsNone(F.strict_match(self._work(), self._work()["seasons"][0], [(100, d)]))

    def test_strict_match_rejects_ambiguous_candidates(self):
        a = self._detail()
        b = self._detail()
        b["ids"] = {"anilist": 200}
        self.assertIsNone(F.strict_match(self._work(), self._work()["seasons"][0],
                                         [(100, a), (200, b)]))

    def test_strict_match_skips_without_banner(self):
        d = self._detail(images={})
        self.assertIsNone(F.strict_match(self._work(), self._work()["seasons"][0], [(100, d)]))

    def test_build_plan_skips_existing_fanart_and_multi_season(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "meta"
            mi = Path(d) / "mi"
            (mi / "anime" / "0" / "100").mkdir(parents=True)
            (mi / "anime" / "0" / "100" / "index.json").write_text(
                json.dumps(self._detail(), ensure_ascii=False), encoding="utf-8")
            (root / "动漫" / "有图").mkdir(parents=True)
            (root / "动漫" / "无图").mkdir(parents=True)
            (root / "动漫" / "多季").mkdir(parents=True)
            (root / "动漫" / "有图" / "fanart.jpg").write_bytes(JPEG)
            catalog = {"works": [
                {"id": "1", "title": "测试番 第二季", "year": "2024", "path": "动漫/有图",
                 "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(12)]}]},
                {"id": "2", "title": "测试番 第二季", "year": "2024", "path": "动漫/无图",
                 "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(12)]}]},
                {"id": "3", "title": "测试番 第二季", "year": "2024", "path": "动漫/多季",
                 "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(12)]},
                             {"season": 2, "episodes": [{"ep": i} for i in range(12)]}]},
            ]}
            (root / "catalog.json.gz").write_bytes(F.M.gzip.compress(
                json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            plan = F.build_plan(root, mi)
            self.assertEqual([p["path"] for p in plan], ["动漫/无图"])
            self.assertEqual(plan[0]["anilist"], 100)


class FanartWriteTest(unittest.TestCase):
    def test_save_writes_jpeg_and_skips_existing(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            n = F.save_fanart(wd, "u", fetch=lambda u: JPEG)
            self.assertEqual(n, len(JPEG))
            self.assertEqual((wd / "fanart.jpg").read_bytes(), JPEG)
            self.assertEqual(F.save_fanart(wd, "u", fetch=lambda u: JPEG), 0)

    def test_save_rejects_non_jpeg(self):
        with tempfile.TemporaryDirectory() as d:
            wd = Path(d)
            self.assertEqual(F.save_fanart(wd, "u", fetch=lambda u: b"<html>"), 0)
            self.assertFalse((wd / "fanart.jpg").exists())

    def test_save_handles_fetch_error(self):
        with tempfile.TemporaryDirectory() as d:
            def boom(u):
                raise RuntimeError("network")
            self.assertEqual(F.save_fanart(Path(d), "u", fetch=boom), 0)

    def test_apply_plan_respects_limit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for name in ("a", "b"):
                (root / name).mkdir()
            plan = [{"path": "a", "banner": "u"}, {"path": "b", "banner": "u"}]
            stats = F.apply_plan(root, plan, workers=2, limit=1, fetch=lambda u: JPEG)
            self.assertEqual(stats["written"], 1)
            self.assertEqual(len(list(root.glob("*/fanart.jpg"))), 1)


class FanartBytesTest(unittest.TestCase):
    def test_fetch_bytes_delegates_to_tmdb_http(self):
        from unittest import mock
        with mock.patch.object(F.tmdb_http, "get_bytes", return_value=JPEG) as gb:
            self.assertEqual(F.fetch_bytes("https://img/banner.jpg"), JPEG)
        kwargs = gb.call_args.kwargs
        self.assertEqual(kwargs.get("label"), "AniList")
        self.assertEqual(kwargs.get("max_bytes"), F.MAX_BYTES)
        self.assertEqual(kwargs.get("attempts"), 3)
        self.assertEqual(kwargs.get("ua"), F.UA)

    def test_fetch_bytes_too_large_is_runtime_error(self):
        from unittest import mock
        with mock.patch.object(F.tmdb_http, "get_bytes", side_effect=ValueError("image too large")):
            with self.assertRaises(RuntimeError) as cm:
                F.fetch_bytes("https://img/banner.jpg")
        self.assertIn("too large", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
