import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import placeholder
import proxy
import video_store
import video_events


class MultiVersionStrmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = {"id": "abcdef123456", "title": "Test", "library": "动漫",
                     "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
                     "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        self.cfg = {"meta_dir": str(self.root), "public_base": "http://example.test"}

    def _write(self, fname, fid, provider="115"):
        with patch.object(engine.VL, "ensure_work_dir"), \
             patch.object(engine.library, "invalidate"), \
             patch("played_guard.clear_local_path"):
            return engine._write_strm(self.cfg, self.work, "Test", fid, fname, provider, 1, 1)

    def test_versions_get_independent_strm_files(self):
        season = self.root / self.work["path"] / "Season 01"
        season.mkdir(parents=True)
        ph = season / "Test - S01E01.strm"
        ph.write_text("http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")

        first = Path(self._write("S01E01.mkv", "m1~f1"))
        self.assertEqual(first, ph)
        self.assertIn("/v/115/m1~f1/S01E01.mkv", first.read_text(encoding="utf-8"))

        second = Path(self._write("S01E01 - [Group] - 1080p.mkv", "m1~f2"))
        self.assertNotEqual(second, first)
        self.assertEqual(second.name, "Test - S01E01 - [Group] - 1080p.strm")
        self.assertIn("/v/115/m1~f2/", second.read_text(encoding="utf-8"))
        self.assertIn("S01E01.mkv", first.read_text(encoding="utf-8"))

        third = Path(self._write("S01E01 - [Group] - 2160p.mkv", "m1~f3"))
        self.assertEqual(third.name, "Test - S01E01 - [Group] - 2160p.strm")
        self.assertTrue(second.exists() and first.exists())
        self.assertIn("/v/115/m1~f3/", third.read_text(encoding="utf-8"))

        # 同版本重下只更新自己，覆盖其他版本不被连带。
        again = Path(self._write("S01E01 - [Group] - 2160p.mkv", "m1~f4"))
        self.assertEqual(again, third)
        self.assertIn("/v/115/m1~f4/", again.read_text(encoding="utf-8"))
        self.assertIn("/v/115/m1~f2/", second.read_text(encoding="utf-8"))

