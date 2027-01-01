"""Regression tests for the unified 115/Quark cloud gate.

These tests use only local fakes; they verify that every cloud entry point
shares the short read cache, per-account concurrency/cooldown, and write
throttling/invalidation instead of bypassing the limiter.
"""
import os
import io
import sys
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_gate
import engine
import quark_offline as qo
import v115
import vquark


def reset_all():
    cloud_gate.reset()
    with v115._DL_GUARD:
        v115._DL_CACHE.clear()
        v115._DL_LOCKS.clear()
        v115._DL_COOLDOWN.clear()
        v115._DL_SEMAPHORES.clear()


class _115Fake:
    def __init__(self):
        self.calls = []
        self.entries = [{"cid": "c1", "n": "dir", "fc": 0}]
        self.search_rows = [{"fid": "f1", "n": "ep01.mkv", "s": 10, "fc": 1}]
        self.lock = threading.Lock()

    def fs_files(self, payload):
        with self.lock:
            self.calls.append(("fs_files", dict(payload)))
        return {"data": list(self.entries)}

    def fs_search(self, payload):
        with self.lock:
            self.calls.append(("fs_search", dict(payload)))
        return {"data": list(self.search_rows)}

    def fs_mkdir(self, name, pid=None):
        with self.lock:
            self.calls.append(("fs_mkdir", name, pid))
        return {"state": True, "cid": "new"}

    def fs_delete(self, cid):
        with self.lock:
            self.calls.append(("fs_delete", cid))
        return {"state": True}

    def user_info(self):
        with self.lock:
            self.calls.append(("user_info",))
        return {"data": {"name": "tester"}}


class _QuarkFake:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()

    def api(self, method, path, **kwargs):
        with self.lock:
            self.calls.append((method, path, kwargs))
        if path == "/file/sort":
            return ({"status": 200, "code": 0,
                     "metadata": {"_total": 1},
                     "data": {"list": [{"fid": "f1", "file_name": "ep.mkv",
                                        "file": True, "size": 5}]}}, {})
        if path == "/file/download":
            return ({"status": 200, "code": 0,
                     "data": [{"download_url": "https://cdn.example/q"}]}, {})
        if path == "/file":
            return ({"status": 200, "code": 0,
                     "data": {"fid": "newdir"}}, {})
        if path == "/file/delete":
            return ({"status": 200, "code": 0}, {})
        return ({"status": 200, "code": 0}, {})


