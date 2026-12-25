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


class _FakeImageResp:
    def __init__(self, status, body, headers):
        self.status = status
        self._body = body
        self._headers = headers or {}

    def read(self, n=None):
        if n is None:
            return self._body
        return self._body[:n]

    def getheader(self, name):
        for k, v in self._headers.items():
            if k.lower() == name.lower():
                return v
        return None


class _FakeImageConn:
    """替身 HTTPSConnection：记录请求，按脚本依次返回响应或抛异常。"""
    script = []
    calls = []

    def __init__(self, host, port=None, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout

    def request(self, method, target, body=None, headers=None):
        _FakeImageConn.calls.append((method, target, headers or {}))

    def getresponse(self):
        step = _FakeImageConn.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def close(self):
        pass


class GetBytesTest(unittest.TestCase):
    def test_success_via_opener(self):
        calls = []
        sleeps = []

        def opener(req, timeout=None):
            calls.append((req.full_url, req.get_header("Accept-encoding"),
                          req.get_header("Accept")))
            return _Resp(b"JPEGDATA")

        out = T.get_bytes("https://image.tmdb.org/t/p/w1280/e.jpg", opener=opener,
                          sleep=sleeps.append)
        self.assertEqual(out, b"JPEGDATA")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "https://image.tmdb.org/t/p/w1280/e.jpg")
        self.assertEqual(calls[0][1], "gzip")
        self.assertEqual(calls[0][2], "image/*")
        self.assertEqual(sleeps, [])

    def test_http_error_not_retried(self):
        calls = []

        def opener(req, timeout=None):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        with self.assertRaises(RuntimeError) as cm:
            T.get_bytes("https://image.tmdb.org/x.jpg", opener=opener,
                        attempts=3, sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "TMDB HTTP 404")
        self.assertEqual(len(calls), 1)

    def test_incomplete_read_retried_with_backoff(self):
        state = {"n": 0}
        sleeps = []

        def opener(req, timeout=None):
            state["n"] += 1
            if state["n"] < 3:
                raise http.client.IncompleteRead(b"half", 100)
            return _Resp(b"FULL")

        out = T.get_bytes("https://image.tmdb.org/x.jpg", opener=opener,
                          attempts=3, sleep=sleeps.append, delay=1.0)
        self.assertEqual(out, b"FULL")
        self.assertEqual(state["n"], 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_exhausted_message(self):
        def opener(req, timeout=None):
            raise http.client.IncompleteRead(b"", 5)

        with self.assertRaises(RuntimeError) as cm:
            T.get_bytes("https://image.tmdb.org/x.jpg", opener=opener,
                        attempts=2, sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "image download failed: IncompleteRead")

    def test_max_bytes_raises_value_error(self):
        def opener(req, timeout=None):
            return _Resp(b"X" * 200)

        with self.assertRaises(ValueError) as cm:
            T.get_bytes("https://image.tmdb.org/x.jpg", opener=opener,
                        max_bytes=100, sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "image too large")

    def test_gzip_body_decoded(self):
        def opener(req, timeout=None):
            return _RespWithHeaders(gzip.compress(b"RAWJPEG"),
                                    {"Content-Encoding": "gzip"})

        out = T.get_bytes("https://image.tmdb.org/x.jpg", opener=opener,
                          sleep=lambda s: None)
        self.assertEqual(out, b"RAWJPEG")

    def test_http_client_transport_verifies_content_length(self):
        _FakeImageConn.script = [
            _FakeImageResp(200, b"HALF", {"Content-Length": "10"}),
            _FakeImageResp(200, b"0123456789", {"Content-Length": "10"}),
        ]
        _FakeImageConn.calls = []
        orig = T.http.client.HTTPSConnection
        T.http.client.HTTPSConnection = _FakeImageConn
        try:
            out = T.get_bytes("https://image.tmdb.org/x.jpg", attempts=2,
                              sleep=lambda s: None)
        finally:
            T.http.client.HTTPSConnection = orig
        self.assertEqual(out, b"0123456789")
        self.assertEqual(len(_FakeImageConn.calls), 2)
        method, target, headers = _FakeImageConn.calls[0]
        self.assertEqual(method, "GET")
        self.assertEqual(target, "/x.jpg")
        self.assertEqual(headers["Accept-Encoding"], "gzip")

    def test_http_client_transport_http_status(self):
        _FakeImageConn.script = [_FakeImageResp(429, b"", {})]
        orig = T.http.client.HTTPSConnection
        T.http.client.HTTPSConnection = _FakeImageConn
        try:
            with self.assertRaises(RuntimeError) as cm:
                T.get_bytes("https://image.tmdb.org/x.jpg", attempts=2,
                            sleep=lambda s: None)
        finally:
            T.http.client.HTTPSConnection = orig
        self.assertEqual(str(cm.exception), "TMDB HTTP 429")
        self.assertEqual(len(_FakeImageConn.calls), 1)


class LabelTest(unittest.TestCase):
    """非 TMDB 调用方可自定义错误前缀（Bangumi/AniList/MediaIndex）。"""

    def test_get_json_http_error_uses_label(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        with self.assertRaises(RuntimeError) as cm:
            T.get_json("https://api.bgm.tv/v0/episodes", opener=opener,
                       sleep=lambda s: None, label="Bangumi")
        self.assertEqual(str(cm.exception), "Bangumi HTTP 404")

    def test_get_json_exhausted_uses_label(self):
        def opener(req, timeout=None):
            raise urllib.error.URLError("boom")

        with self.assertRaises(RuntimeError) as cm:
            T.get_json("https://api.bgm.tv/v0/episodes", opener=opener,
                       attempts=2, sleep=lambda s: None, label="Bangumi")
        self.assertEqual(str(cm.exception), "Bangumi request failed: URLError")

    def test_get_bytes_http_error_uses_label(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)

        with self.assertRaises(RuntimeError) as cm:
            T.get_bytes("https://img/banner.jpg", opener=opener,
                        sleep=lambda s: None, label="AniList")
        self.assertEqual(str(cm.exception), "AniList HTTP 500")

    def test_http_client_transport_label(self):
        _FakeImageConn.script = [_FakeImageResp(503, b"", {})]
        orig = T.http.client.HTTPSConnection
        T.http.client.HTTPSConnection = _FakeImageConn
        try:
            with self.assertRaises(RuntimeError) as cm:
                T.get_bytes("https://img/banner.jpg", attempts=1,
                            sleep=lambda s: None, label="MediaIndex")
        finally:
            T.http.client.HTTPSConnection = orig
        self.assertEqual(str(cm.exception), "MediaIndex HTTP 503")


if __name__ == "__main__":
    unittest.main()
