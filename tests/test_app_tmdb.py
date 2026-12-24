"""app/tmdb.py 传输层：http.client + gzip，异常类型归一（不再 IncompleteRead 直穿）。"""
import gzip
import http.client
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import tmdb  # noqa: E402


class _FakeResp:
    def __init__(self, body, status=200, encoding=""):
        self._body = body
        self.status = status
        self._encoding = encoding

    def read(self):
        return self._body

    def getheader(self, name):
        return self._encoding if name.lower() == "content-encoding" else None


class _FakeConn:
    def __init__(self, log, resp=None, fail=None):
        self.log = log
        self._resp = resp
        self._fail = fail
        self.closed = False

    def request(self, method, target, headers=None):
        self.log.append((method, target, dict(headers or {})))

    def getresponse(self):
        if self._fail is not None:
            raise self._fail
        return self._resp

    def close(self):
        self.closed = True


def _patch_conn(factory_log, conns):
    """把 HTTPSConnection 换成按顺序取 conns 的假连接（用完复用最后一个）。"""
    state = {"i": 0}

    def fake(host, port, timeout=None):
        factory_log.append((host, port))
        i = min(state["i"], len(conns) - 1)
        state["i"] += 1
        return conns[i]

    return mock.patch.object(tmdb.http.client, "HTTPSConnection", fake)


class FetchJsonTest(unittest.TestCase):
    def test_requests_keepalive_gzip(self):
        req_log = []
        conn = _FakeConn(req_log, _FakeResp(json.dumps({"ok": 1}).encode()))
        with _patch_conn([], [conn]):
            out = tmdb._fetch_json("https://api.themoviedb.org/3/tv/5?api_key=x&language=zh-CN", 20)
        self.assertEqual(out, {"ok": 1})
        method, target, headers = req_log[0]
        self.assertEqual(method, "GET")
        self.assertEqual(target, "/3/tv/5?api_key=x&language=zh-CN")
        self.assertEqual(headers.get("Accept-Encoding"), "gzip")
        self.assertNotIn("Connection", headers)
        self.assertTrue(conn.closed)

    def test_gzip_body_decoded(self):
        body = gzip.compress(json.dumps({"name": "闪电侠"}).encode("utf-8"))
        conn = _FakeConn([], _FakeResp(body, encoding="gzip"))
        with _patch_conn([], [conn]):
            out = tmdb._fetch_json("https://api.themoviedb.org/3/tv/60735", 20)
        self.assertEqual(out, {"name": "闪电侠"})

    def test_incomplete_read_retried(self):
        conns = [
            _FakeConn([], fail=http.client.IncompleteRead(b"partial")),
            _FakeConn([], _FakeResp(json.dumps({"ok": True}).encode())),
        ]
        with _patch_conn([], conns), mock.patch.object(tmdb.time, "sleep", lambda s: None):
            out = tmdb._fetch_json("https://api.themoviedb.org/3/tv/5", 20, attempts=2)
        self.assertEqual(out, {"ok": True})

    def test_http_error_not_retried(self):
        req_log = []
        conn = _FakeConn(req_log, _FakeResp(b"{}", status=404))
        with _patch_conn([], [conn]):
            with self.assertRaises(RuntimeError) as cm:
                tmdb._fetch_json("https://api.themoviedb.org/3/tv/5", 20, attempts=2)
        self.assertEqual(str(cm.exception), "TMDB HTTP 404")
        self.assertEqual(len(req_log), 1)

    def test_exhausted_raises_runtime_error(self):
        conns = [_FakeConn([], fail=http.client.RemoteDisconnected("boom"))]
        with _patch_conn([], conns), mock.patch.object(tmdb.time, "sleep", lambda s: None):
            with self.assertRaises(RuntimeError) as cm:
                tmdb._fetch_json("https://api.themoviedb.org/3/tv/5", 20, attempts=2)
        self.assertEqual(str(cm.exception), "request failed: RemoteDisconnected")

    def test_tmdb_detail_handles_request_failure(self):
        with mock.patch.object(tmdb, "_get", side_effect=RuntimeError("request failed: IncompleteRead")):
            out = tmdb.tmdb_detail("key", "tv", "60735")
        self.assertFalse(out["ok"])
        self.assertIn("IncompleteRead", out["error"])


if __name__ == "__main__":
    unittest.main()
