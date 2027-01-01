"""Transient download error retry policy tests.

Covers the user-reported 115 concurrency failures: self-healing errors keep
the task queued with capped exponential backoff (respecting cloud_gate
cooldown), never write failed history until retries are exhausted, while
unresolvable errors still fail immediately. Old failed history stayed
backward-compatible and retryable.
"""
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_gate
import download_manager as DM
import engine
import task_state as TS
import v115
import video_manager
import video_store


class _Base(unittest.TestCase):
    def setUp(self):
        cloud_gate.reset()
        with v115._DL_GUARD:
            v115._DL_CACHE.clear()
            v115._DL_LOCKS.clear()
            v115._DL_COOLDOWN.clear()
            v115._DL_SEMAPHORES.clear()
        self.cfg = {"sources": {"bilibili": {"cookies": "bk"}},
                    "storage": {"115": {"cookies": "ck"}}}
        self.work = {"id": "w1", "title": "Demo", "path": "动漫/Demo",
                     "library": "动漫"}

    def tearDown(self):
        cloud_gate.reset()
        with v115._DL_GUARD:
            v115._DL_COOLDOWN.clear()
            v115._DL_SEMAPHORES.clear()

    def _direct_task(self, **extra):
        tk = {"bili": True, "bili_job": "j1", "bili_kind": "115",
              "bili_ep": {"bvid": "BV1"}, "bili_dest": "/tmp/demo.mp4",
              "bili_mount_id": "m", "bili_cid": "root", "title": "Demo",
              "work": "w1", "season": 1, "ep": 1, "added": 100,
              "status": "queued", "retries": 0}
        tk.update(extra)
        return tk

    def _run_direct(self, tk, state, records, result, log=None):
        with patch.object(DM.vbili, "job_state", return_value=state):
            return DM.process_direct_tasks(
                self.cfg, [tk], "/nonexistent", result, records.append,
                log=log or (lambda *a: None))


