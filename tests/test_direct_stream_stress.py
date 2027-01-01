"""Stress/regression tests for 115 direct-link caching, singleflight, recovery, and throttling.

Only standard-library mocks are used by the default suite. Set ANIFIN_LIVE_115_URL
(and optionally ANIFIN_LIVE_115_UA / ANIFIN_LIVE_115_COOKIE) to run the opt-in,
read-only `Range: bytes=0-0` probe against a real 115 CDN link.
"""
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import direct_stream as D
import v115

COOKIE_A = "UID=3001_A1_1; CID=cid-a; SEID=seid-a; KID=kid-a"
COOKIE_B = "UID=4002_A1_1; CID=cid-b; SEID=seid-b; KID=kid-b"
OLD_URL = "https://cdn.example/expired-link"
NEW_URL = "https://cdn.example/fresh-link"
SOURCE = "https://anifin.example/v/115/pick-e2e/video"


class _Response:
    def __init__(self, status=206, body=b"x", url=NEW_URL):
        self.status = status
        self._body = body
        self._url = url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, size=-1):
        return self._body if size < 0 else self._body[:size]

    def geturl(self):
        return self._url


class _Recorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.active = 0
        self.peak = 0

    def enter(self, fid, app, ua):
        with self.lock:
            self.calls.append({"fid": fid, "app": app, "ua": ua})
            self.active += 1
            self.peak = max(self.peak, self.active)

    def leave(self):
        with self.lock:
            self.active -= 1

    def count(self, fid=None):
        with self.lock:
            return len([c for c in self.calls if fid is None or c["fid"] == fid])


class _V115StateMixin:
    def setUp(self):
        self._saved_settings = (v115._DL_CACHE_TTL, v115._DL_COOLDOWN_MAX, v115._DL_MAX_CONCURRENCY)
        self._reset_v115()

    def tearDown(self):
        v115._DL_CACHE_TTL, v115._DL_COOLDOWN_MAX, v115._DL_MAX_CONCURRENCY = self._saved_settings
        self._reset_v115()

    def _reset_v115(self):
        with v115._DL_GUARD:
            v115._DL_CACHE.clear()
            v115._DL_LOCKS.clear()
            v115._DL_COOLDOWN.clear()
            v115._DL_SEMAPHORES.clear()


