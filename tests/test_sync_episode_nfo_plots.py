import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import sync_episode_nfo_plots as S


class SyncEpisodeNfoPlotsTest(unittest.TestCase):
    def _build(self, d):
        meta = Path(d) / "meta"
        work = meta / "动漫" / "2026年-冬季番" / "测试作品 (2026)"
        season = work / "Season 01"
        season.mkdir(parents=True)
        (season / "Test - S01E01.nfo").write_text(
            "\ufeff<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<episodedetails>\n  <title>第一集</title>\n</episodedetails>\n",
            encoding="utf-8")
        (season / "Test - S01E02.nfo").write_text(
            "<episodedetails>\n  <plot>暂无英文版的简介，请添加内容帮助我们完善数据库。</plot>\n</episodedetails>\n",
            encoding="utf-8")
        (season / "Test - S01E03.nfo").write_text(
            "<episodedetails>\n  <plot>已有真实简介，不要覆盖。</plot>\n</episodedetails>\n",
            encoding="utf-8")
        (season / "Test - S01E06.nfo").write_text(
            "<episodedetails>\n  <plot />\n  <title>第六集</title>\n</episodedetails>\n",
            encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": "动漫/2026年-冬季番/测试作品 (2026)",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "plot": "真实简介 A&B <强调>"},
                {"ep": 2, "plot": "替换占位简介"},
                {"ep": 3, "plot": "catalog 里的另一版简介"},
                {"ep": 4, "plot": "没有 NFO 的集"},
                {"ep": 5, "plot": "暂无英文版的简介，请添加内容帮助我们完善数据库。"},
                {"ep": 6, "plot": "自闭合标签的集"},
            ]}],
        }]}
        (meta / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, season

    def test_collect_and_apply(self):
        with tempfile.TemporaryDirectory() as d:
            meta, season = self._build(d)
            res = S.collect(meta)
            eps = sorted(i["episode"] for i in res["items"])
            self.assertEqual(eps, [1, 2, 6])
            self.assertEqual(S.apply_all(res["items"]), 3)
            t1 = (season / "Test - S01E01.nfo").read_text(encoding="utf-8")
            self.assertIn("<plot>真实简介 A&amp;B &lt;强调&gt;</plot>", t1)
            self.assertIn("</episodedetails>", t1)
            t2 = (season / "Test - S01E02.nfo").read_text(encoding="utf-8")
            self.assertIn("<plot>替换占位简介</plot>", t2)
            self.assertEqual(t2.count("<plot>"), 1)
            t3 = (season / "Test - S01E03.nfo").read_text(encoding="utf-8")
            self.assertIn("已有真实简介，不要覆盖。", t3)
            t6 = (season / "Test - S01E06.nfo").read_text(encoding="utf-8")
            self.assertIn("<plot>自闭合标签的集</plot>", t6)
            self.assertNotIn("<plot />", t6)
            self.assertEqual(t6.count("<plot"), 1)
            # 第二次运行应无可写项（幂等）
            self.assertEqual(S.collect(meta)["count"], 0)

    def test_aired_sync(self):
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            work = meta / "动漫" / "2026年-冬季番" / "测试作品 (2026)"
            season = work / "Season 01"
            season.mkdir(parents=True)
            (season / "Test - S01E01.nfo").write_text(
                "<episodedetails>\n  <title>第一集</title>\n  <plot>已有简介</plot>\n</episodedetails>\n", encoding="utf-8")
            (season / "Test - S01E02.nfo").write_text(
                "<episodedetails>\n  <plot>已有简介</plot>\n  <aired>2020-01-01</aired>\n</episodedetails>\n", encoding="utf-8")
            (season / "Test - S01E03.nfo").write_text(
                "<episodedetails>\n  <plot>已有简介</plot>\n  <aired />\n</episodedetails>\n", encoding="utf-8")
            catalog = {"works": [{
                "id": "w1", "title": "测试作品", "path": "动漫/2026年-冬季番/测试作品 (2026)",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "plot": "已有简介", "aired": "2026-01-08"},
                    {"ep": 2, "plot": "已有简介", "aired": "2026-01-15"},
                    {"ep": 3, "plot": "已有简介", "aired": "2026-01-22"},
                    {"ep": 4, "plot": "已有简介", "aired": "2026/01/29"},
                ]}],
            }]}
            (meta / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            res = S.collect(meta)
            eps = sorted(i["episode"] for i in res["items"])
            self.assertEqual(eps, [1, 3])
            self.assertEqual(res["items"][0]["aired"], "2026-01-08")
            self.assertEqual(res["items"][0]["plot"], "")
            self.assertEqual(S.apply_all(res["items"]), 2)
            t1 = (season / "Test - S01E01.nfo").read_text(encoding="utf-8")
            self.assertIn("<aired>2026-01-08</aired>", t1)
            t2 = (season / "Test - S01E02.nfo").read_text(encoding="utf-8")
            self.assertIn("<aired>2020-01-01</aired>", t2)
            self.assertNotIn("2026-01-15", t2)
            t3 = (season / "Test - S01E03.nfo").read_text(encoding="utf-8")
            self.assertIn("<aired>2026-01-22</aired>", t3)
            self.assertNotIn("<aired />", t3)
            self.assertEqual(t3.count("<aired"), 1)
            self.assertEqual(S.collect(meta)["count"], 0)

    def test_year_mismatch_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            season = meta / "动漫" / "2026年-冬季番" / "测试作品 (2026)" / "Season 01"
            season.mkdir(parents=True)
            (season / "Test - S01E01.nfo").write_text(
                "<episodedetails>\n  <plot>已有简介</plot>\n</episodedetails>\n", encoding="utf-8")
            catalog = {"works": [{
                "id": "w1", "title": "测试作品", "year": "2026",
                "path": "动漫/2026年-冬季番/测试作品 (2026)",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "plot": "已有简介", "aired": "2019-01-01"},
                ]}],
            }]}
            (meta / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            res = S.collect(meta)
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["skipped_year"], 1)
            res2 = S.collect(meta, allow_year_mismatch=True)
            self.assertEqual(res2["count"], 1)
            self.assertEqual(res2["skipped_year"], 0)

    def test_aired_synced_when_plot_placeholder(self):
        """catalog 简介仍是占位时，播出日期也要能补（早期实现会整集跳过）。"""
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            season = meta / "动漫" / "2026年-冬季番" / "测试作品 (2026)" / "Season 01"
            season.mkdir(parents=True)
            (season / "Test - S01E01.nfo").write_text(
                "<episodedetails>\n  <plot />\n</episodedetails>\n", encoding="utf-8")
            catalog = {"works": [{
                "id": "w1", "title": "测试作品", "year": "2026",
                "path": "动漫/2026年-冬季番/测试作品 (2026)",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "plot": "暂无英文版的简介，请添加内容帮助我们完善数据库。", "aired": "2026-01-08"},
                ]}],
            }]}
            (meta / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            res = S.collect(meta)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["items"][0]["aired"], "2026-01-08")
            self.assertEqual(res["items"][0]["plot"], "")
            S.apply_all(res["items"])
            t = (season / "Test - S01E01.nfo").read_text(encoding="utf-8")
            self.assertIn("<aired>2026-01-08</aired>", t)
            self.assertNotIn("暂无", t)

    def test_aired_later_than_work_year_is_written(self):
        """长篇连载：作品年份 2025，播出时间线连续到 2027 的集应写入 <aired>。"""
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            season = meta / "动漫" / "2025年-冬季番" / "测试作品 (2025)" / "Season 01"
            season.mkdir(parents=True)
            (season / "Test - S01E01.nfo").write_text(
                "<episodedetails>\n  <plot>已有简介</plot>\n</episodedetails>\n", encoding="utf-8")
            catalog = {"works": [{
                "id": "w1", "title": "测试作品", "year": "2025",
                "path": "动漫/2025年-冬季番/测试作品 (2025)",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "plot": "已有简介", "aired": "2025-12-20"},
                    {"ep": 2, "plot": "已有简介", "aired": "2025-12-27"},
                    {"ep": 3, "plot": "已有简介", "aired": "2026-01-03"},
                    {"ep": 4, "plot": "已有简介", "aired": "2027-01-10"},
                ]}],
            }]}
            (meta / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            res = S.collect(meta)
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["items"][0]["aired"], "2025-12-20")
            self.assertEqual(res["skipped_year"], 0)

    def test_aired_copy_from_franchise_sibling_skipped(self):
        """第一季写着第二季（同系列兄弟条目）的整季日期时应判为抄写并跳过。"""
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            for name, year in (("测试作品 (2024)", "2024"), ("测试作品 第二季 (2026)", "2026")):
                season = meta / "动漫" / "2026年-冬季番" / name / "Season 01"
                season.mkdir(parents=True)
                (season / "Test - S01E01.nfo").write_text(
                    "<episodedetails>\n  <plot>已有简介</plot>\n</episodedetails>\n", encoding="utf-8")
            catalog = {"works": [
                {"id": "w1", "title": "测试作品", "year": "2024",
                 "path": "动漫/2026年-冬季番/测试作品 (2024)",
                 "seasons": [{"season": 1, "episodes": [
                     {"ep": 1, "plot": "已有简介", "aired": "2026-01-08"}]}]},
                {"id": "w2", "title": "测试作品 第二季", "year": "2026",
                 "path": "动漫/2026年-冬季番/测试作品 第二季 (2026)",
                 "seasons": [{"season": 1, "episodes": [
                     {"ep": 1, "plot": "已有简介", "aired": "2026-01-08"}]}]},
            ]}
            (meta / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            res = S.collect(meta)
            # 只有第二季（年份对得上）会被写入，第一季的抄写日期被跳过
            self.assertEqual([i["work"] for i in res["items"]], ["测试作品 第二季"])
            self.assertEqual(res["skipped_copy"], 1)
            self.assertEqual(res["skipped_early"], 0)

    def test_aired_outlier_in_season_timeline_skipped(self):
        """整季大多在 2022 年，个别集写成 2025 年（疑串档）应跳过。"""
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            season = meta / "动漫" / "2022年-冬季番" / "测试作品 (2022)" / "Season 01"
            season.mkdir(parents=True)
            (season / "Test - S01E04.nfo").write_text(
                "<episodedetails>\n  <plot>已有简介</plot>\n</episodedetails>\n", encoding="utf-8")
            catalog = {"works": [{
                "id": "w1", "title": "测试作品", "year": "2022",
                "path": "动漫/2022年-冬季番/测试作品 (2022)",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "plot": "已有简介", "aired": "2022-01-08"},
                    {"ep": 2, "plot": "已有简介", "aired": "2022-01-15"},
                    {"ep": 3, "plot": "已有简介", "aired": "2022-01-22"},
                    {"ep": 4, "plot": "已有简介", "aired": "2025-06-01"},
                ]}],
            }]}
            (meta / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
            res = S.collect(meta)
            self.assertEqual(res["count"], 0)
            self.assertEqual(res["skipped_outlier"], 1)

    def test_franchise_key(self):
        self.assertEqual(S.franchise_key("凡人修仙传 第五季"), "凡人修仙传")
        self.assertEqual(S.franchise_key("牧神记4"), "牧神记")
        self.assertEqual(S.franchise_key("药屋少女的呢喃：第二季"), "药屋少女的呢喃")

    def test_aired_is_valid(self):
        self.assertTrue(S.aired_is_valid("2026-01-08"))
        self.assertFalse(S.aired_is_valid("2026/01/08"))
        self.assertFalse(S.aired_is_valid(""))
        self.assertIsNone(S.apply_aired_to_nfo("<episodedetails></episodedetails>", ""))

    def test_plot_is_missing(self):
        self.assertTrue(S.plot_is_missing(""))
        self.assertTrue(S.plot_is_missing("暂无英文版的简介，请添加内容帮助我们完善数据库。"))
        self.assertFalse(S.plot_is_missing("正常简介"))


if __name__ == "__main__":
    unittest.main()