class DirectTransientRetryTest(_Base):
    def test_concurrency_error_retries_in_place_then_succeeds(self):
        tk = self._direct_task()
        records = []
        result = {"done": 0, "failed": 0}
        started = time.time()
        pending = self._run_direct(
            tk, {"state": "failed",
                 "error": "115 账号写操作并发已达上限，请稍后重试"},
            records, result)
        self.assertEqual(pending, [tk])
        self.assertEqual(records, [])
        self.assertEqual(result["failed"], 0)
        self.assertEqual(tk["retries"], 1)
        self.assertGreaterEqual(tk["retry_after"], started + TS.TRANSIENT_BACKOFF_BASE
                                - 0.1)
        self.assertIn("115 并发已满，等待自动重试（第 1 次）", tk["progress_text"])
        self.assertNotIn("error", tk)

        # Due retry restarts the failed Bilibili job instead of counting a new failure.
        tk["retry_after"] = time.time() - 1
        with patch.object(engine, "_bili_start_job") as start:
            pending = self._run_direct(
                tk, {"state": "failed",
                     "error": "115 账号写操作并发已达上限，请稍后重试"},
                records, result)
        self.assertEqual(pending, [tk])
        start.assert_called_once()
        self.assertEqual(tk["retries"], 1)
        self.assertEqual(records, [])

        _work = self.work
        adapter = type("A", (), {"cookie": "ck"})()
        with patch.object(DM.vbili, "job_state",
                          return_value={"state": "done", "fid": "f1", "size": 7}), \
             patch.object(DM.library, "get", return_value=_work), \
             patch.object(video_manager.VideoManager, "cloud_adapter",
                          return_value=adapter), \
             patch.object(video_manager.VideoManager, "normalize",
                          return_value=[{"fid": "f1", "n": "Demo S01E01.mp4",
                                         "season": 1, "ep": 1, "s": 7}]), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(engine, "_write_strm", return_value="/tmp/demo.strm"), \
             patch.object(DM, "notify_done") as notify:
            pending = DM.process_direct_tasks(
                self.cfg, [tk], "/nonexistent", result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["done"], 1)
        self.assertEqual([r["status"] for r in records], ["done"])
        self.assertEqual(tk.get("retries"), 1)
        self.assertNotIn("retry_after", tk)
        notify.assert_called_once()

    def test_retry_waits_for_cloud_gate_cooldown(self):
        tk = self._direct_task()
        records = []
        result = {"done": 0, "failed": 0}
        ak = cloud_gate.account_key("115", "ck")
        cloud_gate.mark_cooldown("115", ak)  # 5s default cooldown
        before = time.time()
        with patch.object(TS, "TRANSIENT_BACKOFF_BASE", 1.0), \
             patch.object(TS, "TRANSIENT_BACKOFF_CAP", 10.0):
            pending = self._run_direct(
                tk, {"state": "failed",
                     "error": "115 账号限流冷却中，请 5 秒后重试"},
                records, result)
        self.assertEqual(pending, [tk])
        self.assertEqual(records, [])
        self.assertGreaterEqual(tk["retry_after"], before + 4.5)
        self.assertIn("115 账号限流冷却中，等待自动重试（第 1 次）",
                      tk["progress_text"])
        self.assertNotIn("error", tk)

    def test_retries_exhausted_records_single_terminal_failure(self):
        tk = self._direct_task()
        records = []
        result = {"done": 0, "failed": 0}
        err = "115 账号并发已达上限，请稍后重试"
        with patch.object(TS, "TRANSIENT_MAX_RETRIES", 2), \
             patch.object(TS, "TRANSIENT_BACKOFF_BASE", 10.0), \
             patch.object(TS, "TRANSIENT_BACKOFF_CAP", 100.0), \
             patch.object(DM, "_cleanup_bili_task_temp"):
            # failure 1 -> defer
            self._run_direct(tk, {"state": "failed", "error": err},
                             records, result)
            self.assertEqual((tk["retries"], records), (1, []))
            for expected in (2, 3):
                tk["retry_after"] = time.time() - 1
                with patch.object(engine, "_bili_start_job"):
                    self._run_direct(tk, {"state": "failed", "error": err},
                                     records, result)
                self.assertEqual(tk["retries"], expected - 1)
                if expected == 2:
                    pending = self._run_direct(
                        tk, {"state": "failed", "error": err}, records, result)
                    self.assertEqual(pending, [tk])
                    self.assertEqual(tk["retries"], 2)
                    self.assertEqual(records, [])
                    continue
                pending = self._run_direct(
                    tk, {"state": "failed", "error": err}, records, result)
        self.assertEqual(pending, [])
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertIn(err, records[0]["error"])
        self.assertIn("已自动重试 2 次", records[0]["error"])
        self.assertNotIn("retry_after", tk)
        self.assertNotIn("progress_text", tk)

    def test_unresolvable_errors_fail_immediately(self):
        for err in ("未找到片源", "115 文件不存在", "无权限访问该文件",
                    "115 账号已失效"):
            with self.subTest(err=err):
                tk = self._direct_task()
                records = []
                result = {"done": 0, "failed": 0}
                pending = self._run_direct(
                    tk, {"state": "failed", "error": err}, records, result)
                self.assertEqual(pending, [])
                self.assertEqual(result["failed"], 1)
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["status"], "failed")
                self.assertEqual(records[0]["error"], err)
                self.assertNotIn("retry_after", tk)