class V115DownloadLinkStressTest(_V115StateMixin, unittest.TestCase):
    def test_parallel_same_file_resolves_once(self):
        rec = _Recorder()

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    time.sleep(0.08)
                    return {
                        "url": "https://cdn.example/" + fid,
                        "headers": {
                            "Cookie": "ck=1",
                            "User-Agent": user_agent,
                            "Referer": "https://115.com/",
                            "X-Dropped": "must-not-leak",
                        },
                    }
                finally:
                    rec.leave()

        threads = 16
        barrier = threading.Barrier(threads)

        def request(_):
            barrier.wait(timeout=5)
            return v115.download_link(COOKIE_A, "pick-same", "player-a")

        with patch.object(v115, "client", return_value=Client()):
            with ThreadPoolExecutor(max_workers=threads) as pool:
                results = list(pool.map(request, range(threads)))

        self.assertEqual({r[0] for r in results}, {"https://cdn.example/pick-same"})
        self.assertEqual(rec.count("pick-same"), 1)
        self.assertEqual(rec.count(), 1)
        self.assertEqual(results[0][1], {
            "cookie": "ck=1",
            "user-agent": "player-a",
            "referer": "https://115.com/",
        })
        self.assertEqual(rec.calls[0]["ua"], "player-a")

    def test_parallel_distinct_files_each_resolve_once(self):
        rec = _Recorder()
        per_file_sleep = 0.05

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    time.sleep(per_file_sleep)
                    return {"url": "https://cdn.example/" + fid, "headers": {}}
                finally:
                    rec.leave()

        fids = ["pick-%d" % i for i in range(5)]
        per_fid = 6
        threads = len(fids) * per_fid
        barrier = threading.Barrier(threads)
        limit = max(1, v115._DL_MAX_CONCURRENCY)

        def request(i):
            fid = fids[i % len(fids)]
            barrier.wait(timeout=5)
            return fid, v115.download_link(COOKIE_A, fid, "player-a")[0]

        with patch.object(v115, "client", return_value=Client()):
            with ThreadPoolExecutor(max_workers=threads) as pool:
                results = list(pool.map(request, range(threads)))

        for fid, url in results:
            self.assertEqual(url, "https://cdn.example/" + fid)
        for fid in fids:
            self.assertEqual(rec.count(fid), 1, fid)
        self.assertEqual(rec.count(), len(fids))
        self.assertLessEqual(rec.peak, limit)

    def test_force_refresh_bypasses_cache_and_updates_it(self):
        rec = _Recorder()

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    return {"url": "https://cdn.example/%s/%d" % (fid, len(rec.calls)),
                            "headers": {}}
                finally:
                    rec.leave()

        with patch.object(v115, "client", return_value=Client()):
            first = v115.download_link(COOKIE_A, "pick-f", "ua-f")
            cached = v115.download_link(COOKIE_A, "pick-f", "ua-f")
            forced = v115.download_link(COOKIE_A, "pick-f", "ua-f", force=True)
            after_force = v115.download_link(COOKIE_A, "pick-f", "ua-f")

        self.assertEqual(first[0], "https://cdn.example/pick-f/1")
        self.assertEqual(cached[0], first[0])
        self.assertEqual(forced[0], "https://cdn.example/pick-f/2")
        self.assertEqual(after_force[0], forced[0])
        self.assertEqual(rec.count("pick-f"), 2)
        self.assertEqual([c["ua"] for c in rec.calls], ["ua-f", "ua-f"])

    def test_parallel_force_resolves_are_serialized_per_file(self):
        rec = _Recorder()

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    time.sleep(0.02)
                    return {"url": "https://cdn.example/" + fid, "headers": {}}
                finally:
                    rec.leave()

        threads = 8
        barrier = threading.Barrier(threads)

        def request(_):
            barrier.wait(timeout=5)
            return v115.download_link(COOKIE_A, "pick-force", "ua", force=True)

        with patch.object(v115, "client", return_value=Client()):
            with ThreadPoolExecutor(max_workers=threads) as pool:
                results = list(pool.map(request, range(threads)))

        self.assertEqual(len(results), threads)
        self.assertTrue(all(r[0] == "https://cdn.example/pick-force" for r in results))
        self.assertEqual(rec.peak, 1)
        self.assertGreaterEqual(rec.count("pick-force"), 1)

    def test_cache_ttl_expiry_triggers_fresh_resolve(self):
        rec = _Recorder()

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    return {"url": "https://cdn.example/%s/%d" % (fid, len(rec.calls)),
                            "headers": {}}
                finally:
                    rec.leave()

        with patch.object(v115, "_DL_CACHE_TTL", 0.2), \
                patch.object(v115, "client", return_value=Client()):
            first = v115.download_link(COOKIE_A, "pick-ttl", "ua")
            cached = v115.download_link(COOKIE_A, "pick-ttl", "ua")
            self.assertEqual(cached[0], first[0])
            self.assertEqual(rec.count(), 1)
            time.sleep(0.35)
            fresh = v115.download_link(COOKIE_A, "pick-ttl", "ua")

        self.assertEqual(fresh[0], "https://cdn.example/pick-ttl/2")
        self.assertEqual(rec.count(), 2)

    def test_clear_download_cache_scoping_by_account_and_fid(self):
        rec = _Recorder()

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    return {"url": "https://cdn.example/" + fid, "headers": {}}
                finally:
                    rec.leave()

        with patch.object(v115, "client", return_value=Client()):
            for cookies, fid in ((COOKIE_A, "f1"), (COOKIE_A, "f2"), (COOKIE_B, "f1")):
                v115.download_link(cookies, fid, "ua")

        def key(cookies, fid):
            return (v115._account_key(cookies), fid, "ua")

        self.assertEqual(set(v115._DL_CACHE), {key(COOKIE_A, "f1"), key(COOKIE_A, "f2"),
                                              key(COOKIE_B, "f1")})
        v115.clear_download_cache(COOKIE_A, "f1")
        self.assertEqual(set(v115._DL_CACHE), {key(COOKIE_A, "f2"), key(COOKIE_B, "f1")})
        v115.clear_download_cache(fid="f1")
        self.assertEqual(set(v115._DL_CACHE), {key(COOKIE_A, "f2")})
        v115.clear_download_cache(COOKIE_B)
        self.assertEqual(set(v115._DL_CACHE), {key(COOKIE_A, "f2")})
        v115.clear_download_cache()
        self.assertEqual(v115._DL_CACHE, {})


