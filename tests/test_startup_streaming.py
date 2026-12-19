import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main
import meta_layout
import proxy


class StartupStreamingTest(unittest.TestCase):
    def test_http_available_while_layout_is_pending(self):
        main._LAYOUT_READY.clear()
        server = main.ThreadingHTTPServer(("127.0.0.1", 0), main.H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = "http://127.0.0.1:%d" % server.server_port
            with urllib.request.urlopen(base + "/api/version") as r:
                self.assertEqual(r.status, 200)
            with urllib.request.urlopen(base + "/api/library") as r:
                import json
                self.assertTrue(json.load(r)["scanning"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_missing_metadata_does_not_seed_empty_layout(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(meta_layout, "META_ROOT", tmp + "/meta"), patch.object(meta_layout, "sync_builtin_root", return_value={"ok": False}):
            meta_layout.ensure_layout({"meta_dir": tmp + "/user"}, log=lambda _: None)
            self.assertFalse((Path(tmp) / "meta/.seeded").exists())

    def test_link_cache_is_scoped_and_refreshes(self):
        proxy._LINKS.clear()
        resolve = MagicMock(side_effect=["first", "second", "third"])
        a = proxy._link_key("quark", "account-a", "123")
        b = proxy._link_key("quark", "account-b", "123")
        self.assertEqual(proxy._cached_link(a, resolve), "first")
        self.assertEqual(proxy._cached_link(a, resolve), "first")
        self.assertEqual(proxy._cached_link(b, resolve), "second")
        self.assertEqual(proxy._cached_link(a, resolve, refresh=True), "third")
        proxy._LINKS.clear()

    def test_expired_quark_link_is_retried(self):
        proxy._LINKS.clear()
        error = urllib.error.HTTPError("https://example.test", 403, "expired", {}, None)
        response = MagicMock(status=206)
        with patch.object(proxy.vquark, "download_url", side_effect=["https://example.test/old", "https://example.test/new"]) as resolve, patch.object(proxy.urllib.request, "urlopen", side_effect=[error, response]):
            r, _ = proxy.open_stream_quark({"storage": {"quark": {"access_token": "test"}}}, "123", "bytes=0-9")
        self.assertIs(r, response)
        self.assertEqual(resolve.call_count, 2)
        proxy._LINKS.clear()


if __name__ == "__main__":
    unittest.main()
