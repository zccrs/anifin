"""Transient download error retry policy tests.

Covers the user-reported 115 concurrency failures: self-healing errors keep
the task queued with capped exponential backoff (respecting cloud_gate
cooldown), never write failed history until retries are exhausted, while
unresolvable errors still fail immediately. Old failed history stayed
backward-compatible and retryable.
"""
import os
import sys
import tempfile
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
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.demo_dest = os.path.join(self._tmp.name, "demo.mp4")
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
              "bili_ep": {"bvid": "BV1"}, "bili_dest": self.demo_dest,
              "bili_mount_id": "m", "bili_cid": "root", "title": "Demo",
              "work": "w1", "season": 1, "ep": 1, "added": 100,
              "status": "queued", "retries": 0}
        tk.update(extra)
        return tk

    def _run_direct(self, tk, state, records, result, log=None):
        with patch.object(DM.vbili, "job_state", return_value=state):
            return DM.process_direct_tasks(
                self.cfg, [tk], self._tmp.name, result, records.append,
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
             patch.object(engine, "_write_strm",
                          return_value=os.path.join(self._tmp.name, "demo.strm")), \
             patch.object(DM, "notify_done") as notify:
            pending = DM.process_direct_tasks(
                self.cfg, [tk], self._tmp.name, result, records.append,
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

    def test_cloud_busy_wait_timeout_defers_task(self):
        tk = self._direct_task()
        records = []
        result = {"done": 0, "failed": 0}
        pending = self._run_direct(
            tk, {"state": "failed",
                 "error": "115 账号并发等待超时，请稍后重试"},
            records, result)
        self.assertEqual(pending, [tk])
        self.assertEqual(records, [])
        self.assertEqual(tk["retries"], 1)
        self.assertIn("115 并发等待超时，等待自动重试（第 1 次）",
                      tk["progress_text"])
        self.assertNotIn("error", tk)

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
    def test_legacy_offline_pending_http_url_retries_with_original_url(self):
        cfg = {"meta_dir": self._tmp.name,
               "storage": {"115": {"cookies": "ck"}},
               "tasks": [], "video_target": None, "mounts": []}
        args = {"title": "Demo", "url": "https://example.com/file.torrent",
                "library": "动漫", "year": "2026", "season": 1, "episode": 1,
                "work_id": "w1", "rel": "动漫/Demo"}
        with patch.object(DM.video_store, "target_error", return_value=""), \
             patch.object(engine, "offline_add_url",
                          side_effect=cloud_gate.CloudRateLimited(
                              "115 账号限流冷却中，请 5 秒后重试")):
            r = DM.add_video_download(cfg, args, log=lambda *a: None)
        self.assertTrue(r.get("ok"), r)
        task = r["task"]
        self.assertTrue(task.get("offline_add_pending"))
        self.assertEqual(task.get("source_url"), args["url"])
        self.assertEqual(task.get("hash"), "")

        task["retry_after"] = time.time() - 1
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "offline_add_url", return_value=True) as submit, \
             patch.object(engine, "offline_add",
                          side_effect=AssertionError("must use original URL")):
            pending = DM.process_legacy_tasks(
                cfg, [task], "ck", self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args[2], args["url"])
        self.assertEqual(records, [])
        self.assertFalse(task.get("offline_add_pending"))

    def test_cloud_target_transient_queues_and_retries_submit(self):
        cfg = {"meta_dir": self._tmp.name,
               "storage": {"115": {"cookies": "ck"}},
               "video_target": {"type": "115", "mount_id": "m", "cid": "1"},
               "mounts": [{"id": "m", "type": "115", "name": "115", "cookies": "ck"}],
               "tasks": []}
        args = {"title": "Demo", "url": "magnet:?xt=urn:btih:" + "a" * 40,
                "library": "动漫", "year": "2026", "season": 1, "episode": 1,
                "work_id": "w1", "rel": "动漫/Demo", "allow_multi_version": True}
        with patch.object(DM.video_store, "target_error", return_value=""), \
             patch.object(engine, "_submit_video_target",
                          side_effect=cloud_gate.CloudRateLimited(
                              "115 账号限流冷却中，请 5 秒后重试")):
            r = DM.add_video_download(cfg, args, log=lambda *a: None)
        self.assertTrue(r.get("ok"), r)
        task = r["task"]
        self.assertTrue(task.get("submit_pending"))
        self.assertEqual(task["retries"], 1)
        self.assertIn("115 账号限流冷却中，等待自动重试（第 1 次）",
                      task["progress_text"])

        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(engine, "_submit_video_target") as submit:
            pending = DM.process_submit_pending_tasks(
                cfg, [task], result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [task])
        submit.assert_not_called()
        self.assertEqual(records, [])

        task["retry_after"] = time.time() - 1
        local = {"cloud_destination": {"type": "115", "mount_id": "m",
                                       "cid": "root", "task_cid": "c1"},
                 "cloud_hash": "h"}
        with patch.object(engine, "_submit_video_target",
                          return_value=local) as submit:
            pending = DM.process_submit_pending_tasks(
                cfg, [task], result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [task])
        submit.assert_called_once()
        self.assertNotIn("submit_pending", task)
        self.assertEqual(task["cloud_destination"]["task_cid"], "c1")
        self.assertEqual(task["retries"], 0)
        self.assertEqual(records, [])

    def test_engine_follow_cloud_submit_transient_queues_without_failure(self):
        work = {
            "id": "w1", "title": "测试作品",
            "path": "动漫/2026年-秋季番/测试作品 (2026)",
            "year": "2026", "library": "动漫", "tmdb": "1",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
        }
        side = [{"season": 1, "episode": 1,
                 "release_title": "[G] 测试作品 - 01 [1080p]",
                 "title": "[G] 测试作品 - 01 [1080p]",
                 "quality": {"group": "G", "resolution": "1080p"},
                 "score": 700, "source": "mikan",
                 "magnet": "magnet:?xt=urn:btih:" + ("%040x" % 1)}]
        cfg = {
            "meta_dir": self._tmp.name, "tasks": [], "history": [],
            "follow": [{"id": "w1", "name": "测试作品", "seasons": [1],
                        "channels": [], "last_check": 0}],
            "storage": {"115": {"cookies": "ck"}},
            "video_target": {"type": "115", "mount_id": "m", "cid": "root"},
            "mounts": [{"id": "m", "type": "115", "name": "115",
                        "cookies": "ck"}],
        }
        transient = cloud_gate.CloudRateLimited("115 账号限流冷却中，请 5 秒后重试")
        with patch.object(video_store, "rebind_targets"), \
             patch.object(engine, "cleanup_stale_tmp"), \
             patch.object(engine.TS, "load"), \
             patch.object(engine.TS, "cleanup"), \
             patch.object(engine.video_store, "target_error", return_value=""), \
             patch.object(engine, "_have_by_season", return_value=({1: set()}, work)), \
             patch.object(engine, "follow_baseline_seasons", return_value={1: 0}), \
             patch.object(engine, "_follow_base_ep", return_value=0), \
             patch.object(engine, "_season_expected_eps", return_value=[1]), \
             patch.object(engine.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "collect_sources", return_value=[]), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          side_effect=transient), \
             patch.object(engine, "_submit_video_target",
                          side_effect=transient), \
             patch.object(engine, "notify_push", create=True):
            result = engine.run(cfg, log=lambda *a: None, force=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(len(cfg["tasks"]), 1)
        task = cfg["tasks"][0]
        self.assertTrue(task.get("submit_pending"))
        self.assertEqual(task["retries"], 1)
        self.assertIn("115 账号限流冷却中，等待自动重试（第 1 次）",
                      task["progress_text"])
        self.assertFalse(any(h.get("status") == "failed"
                             for h in cfg.get("history") or []))

    def test_local_downloader_transient_error_resubmits_and_succeeds(self):
        source_url = "https://example.com/video.mp4"
        destination = {"uid": "u", "path": "/videos", "source": "/下载"}
        task = {"downloader_id": "a" * 32, "work": "w1", "season": 1, "ep": 1,
                "title": "Demo", "rel": "动漫/Demo", "library": "动漫",
                "source_url": source_url, "destination": destination,
                "status": "queued", "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}

        def fail(task_obj, cfg):
            task_obj["status"] = "error"
            task_obj["error"] = "下载器连接超时 timed out"
            return []

        with patch.object(DM.library, "get", return_value=self.work), \
             patch.object(DM.lazy_drive, "completed", side_effect=fail):
            remaining, cloud = DM.process_local_tasks(
                self.cfg, [task], self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual((remaining, cloud), ([task], []))
        self.assertEqual(records, [])
        self.assertEqual(result["failed"], 0)
        self.assertEqual(task["retries"], 1)
        self.assertTrue(task.get("resubmit_pending"))
        self.assertIn("网络超时，等待自动重试（第 1 次）", task["progress_text"])
        self.assertNotIn("error", task)

        task["retry_after"] = time.time() - 1

        def waiting(task_obj, cfg):
            task_obj["status"] = "waiting"
            task_obj["progress_text"] = "懒猫下载器等待下载"
            return []

        with patch.object(DM.library, "get", return_value=self.work), \
             patch.object(DM.lazy_drive, "submit", return_value={
                 "downloader_id": "b" * 32, "destination": dict(destination),
                 "submitted_ns": 12345}) as submit, \
             patch.object(DM.lazy_drive, "completed", side_effect=waiting):
            remaining, cloud = DM.process_local_tasks(
                self.cfg, [task], self._tmp.name, result, records.append,
                log=lambda *a: None)
        submit.assert_called_once()
        self.assertEqual(submit.call_args.args[0], destination)
        self.assertEqual(submit.call_args.args[1], source_url)
        self.assertEqual(task["downloader_id"], "b" * 32)
        self.assertEqual(task["submitted_ns"], 12345)
        self.assertNotIn("resubmit_pending", task)
        self.assertEqual(records, [])
        self.assertEqual(remaining, [task])

        with patch.object(DM.library, "get", return_value=self.work), \
             patch.object(DM.lazy_drive, "completed",
                          return_value=[("Demo - S01E01.mkv", "k" * 48)]), \
             patch.object(DM.lazy_drive, "finish_transfer"), \
             patch.object(engine, "_write_strm",
                          return_value=os.path.join(self._tmp.name, "done.strm")), \
             patch.object(DM, "notify_done") as notify:
            remaining, cloud = DM.process_local_tasks(
                self.cfg, [task], self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual((remaining, cloud), ([], []))
        self.assertEqual(result["done"], 1)
        self.assertEqual([r["status"] for r in records], ["done"])
        notify.assert_called_once()

    def test_local_downloader_transient_error_without_source_url_fails(self):
        task = {"downloader_id": "d" * 32, "work": "w1", "season": 1, "ep": 1,
                "title": "Demo", "rel": "动漫/Demo", "library": "动漫",
                "destination": {"uid": "u", "path": "/videos", "source": "/下载"},
                "status": "queued", "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}

        def fail(task_obj, cfg):
            task_obj["status"] = "error"
            task_obj["error"] = "下载器连接超时 timed out"
            return []

        with patch.object(DM.library, "get", return_value=self.work), \
             patch.object(DM.lazy_drive, "completed", side_effect=fail):
            remaining, cloud = DM.process_local_tasks(
                self.cfg, [task], self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual((remaining, cloud), ([], []))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertIn("无法自动重试", records[0]["error"])
        self.assertNotIn("resubmit_pending", task)

    def test_legacy_status_minus_one_transient_requeues_and_resubmits(self):
        task = {"hash": "a" * 40, "title": "Demo", "work": "w1", "season": 1,
                "ep": 1, "rel": "动漫/Demo", "library": "动漫",
                "status": "queued", "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(engine, "offline_tasks", return_value=[
                {"info_hash": "a" * 40, "status": "-1",
                 "status_text": "请求过于频繁"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"):
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        self.assertEqual(records, [])
        self.assertEqual(task["retries"], 1)
        self.assertTrue(task.get("offline_add_pending"))
        self.assertTrue(task.get("offline_failed_task"))
        self.assertIn("115 账号限流冷却中，等待自动重试（第 1 次）",
                      task["progress_text"])

        task["retry_after"] = time.time() - 1
        with patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "_client", return_value=object()), \
             patch.object(v115, "call") as delete_call, \
             patch.object(engine, "offline_add", return_value=True) as submit:
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        delete_call.assert_called_once()
        self.assertEqual(delete_call.call_args.args[2], "clouddownload_task_del")
        submit.assert_called_once()
        self.assertEqual(records, [])
        self.assertNotIn("offline_add_pending", task)
        self.assertNotIn("offline_failed_task", task)
        self.assertEqual(task["retries"], 0)
        self.assertIn("115 离线已提交", task["progress_text"])

    def test_legacy_status_minus_one_delete_failure_keeps_retry_budget(self):
        task = {"hash": "a" * 40, "title": "Demo", "work": "w1", "season": 1,
                "ep": 1, "rel": "动漫/Demo", "library": "动漫",
                "status": "queued", "retries": 1,
                "offline_add_pending": True, "offline_failed_task": True,
                "last_transient_error": "115 账号限流冷却中，请 5 秒后重试"}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "_client", return_value=object()), \
             patch.object(v115, "call",
                          side_effect=cloud_gate.CloudRateLimited(
                              "115 账号限流冷却中，请 5 秒后重试")), \
             patch.object(engine, "offline_add") as submit:
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        self.assertEqual(records, [])
        self.assertEqual(task["retries"], 2)
        self.assertTrue(task.get("offline_failed_task"))
        self.assertTrue(task.get("offline_add_pending"))
        self.assertIn("等待自动重试（第 2 次）", task["progress_text"])
        submit.assert_not_called()

    def test_legacy_status_minus_one_resubmit_false_keeps_budget(self):
        task = {"hash": "a" * 40, "title": "Demo", "work": "w1", "season": 1,
                "ep": 1, "rel": "动漫/Demo", "library": "动漫",
                "status": "queued", "retries": 1,
                "offline_add_pending": True,
                "last_transient_error": "115 账号限流冷却中，请 5 秒后重试"}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "offline_add", return_value=False):
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [task])
        self.assertEqual(records, [])
        self.assertEqual(task["retries"], 2)
        self.assertIn("等待自动重试（第 2 次）", task["progress_text"])

    def test_legacy_status_minus_one_exhausted_records_single_failure(self):
        task = {"hash": "a" * 40, "title": "Demo", "work": "w1", "season": 1,
                "ep": 1, "rel": "动漫/Demo", "library": "动漫",
                "status": "queued", "retries": 0}
        records = []
        result = {"done": 0, "failed": 0}
        with patch.object(TS, "TRANSIENT_MAX_RETRIES", 0), \
             patch.object(engine, "offline_tasks", return_value=[
                 {"info_hash": "a" * 40, "status": "-1",
                  "status_text": "请求过于频繁"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"):
            pending = DM.process_legacy_tasks(
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
                log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["failed"], 1)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertIn("请求过于频繁", records[0]["error"])
        self.assertNotIn("offline_add_pending", task)
        self.assertNotIn("offline_failed_task", task)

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
                self.cfg, [task], self._tmp.name, result, records.append,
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
                self.cfg, [task], self._tmp.name, result, records.append,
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
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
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
                self.cfg, [task], "ck", self._tmp.name, result, records.append,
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
                self.cfg, [tk], self._tmp.name, result,
                lambda e: DM.record_history(hist, e), log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "failed")
        self.assertEqual(hist[0]["error"], old["error"])

        tk["retry_after"] = time.time() - 1
        with patch.object(engine, "_bili_start_job"):
            DM.process_direct_tasks(
                self.cfg, [tk], self._tmp.name, result,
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
             patch.object(engine, "_write_strm",
                          return_value=os.path.join(self._tmp.name, "demo.strm")), \
             patch.object(DM, "notify_done"):
            pending = DM.process_direct_tasks(
                self.cfg, [tk], self._tmp.name, result,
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