class V115AccountConcurrencyTest(_V115StateMixin, unittest.TestCase):
    def test_account_semaphore_limits_concurrent_resolves(self):
        rec = _Recorder()
        lock = threading.Lock()
        active = [0]
        two_entered = threading.Event()
        release = threading.Event()

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                with lock:
                    active[0] += 1
                    current = active[0]
                if current >= 2:
                    two_entered.set()
                try:
                    release.wait(timeout=5)
                    return {"url": "https://cdn.example/" + fid, "headers": {}}
                finally:
                    with lock:
                        active[0] -= 1
                    rec.leave()

        fids = ["limit-%d" % i for i in range(6)]
        v115._DL_MAX_CONCURRENCY = 2
        with patch.object(v115, "client", return_value=Client()):
            pool = ThreadPoolExecutor(max_workers=len(fids))
            try:
                futures = [pool.submit(v115.download_link, COOKIE_A, fid, "ua") for fid in fids]
                self.assertTrue(two_entered.wait(timeout=3), "two resolves never started")
                time.sleep(0.1)
                self.assertEqual(rec.peak, 2)
                self.assertEqual(rec.count(), 2)
                self.assertEqual(rec.active, 2)
            finally:
                release.set()
            try:
                results = [f.result(timeout=5) for f in futures]
            finally:
                pool.shutdown(wait=True)

        self.assertEqual(len(results), len(fids))
        self.assertEqual({r[0] for r in results},
                         {"https://cdn.example/" + fid for fid in fids})
        self.assertEqual(rec.count(), len(fids))
        self.assertLessEqual(rec.peak, 2)
        self.assertEqual(rec.active, 0)

    def test_accounts_do_not_block_each_other(self):
        rec = _Recorder()
        entered = threading.Event()
        release = threading.Event()

        class BlockingClient:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    entered.set()
                    release.wait(timeout=5)
                    return {"url": "https://cdn.example/" + fid, "headers": {}}
                finally:
                    rec.leave()

        class FastClient:
            def download_url(self, fid, app="web", user_agent=""):
                rec.enter(fid, app, user_agent)
                try:
                    return {"url": "https://cdn.example/" + fid, "headers": {}}
                finally:
                    rec.leave()

        def fake_client(cookies):
            return BlockingClient() if cookies == COOKIE_A else FastClient()

        v115._DL_MAX_CONCURRENCY = 1
        with patch.object(v115, "client", side_effect=fake_client):
            pool = ThreadPoolExecutor(max_workers=2)
            try:
                slow = pool.submit(v115.download_link, COOKIE_A, "acct-a-file", "ua-a")
                self.assertTrue(entered.wait(timeout=3), "account A resolve never started")
                started = time.monotonic()
                fast = v115.download_link(COOKIE_B, "acct-b-file", "ua-b")
                elapsed = time.monotonic() - started
                self.assertEqual(fast[0], "https://cdn.example/acct-b-file")
                self.assertLess(elapsed, 2.0)
                self.assertFalse(slow.done(), "account A unexpectedly finished")
            finally:
                release.set()
            try:
                slow_result = slow.result(timeout=5)
            finally:
                pool.shutdown(wait=True)

        self.assertEqual(slow_result[0], "https://cdn.example/acct-a-file")
        self.assertEqual(rec.count("acct-a-file"), 1)
        self.assertEqual(rec.count("acct-b-file"), 1)

    def test_full_semaphore_queues_instead_of_raising(self):
        entered = threading.Event()
        release = threading.Event()
        calls = []

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                calls.append(fid)
                if fid == "pick-busy":
                    entered.set()
                    release.wait(timeout=5)
                return {"url": "https://cdn.example/" + fid, "headers": {}}

        v115._DL_MAX_CONCURRENCY = 1
        with patch.object(v115, "client", return_value=Client()):
            pool = ThreadPoolExecutor(max_workers=2)
            try:
                first = pool.submit(v115.download_link, COOKIE_A, "pick-busy", "ua")
                self.assertTrue(entered.wait(timeout=3))
                second = pool.submit(v115.download_link, COOKIE_A, "pick-second", "ua")
                time.sleep(0.1)
                self.assertFalse(second.done(), "second call should queue on the account slot")
            finally:
                release.set()
            try:
                self.assertEqual(first.result(timeout=5)[0], "https://cdn.example/pick-busy")
                self.assertEqual(second.result(timeout=5)[0], "https://cdn.example/pick-second")
            finally:
                pool.shutdown(wait=True)
        self.assertEqual(calls, ["pick-busy", "pick-second"])
        self.assertEqual(len(v115._DL_CACHE), 2)


