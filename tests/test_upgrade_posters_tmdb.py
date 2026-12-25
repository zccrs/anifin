import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import upgrade_posters_tmdb as U


class UpgradePostersTmdbKeyTest(unittest.TestCase):
    def test_env_key_takes_precedence(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"tmdb": {"api_key": "from-config"}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": "from-env"}, clear=False):
                self.assertEqual(U.tmdb_api_key(str(cfg)), "from-env")

    def test_config_key_when_env_missing(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"tmdb": {"api_key": " cfg-key "}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": ""}, clear=False):
                self.assertEqual(U.tmdb_api_key(str(cfg)), "cfg-key")

    def test_env_config_path_used(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "config.json"
            cfg.write_text(json.dumps({"tmdb": {"api_key": "env-cfg-key"}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": "", "ANIFIN_CONFIG": str(cfg)}, clear=False):
                self.assertEqual(U.tmdb_api_key(), "env-cfg-key")

    def test_missing_key_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"TMDB_API_KEY": ""}, clear=False):
                self.assertEqual(U.tmdb_api_key(str(Path(d) / "none.json")), "")


class ApiPosterUrlTest(unittest.TestCase):
    def test_no_key_returns_empty_without_network(self):
        with mock.patch.object(U.tmdb_http, "get_json") as gj:
            self.assertEqual(U.api_poster_url(1399, False, key=""), "")
            gj.assert_not_called()

    def test_picks_highest_voted_wide_poster(self):
        payload = {"posters": [
            {"file_path": "/small.jpg", "width": 400, "vote_average": 9.0},
            {"file_path": "/a.jpg", "width": 1000, "vote_average": 5.0},
            {"file_path": "/b.jpg", "width": 2000, "vote_average": 5.5},
            {"file_path": "/c.jpg", "width": 1000, "vote_average": 5.5},
        ]}
        seen = []

        def fake(url, **kw):
            seen.append(url)
            return payload

        with mock.patch.object(U.tmdb_http, "get_json", side_effect=fake):
            url = U.api_poster_url(1399, False, key="KEY123")
        self.assertEqual(url, "https://image.tmdb.org/t/p/original/b.jpg")
        self.assertEqual(len(seen), 1)
        self.assertIn("/tv/1399/images?api_key=KEY123", seen[0])

    def test_no_posters_wide_enough_returns_empty(self):
        with mock.patch.object(U.tmdb_http, "get_json", return_value={"posters": [{"file_path": "/x.jpg", "width": 300}]}):
            self.assertEqual(U.api_poster_url(5, False, key="K"), "")

    def test_404_on_tv_falls_back_to_movie(self):
        calls = []

        def fake(url, **kw):
            calls.append(url)
            if "/tv/" in url:
                raise RuntimeError("TMDB HTTP 404")
            return {"posters": [{"file_path": "/m.jpg", "width": 1200, "vote_average": 6}]}

        with mock.patch.object(U.tmdb_http, "get_json", side_effect=fake):
            url = U.api_poster_url(77, False, key="K")
        self.assertEqual(url, "https://image.tmdb.org/t/p/original/m.jpg")
        self.assertEqual(["/tv/" in u for u in calls], [True, False])

    def test_movie_first_when_is_movie(self):
        calls = []

        def fake(url, **kw):
            calls.append(url)
            return {"posters": [{"file_path": "/m.jpg", "width": 1200, "vote_average": 6}]}

        with mock.patch.object(U.tmdb_http, "get_json", side_effect=fake):
            U.api_poster_url(77, True, key="K")
        self.assertIn("/movie/77/images", calls[0])

    def test_error_log_never_contains_key(self):
        logged = []
        secret = "SUPER_SECRET_KEY"
        with mock.patch.object(U.tmdb_http, "get_json", side_effect=RuntimeError("TMDB HTTP 500")), \
                mock.patch.object(U, "log", side_effect=logged.append):
            self.assertEqual(U.api_poster_url(9, True, key=secret), "")
        self.assertTrue(logged)
        self.assertFalse(any(secret in line for line in logged))


class FetchBytesTest(unittest.TestCase):
    def test_delegates_to_tmdb_http_get_bytes(self):
        with mock.patch.object(U.tmdb_http, "get_bytes", return_value=b"JPEGDATA") as gb:
            self.assertEqual(U.fetch_bytes("https://image.tmdb.org/t/p/original/a.jpg"), b"JPEGDATA")
        kw = gb.call_args.kwargs
        self.assertEqual(gb.call_args.args[0], "https://image.tmdb.org/t/p/original/a.jpg")
        self.assertEqual(kw.get("max_bytes"), U.MAX_IMAGE_BYTES)

    def test_retries_then_raises(self):
        with mock.patch.object(U.tmdb_http, "get_bytes", side_effect=RuntimeError("TMDB HTTP 502")) as gb, \
                mock.patch.object(U.time, "sleep"):
            with self.assertRaises(RuntimeError):
                U.fetch_bytes("https://image.tmdb.org/x.jpg", tries=2)
        self.assertEqual(gb.call_count, 2)


class PosterStateTest(unittest.TestCase):
    def test_missing_file_skipped_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "poster.webp")
            self.assertEqual(U.poster_state(out, 1000, False), (False, 0))

    def test_missing_file_included_when_flag(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "poster.webp")
            self.assertEqual(U.poster_state(out, 1000, True), (True, 0))

    def test_sibling_jpg_skips_missing_webp(self):
        with tempfile.TemporaryDirectory() as d:
            Path(os.path.join(d, "poster.jpg")).write_bytes(b"x")
            self.assertEqual(U.poster_state(os.path.join(d, "poster.webp"), 1000, True), (False, 0))

    def test_existing_narrow_poster_needs_upgrade(self):
        class _Im:
            size = (800, 1200)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _Pil:
            @staticmethod
            def open(_path):
                return _Im()

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "poster.webp")
            Path(out).write_bytes(b"x")
            with mock.patch.object(U, "_pil", return_value=_Pil):
                self.assertEqual(U.poster_state(out, 1000, False), (True, 800))
                self.assertEqual(U.poster_state(out, 1000, True), (True, 800))

    def test_existing_wide_poster_skipped(self):
        class _Im:
            size = (1400, 2100)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class _Pil:
            @staticmethod
            def open(_path):
                return _Im()

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "poster.webp")
            Path(out).write_bytes(b"x")
            with mock.patch.object(U, "_pil", return_value=_Pil):
                self.assertEqual(U.poster_state(out, 1000, True), (False, 1400))

    def test_unreadable_poster_skipped(self):
        class _Pil:
            @staticmethod
            def open(_path):
                raise OSError("bad image")

        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "poster.webp")
            Path(out).write_bytes(b"x")
            with mock.patch.object(U, "_pil", return_value=_Pil):
                self.assertEqual(U.poster_state(out, 1000, True), (False, 0))


