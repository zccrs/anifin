import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import v115


class TaskReliabilityTest(unittest.TestCase):
    def test_cleanup_stale_tmp_removes_old_files_only(self):
        with tempfile.TemporaryDirectory() as d:
            old = Path(d) / "old.mp4"
            new = Path(d) / "new.mp4"
            old.write_bytes(b"x")
            new.write_bytes(b"y")
            os.utime(old, (time.time() - 90000, time.time() - 90000))
            removed = engine.cleanup_stale_tmp(d, max_age_seconds=86400)
            self.assertEqual(removed, 1)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())

    def test_task_dedupe_matches_hash_and_url(self):
        cfg = {"tasks": [{"hash": "abc", "source_url": "magnet:?xt=urn:btih:abc"}], "history": []}
        self.assertIsNotNone(engine._task_dedupe_match(cfg, "abc", "", "w", 1, 1))
        self.assertIsNotNone(engine._task_dedupe_match(cfg, "", "magnet:?xt=urn:btih:abc", "w", 1, 1))
        self.assertIsNone(engine._task_dedupe_match(cfg, "other", "magnet:?xt=urn:btih:other", "w", 1, 1))
        cfg["history"] = [{"status": "done", "work": "w", "season": 1, "ep": 2,
                           "source_url": "https://x/file", "hash": "h2"}]
        self.assertIsNone(engine._task_dedupe_match(cfg, "", "https://x/file", "w", 1, 2))
        self.assertIsNone(engine._task_dedupe_match(cfg, "", "https://x/other", "w", 1, 2))


class V115LinkCacheTest(unittest.TestCase):
    def setUp(self):
        v115._DL_CACHE.clear()
        v115._DL_LOCKS.clear()
        v115._DL_COOLDOWN.clear()

    def test_cache_and_singleflight(self):
        calls = []

        class C:
            def download_url(self, fid, app="web", user_agent=""):
                calls.append(fid)
                time.sleep(0.05)
                return {"url": "https://cdn.example/" + fid, "headers": {}}

        with patch.object(v115, "client", return_value=C()):
            r1 = v115.download_link("UID=1", "fid1", "ua")
            r2 = v115.download_link("UID=1", "fid1", "ua")
            self.assertEqual(r1[0], r2[0])
            self.assertEqual(len(calls), 1)
            r3 = v115.download_link("UID=1", "fid1", "ua", force=True)
            self.assertEqual(r3[0], "https://cdn.example/fid1")
            self.assertEqual(len(calls), 2)

    def test_rate_limit_sets_cooldown(self):
        class C:
            def download_url(self, fid, app="web", user_agent=""):
                raise RuntimeError("405 method not allowed")

        with patch.object(v115, "client", return_value=C()), \
             patch.object(v115.time, "sleep"):
            with self.assertRaises(RuntimeError) as cm:
                v115.download_link("UID=2", "fid2", "ua")
            self.assertIn("限流", str(cm.exception))
            with self.assertRaises(RuntimeError) as cm2:
                v115.download_link("UID=2", "fid2", "ua")
            self.assertIn("冷却", str(cm2.exception))

    def test_file_too_big_error_with_429_in_sha1_is_not_rate_limit(self):
        exc = RuntimeError("[Errno 27] {'state': False, 'msg': '文件大小超出限制，请使用115电脑端下载', "
                           "'msg_code': 50028, 'sha1': '3AE42988BB1D25698CD119BA7672C16D4BBC320F'}")
        self.assertFalse(v115._is_rate_limit(exc))
        self.assertTrue(v115._is_rate_limit(RuntimeError("HTTP 429 Too Many Requests")))

    def test_download_link_uses_open_variant_for_large_file(self):
        calls = []
        class C:
            def download_url_open(self, fid, user_agent=""):
                calls.append("open")
                return {"url": "https://cdn.example/large", "headers": {"user-agent": user_agent}}
            def download_url(self, fid, app="web", user_agent=""):
                calls.append("web")
                raise RuntimeError("file too big 50028 文件大小超出限制")

        with patch.object(v115, "client", return_value=C()):
            url, headers = v115.download_link("UID=3", "fid3", "curl/8.5.0")
        self.assertEqual(url, "https://cdn.example/large")
        self.assertEqual(calls, ["web", "open"])


if __name__ == "__main__":
    unittest.main()