class V115CooldownTest(_V115StateMixin, unittest.TestCase):
    def test_rate_limit_keywords(self):
        for message in ("405 Method Not Allowed", "HTTP 429", "code=190044",
                        "请求过于频繁", "触发限流", "Too Many Requests", "RATE LIMIT"):
            self.assertTrue(v115._is_rate_limit(RuntimeError(message)), message)
        for message in ("timeout", "file not found", "invalid pickcode", ""):
            self.assertFalse(v115._is_rate_limit(RuntimeError(message)), message)

    def test_backoff_doubles_and_caps(self):
        ak = "unit-backoff"
        with patch.object(v115, "_DL_COOLDOWN_MAX", 30.0):
            steps = [v115._mark_rate_limit(ak) for _ in range(5)]
        self.assertEqual(steps, [5.0, 10.0, 20.0, 30.0, 30.0])
        self.assertGreater(v115._cooldown_remaining(ak), 0)
        v115._clear_cooldown(ak)
        self.assertEqual(v115._cooldown_remaining(ak), 0)

    def test_cooldown_blocks_same_account_without_new_client_calls(self):
        bad_calls = []

        class BadClient:
            def download_url(self, fid, app="web", user_agent=""):
                bad_calls.append((fid, app))
                raise RuntimeError("405 Method Not Allowed")

        class GoodClient:
            def download_url(self, fid, app="web", user_agent=""):
                return {"url": "https://cdn.example/" + fid, "headers": {}}

        def fake_client(cookies):
            return BadClient() if cookies == COOKIE_A else GoodClient()

        with patch.object(v115, "client", side_effect=fake_client), \
                patch.object(v115.time, "sleep"):
            with self.assertRaises(RuntimeError) as cm:
                v115.download_link(COOKIE_A, "limited-file", "ua")
            self.assertIn("限流", str(cm.exception))
            # One retry of the same app variant was attempted before cooling down.
            self.assertEqual(bad_calls, [("limited-file", "web"), ("limited-file", "web")])
            self.assertGreater(v115._cooldown_remaining(v115._account_key(COOKIE_A)), 0)

            # Same account, different file: rejected by cooldown, no client call.
            with self.assertRaises(RuntimeError) as cm2:
                v115.download_link(COOKIE_A, "other-file", "ua")
            self.assertIn("冷却", str(cm2.exception))
            self.assertEqual(len(bad_calls), 2)
            self.assertNotIn("other-file", [fid for fid, _ in bad_calls])

            # Another account is unaffected by this account's cooldown.
            other = v115.download_link(COOKIE_B, "free-file", "ua")

        self.assertEqual(other[0], "https://cdn.example/free-file")
        self.assertEqual(v115._cooldown_remaining(v115._account_key(COOKIE_B)), 0)

    def test_rate_limit_then_success_clears_cooldown(self):
        attempts = []

        class FlakyClient:
            def download_url(self, fid, app="web", user_agent=""):
                attempts.append(app)
                if len(attempts) == 1:
                    raise RuntimeError("429 Too Many Requests")
                return {"url": "https://cdn.example/recovered", "headers": {}}

        with patch.object(v115, "client", return_value=FlakyClient()), \
                patch.object(v115.time, "sleep"):
            url, _ = v115.download_link(COOKIE_A, "pick-recover", "ua")

        self.assertEqual(url, "https://cdn.example/recovered")
        self.assertEqual(attempts, ["web", "web"])
        ak = v115._account_key(COOKIE_A)
        self.assertNotIn(ak, v115._DL_COOLDOWN)
        self.assertEqual(v115._cooldown_remaining(ak), 0)

    def test_non_rate_limit_errors_fall_back_across_apps_then_android(self):
        sequence = []

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                sequence.append(("download_url", app))
                if app == "web":
                    raise RuntimeError("web app rejected request")
                return {"url": "https://cdn.example/android-ok", "headers": {}}

            def download_url_open(self, fid, user_agent=""):
                sequence.append(("download_url_open", None))
                raise RuntimeError("open api not enabled")

        with patch.object(v115, "client", return_value=Client()):
            url, _ = v115.download_link(COOKIE_A, "pick-fallback", "ua")

        self.assertEqual(url, "https://cdn.example/android-ok")
        self.assertEqual(sequence, [("download_url", "web"),
                                    ("download_url_open", None),
                                    ("download_url", "android")])
        self.assertNotIn(v115._account_key(COOKIE_A), v115._DL_COOLDOWN)

    def test_all_apps_failing_raises_generic_error_without_cooldown(self):
        sequence = []

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                sequence.append(app)
                raise RuntimeError("invalid pickcode")

            def download_url_open(self, fid, user_agent=""):
                sequence.append("open")
                raise RuntimeError("invalid pickcode")

        with patch.object(v115, "client", return_value=Client()):
            with self.assertRaises(RuntimeError) as cm:
                v115.download_link(COOKIE_A, "pick-bad", "ua")

        self.assertIn("无法解析下载链接", str(cm.exception))
        self.assertEqual(sequence, ["web", "open", "android"])
        self.assertNotIn(v115._account_key(COOKIE_A), v115._DL_COOLDOWN)