class WorkTaskCreateTest(unittest.TestCase):
    def test_creates_poster_when_missing(self):
        written = {}

        class _Rgb:
            def save(self, path, fmt, **kw):
                written["fmt"] = fmt
                Path(path).write_bytes(b"RIFFWEBP")

            def close(self):
                pass

        class _Im:
            size = (1200, 1800)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def convert(self, _mode):
                return _Rgb()

            def close(self):
                pass

        class _Pil:
            @staticmethod
            def open(_src):
                return _Im()

        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(U, "BM", d), \
                    mock.patch.object(U, "_pil", return_value=_Pil), \
                    mock.patch.object(U, "api_poster_url", return_value="https://image.tmdb.org/t/p/original/a.jpg"), \
                    mock.patch.object(U, "fetch_bytes", return_value=b"JPEGDATA"):
                r = U.work_task({"path": "动漫/作品 (2026)", "title": "作品"}, "123")
            self.assertEqual(r[0], "created")
            self.assertEqual(r[3], 0)
            out = Path(d) / "动漫" / "作品 (2026)" / "poster.webp"
            self.assertTrue(out.is_file())
            self.assertEqual(written.get("fmt"), "WEBP")

    def test_upgrade_returns_ok_not_created(self):
        class _Rgb:
            def save(self, path, fmt, **kw):
                Path(path).write_bytes(b"RIFFWEBP")

            def close(self):
                pass

        class _Im:
            size = (1400, 2100)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def convert(self, _mode):
                return _Rgb()

            def close(self):
                pass

        class _NewIm(_Im):
            size = (2000, 3000)

        import io as _io

        class _Pil:
            @staticmethod
            def open(src):
                return _NewIm() if isinstance(src, _io.BytesIO) else _Im()

        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "动漫" / "作品 (2026)" / "poster.webp"
            out.parent.mkdir(parents=True)
            out.write_bytes(b"old")
            with mock.patch.object(U, "BM", d), \
                    mock.patch.object(U, "_pil", return_value=_Pil), \
                    mock.patch.object(U, "api_poster_url", return_value="https://image.tmdb.org/t/p/original/a.jpg"), \
                    mock.patch.object(U, "fetch_bytes", return_value=b"JPEGDATA"):
                r = U.work_task({"path": "动漫/作品 (2026)", "title": "作品"}, "123")
            self.assertEqual(r[0], "ok")
            self.assertEqual(r[3], 1400)


class LazyPilTest(unittest.TestCase):
    def test_module_import_does_not_require_pil(self):
        self.assertTrue(callable(U._pil))
        self.assertFalse(hasattr(U, "Image"))


if __name__ == "__main__":
    unittest.main()