class OtherTaskTransientRetryTest(_Base):
    def test_cloud_task_rate_limit_defers_without_failed_history(self):
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "work": "w1", "season": 1, "ep": 1, "rel": "动漫/Demo",
                "title": "Demo", "status": "queued", "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(DM.library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "has_video", return_value=False), \
             patch.object(video_store, "completed",
                          side_effect=cloud_gate.CloudRateLimited(
                              "115 账号限流冷却中，请 5 秒后重试")):
            pending, requeued = DM.process_cloud_tasks(
                self.cfg, [task], "/nonexistent", result, records.append,
                log=lambda *a: None)
        self.assertEqual((pending, requeued), ([task], []))
        self.assertEqual(records, [])
        self.assertEqual(task["retries"], 1)
        self.assertIn("115 账号限流冷却中，等待自动重试（第 1 次）",
                      task["progress_text"])
        self.assertNotIn("error", task)

    def test_local_task_network_timeout_defers(self):
        task = {"downloader_id": "d" * 32, "work": "w1", "season": 1, "ep": 1,
                "title": "Demo", "rel": "动漫/Demo", "library": "动漫",
                "destination": {"uid": "u", "path": "/videos", "source": "/下载"},
                "status": "queued", "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(DM.library, "get", return_value=self.work), \
             patch.object(DM.lazy_drive, "completed",
                          side_effect=TimeoutError("timed out")):
            remaining, cloud = DM.process_local_tasks(
                self.cfg, [task], "/nonexistent", result, records.append,
                log=lambda *a: None)
        self.assertEqual((remaining, cloud), ([task], []))
        self.assertEqual(records, [])
        self.assertEqual(task["retries"], 1)
        self.assertIn("网络超时，等待自动重试（第 1 次）", task["progress_text"])
        self.assertNotIn("error", task)

    def test_legacy_offline_add_pending_retries_then_submits(self):
        task = {"hash": "a" * 40, "title": "Demo", "work": "w1", "season": 1,
                "ep": 1, "rel": "动漫/Demo", "library": "动漫",
                "status": "queued", "offline_add_pending": True, "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "offline_add",
                          side_effect=cloud_gate.CloudRateLimited(
                              "115 账号限流冷却中，请 5 秒后重试")):
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", "/nonexistent", result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        self.assertEqual(records, [])
        self.assertEqual(task["retries"], 1)
        self.assertIn("115 账号限流冷却中，等待自动重试（第 1 次）",
                      task["progress_text"])
        self.assertNotIn("error", task)

        task["retry_after"] = time.time() - 1
        with patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "offline_add", return_value=True) as submit:
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", "/nonexistent", result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        submit.assert_called_once()
        self.assertEqual(records, [])
        self.assertFalse(task.get("offline_add_pending"))
        self.assertIn("115 离线已提交", task["progress_text"])


class OldHistoryCompatibilityTest(_Base):
    def test_old_failed_history_stays_failed_and_retry_merges_in_place(self):
        hist = [{"work": "w1", "season": 1, "ep": 1, "status": "failed",
                 "error": "115 账号写操作并发已达上限，请稍后重试",
                 "title": "Demo", "at": 10}]
        cfg = TS.load({"tasks": [], "history": hist})
        self.assertEqual(cfg["history"][0]["status"], "failed")
        self.assertEqual(cfg["history"][0]["task_state"], "failed")
        self.assertIn("并发已达上限", cfg["history"][0]["error"])

        old = hist[0]
        tk = self._direct_task()
        result = {"done": 0, "failed": 0}
        # A transient failure on the retry task does not add another failed row.
        with patch.object(DM.vbili, "job_state", return_value={
                "state": "failed", "error": "115 账号并发已达上限，请稍后重试"}), \
             patch.object(DM, "_cleanup_bili_task_temp"):
            pending = DM.process_direct_tasks(
                self.cfg, [tk], "/nonexistent", result,
                lambda e: DM.record_history(hist, e), log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "failed")
        self.assertEqual(hist[0]["error"], old["error"])

        tk["retry_after"] = time.time() - 1
        with patch.object(engine, "_bili_start_job"):
            DM.process_direct_tasks(
                self.cfg, [tk], "/nonexistent", result,
                lambda e: DM.record_history(hist, e), log=lambda *a: None)
        adapter = type("A", (), {"cookie": "ck"})()
        with patch.object(DM.vbili, "job_state",
                          return_value={"state": "done", "fid": "f1", "size": 7}), \
             patch.object(DM.library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cloud_adapter",
                          return_value=adapter), \
             patch.object(video_manager.VideoManager, "normalize",
                          return_value=[{"fid": "f1", "n": "Demo S01E01.mp4",
                                         "season": 1, "ep": 1, "s": 7}]), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(engine, "_write_strm", return_value="/tmp/demo.strm"), \
             patch.object(DM, "notify_done"):
            pending = DM.process_direct_tasks(
                self.cfg, [tk], "/nonexistent", result,
                lambda e: DM.record_history(hist, e), log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "done")
        self.assertNotIn("error", hist[0])


class TransientBackoffPolicyTest(unittest.TestCase):
    def test_backoff_is_exponential_and_capped(self):
        with patch.object(TS, "TRANSIENT_BACKOFF_BASE", 10.0), \
             patch.object(TS, "TRANSIENT_BACKOFF_CAP", 40.0):
            self.assertEqual(
                [TS.transient_backoff_seconds(i) for i in range(1, 7)],
                [10.0, 20.0, 40.0, 40.0, 40.0, 40.0])


if __name__ == "__main__":
    unittest.main()
