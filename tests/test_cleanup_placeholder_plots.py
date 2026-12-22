import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import cleanup_placeholder_plots as C

PH = "暂无英文版的简介，请添加内容帮助我们完善数据库。"


class CleanupPlaceholderPlotsTest(unittest.TestCase):
    def _build(self, d):
        meta = Path(d) / "meta"
        work = meta / "动漫" / "2026年-冬季番" / "测试作品 (2026)"
        season = work / "Season 01"
        season.mkdir(parents=True)
        (season / "Test - S01E01.nfo").write_text(
            "\ufeff<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<episodedetails>\n"
            "  <plot>%s</plot>\n  <title>第一集</title>\n</episodedetails>\n" % PH,
            encoding="utf-8")
        (season / "Test - S01E02.nfo").write_text(
            "<episodedetails>\n  <plot>真实简介，保留。</plot>\n</episodedetails>\n",
            encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": "动漫/2026年-冬季番/测试作品 (2026)",
            "plot": PH,
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "plot": PH},
                {"ep": 2, "plot": "真实简介，保留。"},
                {"ep": 3, "plot": ""},
            ]}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, season

    def test_is_placeholder(self):
        self.assertTrue(C.is_placeholder(PH))
        self.assertTrue(C.is_placeholder("  暂无简介  "))
        self.assertFalse(C.is_placeholder(""))
        self.assertFalse(C.is_placeholder(None))
        self.assertFalse(C.is_placeholder("真实简介"))
        self.assertFalse(C.is_placeholder("这部作品暂无续作计划。"))

    def test_strip_nfo(self):
        text = "<episodedetails>\n  <plot>%s</plot>\n  <title>x</title>\n</episodedetails>\n" % PH
        new = C.strip_placeholder_plot_nfo(text)
        self.assertNotIn("<plot>", new)
        self.assertIn("<title>x</title>", new)
        self.assertIsNone(C.strip_placeholder_plot_nfo(
            "<episodedetails>\n  <plot>真实简介</plot>\n</episodedetails>\n"))
        self.assertIsNone(C.strip_placeholder_plot_nfo("<episodedetails></episodedetails>"))

    def test_collect_and_apply(self):
        with tempfile.TemporaryDirectory() as d:
            meta, season = self._build(d)
            res = C.collect(meta)
            eps = sorted(i["episode"] for i in res["items"] if i["kind"] == "episode")
            self.assertEqual(eps, [1])
            self.assertEqual([i["kind"] for i in res["items"] if i["kind"] == "work"], ["work"])
            applied = C.apply_all(meta, res["items"])
            self.assertEqual(applied, {"catalog_cleared": 2, "nfo_cleared": 1})
            t1 = (season / "Test - S01E01.nfo").read_text(encoding="utf-8")
            self.assertNotIn("暂无英文版", t1)
            self.assertIn("<title>第一集</title>", t1)
            t2 = (season / "Test - S01E02.nfo").read_text(encoding="utf-8")
            self.assertIn("真实简介，保留。", t2)
            cat = C.load_catalog(meta)
            w = cat["works"][0]
            self.assertEqual(w["plot"], "")
            self.assertEqual([e["plot"] for e in w["seasons"][0]["episodes"]],
                             ["", "真实简介，保留。", ""])
            # 幂等：再跑一遍应当没有待清理项
            self.assertEqual(C.collect(meta)["count"], 0)


if __name__ == "__main__":
    unittest.main()