class V115GateTest(unittest.TestCase):
    def setUp(self):
        reset_all()

    def tearDown(self):
        reset_all()

    def test_transient_error_classifier_and_labels(self):
        for message in (
                "115 账号并发已达上限，请稍后重试",
                "115 账号写操作并发已达上限，请稍后重试",
                "115 账号限流冷却中，请 30 秒后重试",
                "HTTP 429 Too Many Requests",
                "请求过于频繁",
                "request timed out"):
            self.assertTrue(cloud_gate.is_transient_error(message), message)
        self.assertTrue(cloud_gate.is_transient_error(cloud_gate.CloudRateLimited("冷却中")))
        self.assertTrue(cloud_gate.is_transient_error(TimeoutError("timed out")))
        self.assertTrue(cloud_gate.is_transient_error(ConnectionResetError("reset")))
        self.assertTrue(cloud_gate.is_transient_error(
            "115 账号并发等待超时，请稍后重试"))
        self.assertTrue(cloud_gate.is_transient_error(
            cloud_gate.CloudBusy("115 账号并发等待超时，请稍后重试")))
        for message in ("未找到片源", "115 文件不存在", "无权限访问该文件",
                        "115 账号已失效", "invalid pickcode", "视频大小超出限制"):
            self.assertFalse(cloud_gate.is_transient_error(message), message)
        self.assertEqual(
            cloud_gate.transient_error_label("115 账号写操作并发已达上限，请稍后重试"),
            "115 并发已满")
        self.assertEqual(
            cloud_gate.transient_error_label("115 账号并发已达上限，请稍后重试"),
            "115 并发已满")
        self.assertEqual(
            cloud_gate.transient_error_label("115 账号限流冷却中，请 30 秒后重试"),
            "115 账号限流冷却中")
        self.assertEqual(cloud_gate.transient_error_label(TimeoutError("timed out")),
                         "网络超时")
        self.assertEqual(
            cloud_gate.transient_error_label("115 账号并发等待超时，请稍后重试"),
            "115 并发等待超时")
        self.assertEqual(
            cloud_gate.transient_error_label("115 账号写操作并发等待超时，请稍后重试"),
            "115 并发等待超时")

    def test_acquire_timeout_configuration_semantics(self):
        p = cloud_gate._provider("timeout-config-test")
        for raw in ("", "0", "-1", "not-a-number"):
            with patch.dict(os.environ, {"ANIFIN_CLOUD_ACQUIRE_TIMEOUT": raw}):
                self.assertIsNone(cloud_gate._acquire_timeout(p), raw)
        with patch.dict(os.environ, {"ANIFIN_CLOUD_ACQUIRE_TIMEOUT": "2.5"}):
            self.assertEqual(cloud_gate._acquire_timeout(p), 2.5)

    def test_explicit_acquire_timeout_raises_cloud_busy(self):
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def hold():
            try:
                cloud_gate.call("timeout-test", "acct", lambda: (
                    entered.set(), release.wait(timeout=3), "held")[2], kind="read")
            except Exception as exc:                  # noqa: BLE001
                errors.append(exc)

        cloud_gate.reset("timeout-test")
        try:
            with patch.dict(os.environ, {
                    "ANIFIN_CLOUD_MAX_CONCURRENCY": "1",
                    "ANIFIN_CLOUD_WRITE_INTERVAL": "0",
                    "ANIFIN_CLOUD_ACQUIRE_TIMEOUT": "0.05"}):
                thread = threading.Thread(target=hold)
                thread.start()
                self.assertTrue(entered.wait(timeout=2))
                with self.assertRaises(cloud_gate.CloudBusy) as cm:
                    cloud_gate.call("timeout-test", "acct",
                                    lambda: "second", kind="read")
                self.assertIn("等待超时", str(cm.exception))
                release.set()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

                # Same deadline also bounds a blocked write lock.
                write_entered = threading.Event()
                write_release = threading.Event()

                def hold_write():
                    cloud_gate.call("timeout-test", "write-acct", lambda: (
                        write_entered.set(), write_release.wait(timeout=3),
                        "write")[2], kind="write")

                wt = threading.Thread(target=hold_write)
                wt.start()
                self.assertTrue(write_entered.wait(timeout=2))
                with self.assertRaises(cloud_gate.CloudBusy) as cm2:
                    cloud_gate.call("timeout-test", "write-acct",
                                    lambda: "second-write", kind="write")
                self.assertIn("写操作并发等待超时", str(cm2.exception))
                write_release.set()
                wt.join(timeout=3)
                self.assertFalse(wt.is_alive())
        finally:
            release.set()
            cloud_gate.reset("timeout-test")
        self.assertEqual(errors, [])

    def test_queued_waiter_rechecks_cooldown_and_releases_slot(self):
        for kind in ("read", "write"):
            with self.subTest(kind=kind):
                cloud_gate.reset("cooldown-race")
                release = threading.Event()
                try:
                    with patch.dict(os.environ, {
                            "ANIFIN_CLOUD_MAX_CONCURRENCY": "1",
                            "ANIFIN_CLOUD_ACQUIRE_TIMEOUT": ""}):
                        entered = threading.Event()
                        waiter_errors = []
                        ran = []
                        account = "acct-" + kind

                        def holder():
                            def hold():
                                entered.set()
                                self.assertTrue(release.wait(timeout=3))
                                raise RuntimeError("holder released")
                            try:
                                cloud_gate.call("cooldown-race", account,
                                                hold, kind=kind)
                            except RuntimeError:
                                pass

                        holder_thread = threading.Thread(target=holder)
                        holder_thread.start()
                        self.assertTrue(entered.wait(timeout=2))

                        def waiter():
                            try:
                                cloud_gate.call(
                                    "cooldown-race", account,
                                    lambda: ran.append(kind), kind=kind)
                            except Exception as exc:      # noqa: BLE001
                                waiter_errors.append(exc)

                        waiter_thread = threading.Thread(target=waiter)
                        waiter_thread.start()
                        time.sleep(0.1)
                        cloud_gate.mark_cooldown("cooldown-race", account)
                        release.set()
                        holder_thread.join(timeout=3)
                        waiter_thread.join(timeout=3)
                        self.assertFalse(holder_thread.is_alive())
                        self.assertFalse(waiter_thread.is_alive())
                        self.assertEqual(len(waiter_errors), 1)
                        self.assertIsInstance(waiter_errors[0],
                                              cloud_gate.CloudRateLimited)
                        self.assertEqual(ran, [])
                        cloud_gate.clear_cooldown("cooldown-race", account)
                        self.assertEqual(
                            cloud_gate.call("cooldown-race", account,
                                            lambda: "ok", kind=kind), "ok")
                finally:
                    release.set()
                    cloud_gate.reset("cooldown-race")

    def test_saturated_slots_queue_and_writes_do_not_starve_reads(self):
        results = []
        errors = []
        started = threading.Event()
        release = threading.Event()

        def slow_write():
            started.set()
            self.assertTrue(release.wait(timeout=3))
            return "slow"

        def run(fn):
            try:
                results.append(fn())
            except Exception as exc:                  # noqa: BLE001
                errors.append(exc)

        cloud_gate.reset("queue-test")
        try:
            with patch.dict(os.environ, {
                    "ANIFIN_CLOUD_MAX_CONCURRENCY": "2",
                    "ANIFIN_CLOUD_WRITE_INTERVAL": "0",
                    "ANIFIN_CLOUD_ACQUIRE_TIMEOUT": ""}):
                threads = [threading.Thread(target=run, args=(
                    lambda: cloud_gate.call("queue-test", "acct", slow_write,
                                            kind="write"),))]
                for i in range(2):
                    threads.append(threading.Thread(target=run, args=(
                        lambda i=i: cloud_gate.call(
                            "queue-test", "acct", lambda: "w%d" % i, kind="write"),)))
                threads[0].start()
                self.assertTrue(started.wait(timeout=2))
                for t in threads[1:]:
                    t.start()
                time.sleep(0.05)
                read_thread = threading.Thread(target=run, args=(
                    lambda: cloud_gate.call("queue-test", "acct",
                                            lambda: "read", kind="read"),))
                read_thread.start()
                read_thread.join(timeout=1.5)
                self.assertFalse(read_thread.is_alive(),
                                 "read starved behind queued writes")
                self.assertIn("read", results)
                release.set()
                for t in threads:
                    t.join(timeout=3)
                    self.assertFalse(t.is_alive())
        finally:
            release.set()
            cloud_gate.reset("queue-test")
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), ["read", "slow", "w0", "w1"])

    def test_direct_link_uses_same_gate_slot_as_other_115_calls(self):
        reset_all()
        entered = threading.Event()
        release = threading.Event()
        calls = []

        class Client:
            def download_url(self, fid, app="web", user_agent=""):
                calls.append(("link", fid))
                entered.set()
                release.wait(timeout=3)
                return {"url": "https://cdn.example/" + fid, "headers": {}}

            def fs_files(self, payload):
                calls.append(("list", payload))
                return {"data": []}

        with patch.object(v115, "_DL_MAX_CONCURRENCY", 1), \
             patch.object(v115, "client", return_value=Client()):
            with v115._DL_GUARD:
                v115._DL_SEMAPHORES.clear()
            pool = ThreadPoolExecutor(max_workers=2)
            try:
                link_future = pool.submit(v115.download_link, "UID=slot", "f1", "ua")
                self.assertTrue(entered.wait(timeout=2))
                list_future = pool.submit(
                    v115.call, "UID=slot", Client(), "fs_files",
                    {"cid": "0", "limit": 1, "offset": 0, "show_dir": 1})
                time.sleep(0.1)
                self.assertFalse(list_future.done(),
                                 "other 115 call bypassed the shared account slot")
            finally:
                release.set()
            try:
                self.assertEqual(link_future.result(timeout=3)[0],
                                 "https://cdn.example/f1")
                self.assertEqual(list_future.result(timeout=3), {"data": []})
            finally:
                pool.shutdown(wait=True)
        self.assertEqual(calls[0], ("link", "f1"))
        self.assertEqual(calls[1][0], "list")

    def test_listing_and_search_share_cache_and_writes_invalidate(self):
        fake = _115Fake()
        with patch.object(v115, "client", return_value=fake):
            a = v115.list_dir("UID=1", "root")
            b = v115.list_dir("UID=1", "root")
            self.assertEqual(a, b)
            self.assertEqual(len([x for x in fake.calls if x[0] == "fs_files"]), 1)

            rows1 = v115.invoke(v115._account_key("UID=1"), fake, "fs_search",
                                {"search_value": ".", "cid": "root", "limit": 10})
            rows2 = v115.invoke(v115._account_key("UID=1"), fake, "fs_search",
                                {"search_value": ".", "cid": "root", "limit": 10})
            self.assertEqual(rows1, rows2)
            self.assertEqual(len([x for x in fake.calls if x[0] == "fs_search"]), 1)

            v115.call("UID=1", fake, "fs_mkdir", "new", pid="root")
            # A write clears the account's read cache so post-move listings are fresh.
            v115.list_dir("UID=1", "root")
            self.assertEqual(len([x for x in fake.calls if x[0] == "fs_files"]), 2)

    def test_account_info_cached_and_cooldown_blocks_all_operations(self):
        fake = _115Fake()
        with patch.object(v115, "client", return_value=fake):
            self.assertEqual(v115.account("UID=info")["name"], "tester")
            self.assertEqual(v115.account("UID=info")["name"], "tester")
            self.assertEqual(len([x for x in fake.calls if x[0] == "user_info"]), 1)

        bad = _115Fake()
        bad.fs_files = lambda payload: (_ for _ in ()).throw(RuntimeError("405 Method Not Allowed"))
        other = _115Fake()
        with patch.object(v115, "client", side_effect=lambda ck: bad if ck == "UID=bad" else other), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError) as cm:
                v115.list_dir("UID=bad", "root")
            self.assertIn("限流", str(cm.exception))
            self.assertGreater(cloud_gate.cooldown_remaining(
                "115", v115._account_key("UID=bad")), 0)
            before = len(bad.calls)
            with self.assertRaises(RuntimeError) as cm2:
                v115.call("UID=bad", bad, "fs_mkdir", "new", pid="root")
            self.assertIn("冷却", str(cm2.exception))
            self.assertEqual(len(bad.calls), before)
            # A different account is unaffected.
            self.assertEqual(v115.list_dir("UID=good", "root"), other.entries)

    def test_write_operations_serialize_and_invalidate_after_rate_limit(self):
        active = 0
        peak = 0
        lock = threading.Lock()
        times = []

        class W:
            def fs_mkdir(self, name, pid=None):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                    times.append(time.time())
                time.sleep(0.03)
                with lock:
                    active -= 1
                return {"state": True, "cid": name}

        w = W()
        with patch.dict(os.environ, {"ANIFIN_CLOUD_WRITE_INTERVAL": "0.05"}):
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda i: v115.call("UID=w", w, "fs_mkdir", "d%d" % i),
                              range(4)))
        self.assertEqual(peak, 1)
        gaps = sorted(times)
        self.assertTrue(all(b - a >= 0.04 for a, b in zip(gaps, gaps[1:])), gaps)

        # A write rejected by rate limiting still enters the shared cooldown.
        limited = _115Fake()
        limited.fs_mkdir = lambda name, pid=None: (_ for _ in ()).throw(RuntimeError("429"))
        with patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError):
                v115.call("UID=lim", limited, "fs_mkdir", "x", pid="root")
        self.assertGreater(cloud_gate.cooldown_remaining(
            "115", v115._account_key("UID=lim")), 0)

    def test_engine_offline_entry_uses_shared_cooldown(self):
        class BadOffline:
            def clouddownload_task_add_url(self, payload):
                raise RuntimeError("HTTP 429 Too Many Requests")

        with patch.object(engine, "_client", return_value=BadOffline()), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError):
                engine.offline_add("UID=engine", "Demo", "a" * 40)
        self.assertGreater(cloud_gate.cooldown_remaining(
            "115", v115._account_key("UID=engine")), 0)

    def test_direct_link_and_other_calls_share_account_cooldown(self):
        class BadClient:
            def fs_files(self, payload):
                raise RuntimeError("405 Method Not Allowed")

        with patch.object(v115, "client", return_value=BadClient()), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError):
                v115.list_dir("UID=xlink", "root")
        calls = []
        class LinkClient:
            def download_url(self, fid, app="web", user_agent=""):
                calls.append(fid)
                return {"url": "https://cdn.example/x", "headers": {}}
        with patch.object(v115, "client", return_value=LinkClient()):
            with self.assertRaises(RuntimeError) as cm:
                v115.download_link("UID=xlink", "f1", "ua")
        self.assertIn("冷却", str(cm.exception))
        self.assertEqual(calls, [])

        class BadLink:
            def download_url(self, fid, app="web", user_agent=""):
                raise RuntimeError("405 Method Not Allowed")

            def download_url_open(self, fid, user_agent=""):
                raise RuntimeError("405 Method Not Allowed")

        with patch.object(v115, "client", return_value=BadLink()), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError):
                v115.download_link("UID=xlink2", "f1", "ua")
        blocked = _115Fake()
        with self.assertRaises(RuntimeError) as cm2:
            v115.call("UID=xlink2", blocked, "fs_mkdir", "x", pid="root")
        self.assertIn("冷却", str(cm2.exception))
        self.assertEqual(blocked.calls, [])


