import datetime as dt
import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import collect_download_sources as C
import engine


class CollectDownloadSourcesTest(unittest.TestCase):
    def test_parse_range_does_not_confuse_season_and_episode(self):
        title = "[LoliHouse] 夜樱家的大作战 第二季 / Yozakura-san Chi no Daisakusen Season 2 - 33 [WebRip 1080p]"
        self.assertIsNone(C.parse_range(title))
        self.assertFalse(C.is_batch(title))
        self.assertEqual(engine.parse_ep(title), 33)

    def test_parse_range_real_batch(self):
        self.assertEqual(C.parse_range("[组] Show [01-12 合集][1080p]"), (1, 12))
        self.assertTrue(C.is_batch("[组] Show [01-12 合集][1080p]"))

    def test_season_of_recognizes_sxxeyy(self):
        self.assertEqual(C.season_of("冰之城墙 The Ramparts of Ice S02E07 1080p"), 2)
        self.assertEqual(C.season_of("作品 第二季 - 02"), 2)
        self.assertIsNone(C.season_of("作品 - 02"))

    def test_title_relevant_rejects_wrong_season(self):
        work = {"title": "测试作品 第二季", "year": "2026", "path": "x"}
        self.assertTrue(C.title_relevant(work, "[组] 测试作品 第二季 - 02 [1080p]", "2026-04-01"))
        self.assertFalse(C.title_relevant(work, "[组] 测试作品 第三季 - 02 [1080p]", "2026-04-01"))
        # 不按发布时间做时效过滤：标题/季号匹配即保留。
        self.assertTrue(C.title_relevant(work, "[组] 测试作品 第二季 - 02 [1080p]", "2018-04-01"))

    def test_traditional_release_title_matches_simplified_alias(self):
        work = {"title": "冰之城墙 第二季", "year": "2026", "path": "x"}
        self.assertTrue(C.title_relevant(
            work, "冰之城牆「氷の城壁」The Ramparts of Ice S02E02 1080p 日英雙語-多國字幕",
            "2026-10-08"))

    def test_sequel_absolute_episode_numbers_map_by_offset_and_date(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            base = dt.date(2026, 10, 1)
            work = {"id": "s2", "title": "冰之城墙 第二季", "year": "2026", "path": "x",
                    "seasons": [{"season": 2, "episodes": [
                        {"ep": n, "aired": (base + dt.timedelta(days=7 * (n - 1))).isoformat()}
                        for n in range(1, 14)]}]}
            s1 = {"id": "s1", "title": "冰之城墙 第一季", "year": "2026",
                  "path": "y", "seasons": [{"season": 1, "episodes": [{"ep": n} for n in range(1, 15)]}]}
            (root / "catalog.json.gz").write_bytes(gzip.compress(
                json.dumps({"works": [s1, work]}).encode()))
            items = []
            for n in range(1, 14):
                absolute = n + 14
                pub = (base + dt.timedelta(days=7 * (n - 1) + 2)).isoformat()
                items.append({"title": f"[SweetSub][冰之城墙][{absolute}][WebRip][1080P]",
                              "torrent": f"magnet:?xt=urn:btih:{n:040x}", "pub": pub})
            items.append({"title": "[桜都字幕组] 冰之城墙 [02][1080P]",
                          "torrent": "magnet:?xt=urn:btih:" + "9" * 40, "pub": "2026-04-13"})
            items.append({"title": "冰之城牆「氷の城壁」S02E02 1080p",
                          "torrent": "magnet:?xt=urn:btih:" + "8" * 40, "pub": "2026-10-08"})
            items.append({"title": "[CamRip] 冰之城墙 [16] [720p]",
                          "torrent": "magnet:?xt=urn:btih:" + "7" * 40, "pub": "2018-04-01"})
            with patch.object(C, "SOURCES", [{"id": "mikan_cn"}]), \
                 patch.object(C, "search_one", return_value=items):
                _, rec = C.collect_work(work, meta_root=root)
            eps = rec["seasons"].get("2", {}).get("episodes", {})
            self.assertEqual(sorted(int(k) for k in eps), list(range(1, 14)))
            titles = [s["release_title"] for s in eps["2"]["sources"]]
            self.assertTrue(any("冰之城牆" in t for t in titles))
            # 不做质量/时效/数量截断：旧季、CAM、同资源等匹配项全部收录。
            self.assertIn("[桜都字幕组] 冰之城墙 [02][1080P]", titles)
            self.assertIn("[CamRip] 冰之城墙 [16] [720p]", titles)
            self.assertGreaterEqual(len(titles), 4)
            self.assertEqual(engine.parse_ep("[组] 冰之城墙 OVA - 01 [1080p]"), 1)

    def test_candidate_requires_magnet_or_torrent(self):
        src = {"id": "mikan_cn"}
        ok = C.candidate_from_item(src, {"title": "[组] 作品 - 01 [1080p 10bit]", "torrent": "https://x/a.torrent"}, 1)
        self.assertEqual(ok["torrent_url"], "https://x/a.torrent")
        self.assertEqual(ok["episode"], 1)
        self.assertIsNotNone(ok["quality"])
        self.assertIsNone(C.candidate_from_item(src, {"title": "[组] 作品 - 01", "torrent": "not-a-url"}, 1))

    def test_collect_work_keeps_batch_releases_with_markers(self):
        work = {"id": "w1", "title": "测试作品 第二季", "year": "2026", "path": "x",
                "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 13)]}]}
        batch_item = {"title": "[LoliHouse] 测试作品 第二季 全集 [WebRip 1080p HEVC-10bit]",
                      "torrent": "https://x/all.torrent", "pub": "2026-04-01"}
        ranged_item = {"title": "[组] 测试作品 第二季 [01-12 合集][1080p]",
                       "torrent": "https://x/range.torrent", "pub": "2026-04-01"}
        with patch.object(C, "SOURCES", [{"id": "mikan_cn"}]), \
             patch.object(C, "search_one", return_value=[batch_item, ranged_item]):
            _, rec = C.collect_work(work)
        self.assertEqual(len(rec["batches"]), 2)
        ranges = sorted(str(x.get("episode_range")) for x in rec["batches"])
        self.assertEqual(ranges, ["None", "[1, 12]"])
        self.assertTrue(all(x.get("batch") is True for x in rec["batches"]))
        self.assertEqual(rec["seasons"], {})

    def test_collect_work_splits_single_episode_release(self):
        work = {"id": "w1", "title": "测试作品 第二季", "year": "2026", "path": "x",
                "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 11)]}]}
        fake_item = {"title": "[LoliHouse] 测试作品 第二季 / Show Season 2 - 02 [WebRip 1080p HEVC-10bit]",
                     "torrent": "https://x/2.torrent", "pub": "2026-04-01"}
        with patch.object(C, "SOURCES", [{"id": "mikan_cn"}]):
            with patch.object(C, "search_one", return_value=[fake_item]):
                _, rec = C.collect_work(work)
        eps = rec["seasons"].get("2", {}).get("episodes", {})
        self.assertIn("2", eps)
        self.assertEqual(eps["2"]["sources"][0]["release_title"], fake_item["title"])
        self.assertEqual(rec["stats"]["episode_count"], 1)

    def test_collect_work_includes_bilibili_official_and_up_sources(self):
        work = {"id": "w1", "title": "测试作品 第二季", "year": "2026", "path": "x",
                "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 4)]}]}

        def fake_bangumi(cookies, keyword):
            return [{"season_id": 42, "title": "测试作品 第二季", "index_show": "全3话"}]

        def fake_episodes(cookies, season_id):
            return [{"ep": n, "ep_id": 100 + n, "cid": 200 + n, "bvid": f"BV{n}",
                     "title": str(n), "long_title": f"标题{n}", "duration_ms": 1400000,
                     "pub_time": 1790000000} for n in (1, 2, 3)]

        def fake_videos(cookies, keyword, page=1):
            if page != 1:
                return []
            return [
                {"bvid": "BVup", "title": "测试作品 第二季 4K修复 第2话",
                 "duration": 1400, "author": "UP", "play": 99},
                {"bvid": "BVclip", "title": "测试作品 第二季 第2话 片段",
                 "duration": 1400, "author": "UP", "play": 999},
                {"bvid": "BVfull", "title": "测试作品 第二季 全3话 4K",
                 "duration": 50000, "author": "UP", "play": 999},
                {"bvid": "BVs1", "title": "测试作品 第一季 第2话",
                 "duration": 1400, "author": "UP", "play": 999},
            ]

        with patch.object(C, "SOURCES", [{"id": "bilibili"}]), \
             patch.object(C.vbili, "search_bangumi", side_effect=fake_bangumi), \
             patch.object(C.vbili, "search_videos", side_effect=fake_videos), \
             patch.object(C.vbili, "_ugc_pages", return_value=[
                 {"page": 1, "cid": 301, "part": "第2话", "duration": 1400}]), \
             patch.object(C.vbili, "season_episodes", side_effect=fake_episodes):
            _, rec = C.collect_work(work)
        eps = rec["seasons"]["2"]["episodes"]
        self.assertEqual(sorted(int(k) for k in eps), [1, 2, 3])
        self.assertEqual(rec["stats"]["sources"]["bilibili"], 4)
        first = eps["1"]["sources"][0]
        self.assertEqual(first["source"], "bilibili")
        self.assertTrue(first["direct"])
        self.assertEqual(first["magnet"], "")
        self.assertEqual(first["bili_ep"]["ep_id"], 101)
        self.assertEqual(first["page_url"], "https://www.bilibili.com/bangumi/play/ep101")
        ep2 = eps["2"]["sources"]
        titles = [s["release_title"] for s in ep2]
        self.assertIn("测试作品 第二季 4K修复 第2话", titles)
        self.assertNotIn("测试作品 第二季 第2话 片段", titles)
        self.assertNotIn("测试作品 第二季 全3话 4K", titles)
        self.assertNotIn("测试作品 第一季 第2话", titles)
        self.assertTrue(any(s.get("remaster") for s in ep2))
        self.assertTrue(all(s["source"] == "bilibili" for s in ep2))

    def test_collect_work_dedupe_keeps_distinct_page_url_candidates(self):
        """Regression for 6b3216e: candidates without magnet/infohash/torrent_url deduplicate by page_url."""
        work = {"id": "w1", "title": "测试作品 第二季", "year": "2026", "path": "x",
                "seasons": [{"season": 2, "episodes": [{"ep": 1}]}]}
        found = {
            (2, 1): [
                {"source": "bilibili", "release_title": "测试作品 第二季 第1话",
                 "page_url": "https://www.bilibili.com/video/BV1AAA?p=1", "score": 600},
                {"source": "bilibili", "release_title": "测试作品 第二季 第1话",
                 "page_url": "https://www.bilibili.com/video/BV1BBB?p=1", "score": 550},
                {"source": "bilibili", "release_title": "测试作品 第二季 第1话",
                 "page_url": "https://www.bilibili.com/video/BV1AAA?p=1", "score": 500},
            ]
        }
        with patch.object(C, "SOURCES", [{"id": "bilibili"}]), \
             patch.object(C.vbili, "collect_for_work", return_value=(found, [])):
            _, rec = C.collect_work(work)
        ep1 = rec["seasons"]["2"]["episodes"]["1"]["sources"]
        self.assertEqual(
            [c["page_url"] for c in ep1],
            ["https://www.bilibili.com/video/BV1AAA?p=1",
             "https://www.bilibili.com/video/BV1BBB?p=1"],
        )


if __name__ == "__main__":
    unittest.main()
