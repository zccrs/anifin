import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import community
import engine
import main
import video_store


class GuardTest(unittest.TestCase):
    def test_no_target_even_with_115_cookie_has_no_side_effects(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"meta_dir": tmp + "/meta", "storage": {"115": {"cookies": "test"}}}
            with patch.object(engine, "offline_add_url") as offline, patch.object(engine.library, "scan") as scan:
                r = engine.add_video_download(cfg, {"title": "Test", "url": "magnet:?xt=urn:btih:" + "a" * 40})
            self.assertFalse(r["ok"])
            self.assertIn("视频存储目录", r["error"])
            self.assertFalse(Path(cfg["meta_dir"]).exists())
            self.assertNotIn("tasks", cfg)
            offline.assert_not_called()
            scan.assert_not_called()

    def test_follow_waits_for_target_without_consuming_check(self):
        cfg = {"follow": [{"id": "123", "name": "Test"}], "storage": {"115": {"cookies": "test"}}}
        with patch.object(engine, "_have_episodes") as have, patch.object(engine, "collect_sources") as collect:
            r = engine.run(cfg, log=lambda _: None, force=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["queued"], 0)
        self.assertNotIn("last_check", cfg["follow"][0])
        have.assert_not_called()
        collect.assert_not_called()

    def test_bad_target_and_downloader_fail_before_writes(self):
        self.assertTrue(video_store.target_error({"video_target": {"mount_id": "x", "cid": "bad"}}))
        with patch.object(video_store.drive, "resolve"), patch.object(video_store.drive, "ticket", return_value="token"), \
             patch.object(video_store.drive, "check", side_effect=ValueError("下载器不可用")), \
             patch.object(engine.library, "scan") as scan:
            r = engine.add_video_download({"video_target": {"uid": "u", "path": "/videos", "source": "/下载"}},
                                          {"title": "Test", "url": "https://example.com/a.mp4"})
            self.assertFalse(r["ok"])
            self.assertIn("下载器不可用", r["error"])
            scan.assert_not_called()

    def test_http_routes_require_post_identity_and_same_origin(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"ANIFIN_GITHUB_STORE": tmp + "/store"}):
            server = main.ThreadingHTTPServer(("127.0.0.1", 0), main.H)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = "http://127.0.0.1:%d" % server.server_port
            def post(path, body, headers=None):
                req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
                with urllib.request.urlopen(req, timeout=5) as r:
                    return json.load(r)
            try:
                with urllib.request.urlopen(base + "/api/community/status") as r:
                    self.assertFalse(json.load(r)["ok"])
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(base + "/api/community/start")
                self.assertEqual(e.exception.code, 404)
                self.assertIn("登录", post("/api/community/draft-issue", {"title": "错误", "description": "说明"},
                                          {"X-HC-User-ID": "alice"})["error"])
                with self.assertRaises(urllib.error.HTTPError) as e:
                    post("/api/community/configure", {"client_id": "testclient123"}, {"X-HC-User-ID": "alice"})
                self.assertEqual(e.exception.code, 403)
                with self.assertRaises(urllib.error.HTTPError) as e:
                    post("/api/community/start", {}, {"X-HC-User-ID": "alice", "Origin": "https://evil.example"})
                self.assertEqual(e.exception.code, 403)
                self.assertTrue(post("/api/community/configure", {"client_id": "testclient123"},
                                     {"X-HC-User-ID": "alice", "X-HC-User-Role": "ADMIN"})["ok"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
