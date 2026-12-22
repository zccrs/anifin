import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_thumbs as B


class BackfillEpisodeThumbsTest(unittest.TestCase):
    def _build(self, d):
        base = Path(d)
        meta = base / "meta"
        lib = base / "lib"
        rel = "动漫/2026年-冬季番/测试作品 (2026)"
        work = meta / rel
        season = work / "Season 01"
        season.mkdir(parents=True)
        (season / "Test - S01E01 - [Group] 1080p.nfo").write_text("<episodedetails/>", encoding="utf-8")
        (season / "Test - S01E02 - [Group] 1080p.nfo").write_text("<episodedetails/>", encoding="utf-8")
        (season / "Test - S01E03 - [Group] 1080p.nfo").write_text("<episodedetails/>", encoding="utf-8")
        # 本地库：用「新番点播/」路径，验证回退查找；E01 有剧照，E02 只有非 thumb 图，E03 只有 E03x 干扰名
        lib_season = lib / "新番点播" / "2026年-冬季番" / "测试作品 (2026)" / "Season 01"
        lib_season.mkdir(parents=True)
        (lib_season / "Test - S01E01-thumb.jpg").write_bytes(b"JPGDATA")
        (lib_season / "Test - S01E02-poster.jpg").write_bytes(b"NOPE")
        (lib_season / "Test - S01E030-thumb.jpg").write_bytes(b"WRONGEP")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": rel,
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "thumb": ""},
                {"ep": 2, "thumb": ""},
                {"ep": 3, "thumb": ""},
                {"ep": 1, "thumb": "Season 01/existing-thumb.webp"},
            ]}],
        }]}
        (meta / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, lib, season

    def test_collect_matches_only_existing_thumb(self):
        with tempfile.TemporaryDirectory() as d:
            meta, lib, _ = self._build(d)
            res = B.collect(meta, lib)
            self.assertEqual(res["count"], 1)
            item = res["items"][0]
            self.assertEqual((item["season"], item["episode"]), (1, 1))
            self.assertEqual(item["thumb"], "Season 01/Test - S01E01 - [Group] 1080p-thumb.webp")
            self.assertEqual(res["works_without_library"], 0)

    def test_apply_writes_file_and_catalog_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            meta, lib, season = self._build(d)
            calls = []

            def fake_convert(src, dest, **kw):
                calls.append((Path(src).name, Path(dest).name))
                Path(dest).parent.mkdir(parents=True, exist_ok=True)
                Path(dest).write_bytes(b"RIFFxxxxWEBP")

            res = B.collect(meta, lib)
            stats = B.apply_all(meta, res["items"], convert=fake_convert)
            self.assertEqual(stats["written"], 1)
            self.assertEqual(stats["updated_fields"], 1)
            self.assertEqual(calls, [("Test - S01E01-thumb.jpg",
                                      "Test - S01E01 - [Group] 1080p-thumb.webp")])
            dest = season / "Test - S01E01 - [Group] 1080p-thumb.webp"
            self.assertTrue(dest.exists())
            cat = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
            eps = cat["works"][0]["seasons"][0]["episodes"]
            self.assertEqual(eps[0]["thumb"], "Season 01/Test - S01E01 - [Group] 1080p-thumb.webp")
            # 已有 thumb 的同集条目不被覆盖
            self.assertEqual(eps[3]["thumb"], "Season 01/existing-thumb.webp")
            # 幂等：第二次 collect 应为 0 条
            self.assertEqual(B.collect(meta, lib)["count"], 0)

    def test_reuses_existing_target_file(self):
        with tempfile.TemporaryDirectory() as d:
            meta, lib, season = self._build(d)
            dest = season / "Test - S01E01 - [Group] 1080p-thumb.webp"
            dest.write_bytes(b"RIFFxxxxWEBP")

            def boom(*a, **kw):
                raise AssertionError("已存在的目标文件不应重新编码")

            stats = B.apply_all(meta, B.collect(meta, lib)["items"], convert=boom)
            self.assertEqual(stats["written"], 0)
            self.assertEqual(stats["reused"], 1)
            self.assertEqual(stats["updated_fields"], 1)

    def test_episode_number_not_prefix_matched(self):
        self.assertIsNone(B._ep_pattern(1, 1).search("Show - S01E010"))
        self.assertIsNotNone(B._ep_pattern(1, 10).search("Show - S01E10"))


if __name__ == "__main__":
    unittest.main()
