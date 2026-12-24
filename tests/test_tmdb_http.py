"""tmdb_http.get_json：网络抖动重试与异常归一（HTTPException 不再击穿整批扫描）。"""
import gzip
import http.client
import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import tmdb_http as T  # noqa: E402


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


def _ok(payload):
    return _Resp(json.dumps(payload).encode("utf-8"))


class _RespWithHeaders(_Resp):
    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers


class GetJsonTest(unittest.TestCase):
    def test_success_no_retry(self):
        calls = []
        sleeps = []

        def opener(req, timeout=None):
            calls.append((req.full_url, timeout, req.get_header("User-agent")))
            return _ok({"id": 5})

        out = T.get_json("https://api.themoviedb.org/3/tv/5", timeout=7,
                         opener=opener, sleep=sleeps.append)
        self.assertEqual(out, {"id": 5})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], 7)
        self.assertEqual(calls[0][2], T.DEFAULT_UA)
        self.assertEqual(sleeps, [])

    def test_incomplete_read_retried_then_success(self):
        state = {"n": 0}
        sleeps = []

        def opener(req, timeout=None):
            state["n"] += 1
            if state["n"] == 1:
                raise http.client.IncompleteRead(b"")
            return _ok({"ok": True})

        out = T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                         sleep=sleeps.append)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(state["n"], 2)
        self.assertEqual(sleeps, [1.0])

    def test_incomplete_read_exhausted_raises_runtime_error(self):
        state = {"n": 0}

        def opener(req, timeout=None):
            state["n"] += 1
            raise http.client.IncompleteRead(b"partial")

        with self.assertRaises(RuntimeError) as cm:
            T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                       sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "TMDB request failed: IncompleteRead")
        self.assertEqual(state["n"], 3)

    def test_http_error_not_retried(self):
        state = {"n": 0}
        sleeps = []

        def opener(req, timeout=None):
            state["n"] += 1
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        with self.assertRaises(RuntimeError) as cm:
            T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                       sleep=sleeps.append)
        self.assertEqual(str(cm.exception), "TMDB HTTP 404")
        self.assertEqual(state["n"], 1)
        self.assertEqual(sleeps, [])

    def test_url_error_retried_with_backoff(self):
        state = {"n": 0}
        sleeps = []

        def opener(req, timeout=None):
            state["n"] += 1
            if state["n"] < 3:
                raise urllib.error.URLError("boom")
            return _ok({"ok": 1})

        out = T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                         sleep=sleeps.append)
        self.assertEqual(out, {"ok": 1})
        self.assertEqual(state["n"], 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_bad_status_line_retried(self):
        state = {"n": 0}

        def opener(req, timeout=None):
            state["n"] += 1
            if state["n"] == 1:
                raise http.client.BadStatusLine("garbage")
            return _ok({"ok": 2})

        out = T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                         sleep=lambda s: None)
        self.assertEqual(out, {"ok": 2})
        self.assertEqual(state["n"], 2)

    def test_attempts_one_no_retry(self):
        state = {"n": 0}

        def opener(req, timeout=None):
            state["n"] += 1
            raise TimeoutError("slow")

        with self.assertRaises(RuntimeError) as cm:
            T.get_json("https://api.themoviedb.org/3/tv/5", attempts=1,
                       opener=opener, sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "TMDB request failed: TimeoutError")
        self.assertEqual(state["n"], 1)

    def test_requests_gzip_encoding(self):
        seen = []

        def opener(req, timeout=None):
            seen.append(req.get_header("Accept-encoding"))
            return _ok({"ok": 1})

        T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                   sleep=lambda s: None)
        self.assertEqual(seen, ["gzip"])

    def test_gzip_response_decoded(self):
        body = gzip.compress(json.dumps({"name": "闪电侠"}).encode("utf-8"))

        def opener(req, timeout=None):
            return _RespWithHeaders(body, {"Content-Encoding": "gzip"})

        out = T.get_json("https://api.themoviedb.org/3/tv/60735", opener=opener,
                         sleep=lambda s: None)
        self.assertEqual(out, {"name": "闪电侠"})

    def test_identity_response_still_parsed(self):
        def opener(req, timeout=None):
            return _RespWithHeaders(json.dumps({"ok": 3}).encode("utf-8"),
                                    {"Content-Encoding": "identity"})

        out = T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                         sleep=lambda s: None)
        self.assertEqual(out, {"ok": 3})

    def test_truncated_gzip_retried(self):
        state = {"n": 0}

        def opener(req, timeout=None):
            state["n"] += 1
            if state["n"] == 1:
                body = gzip.compress(b'{"ok": 1}')[:-4]
                return _RespWithHeaders(body, {"Content-Encoding": "gzip"})
            body = gzip.compress(json.dumps({"ok": 2}).encode("utf-8"))
            return _RespWithHeaders(body, {"Content-Encoding": "gzip"})

        out = T.get_json("https://api.themoviedb.org/3/tv/5", opener=opener,
                         sleep=lambda s: None)
        self.assertEqual(out, {"ok": 2})
        self.assertEqual(state["n"], 2)

    def test_custom_ua_passed(self):
        seen = []

        def opener(req, timeout=None):
            seen.append(req.get_header("User-agent"))
            return _ok({})

        T.get_json("https://api.themoviedb.org/3/tv/5", ua="CustomUA/1.0",
                   opener=opener, sleep=lambda s: None)
        self.assertEqual(seen, ["CustomUA/1.0"])

    def test_module_get_json_delegates_with_module_ua(self):
        import backfill_tmdb_from_search as S
        seen = {}

        def fake(url, timeout=20, ua=None):
            seen.update(url=url, timeout=timeout, ua=ua)
            return {"delegated": True}

        orig = T.get_json
        T.get_json = fake
        try:
            out = S._get_json("https://api.themoviedb.org/3/tv/5")
        finally:
            T.get_json = orig
        self.assertEqual(out, {"delegated": True})
        self.assertEqual(seen["ua"], S.UA)
        self.assertEqual(seen["timeout"], 20)


if __name__ == "__main__":
    unittest.main()
