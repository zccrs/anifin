import gzip
import http.client
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import anilist_http as A


def _payload():
    return {"query": "query($ids:[Int]){Page{media(id_in:$ids){id}}}",
            "variables": {"ids": [1, 2]}}


class PostGraphqlTest(unittest.TestCase):
    def test_success_sends_gzip_headers_and_parses_body(self):
        calls = []

        def transport(method, url, body, headers, timeout):
            calls.append((method, url, body, headers, timeout))
            return gzip.compress(json.dumps({"data": {"x": "中文"}}).encode("utf-8")), "gzip"

        out = A.post_graphql(_payload(), transport=transport, timeout=17)
        self.assertEqual(out, {"data": {"x": "中文"}})
        self.assertEqual(len(calls), 1)
        method, url, body, headers, timeout = calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, A.ENDPOINT)
        self.assertEqual(timeout, 17)
        self.assertEqual(headers["Accept-Encoding"], "gzip")
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(json.loads(body.decode("utf-8")), _payload())

    def test_remote_disconnected_is_retried_then_succeeds(self):
        attempts, sleeps = [], []

        def transport(*a, **k):
            attempts.append(1)
            if len(attempts) < 3:
                raise http.client.RemoteDisconnected("closed")
            return json.dumps({"data": {}}).encode(), ""

        out = A.post_graphql(_payload(), transport=transport,
                            sleep=sleeps.append, delay=1.0)
        self.assertEqual(out, {"data": {}})
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_retry_exhausted_normalizes_error(self):
        attempts = []

        def transport(*a, **k):
            attempts.append(1)
            raise http.client.RemoteDisconnected("closed")

        with self.assertRaises(RuntimeError) as cm:
            A.post_graphql(_payload(), transport=transport, attempts=3,
                          sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "AniList request failed: RemoteDisconnected")
        self.assertEqual(len(attempts), 3)

    def test_truncated_gzip_is_retried(self):
        attempts = []

        def transport(*a, **k):
            attempts.append(1)
            if len(attempts) == 1:
                return b"\x1f\x8b\x08\x00truncated", "gzip"
            return gzip.compress(b'{"data": {"ok": 1}}'), "gzip"

        out = A.post_graphql(_payload(), transport=transport, sleep=lambda s: None)
        self.assertEqual(out, {"data": {"ok": 1}})
        self.assertEqual(len(attempts), 2)

    def test_http_status_not_retried(self):
        attempts = []

        def transport(*a, **k):
            attempts.append(1)
            raise RuntimeError("AniList HTTP 503")

        with self.assertRaises(RuntimeError) as cm:
            A.post_graphql(_payload(), transport=transport, attempts=3,
                          sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "AniList HTTP 503")
        self.assertEqual(len(attempts), 1)

    def test_url_error_retried_and_wrapped(self):
        import urllib.error

        def transport(*a, **k):
            raise urllib.error.URLError("name resolution")

        with self.assertRaises(RuntimeError) as cm:
            A.post_graphql(_payload(), transport=transport, attempts=2,
                          sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "AniList request failed: URLError")


class GetBytesTest(unittest.TestCase):
    def test_retries_and_decodes_gzip(self):
        attempts = []

        def transport(method, url, body, headers, timeout):
            attempts.append((method, url, headers))
            if len(attempts) == 1:
                raise ConnectionResetError("reset")
            return gzip.compress(b"RIFFxxxxWEBP"), "gzip"

        raw = A.get_bytes("https://s4.anilist.co/x.jpg", transport=transport,
                          sleep=lambda s: None)
        self.assertEqual(raw, b"RIFFxxxxWEBP")
        self.assertEqual(attempts[-1][0], "GET")
        self.assertEqual(attempts[-1][2]["Accept"], "image/*")
        self.assertEqual(len(attempts), 2)

    def test_failure_message_shape(self):
        def transport(*a, **k):
            raise TimeoutError("timed out")

        with self.assertRaises(RuntimeError) as cm:
            A.get_bytes("https://s4.anilist.co/x.jpg", transport=transport,
                       attempts=2, sleep=lambda s: None)
        self.assertEqual(str(cm.exception), "image download failed: TimeoutError")


if __name__ == "__main__":
    unittest.main()