class DirectStreamRecoveryTest(_V115StateMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.cfg = {
            "stream_mode": "direct",
            "jellyfin": {"url": "http://jf"},
            "public_base": "https://anifin.example",
            "storage": {"115": {"cookies": COOKIE_A}},
        }

    def test_checked_url_retries_with_force_after_expired_403(self):
        resolve_calls = []
        probes = []

        def fake_resolve(cfg, source, ua, force=False):
            resolve_calls.append({"source": source, "ua": ua, "force": force})
            return NEW_URL if len(resolve_calls) == 2 else OLD_URL

        def fake_urlopen(request, timeout=None):
            probes.append((request.full_url,
                           request.get_header("Range"),
                           request.get_header("User-agent")))
            if request.full_url == OLD_URL:
                raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", Message(), None)
            return _Response(status=206, body=b"x", url=NEW_URL)

        with patch.object(D, "_resolve", side_effect=fake_resolve), \
                patch.object(D.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(v115, "clear_download_cache",
                             wraps=v115.clear_download_cache) as clearer:
            result = D._checked_url(self.cfg, SOURCE, "player-1")

        self.assertEqual(result, NEW_URL)
        self.assertEqual([c["force"] for c in resolve_calls], [False, True])
        self.assertEqual({c["ua"] for c in resolve_calls}, {"player-1"})
        self.assertEqual({c["source"] for c in resolve_calls}, {SOURCE})
        self.assertEqual(probes, [(OLD_URL, "bytes=0-0", "player-1"),
                                  (NEW_URL, "bytes=0-0", "player-1")])
        clearer.assert_called_once()
        self.assertEqual(clearer.call_args.kwargs, {"fid": ""})

    def test_checked_url_retries_once_for_expired_status_codes(self):
        for code in (401, 403, 404, 410, 412):
            with self.subTest(code=code):
                resolve_calls = []
                probes = []

                def fake_resolve(cfg, source, ua, force=False):
                    resolve_calls.append(force)
                    return OLD_URL

                def fake_urlopen(request, timeout=None):
                    probes.append(request.full_url)
                    raise urllib.error.HTTPError(
                        request.full_url, code, "Expired", Message(), None)

                with patch.object(D, "_resolve", side_effect=fake_resolve), \
                        patch.object(D.urllib.request, "urlopen", side_effect=fake_urlopen), \
                        patch.object(v115, "clear_download_cache",
                                     wraps=v115.clear_download_cache) as clearer:
                    result = D._checked_url(self.cfg, SOURCE, "player-1")

                self.assertEqual(result, "")
                self.assertEqual(resolve_calls, [False, True])
                self.assertEqual(probes, [OLD_URL, OLD_URL])
                self.assertEqual(clearer.call_count, 1)

    def test_checked_url_gives_up_after_two_failed_probes(self):
        resolve_calls = []
        probes = []

        def fake_resolve(cfg, source, ua, force=False):
            resolve_calls.append(force)
            return OLD_URL

        def fake_urlopen(request, timeout=None):
            probes.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", Message(), None)

        with patch.object(D, "_resolve", side_effect=fake_resolve), \
                patch.object(D.urllib.request, "urlopen", side_effect=fake_urlopen), \
                patch.object(v115, "clear_download_cache",
                             wraps=v115.clear_download_cache) as clearer:
            result = D._checked_url(self.cfg, SOURCE, "player-1")

        self.assertEqual(result, "")
        self.assertEqual(resolve_calls, [False, True])
        self.assertEqual(probes, [OLD_URL, OLD_URL])
        self.assertEqual(clearer.call_count, 1)

    def test_checked_url_rejects_non_public_url_without_probing(self):
        with patch.object(D, "_resolve", return_value="http://127.0.0.1/private") as resolve, \
                patch.object(D.urllib.request, "urlopen") as opener:
            result = D._checked_url(self.cfg, SOURCE, "player-1")

        self.assertEqual(result, "")
        resolve.assert_called_once()
        self.assertFalse(resolve.call_args.kwargs.get("force", False))
        opener.assert_not_called()

    def test_redirect_target_recovers_from_cached_403_end_to_end(self):
        calls = []

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                calls.append({"fid": fid, "app": app, "ua": user_agent})
                url = OLD_URL if len(calls) == 1 else NEW_URL
                return {"url": url, "headers": {}}

        # Warm the v115 cache with a link that is about to expire.
        with patch.object(v115, "client", return_value=Client()):
            primed = v115.download_link(COOKIE_A, "pick-e2e", "player-x")
            self.assertEqual(primed[0], OLD_URL)
            self.assertEqual(len(calls), 1)

            handler = SimpleNamespace(
                command="GET",
                path="/jellyfin/Videos/" + "a" * 32 + "/stream?static=true",
                headers={"Authorization": 'MediaBrowser Token="user-token"',
                         "User-Agent": "player-x"},
            )
            probes = []

            def fake_urlopen(request, timeout=None):
                probes.append(request.full_url)
                if request.full_url == OLD_URL:
                    raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", Message(), None)
                return _Response(status=206, body=b"x", url=NEW_URL)

            with patch.object(D.jelly, "_req", side_effect=[
                    (200, {"Id": "u", "Policy": {}}),
                    (200, {"MediaSources": [{"Id": "s", "SupportsDirectPlay": True}]}),
                    (200, {"Path": "/media/anif/user_meta/video.strm"}),
                ]) as jelly_req, \
                    patch.object(D, "_source_file", return_value=SOURCE), \
                    patch.object(D.urllib.request, "urlopen", side_effect=fake_urlopen):
                result = D.redirect_target(handler, self.cfg)

            self.assertEqual(result, NEW_URL)
            self.assertEqual(probes, [OLD_URL, NEW_URL])
            self.assertEqual([c["fid"] for c in calls], ["pick-e2e", "pick-e2e"])
            self.assertEqual([c["ua"] for c in calls], ["player-x", "player-x"])
            self.assertTrue(all(call.args[1] == "user-token"
                                for call in jelly_req.call_args_list))

            # Fresh link is now cached, so a follow-up play does not resolve again.
            follow_up = v115.download_link(COOKIE_A, "pick-e2e", "player-x")
            self.assertEqual(follow_up[0], NEW_URL)
            self.assertEqual(len(calls), 2)


LIVE_URL = os.environ.get("ANIFIN_LIVE_115_URL", "").strip()


@unittest.skipUnless(LIVE_URL, "set ANIFIN_LIVE_115_URL to run the read-only 115 Range probe")
class LiveV115RangeProbeTest(unittest.TestCase):
    def test_read_only_first_byte_range_probe(self):
        headers = {
            "User-Agent": os.environ.get("ANIFIN_LIVE_115_UA") or v115.DL_UA,
            "Range": "bytes=0-0",
        }
        cookie = os.environ.get("ANIFIN_LIVE_115_COOKIE") or ""
        if cookie:
            headers["Cookie"] = cookie
        self.assertTrue(D._https_public(LIVE_URL))
        request = urllib.request.Request(LIVE_URL, headers=headers)
        with urllib.request.urlopen(request, timeout=15) as response:
            self.assertIn(response.status, (200, 206))
            self.assertEqual(len(response.read(1)), 1)


if __name__ == "__main__":
    unittest.main()