class QuarkGateTest(unittest.TestCase):
    def setUp(self):
        reset_all()

    def tearDown(self):
        reset_all()

    def test_web_list_and_download_cache_and_write_invalidation(self):
        fake = _QuarkFake()
        with patch.object(qo, "_api_call", side_effect=fake.api):
            r1 = qo.list_dir("qck", "root")
            r2 = qo.list_dir("qck", "root")
            self.assertEqual(r1, r2)
            self.assertEqual(len([x for x in fake.calls if x[1] == "/file/sort"]), 1)

            u1 = qo.download_url("qck", "f1")
            u2 = qo.download_url("qck", "f1")
            self.assertEqual(u1, u2)
            self.assertEqual(len([x for x in fake.calls if x[1] == "/file/download"]), 1)

            self.assertEqual(qo.mkdir("qck", "root", "new"), "newdir")
            qo.list_dir("qck", "root")
            self.assertEqual(len([x for x in fake.calls if x[1] == "/file/sort"]), 2)

    def test_web_raw_http_rate_limit_sets_account_cooldown(self):
        err = urllib.error.HTTPError("https://drive.quark.cn/x", 429,
                                     "Too Many Requests", {}, io.BytesIO(b"{}"))
        with patch.object(qo.urllib.request, "urlopen", side_effect=err), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError) as cm:
                qo.list_dir("qraw-cookie", "root")
            self.assertIn("限流", str(cm.exception))
            self.assertGreater(cloud_gate.cooldown_remaining(
                "quark", qo._quark_account_key("qraw-cookie")), 0)
            with self.assertRaises(RuntimeError) as cm2:
                qo.download_url("qraw-cookie", "f1")
            self.assertIn("冷却", str(cm2.exception))

    def test_web_rate_limit_blocks_next_operation_and_other_account_works(self):
        bad = _QuarkFake()
        bad.api = lambda method, path, **kwargs: (_ for _ in ()).throw(
            RuntimeError("HTTP 429 Too Many Requests"))
        good = _QuarkFake()
        with patch.object(qo, "_api_call", side_effect=lambda *a, **k: (bad if k.get("cookie") == "qbad" else good).api(*a, **k)), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError) as cm:
                qo.list_dir("qbad", "root")
            self.assertIn("限流", str(cm.exception))
            self.assertGreater(cloud_gate.cooldown_remaining(
                "quark", qo._quark_account_key("qbad")), 0)
            before = len(bad.calls)
            with self.assertRaises(RuntimeError) as cm2:
                qo.download_url("qbad", "f1")
            self.assertIn("冷却", str(cm2.exception))
            self.assertEqual(len(bad.calls), before)
            self.assertTrue(qo.list_dir("qgood", "root")["files"])

    def test_write_invalidates_cache_and_rate_limit_cools_account(self):
        fake = _QuarkFake()
        with patch.object(qo, "_api_call", side_effect=fake.api):
            qo.list_dir("qck", "root")
            qo.mkdir("qck", "root", "new")
            qo.list_dir("qck", "root")
            self.assertEqual(len([x for x in fake.calls if x[1] == "/file/sort"]), 2)

        calls = []

        def limited(method, path, **kwargs):
            calls.append((method, path))
            if method == "POST":
                raise RuntimeError("HTTP 429 Too Many Requests")
            return fake.api(method, path, **kwargs)

        with patch.object(qo, "_api_call", side_effect=limited), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError):
                qo.mkdir("qwr", "root", "blocked")
            self.assertGreater(cloud_gate.cooldown_remaining(
                "quark", qo._quark_account_key("qwr")), 0)
            before = len(calls)
            with self.assertRaises(RuntimeError) as cm:
                qo.download_url("qwr", "f1")
            self.assertIn("冷却", str(cm.exception))
            self.assertEqual(len(calls), before)

    def test_tv_list_and_link_cache(self):
        req_calls = []
        raw_calls = []

        def fake_req(path, method="GET", params=None, token="", device_id=""):
            req_calls.append((path, dict(params or {})))
            return {"data": {"files": [{"filename": "ep.mkv", "fid": "f1",
                                         "file_type": 1, "size": 3}],
                             "total_count": 1}}

        with patch.object(vquark, "_req", side_effect=fake_req), \
             patch.object(vquark, "_tv_download_url_raw",
                          side_effect=lambda *a: raw_calls.append(a) or "https://cdn.example/tv"):
            a = vquark.list_dir("tok-cache", "dev", "0")
            b = vquark.list_dir("tok-cache", "dev", "0")
            self.assertEqual(a, b)
            self.assertEqual(len(req_calls), 1)
            u1 = vquark.download_url("tok-cache", "dev", "f1")
            u2 = vquark.download_url("tok-cache", "dev", "f1")
            self.assertEqual((u1, u2), ("https://cdn.example/tv", "https://cdn.example/tv"))
            self.assertEqual(len(raw_calls), 1)

    def test_tv_raw_http_download_cache_does_not_deadlock(self):
        calls = []

        class Resp:
            def read(self):
                return b'{"status":200,"data":{"download_url":"https://cdn.example/raw"}}'

        def fake_open(rq, timeout=None):
            calls.append(rq.full_url)
            return Resp()

        with patch.object(vquark.urllib.request, "urlopen", side_effect=fake_open):
            u1 = vquark.download_url("tok-raw", "dev", "f1")
            u2 = vquark.download_url("tok-raw", "dev", "f1")
        self.assertEqual((u1, u2), ("https://cdn.example/raw", "https://cdn.example/raw"))
        self.assertEqual(len(calls), 1)

    def test_tv_list_fallback_and_cooldown_blocks_followup_download(self):
        calls = []

        def limited_req(path, method="GET", params=None, token="", device_id=""):
            calls.append((path, token))
            raise RuntimeError("HTTP 429 Too Many Requests")

        with patch.object(vquark, "_req", side_effect=limited_req), \
             patch("cloud_gate.time.sleep"):
            with self.assertRaises(RuntimeError) as cm:
                vquark.list_dir("tok-bad", "dev", "0")
            self.assertIn("限流", str(cm.exception))
            self.assertGreater(cloud_gate.cooldown_remaining(
                "quark", vquark._account_key("tok-bad", "dev")), 0)
            before = len(calls)
            with self.assertRaises(RuntimeError) as cm2:
                vquark.download_url("tok-bad", "dev", "f1")
            self.assertIn("冷却", str(cm2.exception))
            self.assertEqual(len(calls), before)


if __name__ == "__main__":
    unittest.main()