    def test_placeholder_replaced_by_versioned_strm_not_left_behind(self):
        season = self.root / self.work["path"] / "Season 01"
        season.mkdir(parents=True)
        ph = season / "Test - S01E01.strm"
        ph.write_text("http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        dst = Path(self._write("S01E01 - 1080p.mkv", "m1~f1"))
        self.assertEqual(dst.name, "Test - S01E01 - 1080p.strm")
        self.assertFalse(ph.exists())
        self.assertTrue(dst.exists())

    def test_detail_reads_each_version_strm_path(self):
        season = self.root / self.work["path"] / "Season 01"
        season.mkdir(parents=True)
        (season / "Test - S01E01 - [Group] - 1080p.strm").write_text(
            "http://example.test/v/115/m1~f1/S01E01 - [Group] - 1080p.mkv", encoding="utf-8")
        (season / "Test - S01E01 - [Group] - 2160p.strm").write_text(
            "http://example.test/v/115/m1~f2/S01E01 - [Group] - 2160p.mkv", encoding="utf-8")
        cfg = dict(self.cfg, video_target={"mount_id": "m1", "type": "115",
                                           "virtual": "/115网盘/视频"})
        with patch("meta_layout.USER_LAYER_ROOT", ""), patch("meta_layout.META_ROOT", ""):
            result = video_store.existing_video_map(cfg, self.work)
        info = result[(1, 1)]
        paths = [v["path"] for v in info["videos"]]
        self.assertEqual(len(paths), 2)
        self.assertTrue(any(p.endswith("S01E01 - [Group] - 1080p.mkv") for p in paths))
        self.assertTrue(any(p.endswith("S01E01 - [Group] - 2160p.mkv") for p in paths))
        self.assertTrue(all(p.startswith("/115网盘/视频/动漫/") for p in paths))

    def test_detail_keeps_same_named_versions_distinct_via_strm_suffix(self):
        season = self.root / self.work["path"] / "Season 01"
        season.mkdir(parents=True)
        (season / "Test - S01E01 - 1080p.strm").write_text(
            "http://example.test/v/115/m1~f1/S01E01.mkv", encoding="utf-8")
        (season / "Test - S01E01 - 2160p.strm").write_text(
            "http://example.test/v/115/m1~f2/S01E01.mkv", encoding="utf-8")
        with patch("meta_layout.USER_LAYER_ROOT", ""), patch("meta_layout.META_ROOT", ""):
            result = video_store.existing_video_map(self.cfg, self.work)
        videos = result[(1, 1)]["videos"]
        self.assertEqual(len(videos), 2)
        self.assertEqual(len({v["path"] for v in videos}), 2)
        self.assertTrue(any("1080p" in v["name"] for v in videos))
        self.assertTrue(any("2160p" in v["name"] for v in videos))


class MissingStreamFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work_rel = "动漫/2026年-春季番/Test (2026) {tmdb-1}"
        self.wid = hashlib.sha1(self.work_rel.encode("utf-8")).hexdigest()[:12]
        season = self.root / self.work_rel / "Season 01"
        season.mkdir(parents=True)
        self.strm = season / "Test - S01E01 - 1080p.strm"
        self.url = "http://example.test/v/115/m1~f1/S01E01 - 1080p.mkv"
        self.strm.write_text(self.url, encoding="utf-8")
        self.cfg = {"meta_dir": str(self.root),
                    "storage": {"115": {"cookies": "test-cookie"}}}

    def _handler(self):
        handler = MagicMock()
        handler.command = "GET"
        handler.headers = {}
        return handler

    def test_stream_failure_redirects_to_placeholder_and_triggers_download(self):
        handler = self._handler()
        req = "115/m1~f1/S01E01%20-%201080p.mkv"
        with patch.object(proxy.C, "load", return_value=self.cfg), \
             patch.object(proxy, "open_stream", side_effect=RuntimeError("115 文件不存在")), \
             patch.object(video_events, "request_playback") as request, \
             patch.object(placeholder, "_queue_playback"), \
             patch("library.catalog_entry", return_value=None), \
             patch("library.catalog", return_value=[]):
            proxy.handle_request(handler, req)
        handler.send_response.assert_called_once_with(302)
        handler.send_header.assert_any_call("Location", "/v/placeholder/%s/S01E01" % self.wid)
        request.assert_called_once_with(self.wid, 1, 1)
        self.assertTrue(placeholder.is_placeholder_url(self.strm.read_text(encoding="utf-8")))

    def test_quark_stream_failure_uses_same_placeholder_fallback(self):
        handler = self._handler()
        req = "quark/m1~f1/S01E01%20-%201080p.mkv"
        self.strm.write_text("http://example.test" + "/v/" + req.replace("%20", " "), encoding="utf-8")
        with patch.object(proxy.C, "load", return_value=self.cfg), \
             patch.object(proxy, "open_stream_quark", side_effect=RuntimeError("夸克文件不存在")), \
             patch.object(video_events, "request_playback") as request, \
             patch.object(placeholder, "_queue_playback"), \
             patch("library.catalog_entry", return_value=None), \
             patch("library.catalog", return_value=[]):
            proxy.handle_request(handler, req)
        handler.send_response.assert_called_once_with(302)
        request.assert_called_once_with(self.wid, 1, 1)

    def test_unmapped_stream_failure_still_reports_error(self):
        handler = self._handler()
        with patch.object(proxy.C, "load", return_value=self.cfg), \
             patch.object(proxy, "open_stream", side_effect=RuntimeError("boom")):
            proxy.handle_request(handler, "115/m1~other/S01E09.mkv")
        handler.send_response.assert_called_once_with(502)


if __name__ == "__main__":
    unittest.main()
