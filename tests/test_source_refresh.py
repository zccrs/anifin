"""后台来源刷新任务：立即返回、落盘、并发去重、SSE 进度。"""
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import main as A
import download_sources as DS
import source_refresh as SR


def make_work():
    return {
        "id": "w1",
        "title": "测试作品",
        "path": "动漫/2026年-秋季番/测试作品 (2026)",
        "year": "2026",
        "library": "动漫",
        "tmdb": "1",
        "seasons": [{"season": 1, "episodes": [
            {"ep": i, "aired": f"2026-10-{i:02d}"} for i in range(1, 4)]}],
    }


def bili_ugc(ep=1):
    return {(1, ep): [{
        "source": "bilibili",
        "release_title": f"[B站] 测试作品 第{ep}话",
        "direct": True,
        "quality": {"group": "B站", "up": "测试UP"},
        "bili_ep": {"bvid": "BVrefresh", "page": ep, "cid": 900 + ep,
                    "ep_id": 0, "author": "测试UP"},
    }]}


class SourceRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patch_cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.patch_cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.port = cls.server.server_port
        cls.url = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.patch_cfg.stop()
        if not cls.ready:
            A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def setUp(self):
        A.event_checker.reset()
        Path(A.C.CFG_PATH).unlink(missing_ok=True)
        A.C.load()
        SR.reset_state()

    def tearDown(self):
        A.event_checker.wait_idle(2)
        A.event_checker.reset()
        SR.reset_state()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
                                     headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def get(self, path):
        return self.call(path)

    def post(self, path, body):
        return self.call(path, body)

    def wait_task(self, task_id, timeout=8):
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.get("/api/work/sources/task?task_id=" + task_id)
            if r.get("ok") and not r["task"].get("running"):
                return r["task"]
            time.sleep(0.02)
        raise AssertionError("source refresh task did not finish")

    def _meta(self, td, create=True):
        meta = Path(td) / "meta"
        work = make_work()
        if create:
            (meta / work["path"] / "Season 01").mkdir(parents=True, exist_ok=True)
        A.C.patch({"meta_dir": str(meta),
                   "sources": {"bilibili": {"cookies": "ck"}}})
        return meta, work

    def test_trigger_returns_immediately_and_background_persists_sources(self):
        gate = threading.Event()
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            d = meta / work["path"] / "Season 01"
            (d / "S01E01.sources.json").write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0,
                "sources": [{"source": "legacy", "release_title": "旧来源",
                             "magnet": "magnet:?xt=urn:btih:" + "a" * 40}],
            }, ensure_ascii=False), encoding="utf-8")

            def slow_bili(work, cookies="", log=None):
                gate.wait(3)
                return bili_ugc(1), []

            def fake_search(cfg, src, query, log):
                if src.get("id") == "dmhy" and query == "测试作品":
                    return [
                        {"title": "[GroupA] 测试作品 - 01 [1080p]",
                         "torrent": "https://example.test/1.torrent", "size": 100},
                        {"title": "[GroupA] 测试作品 - 02 [1080p]",
                         "torrent": "https://example.test/2.torrent", "size": 100},
                    ]
                return []

            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None), \
                 patch.object(A.vbili, "collect_for_work", side_effect=slow_bili), \
                 patch.object(SR, "_search_source", side_effect=fake_search):
                t0 = time.time()
                r = self.post("/api/work/sources/refresh", {"id": "w1", "season": 1})
                elapsed = time.time() - t0
                self.assertTrue(r.get("ok"), r)
                self.assertTrue(r.get("task_id"))
                self.assertEqual(r["task"]["status"], "running")
                self.assertLess(elapsed, 1.0, "trigger must not wait for source fetching")
                gate.set()
                task = self.wait_task(r["task_id"])

            self.assertEqual(task["status"], "done")
            self.assertGreater(task.get("seq", 0), 0)
            self.assertGreaterEqual(task["total"], 2)
            self.assertEqual(task["done"], task["total"])
            self.assertGreaterEqual(task["updated"], 3)
            sources = []
            for fp in d.glob("*.sources.json"):
                try:
                    obj = json.loads(fp.read_text(encoding="utf-8"))
                except ValueError:
                    continue
                if int(obj.get("season") or 1) == 1 and int(obj.get("episode") or 0) == 1:
                    sources.extend(obj.get("sources") or [])
            self.assertTrue(any(s.get("source") == "legacy" for s in sources))
            self.assertTrue(any(s.get("source") == "dmhy" for s in sources))
            bili = [s for s in sources if s.get("source") == "bilibili"]
            self.assertTrue(bili)
            self.assertEqual(bili[0]["bili_ep"]["cid"], 901)
            ep2 = json.loads((d / "S01E02.sources.json").read_text(encoding="utf-8"))
            self.assertTrue(any(s.get("source") == "dmhy" and s.get("episode") == 2
                                for s in ep2["sources"]))

    def test_duplicate_trigger_reuses_running_task(self):
        gate = threading.Event()
        calls = {"n": 0}
        with tempfile.TemporaryDirectory() as td:
            _, work = self._meta(td)

            def slow_bili(work, cookies="", log=None):
                calls["n"] += 1
                gate.wait(3)
                return {}, []

            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None), \
                 patch.object(A.vbili, "collect_for_work", side_effect=slow_bili), \
                 patch.object(SR, "_search_source", return_value=[]):
                first = self.post("/api/work/sources/refresh", {"id": "w1"})
                second = self.post("/api/work/sources/refresh", {"id": "w1"})
                self.assertTrue(first.get("ok"))
                self.assertTrue(second.get("ok"))
                self.assertEqual(second["task_id"], first["task_id"])
                self.assertTrue(second.get("reused"))
                self.assertEqual(calls["n"], 1)
                gate.set()
                task = self.wait_task(first["task_id"])
            self.assertEqual(task["status"], "done")
            self.assertEqual(calls["n"], 1)

    def test_refresh_dedupe_collapses_repeated_same_group_release(self):
        rows = [
            {"source": "dmhy", "group": "异域字幕组", "release_title": "[异域字幕组] Crystal S01E01 [1080p]",
             "torrent_url": "https://one.test/a.torrent", "episode": 1},
            {"source": "nyaa", "group": "异域字幕组", "release_title": "[异域字幕组] Crystal S01E01 [1080p]",
             "torrent_url": "https://two.test/a.torrent", "infohash": "a" * 40, "episode": 1},
        ]
        deduped = SR._dedupe_candidates(rows)
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].get("infohash"), "a" * 40)

    def test_persist_rss_dedupes_existing_sidecar_and_live_refresh_keeps_it(self):
        import download_manager as DM
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            d = meta / work["path"] / "Season 01"
            ih = "e" * 40
            (d / "S01E01.sources.json").write_text(json.dumps({
                "season": 1, "episode": 1, "default_index": 0,
                "sources": [
                    {"title": "[GroupA] 测试作品 - 01 [1080p]",
                     "torrent": f"https://mikanime.tv/Download/20240101/{ih}.torrent",
                     "season": 1, "episode": 1},
                    {"title": "[GroupA] 测试作品 - 01 [1080p]",
                     "torrent": f"https://mikanani.me/Download/20240101/{ih}.torrent",
                     "season": 1, "episode": 1},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            per_source = {"mikan_cn": {
                "singles": {(1, 1): [{
                    "source": "mikan_cn", "season": 1, "episode": 1,
                    "release_title": "[GroupA] 测试作品 - 01 [1080p]",
                    "torrent_url": f"https://mikanani.me/Download/20240101/{ih}.torrent",
                    "infohash": ih, "score": 100,
                }]},
                "batches": [], "count": 1,
            }}
            rows, eps = SR._persist_rss(work, str(meta), work["path"], per_source)
            self.assertEqual(eps, 1)
            self.assertEqual(rows, 1)
            saved = json.loads((d / "S01E01.sources.json").read_text(encoding="utf-8"))
            self.assertEqual(saved.get("work_id"), work["id"])
            self.assertEqual(len(saved["sources"]), 1)
            self.assertEqual(saved["sources"][0].get("infohash"), ih)
            # A later detached live refresh must merge into the same deduped row,
            # not overwrite it with raw mirror duplicates.
            DM._persist_live_sources(work, str(meta), work["path"], 1, [{
                "title": "[GroupA] 测试作品 - 01 [1080p]",
                "torrent": f"https://mikanime.tv/Download/20240101/{ih}.torrent",
                "season": 1, "episode": 1,
            }])
            saved = json.loads((d / "S01E01.sources.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved["sources"]), 1)
            self.assertEqual(saved["sources"][0].get("infohash"), ih)
            self.assertEqual(saved["sources"][0].get("source"), "mikan_cn")

    def test_empty_and_failed_refresh_preserve_existing_sidecars(self):
        """c_469nqj: empty/timeout/failed refresh must never write an empty payload."""
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            sidecar = meta / work["path"] / "Season 01" / "S01E01.sources.json"
            initial = {"schema": 1, "season": 1, "episode": 1, "default_index": 0,
                       "sources": [
                           {"source": "metadata", "release_title": "[元数据] 01",
                            "infohash": "a" * 40, "season": 1, "episode": 1},
                           {"source": "local", "release_title": "[本地] 01",
                            "infohash": "b" * 40, "season": 1, "episode": 1},
                       ]}
            raw = json.dumps(initial, ensure_ascii=False, separators=(",", ":"))
            sidecar.write_text(raw, encoding="utf-8")

            self.assertEqual(SR._persist_rss(work, str(meta), work["path"], {}), (0, 0))
            self.assertEqual(SR._persist_rss(work, str(meta), work["path"], {
                "nyaa": {"singles": {}, "batches": [], "count": 0, "errors": ["timeout"]},
            }), (0, 0))
            self.assertEqual(sidecar.read_text(encoding="utf-8"), raw)

            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None), \
                 patch.object(A.vbili, "collect_for_work", side_effect=TimeoutError(" bilibili timeout")), \
                 patch.object(SR, "_search_source", side_effect=TimeoutError("rss timeout")):
                started = SR.start_refresh("w1", season=1)
                task = self.wait_task(started["task_id"])
            self.assertEqual(task["status"], "failed")
            self.assertEqual(sidecar.read_text(encoding="utf-8"), raw)

    def test_bulk_refresh_appends_without_dropping_local_or_metadata_same_source(self):
        """c_469nqj: 1000+ refreshed rows must not clear same-source local/metadata rows."""
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            d = meta / work["path"] / "Season 01"
            sidecar = d / "S01E01.sources.json"
            before = [
                {"source": "nyaa", "release_title": "[元数据] 芙莉莲 - 01",
                 "infohash": "1" * 40, "season": 1, "episode": 1},
                {"source": "dmhy", "release_title": "[本地] 芙莉莲 - 01",
                 "infohash": "2" * 40, "season": 1, "episode": 1},
                {"source": "nyaa", "release_title": "[本地nyaa] 芙莉莲 - 01",
                 "infohash": "3" * 40, "season": 1, "episode": 1},
            ]
            sidecar.write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0, "sources": before,
            }, ensure_ascii=False), encoding="utf-8")
            refreshed = [{"source": "nyaa", "release_title": f"[刷新{i}] 芙莉莲 - 01",
                          "infohash": "%040x" % i, "season": 1, "episode": 1}
                         for i in range(10, 1010)]
            per_source = {"nyaa": {"singles": {(1, 1): refreshed}, "batches": [], "count": len(refreshed)}}
            SR._persist_rss(work, str(meta), work["path"], per_source)
            saved = json.loads(sidecar.read_text(encoding="utf-8"))["sources"]
            hashes = {s.get("infohash") for s in saved}
            for row in before:
                self.assertIn(row["infohash"], hashes,
                              "pre-existing local/metadata source must survive same-source refresh")
            self.assertIn("%040x" % 1009, hashes)
            self.assertGreaterEqual(len(saved), len(before) + len(refreshed) - 1)

    def test_refresh_exception_during_atomic_write_keeps_old_sidecar(self):
        """c_469nqj: exception mid-write preserves the old file and leaves no temp."""
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            d = meta / work["path"] / "Season 01"
            sidecar = d / "S01E01.sources.json"
            raw = json.dumps({"schema": 1, "season": 1, "episode": 1, "default_index": 0,
                              "sources": [{"source": "local", "release_title": "[本地] 01",
                                           "infohash": "a" * 40, "season": 1, "episode": 1}]},
                             ensure_ascii=False, separators=(",", ":"))
            sidecar.write_text(raw, encoding="utf-8")
            orig_dump = DS.json.dump
            calls = {"n": 0}

            def failing_dump(obj, fh, **kwargs):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("simulated crash while writing sidecar")
                return orig_dump(obj, fh, **kwargs)

            with patch.object(DS.json, "dump", side_effect=failing_dump):
                with self.assertRaises(RuntimeError):
                    DS.merge_and_write_sidecars(work, str(meta), work["path"], 1, {
                        1: [{"source": "nyaa", "release_title": "[新] 01",
                             "infohash": "b" * 40, "season": 1, "episode": 1}],
                    })
            self.assertEqual(sidecar.read_text(encoding="utf-8"), raw)
            self.assertEqual(list(d.glob(".sources.*.tmp")), [])

    def test_concurrent_rss_refresh_writers_keep_all_sources(self):
        """c_469nqj: concurrent same-sidecar refreshes must never delete each other's rows."""
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            d = meta / work["path"] / "Season 01"
            sidecar = d / "S01E01.sources.json"
            sidecar.write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0,
                "sources": [
                    {"source": "dmhy", "release_title": "[元数据] 01",
                     "infohash": "a" * 40, "season": 1, "episode": 1},
                    {"source": "nyaa", "release_title": "[本地] 01",
                     "infohash": "b" * 40, "season": 1, "episode": 1},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            errors = []

            def run(sid, ih):
                try:
                    SR._persist_rss(work, str(meta), work["path"], {
                        sid: {"singles": {(1, 1): [{"source": sid,
                                                    "release_title": f"[{sid}] 01",
                                                    "infohash": ih, "season": 1, "episode": 1}]},
                              "batches": [], "count": 1},
                    })
                except Exception as exc:                  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=run, args=("dmhy", "c" * 40)),
                       threading.Thread(target=run, args=("nyaa", "d" * 40))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
            self.assertFalse(errors)
            hashes = {s.get("infohash") for s in
                      json.loads(sidecar.read_text(encoding="utf-8"))["sources"]}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40, "d" * 40} <= hashes)

    def test_fuse_view_upper_mismatch_keeps_upper_local_sources(self):
        """c_469nqj: stale FUSE view must not overwrite writable upper sidecars."""
        import meta_layout as ML
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            meta, upper = root / "meta", root / "upper"
            _, work = self._meta(str(root))
            rel = work["path"]
            vis = meta / rel / "Season 01"
            up = upper / rel / "Season 01"
            vis.mkdir(parents=True, exist_ok=True)
            up.mkdir(parents=True, exist_ok=True)
            meta_row = {"source": "nyaa", "release_title": "[元数据] 01",
                        "infohash": "a" * 40, "season": 1, "episode": 1}
            local_rows = [
                {"source": "local", "release_title": "[本地] 01",
                 "infohash": "b" * 40, "season": 1, "episode": 1},
                {"source": "nyaa", "release_title": "[本地nyaa] 01",
                 "infohash": "c" * 40, "season": 1, "episode": 1},
            ]
            ep2_local = {"source": "local", "release_title": "[本地] 02",
                         "infohash": "e" * 40, "season": 1, "episode": 2}
            for d, rows in ((vis, [meta_row]), (up, [meta_row] + local_rows)):
                (d / "S01E01.sources.json").write_text(json.dumps({
                    "schema": 1, "season": 1, "episode": 1, "default_index": 0, "sources": rows,
                }, ensure_ascii=False), encoding="utf-8")
            (up / "S01E02.sources.json").write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 2, "default_index": 0, "sources": [ep2_local],
            }, ensure_ascii=False), encoding="utf-8")
            with patch.object(ML, "writable_meta_root", return_value=str(upper)):
                DS.merge_and_write_sidecars(work, str(meta), rel, 1, {
                    1: [{"source": "nyaa", "release_title": "[刷新] 01",
                         "infohash": "d" * 40, "season": 1, "episode": 1}],
                    2: [{"source": "nyaa", "release_title": "[刷新] 02",
                         "infohash": "f" * 40, "season": 1, "episode": 2}],
                })
            ep1 = {s.get("infohash") for s in
                   json.loads((up / "S01E01.sources.json").read_text(encoding="utf-8"))["sources"]}
            ep2 = {s.get("infohash") for s in
                   json.loads((up / "S01E02.sources.json").read_text(encoding="utf-8"))["sources"]}
            self.assertTrue({"a" * 40, "b" * 40, "c" * 40, "d" * 40} <= ep1, ep1)
            self.assertTrue({"e" * 40, "f" * 40} <= ep2, ep2)

    def test_metadata_bundled_sources_with_season_mismatch_are_preserved(self):
        """c_469nqj: strict additive merge keeps existing rows even if season differs."""
        with tempfile.TemporaryDirectory() as td:
            meta, work = self._meta(td)
            sidecar = meta / work["path"] / "Season 01" / "S01E01.sources.json"
            sidecar.write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0,
                "sources": [{"source": "metadata", "release_title": "[元数据] 01",
                             "infohash": "a" * 40, "season": 2, "episode": 1}],
            }, ensure_ascii=False), encoding="utf-8")
            SR._persist_rss(work, str(meta), work["path"], {
                "nyaa": {"singles": {(1, 1): [{"source": "nyaa", "release_title": "[刷新] 01",
                                               "infohash": "b" * 40, "season": 1, "episode": 1}]},
                         "batches": [], "count": 1},
            })
            hashes = {s.get("infohash") for s in
                      json.loads(sidecar.read_text(encoding="utf-8"))["sources"]}
            self.assertTrue({"a" * 40, "b" * 40} <= hashes, hashes)

    def test_episode_api_rows_retain_download_fields(self):
        with tempfile.TemporaryDirectory() as td:
            season = Path(td) / "Season 01"
            season.mkdir()
            (season / "S01E01.sources.json").write_text(json.dumps({
                "season": 1, "episode": 1, "default_index": 0,
                "sources": [{"source": "dmhy", "group": "异域字幕组", "title": "Crystal E01",
                             "size": 123, "score": 45, "infohash": "a" * 40,
                             "torrent_url": "https://example.test/a.torrent"}],
            }), encoding="utf-8")
            row = DS.episode_sources(td)[(1, 1)]["sources"][0]
            self.assertEqual(row["infohash"], "a" * 40)
            self.assertEqual(row["torrent_url"], "https://example.test/a.torrent")
            self.assertEqual(row["group"], "异域字幕组")
            self.assertEqual(row["score"], 45)

    def test_sse_emits_progress_and_completion_events(self):
        gate = threading.Event()
        with tempfile.TemporaryDirectory() as td:
            _, work = self._meta(td)

            def slow_bili(work, cookies="", log=None):
                gate.wait(3)
                return bili_ugc(1), []

            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None), \
                 patch.object(A.vbili, "collect_for_work", side_effect=slow_bili), \
                 patch.object(SR, "_search_source", return_value=[]):
                conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
                conn.request("GET", "/api/events")
                resp = conn.getresponse()
                try:
                    self.assertEqual(resp.status, 200)
                    self.assertIn(b"connected", resp.fp.readline())
                    trigger = self.post("/api/work/sources/refresh", {"id": "w1"})
                    task_id = trigger["task_id"]
                    events = []
                    current_event = ""
                    deadline = time.time() + 8
                    released = False
                    while time.time() < deadline:
                        raw = resp.fp.readline()
                        if not raw:
                            break
                        line = raw.decode("utf-8", "ignore").strip()
                        if line.startswith("event:"):
                            current_event = line.split(":", 1)[1].strip()
                        elif line.startswith("data:") and current_event == "source-refresh":
                            payload = json.loads(line.split(":", 1)[1].strip())
                            if payload.get("work_id") != "w1":
                                continue
                            events.append(payload)
                            if not released:
                                released = True
                                gate.set()
                            if payload.get("status") == "done":
                                break
                    gate.set()
                    self.assertTrue(events, "expected source-refresh SSE events")
                    self.assertTrue(any(e.get("status") == "running" for e in events))
                    self.assertEqual(events[-1].get("task_id"), task_id)
                    self.assertEqual(events[-1].get("status"), "done")
                    self.assertGreaterEqual(int(events[-1].get("updated") or 0), 1)
                finally:
                    conn.close()
            task = self.wait_task(task_id)
            self.assertEqual(task["status"], "done")

    def test_season_mismatch_release_rejected_for_seasonless_title(self):
        work = {
            "id": "212bcb8bcc2f", "title": "无职转生～到了异世界就拿出真本事～",
            "series_title": "无职转生", "season_number": 1,
            "seasons": [{"season": 1, "episodes": [{"ep": e} for e in range(1, 12)]}],
        }
        s3 = "[ANi] 无职转生～到了异世界就拿出真本事～第三季 - 10 [1080P]"
        s1 = "[桜都字幕组] 无职转生～到了异世界就拿出真本事～ / Mushoku Tensei [10][1080p]"
        self.assertFalse(SR._title_relevant(work, s3))
        self.assertTrue(SR._title_relevant(work, s1))
        self.assertIsNone(SR._release_season(work, s3))
        self.assertEqual(SR._release_season(work, s1), 1)
        part2 = {
            "id": "w2", "title": "无职转生～到了异世界就拿出真本事～ 第2部分",
            "series_title": "无职转生", "season_number": 1,
            "seasons": [{"season": 1, "episodes": [{"ep": e} for e in range(1, 13)]}],
        }
        self.assertTrue(SR._title_relevant(part2, "无职转生～到了异世界就拿出真本事～ 第2部分 [03]"))
        self.assertEqual(SR._release_season(part2, "无职转生～到了异世界就拿出真本事～ 第2部分 [03]"), 1)
        split_s2 = {
            "id": "w3", "title": "无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分",
            "series_title": "无职转生", "season_number": 2,
            "seasons": [{"season": 1, "episodes": [{"ep": e} for e in range(1, 13)]}],
        }
        self.assertEqual(SR._release_season(split_s2, "[组] 无职转生 第二季 [03]"), 1)
        self.assertIsNone(SR._release_season(split_s2, "[组] 无职转生 第三季 [03]"))

    def test_local_channels_mode_does_not_probe_network(self):
        with tempfile.TemporaryDirectory() as td:
            _, work = self._meta(td)
            with patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=[]), \
                 patch.object(A.vbili, "find_work_episodes",
                              side_effect=AssertionError("local mode must not probe Bilibili")), \
                 patch.object(A.engine, "search_site",
                              side_effect=AssertionError("local mode must not search sites")):
                r = self.get("/api/channels?id=w1&local=1")
            self.assertTrue(r.get("ok"), r)
            self.assertTrue(r.get("channels"))
            bc = next(c for c in r["channels"] if c["id"] == "bilibili")
            self.assertEqual(bc["note"], "本地暂无来源，后台刷新中…")

    def test_movie_refresh_persists_single_release_without_episode_number_to_root_sidecar(self):
        # 卡片 c_5w0ci1：电影单集发布标题不含集号（带年份），旧 parse_ep 直接丢弃。
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            rel = "电影/青春猪头少年不会梦到亲爱好朋友 (2026)"
            wd = meta / rel
            wd.mkdir(parents=True)
            (wd / "青春猪头少年不会梦到亲爱好朋友 (2026).strm").write_text(
                "http://placeholder", encoding="utf-8")
            work = {
                "id": "1b34a261e9cc",
                "title": "青春猪头少年不会梦到亲爱好朋友",
                "original_title": "青春ブタ野郎はディアフレンドの夢を見ない",
                "year": "2026", "library": "电影", "episodes": 1, "path": rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "aired": "2026-10-16"}]}],
            }
            A.C.patch({"meta_dir": str(meta),
                       "sources": {"bilibili": {"cookies": ""}}})

            def fake_search(cfg, src, query, log):
                if src.get("id") == "dmhy" and query == work["title"]:
                    return [
                        {"title": "[LoliHouse] 青春猪头少年不会梦到亲爱好朋友 (2026) [1080p]",
                         "torrent": "https://example.test/movie-1.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 2026 [1080p]",
                         "torrent": "https://example.test/movie-2.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱的朋友 [1080p]",
                         "torrent": "https://example.test/movie-3.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到圣诞服女郎 - 02 [1080p]",
                         "torrent": "https://example.test/other-work.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到怀梦美少女 [1080p]",
                         "torrent": "https://example.test/other-movie.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) [PV]",
                         "torrent": "https://example.test/pv.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) [全角ＰＶ]",
                         "torrent": "https://example.test/fullwidth-pv.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) 合集 [1080p]",
                         "torrent": "https://example.test/collection.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) 全集 [1080p]",
                         "torrent": "https://example.test/complete.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) Fin [1080p]",
                         "torrent": "https://example.test/fin.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) 全1集 特典 [1080p]",
                         "torrent": "https://example.test/batch-special.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) 第1-2集 PV [1080p]",
                         "torrent": "https://example.test/batch-pv.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 续集 [1080p]",
                         "torrent": "https://example.test/sequel.torrent", "size": 100},
                        {"title": "[Group] 青春猪头少年不会梦到亲爱好朋友 剧场版2 [1080p]",
                         "torrent": "https://example.test/sequel2.torrent", "size": 100},
                    ]
                return []

            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None), \
                 patch.object(A.vbili, "collect_for_work", return_value=({}, [])), \
                 patch.object(SR, "_search_source", side_effect=fake_search):
                r = self.post("/api/work/sources/refresh",
                              {"id": work["id"], "season": 1})
                task = self.wait_task(r["task_id"])
            self.assertEqual(task["status"], "done")
            self.assertGreaterEqual(task["updated"], 1)
            sidecar = wd / "青春猪头少年不会梦到亲爱好朋友 (2026).sources.json"
            self.assertTrue(sidecar.is_file())
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual((saved["season"], saved["episode"]), (1, 1))
            titles = {s["release_title"] for s in saved["sources"]}
            self.assertEqual(titles, {
                "[LoliHouse] 青春猪头少年不会梦到亲爱好朋友 (2026) [1080p]",
                "[Group] 青春猪头少年不会梦到亲爱好朋友 2026 [1080p]",
                "[Group] 青春猪头少年不会梦到亲爱的朋友 [1080p]",
            })
            self.assertFalse((wd / "Season 01").exists())
            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None):
                srcs = self.get("/api/work/sources?id=" + work["id"])
            self.assertTrue(srcs["ok"])
            self.assertEqual(srcs["count"], 3)
            self.assertTrue(all(s["episode"] == 1 for s in srcs["sources"]))

            # /api/channels scoring must apply the same movie guards.
            A._CHANNEL_CACHE.clear()
            bad_items = [
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 直播 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 访谈 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 特别篇 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 混剪 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 切片 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 速看 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 舞台见面会 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 (2026) [ＰＶ]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 合集 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 全集 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 Fin [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 第2季 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 第二季 [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友2 [1080p]"},
            ]
            with patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=[]), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "search_site", return_value=bad_items):
                r1 = self.get("/api/channels?id=" + work["id"])
            dmhy1 = next(c for c in r1["channels"] if c["id"] == "dmhy")
            self.assertEqual(dmhy1["note"], "未找到当前候选")
            A._CHANNEL_CACHE.clear()
            good_items = [
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 (2026) [1080p]"},
                {"title": "[G] 青春猪头少年不会梦到亲爱好朋友 直播 [1080p]"},
            ]
            with patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=[]), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "search_site", return_value=good_items):
                r2 = self.get("/api/channels?id=" + work["id"])
            dmhy2 = next(c for c in r2["channels"] if c["id"] == "dmhy")
            self.assertEqual(dmhy2["note"], "找到 1 条资源")
            self.assertEqual(dmhy2["best_title"], good_items[0]["title"])

    def test_custom_rss_channel_live_probe_does_not_crash_and_filters_movie_items(self):
        # /api/channels 的 src: 自定义 RSS 分支与内置站点共用 _channel_item_ok。
        work = {
            "id": "1b34a261e9cc",
            "title": "青春猪头少年不会梦到亲爱好朋友",
            "library": "电影", "path": "电影/青春猪头少年不会梦到亲爱好朋友 (2026)",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
        }
        A.C.patch({"sources": {"bilibili": {"cookies": ""},
                               "custom": [{"id": "myrss", "name": "My RSS",
                                           "url": "https://example.test/rss"}]}})
        valid = "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) [1080p]"
        bad = "[Group] 青春猪头少年不会梦到亲爱好朋友 (2026) [PV]"
        A._CHANNEL_CACHE.clear()
        with patch.object(A.library, "catalog_entry", return_value=work), \
             patch.object(DS, "sources_for_work", return_value=[]), \
             patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
             patch.object(A.engine, "search_site", return_value=[]), \
             patch.object(A.engine, "rss_search", return_value=[
                 {"title": valid}, {"title": bad}]):
            r = self.get("/api/channels?id=" + work["id"])
        self.assertTrue(r["ok"], r)
        ch = next(c for c in r["channels"] if c["id"] == "src:myrss")
        self.assertEqual(ch["note"], "找到 1 条资源")
        self.assertEqual(ch["best_title"], valid)
        A._CHANNEL_CACHE.clear()
        with patch.object(A.library, "catalog_entry", return_value=work), \
             patch.object(DS, "sources_for_work", return_value=[]), \
             patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
             patch.object(A.engine, "search_site", return_value=[]), \
             patch.object(A.engine, "rss_search", return_value=[{"title": bad}]):
            r2 = self.get("/api/channels?id=" + work["id"])
        ch2 = next(c for c in r2["channels"] if c["id"] == "src:myrss")
        self.assertEqual(ch2["note"], "未找到当前候选")


if __name__ == "__main__":
    unittest.main()
