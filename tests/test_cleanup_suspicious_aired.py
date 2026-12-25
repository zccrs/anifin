import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import cleanup_suspicious_aired as C


def _write_catalog(meta: Path, catalog: dict) -> None:
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8"), mtime=0))


def _read_catalog(meta: Path) -> dict:
    return json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))


class IsEarlyTest(unittest.TestCase):
    def test_boundary(self):
        self.assertTrue(C.is_early("2026", "2024-12-31"))   # 差 2 年
        self.assertTrue(C.is_early("2026", "2020-07-25"))
        self.assertFalse(C.is_early("2026", "2025-01-01"))  # 差 1 年仍可信
        self.assertFalse(C.is_early("2026", "2026-04-01"))
        self.assertFalse(C.is_early("2026", "2027-01-01"))  # 晚于作品年份不算 early
        self.assertFalse(C.is_early("", "2020-01-01"))
        self.assertFalse(C.is_early("未知", "2020-01-01"))
        self.assertFalse(C.is_early("2026", "2020-13-99"))  # 非法日期
        self.assertFalse(C.is_early("2026", ""))


class CleanupSuspiciousAiredTest(unittest.TestCase):
    def _build(self, d):
        meta = Path(d) / "meta"
        work = meta / "动漫" / "2026年-冬季番" / "测试作品 (2026)"
        season = work / "Season 01"
        season.mkdir(parents=True)
        (season / "Test - S01E01.nfo").write_text(
            "<episodedetails>\n  <title>第一集</title>\n</episodedetails>\n", encoding="utf-8")
        (season / "Test - S01E02.nfo").write_text(
            "<episodedetails>\n  <title>第二集</title>\n  <aired>2026-01-08</aired>\n</episodedetails>\n",
            encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "year": "2026",
            "path": "动漫/2026年-冬季番/测试作品 (2026)",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "aired": "2020-07-25"},          # early → 清
                {"ep": 2, "aired": "2019-01-01"},          # early 但 NFO 有 aired → 跳过
                {"ep": 3, "aired": "2026-02-01"},          # 正常 → 不动
                {"ep": 4, "aired": ""},                    # 空 → 不动
                {"ep": 5, "aired": "2025-01-01"},          # 差 1 年 → 不动
            ]}],
        }]}
        _write_catalog(meta, catalog)
        return meta

    def test_collect_only_early(self):
        with tempfile.TemporaryDirectory() as d:
            meta = self._build(d)
            res = C.collect(meta)
            self.assertEqual([i["episode"] for i in res["items"]], [1])
            self.assertEqual(res["works"], 1)
            self.assertEqual(res["nfo_has_aired"], 1)
            self.assertEqual(res["items"][0]["aired"], "2020-07-25")

    def test_apply_clears_and_backs_up(self):
        with tempfile.TemporaryDirectory() as d:
            meta = self._build(d)
            before = (meta / "catalog.json.gz").read_bytes()
            res = C.collect(meta)
            info = C.apply(meta, C.load_catalog(meta), res["items"], stamp="20261225-000000")
            self.assertEqual(info["cleared"], 1)
            self.assertEqual(info["provenance_rows"], 1)
            backup = Path(info["backup"]) / "catalog.json.gz"
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_bytes(), before)
            cat = _read_catalog(meta)
            eps = {e["ep"]: e for e in cat["works"][0]["seasons"][0]["episodes"]}
            self.assertEqual(eps[1]["aired"], "")
            self.assertEqual(eps[2]["aired"], "2019-01-01")   # NFO 有 aired → 保留
            self.assertEqual(eps[3]["aired"], "2026-02-01")
            self.assertEqual(eps[5]["aired"], "2025-01-01")
            rows = C.load_provenance(meta)
            self.assertEqual(rows[0]["episode"], 1)
            self.assertEqual(rows[0]["aired"], "2020-07-25")
            # 幂等
            self.assertEqual(C.collect(meta)["count"], 0)

    def test_restore_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            meta = self._build(d)
            res = C.collect(meta)
            C.apply(meta, C.load_catalog(meta), res["items"], stamp="20261225-000000")
            out = C.restore(meta)
            self.assertEqual(out["restored"], 1)
            cat = _read_catalog(meta)
            eps = {e["ep"]: e for e in cat["works"][0]["seasons"][0]["episodes"]}
            self.assertEqual(eps[1]["aired"], "2020-07-25")
            # 还原后 collect 又能看到（证明可逆）
            self.assertEqual(C.collect(meta)["count"], 1)

    def test_restore_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            meta = self._build(d)
            res = C.collect(meta)
            C.apply(meta, C.load_catalog(meta), res["items"], stamp="20261225-000000")
            cat = _read_catalog(meta)
            cat["works"][0]["seasons"][0]["episodes"][0]["aired"] = "2026-03-03"
            _write_catalog(meta, cat)
            out = C.restore(meta)
            self.assertEqual(out["restored"], 0)
            cat = _read_catalog(meta)
            self.assertEqual(cat["works"][0]["seasons"][0]["episodes"][0]["aired"], "2026-03-03")

    def test_limit(self):
        with tempfile.TemporaryDirectory() as d:
            meta = self._build(d)
            self.assertEqual(C.collect(meta, limit=1)["count"], 1)

    def test_missing_nfo_episode_still_cleared(self):
        """没有分集 NFO 的集（只有 strm 的占位集）也按 catalog 清。"""
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            meta.mkdir()
            _write_catalog(meta, {"works": [{
                "id": "w2", "title": "占位作品", "year": "2026", "path": "动漫/x/占位作品 (2026)",
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2018-04-01"}]}],
            }]})
            res = C.collect(meta)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["nfo_has_aired"], 0)
            info = C.apply(meta, C.load_catalog(meta), res["items"], stamp="20261225-000001")
            self.assertEqual(info["cleared"], 1)
            self.assertEqual(_read_catalog(meta)["works"][0]["seasons"][0]["episodes"][0]["aired"], "")


if __name__ == "__main__":
    unittest.main()
