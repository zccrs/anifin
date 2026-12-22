"""历史季度元信息补全：扫描缺失 / 幂等 / 不污染官方层 / 失败重试 / API 路由。"""
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import backfill_history as BH
import config as C


REL = "动漫/2024年-秋季番/青之箱 (2024)"


def _work(wid="w1", seasons=None, rel=REL, tmdb=""):
    if seasons is None:
        seasons = [
            {"season": 1, "episodes": [
                {"ep": 1, "name": "A", "plot": "p1", "aired": "2024-10-03", "rating": "8.1",
                 "thumb": "Season 01/青之箱 - S01E01 - Foo-thumb.webp"}]},
            {"season": 2, "episodes": [
                {"ep": 1, "name": "B", "plot": "p2", "aired": "2025-01-02", "rating": "8.2",
                 "thumb": ""}]},
        ]
    return {"id": wid, "title": "青之箱", "path": rel, "year": "2024",
            "tmdb": tmdb, "seasons": seasons}


def _tree_sig(root):
    out = {}
    base = Path(root)
    if not base.exists():
        return out
    for p in sorted(base.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(base))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class BackfillHistoryTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.builtin = self.root / "builtin"
        self.official = self.root / "official"
        self.local = self.root / "local"
        self.upper = self.root / "upper"
        self.meta = self.root / "meta"
        for p in (self.builtin, self.official, self.local, self.upper, self.meta):
            p.mkdir(parents=True, exist_ok=True)
        self.patches = [
            patch.object(BH.ML, "BUILTIN_ROOT", str(self.builtin)),
            patch.object(BH.ML, "OFFICIAL_ROOT", str(self.official)),
            patch.object(BH.ML, "LOCAL_ROOT", str(self.local)),
            patch.object(BH.ML, "USER_LAYER_ROOT", str(self.upper)),
            patch.object(BH.ML, "META_ROOT", str(self.meta)),
            patch.object(BH.C, "CFG_PATH", str(self.root / "config.json")),
            patch.object(BH.C, "load", return_value={
                "meta_dir": str(self.meta), "meta_sync": {"priority": "local"}}),
        ]
        for p in self.patches:
            p.start()
        BH.reset_memory()

    def tearDown(self):
        BH.reset_memory()
        for p in reversed(self.patches):
            p.stop()
        self.td.cleanup()

    def _cfg(self, follow):
        return {"meta_dir": str(self.meta), "follow": follow,
                "meta_sync": {"priority": "local"}}

    def _scan(self, work_list, follow):
        with patch.object(BH.library, "get", side_effect=lambda meta, wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)), \
             patch.object(BH.library, "catalog_entry", side_effect=lambda wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)):
            return BH.scan_missing(self._cfg(follow), meta_dir=str(self.meta))

    def _start(self, work_list, follow, **kw):
        with patch.object(BH.library, "get", side_effect=lambda meta, wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)), \
             patch.object(BH.library, "catalog_entry", side_effect=lambda wid: next(
                (dict(w) for w in work_list if str(w["id"]) == str(wid)), None)):
            return BH.start(self._cfg(follow), background=False, **kw)

    def test_scan_missing_history_seasons_dedup_and_skip_present(self):
        work = _work()
        work["seasons"].append({"season": 3, "episodes": [
            {"ep": 1, "name": "C", "aired": "2025-04-01"}]})
        single = _work("w2", seasons=[
            {"season": 1, "episodes": [{"ep": 1, "name": "only", "aired": "2024-10-01"}]}])
        # season 1 已在用户层完整存在；season 3 是最新季不算历史季，season 2 缺失
        d = self.upper / REL / "Season 01"
        d.mkdir(parents=True)
        (d / "ep1.nfo").write_text("<episodedetails/>", encoding="utf-8")
        res = self._scan([work, single], [{"id": "w1"}, {"id": "w1"}, {"id": "w2"}])
        self.assertTrue(res["ok"])
        self.assertEqual(res["total"], 1)
        item = res["missing"][0]
        self.assertEqual((item["work_id"], item["season"]), ("w1", 2))
        self.assertEqual(item["season_dir"], "Season 02")
        self.assertIn("2025年-冬季番", item["quarters"])
        # follow 里的未知作品只记 unresolved，不崩溃
        res2 = self._scan([work], [{"id": "missing"}])
        self.assertEqual(res2["total"], 0)
        self.assertEqual(res2["unresolved"], ["missing"])

    def test_fill_is_idempotent_and_never_overwrites_user_files(self):
        work = _work()
        # 让 season 1 需要 2 个 nfo；用户层已有第 1 集（带用户修改）
        work["seasons"][0]["episodes"].append(
            {"ep": 2, "name": "A2", "plot": "p1b", "aired": "2024-10-10", "rating": "8"})
        upper_season = self.upper / REL / "Season 01"
        upper_season.mkdir(parents=True)
        user_nfo = upper_season / "青之箱 - S01E01 - Foo.nfo"
        user_nfo.write_text("USER EDIT", encoding="utf-8")
        # lower local 层缺 S01E01 但有 S01E02 元数据
        src_local = self.local / REL / "Season 01"
        src_local.mkdir(parents=True)
        (src_local / "青之箱 - S01E02 - Foo.nfo").write_text("LOCAL NFO", encoding="utf-8")
        (src_local / "青之箱 - S01E02 - Foo-thumb.webp").write_bytes(b"thumb")
        (self.local / REL / "tvshow.nfo").write_text("LOCAL TVSHOW", encoding="utf-8")

        r1 = self._start([work], [{"id": "w1"}])
        self.assertTrue(r1["ok"])
        job1 = r1["job"]
        self.assertEqual(job1["status"], "done")
        self.assertEqual(job1["filled"], 1)
        self.assertEqual(len(self._scan([work], [{"id": "w1"}])["missing"]), 0)
        self.assertEqual(user_nfo.read_text(encoding="utf-8"), "USER EDIT")
        self.assertTrue((upper_season / "青之箱 - S01E02 - Foo.nfo").is_file())
        self.assertTrue((self.upper / REL / "tvshow.nfo").is_file())

        sig_before = _tree_sig(self.upper)
        r2 = self._start([work], [{"id": "w1"}])
        self.assertTrue(r2["ok"])
        self.assertNotEqual(r1["job"]["id"], r2["job"]["id"])
        self.assertEqual(r2["job"]["total"], 0)
        self.assertEqual(r2["job"]["status"], "done")
        self.assertEqual(_tree_sig(self.upper), sig_before)

    def test_writes_only_upper_and_does_not_pollute_official_or_builtin(self):
        work = _work()
        for layer, name in ((self.builtin, "BUILTIN"), (self.official, "OFFICIAL"),
                            (self.local, "LOCAL")):
            sdir = layer / REL / "Season 01"
            sdir.mkdir(parents=True)
            (sdir / "ep.nfo").write_text(name, encoding="utf-8")
            (sdir / "ep-thumb.webp").write_bytes(name.encode())
            (layer / REL / "tvshow.nfo").write_text(name, encoding="utf-8")
        before = {n: _tree_sig(p) for n, p in (
            ("builtin", self.builtin), ("official", self.official), ("local", self.local))}
        res = self._start([work], [{"id": "w1"}])
        job = res["job"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["items"][0]["source"], "local")
        dst = self.upper / REL / "Season 01"
        self.assertEqual((dst / "ep.nfo").read_text(encoding="utf-8"), "LOCAL")
        self.assertEqual((self.upper / REL / "tvshow.nfo").read_text(encoding="utf-8"), "LOCAL")
        after = {n: _tree_sig(p) for n, p in (
            ("builtin", self.builtin), ("official", self.official), ("local", self.local))}
        self.assertEqual(before, after)
        self.assertFalse((self.builtin / REL / "Season 02").exists())
        self.assertFalse((self.official / REL / "Season 02").exists())

    def test_unfillable_marked_and_status_persisted(self):
        work = _work("w9", seasons=[
            {"season": 1, "episodes": []},
            {"season": 2, "episodes": [{"ep": 1, "name": "B", "aired": "2025-01-02"}]}])
        res = self._start([work], [{"id": "w9"}])
        job = res["job"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["unfillable"], 1)
        self.assertEqual(job["items"][0]["status"], "unfillable")
        self.assertEqual(job["filled"], 0)
        # 持久化状态可通过 status 轮询
        st = BH.status(job["id"])
        self.assertTrue(st["ok"])
        self.assertEqual(st["job"]["id"], job["id"])
        self.assertEqual(st["job"]["items"][0]["status"], "unfillable")
        self.assertEqual(BH.status()["job"]["id"], job["id"])
        state_file = self.root / "backfill_history.json"
        self.assertTrue(state_file.is_file())
        data = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(data["current"]["id"], job["id"])

    def test_failed_item_can_be_retried(self):
        work = _work("w4", tmdb="999", seasons=[
            {"season": 1, "episodes": []},
            {"season": 2, "episodes": [{"ep": 1, "name": "B", "aired": "2025-01-02"}]}])
        rows = [{"ep": 1, "name": "第一集", "plot": "简介", "aired": "2024-10-03",
                 "rating": "8.0", "thumb": ""}]
        with patch.object(BH, "_fetch_external_rows", side_effect=[RuntimeError("network down"), rows]):
            r1 = self._start([work], [{"id": "w4"}])
            job1 = r1["job"]
            self.assertEqual(job1["status"], "failed")
            self.assertEqual(job1["failed"], 1)
            self.assertEqual(job1["items"][0]["status"], "failed")
            self.assertEqual(job1["items"][0]["attempts"], 1)
            self.assertFalse((self.upper / REL / "Season 01").exists())
            r2 = self._start([work], [{"id": "w4"}], retry=True, retry_of=job1["id"])
            job2 = r2["job"]
            self.assertEqual(job2["status"], "done")
            self.assertEqual(job2["filled"], 1)
            self.assertEqual(job2["retry_of"], job1["id"])
            self.assertEqual(job2["items"][0]["attempts"], 2)
            nfo = self.upper / REL / "Season 01" / "青之箱 - S01E01.nfo"
            self.assertTrue(nfo.is_file())
            self.assertIn("<title>第一集</title>", nfo.read_text(encoding="utf-8"))

    def test_concurrent_start_dedupes_active_job(self):
        work = _work()
        gate = threading.Event()
        started = threading.Event()

        def slow_fill(item, w, upper_root, log=None):
            started.set()
            gate.wait(timeout=5)
            return "skipped", "test", "", 0

        with patch.object(BH, "_fill_item", side_effect=slow_fill), \
             patch.object(BH.library, "get", return_value=work), \
             patch.object(BH.library, "catalog_entry", return_value=work):
            r1 = BH.start(self._cfg([{"id": "w1"}]), background=True)
            self.assertTrue(r1["ok"])
            self.assertTrue(started.wait(timeout=5))
            r2 = BH.start(self._cfg([{"id": "w1"}]), background=True)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["deduped"])
            self.assertEqual(r2["job"]["id"], r1["job"]["id"])
            gate.set()
            for _ in range(100):
                st = BH.status(r1["job"]["id"])
                if st["job"] and st["job"]["status"] not in ("queued", "running"):
                    break
                time.sleep(0.02)
            self.assertEqual(BH.status(r1["job"]["id"])["job"]["status"], "done")


class BackfillHistoryApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as A
        cls.A = A
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patch_cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.patch_cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.patch_cfg.stop()
        if not cls.ready:
            cls.A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def test_status_start_retry_and_missing_routes(self):
        A = self.A
        with patch.object(A.backfill_history, "status", return_value={
                "ok": True, "job": {"id": "j1", "status": "done"}, "status": "done"}) as st:
            r = self.call("/api/meta/backfill_history/status?job_id=j1")
            self.assertTrue(r["ok"])
            self.assertEqual(r["job"]["id"], "j1")
            st.assert_called_once_with("j1")
        with patch.object(A.backfill_history, "start", return_value={
                "ok": True, "deduped": False, "job": {"id": "j2"}}) as start:
            r = self.call("/api/meta/backfill_history/start", {})
            self.assertTrue(r["ok"] and r["started"])
            self.assertEqual(r["job"]["id"], "j2")
            self.assertFalse(start.call_args.kwargs.get("retry", False))
        with patch.object(A.backfill_history, "start", return_value={
                "ok": True, "deduped": False, "job": {"id": "j3", "retry_of": "j2"}}) as start:
            r = self.call("/api/meta/backfill_history/retry", {"job_id": "j2"})
            self.assertTrue(r["ok"] and r["started"])
            self.assertTrue(start.call_args.kwargs.get("retry"))
            self.assertEqual(start.call_args.kwargs.get("retry_of"), "j2")
        with patch.object(A.backfill_history, "scan_missing", return_value={
                "ok": True, "missing": [], "total": 0}) as scan:
            r = self.call("/api/meta/backfill_history/missing")
            self.assertTrue(r["ok"])
            self.assertEqual(r["total"], 0)
            scan.assert_called_once()


class BackfillHistoryUiBuildTests(unittest.TestCase):
    def test_built_web_bundle_wires_backfill_panel(self):
        """前端产物必须包含历史季度补全入口（避免只改 App.tsx 未重新构建）。"""
        root = Path(__file__).resolve().parents[1] / "app" / "static_web"
        html = (root / "index.html").read_text(encoding="utf-8")
        refs = re.findall(r'(?:src|href)="(\./assets/[^"]+)"', html)
        self.assertTrue(refs, "index.html 未引用构建产物")
        blob = ""
        for ref in refs:
            fp = root / ref[2:]
            if fp.is_file():
                blob += fp.read_text(encoding="utf-8", errors="ignore")
        for ep in ("/api/meta/backfill_history/status",
                   "/api/meta/backfill_history/missing",
                   "/api/meta/backfill_history/start",
                   "/api/meta/backfill_history/retry"):
            self.assertIn(ep, blob)
        self.assertIn("历史季度元数据补全", blob)


if __name__ == "__main__":
    unittest.main()
