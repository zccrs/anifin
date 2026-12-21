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

    def test_user_meta_host_default_and_override(self):
        import config as C
        with patch.dict(os.environ, {
                "CHASEANIME_JELLYFIN_HINT": "http://jellyfin",
                "LAZYCAT_APP_SERVICE_NAME": "jellyfin",
                "LAZYCAT_APP_ID": "cloud.lazycat.app.anifin"}, clear=False):
            cfg = {"public_base": "https://example.test", "user_meta_host": ""}
            self.assertEqual(C.stream_base(cfg), "http://jellyfin.cloud.lazycat.app.anifin.lzcapp:8787")
            cfg["user_meta_host"] = "http://meta.example:9000/"
            self.assertEqual(C.stream_base(cfg), "http://meta.example:9000")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(C.stream_base({"public_base": "https://example.test", "user_meta_host": ""}),
                             "https://example.test")

    def test_update_user_meta_host_rewrites_real_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "动漫/2025/作品/Season 01"
            directory.mkdir(parents=True)
            cfg = {"meta_dir": tmp, "public_base": "https://example.test",
                   "user_meta_host": "http://new.example:8787"}
            real = directory / "episode.strm"
            real.write_text("http://old.example:8787/v/115/123/file.mkv")
            ph = directory / "placeholder.strm"
            ph.write_text("http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/v/placeholder/abcdef123456/S01E01")
            other = directory / "other.strm"
            other.write_text("https://elsewhere.test/not-ours.mkv")
            (directory / "link.strm").symlink_to(real)
            self.assertEqual(engine.update_user_meta_host(cfg, lambda _: None, roots=[tmp]), 1)
            self.assertEqual(real.read_text(), "http://new.example:8787/v/115/123/file.mkv")
            self.assertTrue(ph.read_text().startswith("http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/v/placeholder/"))
            self.assertEqual(other.read_text(), "https://elsewhere.test/not-ours.mkv")
            self.assertEqual(engine.update_user_meta_host(cfg, lambda _: None, roots=[tmp]), 0)

    def test_proxy_rewrite_uses_requester_host_for_multiple_domains(self):
        import playback_urls as P
        cfg = {"public_base": "https://a.example", "jellyfin": {"api_key": "test-key"},
               "user_meta_host": "http://meta.internal:8787"}
        stored = "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787/v/placeholder/abcdef123456/S01E01"
        d1 = {"MediaSources": [{"Path": stored}]}
        self.assertTrue(P.rewrite(d1, {"Host": "a.example", "X-Forwarded-Proto": "https"}, cfg))
        self.assertIn("https://a.example/v/signed/", d1["MediaSources"][0]["Path"])
        d2 = {"MediaSources": [{"Path": "http://meta.internal:8787/v/placeholder/abcdef123456/S01E01"}]}
        self.assertTrue(P.rewrite(d2, {"Host": "b.example", "X-Forwarded-Proto": "https"}, cfg))
        self.assertIn("https://b.example/v/signed/", d2["MediaSources"][0]["Path"])
        self.assertTrue(P.rewrite(d2, {"Host": "b.example", "X-Forwarded-Proto": "https"}, cfg) is False)

    def test_proxy_host_fallback_uses_settings_host(self):
        import playback_urls as P
        cfg = {"public_base": "https://public.example", "user_meta_host": "https://fallback.example:9000",
               "jellyfin": {"api_key": "test-key"}}
        data = {"MediaSources": [{"Path": "http://old.lzcapp:8787/v/placeholder/abcdef123456/S01E01"}]}
        self.assertTrue(P.rewrite(data, {}, cfg))
        self.assertIn("https://fallback.example:9000/v/signed/", data["MediaSources"][0]["Path"])
        data2 = {"MediaSources": [{"Path": "http://old.lzcapp:8787/v/placeholder/abcdef123456/S01E01"}]}
        self.assertTrue(P.rewrite(data2, {"Host": "bad host"}, cfg))
        self.assertIn("https://fallback.example:9000/v/signed/", data2["MediaSources"][0]["Path"])
        cfg2 = {"public_base": "https://public.example", "user_meta_host": "", "jellyfin": {"api_key": "test-key"}}
        data3 = {"MediaSources": [{"Path": "http://old.lzcapp:8787/v/placeholder/abcdef123456/S01E01"}]}
        self.assertTrue(P.rewrite(data3, {}, cfg2))
        self.assertIn("https://public.example/v/signed/", data3["MediaSources"][0]["Path"])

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
