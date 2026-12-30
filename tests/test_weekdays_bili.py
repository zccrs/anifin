import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import library
import vbili
import engine
import lazy_drive


class WeekdayAndBiliTests(unittest.TestCase):
    def test_bilibili_direct_does_not_win_default_source_selection(self):
        items = [
            {"source": "bilibili", "direct": True, "ep": ep, "score": 500}
            for ep in (1, 2, 3)
        ] + [
            {"source": "nyaa", "ep": 1, "score": 1050,
             "title": "[Doomdos 4K] Show S01E01"}
        ]
        chosen, info = engine.choose_series_source(items, expected_eps={1, 2, 3})
        self.assertEqual(chosen, "Doomdos 4K")
        self.assertEqual(info["coverage"], 1)

    def test_work_weekdays_picks_most_common_weekday_per_quarter(self):
        work = {"seasons": [{"season": 1, "episodes": [
            {"ep": 1, "aired": "2026-10-05"},  # 周一
            {"ep": 2, "aired": "2026-10-12"},  # 周一
            {"ep": 3, "aired": "2026-10-20"},  # 周二
            {"ep": 4, "aired": "2026-07-01"},  # 周三（夏季番）
        ]}]}
        wd = library.work_weekdays(work)
        self.assertEqual(wd.get("2026年-秋季番"), 0)
        self.assertEqual(wd.get("2026年-夏季番"), 2)

    def test_bili_match_and_episodes(self):
        def fake_json(url, cookies=None, timeout=20):
            if vbili.SEARCH in url:
                return {"code": 0, "data": {"result": [
                    {"season_id": 76133, "title": "<em class=\"keyword\">金牌得主</em>"}]}}
            if vbili.SEASON in url:
                return {"code": 0, "result": {"title": "金牌得主", "episodes": [
                    {"ep_id": 1404755, "id": 1404755, "cid": 28224585915, "bvid": "BV1",
                     "title": "1", "long_title": "曲目01", "duration": 1380045},
                    {"ep_id": 1404756, "id": 1404756, "cid": 28224586013, "bvid": "BV2",
                     "title": "2", "long_title": "曲目02", "duration": 1377959},
                    {"ep_id": 9, "cid": 8, "title": "PV"}]}}
            raise AssertionError(url)
        with patch.object(vbili, "_wbi_key", return_value="k"), \
                patch.object(vbili, "_get_json", side_effect=fake_json):
            eps, season = vbili.find_work_episodes("SESSDATA=x", {"title": "金牌得主"}, log=lambda *_: None)
        self.assertEqual(season["season_id"], 76133)
        self.assertEqual(sorted(eps), [1, 2])
        self.assertEqual(eps[1]["ep_id"], 1404755)

    def test_playurl_prefers_h264_then_audio_highest(self):
        data = {"code": 0, "result": {"dash": {
            "video": [
                {"id": 80, "baseUrl": "hevc", "bandwidth": 999, "codecs": "hev1.1"},
                {"id": 64, "baseUrl": "avc_low", "bandwidth": 100, "codecs": "avc1.6400"},
                {"id": 32, "baseUrl": "avc_high", "bandwidth": 500, "codecs": "avc1.640032"},
            ],
            "audio": [
                {"baseUrl": "a1", "bandwidth": 100, "codecs": "mp4a"},
                {"baseUrl": "a2", "bandwidth": 300, "codecs": "mp4a"},
            ]}}}
        with patch.object(vbili, "_get_json", return_value=data):
            st = vbili.playurl("SESSDATA=x", 1, 2)
        self.assertEqual(st["video_url"], "avc_high")
        self.assertEqual(st["audio_url"], "a2")

    def test_bili_local_target_dest_path(self):
        with tempfile.TemporaryDirectory() as td:
            uid = "u1"
            (Path(td) / uid / "videos").mkdir(parents=True)
            with patch.object(lazy_drive, "ROOT", Path(td)):
                cfg = {"video_target": {"uid": uid, "path": "/videos", "source": "/下载"}}
                role, target = engine._bili_local_target(cfg)
                self.assertEqual(role, "primary")
                dest, rel = engine._bili_dest_path(
                    target, {"title": "金牌得主", "year": "2025", "library": "动漫"}, 1, 1)
                self.assertTrue(dest.endswith("Season 01/金牌得主 - S01E01 - B站.mp4"))
                self.assertTrue(rel.startswith("动漫/"))

    def test_bili_115_plan(self):
        parts, fname = engine._bili_115_plan(
            {"title": "金牌得主", "year": "2025", "library": "动漫"}, 1, 1)
        self.assertEqual(parts, ["动漫", "金牌得主 (2025)", "Season 01"])
        self.assertEqual(fname, "金牌得主 - S01E01 - B站.mp4")

    def test_bili_variant_uses_measured_resolution_codec_and_bit_depth(self):
        variant = vbili.stream_variant(
            {"height": 1080, "codecs": "avc1.640032"},
            {"codec_name": "h264", "height": 1080, "pix_fmt": "yuv420p"})
        self.assertEqual(variant, "B站官方 中字 1080p 8bit AVC")

    def test_search_videos_parses_mmss_duration(self):
        data = {"code": 0, "data": {"result": [
            {"bvid": "BV1x", "title": "作品 4K 修复", "duration": "23:00",
             "author": "up", "play": 10}]}}
        with patch.object(vbili, "_wbi_key", return_value="k"), \
                patch.object(vbili, "_get_json", return_value=data):
            rs = vbili.search_videos("SESSDATA=x", "作品 4K")
        self.assertEqual(rs[0]["duration"], 1380)

    def test_remaster_requires_matching_duration_and_4k(self):
        rs = [
            {"bvid": "BVgood", "title": "金牌得主 4K修复 第1话", "duration": 1380,
             "author": "up", "play": 100},
            {"bvid": "BVcomp", "title": "金牌得主 4K 全集合集", "duration": 20000,
             "author": "up", "play": 9999},
            {"bvid": "BVplain", "title": "金牌得主 1080p", "duration": 1380,
             "author": "up", "play": 99999},
        ]
        with patch.object(vbili, "search_videos", return_value=rs):
            got = vbili.find_remaster_videos("SESSDATA=x", "金牌得主", {1: 1380000})
        self.assertEqual(got[1]["bvid"], "BVgood")


if __name__ == "__main__":
    unittest.main()
