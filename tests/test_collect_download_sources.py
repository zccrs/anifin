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
            with patch.object(C, "SOURCES", [{"id": "mikan_cn"}]), \
                 patch.object(C, "search_one", return_value=items):
                _, rec = C.collect_work(work, meta_root=root)
            eps = rec["seasons"].get("2", {}).get("episodes", {})
            self.assertEqual(sorted(int(k) for k in eps), list(range(1, 14)))
            titles = [s["release_title"] for s in eps["2"]["sources"]]
            self.assertTrue(any("冰之城牆" in t for t in titles))
            self.assertNotIn("[桜都字幕组] 冰之城墙 [02][1080P]", titles)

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


if __name__ == "__main__":
    unittest.main()
