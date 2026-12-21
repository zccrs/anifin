import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import proxy


class StreamUrlsTest(unittest.TestCase):
    def test_base_and_generated_urls(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CHASEANIME_JELLYFIN_HINT": "http://jellyfin"}), patch.object(engine.VL, "ensure_work_dir"):
            cfg = {"meta_dir": tmp, "public_base": "https://example.test"}
            work = {"path": "动漫/2025/作品", "library": "动漫"}
            for provider in ("115", "quark", "local"):
                path = engine._write_strm(cfg, work, "测试", "123", provider + ".mkv", provider)
                self.assertEqual(Path(path).read_text(), engine._stream_base(cfg) + "/v/" + provider + "/123/" + provider + ".mkv")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(engine._stream_base({"public_base": "https://example.test/"}), "https://example.test")

    def test_migration_is_scoped_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "CHASEANIME_JELLYFIN_HINT": "http://jellyfin",
                "LAZYCAT_APP_SERVICE_NAME": "jellyfin",
                "LAZYCAT_APP_ID": "cloud.lazycat.app.anifin"}):
            cfg = {"meta_dir": tmp, "public_base": "https://example.test"}
            directory = Path(tmp) / "动漫/2025/作品/Season 01"
            directory.mkdir(parents=True)
            target = directory / "episode.strm"
            target.write_text("https://example.test/v/115/123/file.mkv")
            other = directory / "other.strm"
            other.write_text("https://elsewhere.test/v/115/123/file.mkv")
            (directory / "link.strm").symlink_to(other)
            self.assertEqual(engine.repair_stream_urls(cfg, lambda _: None), 1)
            self.assertTrue(target.read_text().startswith(engine._stream_base(cfg) + "/v/115/"))
            self.assertTrue(other.read_text().startswith("https://elsewhere.test/"))
            self.assertEqual(engine.repair_stream_urls(cfg, lambda _: None), 0)


    def test_legacy_lzcapp_placeholder_rewritten_at_playback(self):
        import playback_urls as P
        cfg = {"public_base": "http://192.168.1.10:8787", "jellyfin": {"api_key": "test-key"}}
        headers = {"Host": "192.168.1.10:8787"}
        data = {"MediaSources": [{"Path": "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/v/placeholder/abcdef123456/S01E01"}]}
        self.assertTrue(P.rewrite(data, headers, cfg))
        path = data["MediaSources"][0]["Path"]
        self.assertIn("http://192.168.1.10:8787/v/signed/", path)
        self.assertTrue(P.rewrite(data, headers, cfg) is False)

    def test_cloud_head_does_not_write_body(self):
        handler = MagicMock()
        handler.command = "HEAD"
        handler.headers = {}
        response = MagicMock(status=206, headers={"Content-Length": "100"})
        with patch.object(proxy.C, "load", return_value={"storage": {"115": {"cookies": "test"}}}), patch.object(proxy, "open_stream", return_value=(response, "ua")):
            proxy.handle_request(handler, "115/123/file.mkv")
        handler.send_response.assert_called_once_with(206)
        response.read.assert_not_called()
        response.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
