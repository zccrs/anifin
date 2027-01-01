"""Regression tests for the plan-task scheduler and event-driven checker."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import config as C
import engine
import event_checker
import events
import meta_auto
import scheduler
import video_events
import video_store


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        scheduler.reset()

    def tearDown(self):
        scheduler.stop()
        scheduler.reset()

    def test_interval_once_daily_and_cancel(self):
        calls = []
        scheduler.schedule("interval-job", lambda: calls.append("i"),
                           every=10, next_run=100)
        self.assertEqual(scheduler.run_due(99), [])
        self.assertEqual(scheduler.run_due(100), ["interval-job"])
        self.assertEqual(calls, ["i"])
        t = scheduler.get_task("interval-job")
        self.assertAlmostEqual(t["next_run"], 110.0, places=3)
        self.assertEqual(t["runs"], 1)

        scheduler.schedule("once-job", lambda: calls.append("o"), at=105)
        self.assertEqual(scheduler.run_due(105), ["once-job"])
        self.assertIsNone(scheduler.get_task("once-job"))

        self.assertTrue(scheduler.cancel("interval-job"))
        self.assertFalse(scheduler.cancel("interval-job"))
        self.assertIsNone(scheduler.get_task("interval-job"))

        day = scheduler.schedule("daily-job", lambda: calls.append("d"),
                                 daily="09:00", timezone="Asia/Shanghai",
                                 next_run=300)
        self.assertEqual(day["kind"], "daily")
        self.assertEqual(scheduler.run_due(300), ["daily-job"])
        self.assertEqual(calls, ["i", "o", "d"])
        self.assertGreater(scheduler.get_task("daily-job")["next_run"], 300)

    def test_callback_error_is_isolated_and_recorded(self):
        calls = []
        scheduler.schedule("bad", lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                           every=60, next_run=10)
        scheduler.schedule("good", lambda: calls.append("ok"), every=60, next_run=10)
        done = scheduler.run_due(10, log=lambda *a: None)
        self.assertEqual(set(done), {"bad", "good"})
        self.assertEqual(calls, ["ok"])
        bad = scheduler.get_task("bad")
        self.assertIn("boom", bad["last_error"])
        self.assertEqual(bad["runs"], 1)

    def test_loop_dispatches_interval_callback_and_stops(self):
        fired = threading.Event()
        stop = threading.Event()
        scheduler.schedule("tick", fired.set, every=0.05)
        scheduler.start(log=lambda *a: None, stop_event=stop)
        try:
            self.assertTrue(fired.wait(2))
        finally:
            stop.set()
            scheduler.stop()

    def test_daily_next_run_uses_timezone(self):
        nxt = scheduler.next_daily(0, "09:00", "Asia/Shanghai")
        self.assertGreater(nxt, 0)


class EventCheckerTest(unittest.TestCase):
    def setUp(self):
        event_checker.reset()
        scheduler.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg_path = self.tmp.name + "/config.json"
        self.cfg_patch = patch.object(C, "CFG_PATH", self.cfg_path)
        self.cfg_patch.start()
        self.addCleanup(self.cfg_patch.stop)
        self.env_patch = patch.dict(os.environ, {"CHASEANIME_CFG": self.cfg_path})
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        C.load()

    def tearDown(self):
        event_checker.wait_idle(2)
        event_checker.reset()
        scheduler.stop()
        scheduler.reset()

    def _start(self):
        event_checker.start(log=lambda *a: None, start_scheduler=False, sync=False)

    def test_playback_request_is_queued_ahead_of_routine_checks(self):
        with patch.object(event_checker, "_ensure_worker"), \
                patch.object(event_checker, "_ensure_playback_worker"):
            event_checker.request_check("follow", follow_check=True)
            event_checker.request_check("playback", playback_only=True,
                                        follow_check=False, only_work="w")
        with event_checker._COND:
            self.assertEqual([x["reason"] for x in event_checker._PENDING], ["follow"])
            self.assertEqual([x["reason"] for x in event_checker._PLAYBACK_PENDING], ["playback"])

    def test_meta_event_triggers_engine_immediately(self):
        calls = []

        def run(**kwargs):
            calls.append(kwargs)
            return {"ok": True}

        with patch.object(engine, "run_and_save", side_effect=run):
            self._start()
            events.publish(event_checker.META_UPDATED, {"source": "test"})
            self.assertTrue(event_checker.wait_idle(2))
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(calls[0]["force"])
        self.assertTrue(calls[0]["follow_check"])

    def test_file_landed_and_follow_changed_events(self):
        calls = []

        def run(**kwargs):
            calls.append(kwargs)
            return {"ok": True}

        with patch.object(engine, "run_and_save", side_effect=run):
            self._start()
            events.publish(event_checker.FILE_LANDED,
                           {"work_id": "w1", "season": 1, "episode": 1})
            self.assertTrue(event_checker.wait_idle(2))
            self.assertFalse(calls[0]["force"])
            self.assertTrue(calls[0]["follow_check"])

            events.publish(event_checker.FOLLOW_CHANGED,
                           {"action": "add", "work_id": "w2"})
            self.assertTrue(event_checker.wait_idle(2))
        self.assertEqual(calls[-1]["only_work"], "w2")
        self.assertTrue(calls[-1]["force"])
        self.assertTrue(calls[-1]["follow_check"])

    def test_meta_auto_trigger_publishes_meta_event(self):
        calls = []
        with patch.object(engine, "run_and_save",
                          side_effect=lambda **kw: calls.append(kw) or {"ok": True}):
            self._start()
            with patch.object(meta_auto, "_FOLLOW_REFRESHER", lambda **kw: None):
                meta_auto.trigger_follow_refresh("video_ready")
            self.assertTrue(event_checker.wait_idle(2))
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(calls[0]["force"])
        self.assertTrue(calls[0]["follow_check"])

    def test_playback_request_event_triggers_playback_check(self):
        calls = []
        with patch.object(engine, "run_and_save",
                          side_effect=lambda **kw: calls.append(kw) or {"ok": True}):
            self._start()
            try:
                video_events.request_playback("w-play", 2, 3)
                self.assertTrue(event_checker.wait_idle(2))
            finally:
                video_events.playback_ready("w-play", 2, 3)
        self.assertGreaterEqual(len(calls), 1)
        self.assertTrue(calls[0]["force"])
        self.assertFalse(calls[0]["follow_check"])
        self.assertTrue(calls[0]["playback_only"])

    def test_engine_backpressure_serializes_worker(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def run(**kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return {"ok": True}

        with patch.object(engine, "run_and_save", side_effect=run):
            self._start()
            event_checker.request_check("one", force=True)
            event_checker.request_check("two", force=False)
            self.assertTrue(event_checker.wait_idle(2))
        self.assertEqual(peak, 1)

    def test_sync_schedules_registers_interval_daily_and_fallbacks(self):
        cfg = {
            "engine": {"enabled": True, "schedule_mode": "interval",
                       "interval_minutes": 30},
            "follow": [{"id": "w1", "name": "A", "interval_minutes": 10},
                       {"id": "w2", "name": "B"}],
            "meta_sync": {"enabled": False, "mode": "local"},
        }
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules(cfg)
        names = {t["name"] for t in scheduler.tasks()}
        self.assertIn("follow:w1", names)
        self.assertIn("follow:w2", names)
        self.assertIn("meta_marker_watch", names)
        self.assertIn("download_fallback", names)
        self.assertIn("played_guard_cleanup", names)
        self.assertIn("cloud_temp_sweep", names)
        self.assertEqual(scheduler.get_task("cloud_temp_sweep")["every"],
                         float(video_store.CLOUD_SWEEP_INTERVAL))
        self.assertEqual(scheduler.get_task("follow:w1")["every"], 600.0)
        self.assertEqual(scheduler.get_task("follow:w2")["every"], 1800.0)
        self.assertEqual(scheduler.get_task("meta_marker_watch")["every"],
                         float(event_checker.timing.META_MARKER_WATCH_SECONDS))
        self.assertEqual(scheduler.get_task("follow_pending_fallback")["every"], 60.0)

        # removing follows cancels managed follow tasks but keeps fallbacks
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules({"engine": {"enabled": True}, "follow": []})
        names = {t["name"] for t in scheduler.tasks()}
        self.assertNotIn("follow:w1", names)
        self.assertNotIn("follow:w2", names)
        self.assertIn("meta_marker_watch", names)

        # daily mode creates a daily follow task, immediate when today's catch-up is due
        daily_cfg = {
            "engine": {"enabled": True, "schedule_mode": "daily",
                       "daily_time": "09:00", "timezone": "Asia/Shanghai"},
            "follow": [{"id": "w1", "name": "A"}],
            "meta_sync": {"enabled": False, "mode": "local"},
        }
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}), \
             patch("timing.daily_due", return_value="2026-12-20"):
            event_checker.sync_schedules(daily_cfg)
        daily = scheduler.get_task("follow_daily")
        self.assertEqual(daily["kind"], "daily")
        self.assertEqual(daily["daily"], "09:00")
        self.assertLessEqual(daily["next_run"], time.time() + 2)

    def test_daily_follow_callback_runs_due_check_and_records_day(self):
        cfg = {"engine": {"enabled": True, "schedule_mode": "daily",
                          "daily_time": "09:00", "timezone": "Asia/Shanghai"},
               "follow": [{"id": "w1", "name": "A"}], "tasks": []}
        queued = []
        with patch.object(event_checker.C, "load", return_value=cfg), \
             patch.object(event_checker.timing, "daily_due", return_value="2026-12-20"), \
             patch.object(event_checker, "request_check",
                          side_effect=lambda *a, **kw: queued.append((a, kw))):
            event_checker._daily_follow_check()
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0][1]["daily_day"], "2026-12-20")
        self.assertTrue(queued[0][1]["force"])
        with patch.object(event_checker.C, "load", return_value=cfg), \
             patch.object(event_checker.C, "patch") as save:
            event_checker._record_daily(
                {"daily_day": "2026-12-20",
                 "daily_engine": {"schedule_mode": "daily", "daily_time": "09:00",
                                  "timezone": "Asia/Shanghai"}},
                {"ok": True})
        save.assert_called_once_with({"engine": {"last_daily": "2026-12-20"}})

    def test_pending_retry_setting_controls_pending_fallback(self):
        cfg = {"engine": {"enabled": False}, "follow": []}
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            C.patch({"timing": {"pending_retry_seconds": 25}})
            event_checker.sync_schedules(cfg)
            self.assertEqual(scheduler.get_task("follow_pending_fallback")["every"], 25.0)
            C.patch({"timing": {"pending_retry_seconds": 5}})
            event_checker.sync_schedules(cfg)
            self.assertEqual(scheduler.get_task("follow_pending_fallback")["every"], 10.0)
            C.patch({"timing": {"pending_retry_seconds": 120}})
            event_checker.sync_schedules(cfg)
            self.assertEqual(scheduler.get_task("follow_pending_fallback")["every"], 60.0)

    def test_meta_git_sync_task_defaults_to_one_hour(self):
        cfg = {"engine": {"enabled": False}, "follow": [],
               "meta_sync": {"enabled": True, "mode": "git"}}
        with patch("meta_git.settings", return_value={"enabled": True, "mode": "git"}), \
             patch("meta_git._load_state", return_value={"last_check": 0}):
            event_checker.sync_schedules(cfg)
        task = scheduler.get_task("meta_git_sync")
        self.assertIsNotNone(task)
        self.assertEqual(task["every"], 3600.0)

    def test_meta_git_sync_task_uses_configured_interval(self):
        cfg = {"engine": {"enabled": False}, "follow": [],
               "meta_sync": {"enabled": True, "mode": "git", "interval_minutes": 45}}
        with patch("meta_git.settings", return_value={"enabled": True, "mode": "git",
                                                      "interval_minutes": 45}), \
             patch("meta_git._load_state", return_value={"last_check": 0}):
            event_checker.sync_schedules(cfg)
        task = scheduler.get_task("meta_git_sync")
        self.assertIsNotNone(task)
        self.assertEqual(task["every"], 2700.0)

    def test_jellyfin_daily_refresh_registration_and_callback(self):
        base = {
            "engine": {"enabled": False, "timezone": "Asia/Shanghai"},
            "follow": [],
            "jellyfin": {"url": "http://jf.local:8096", "api_key": "k"},
            "jellyfin_refresh": {"enabled": True, "time": "02:00"},
            "meta_sync": {"enabled": False, "mode": "local"},
        }
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules(base)
        task = scheduler.get_task("jellyfin_daily_refresh")
        self.assertIsNotNone(task)
        self.assertEqual(task["kind"], "daily")
        self.assertEqual(task["daily"], "02:00")
        self.assertEqual(task["timezone"], "Asia/Shanghai")
        self.assertEqual(task["meta"], {"kind": "jellyfin_refresh", "mode": "daily"})
        self.assertGreater(task["next_run"], time.time())
        first_next = task["next_run"]

        # Re-syncing the same definition keeps the scheduled time.
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules(base)
        self.assertAlmostEqual(
            scheduler.get_task("jellyfin_daily_refresh")["next_run"], first_next, places=3)

        # Changing the configured time recomputes the next run.
        changed = dict(base, jellyfin_refresh={"enabled": True, "time": "03:15"})
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules(changed)
        task = scheduler.get_task("jellyfin_daily_refresh")
        self.assertEqual(task["daily"], "03:15")
        self.assertNotAlmostEqual(task["next_run"], first_next, places=3)

        with patch.object(event_checker.C, "load", return_value=changed), \
             patch("jelly.refresh_all", return_value={"ok": True}) as refresh:
            event_checker._jellyfin_refresh_scheduled()
        refresh.assert_called_once_with("http://jf.local:8096", "k")

        # Disabled plan cancels the managed task.
        disabled = dict(base, jellyfin_refresh={"enabled": False, "time": "02:00"})
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules(disabled)
        self.assertIsNone(scheduler.get_task("jellyfin_daily_refresh"))

        # Missing credentials never registers the task.
        no_key = dict(base, jellyfin={"url": "http://jf.local:8096", "api_key": ""})
        with patch("meta_git.settings", return_value={"enabled": False, "mode": "local"}):
            event_checker.sync_schedules(no_key)
        self.assertIsNone(scheduler.get_task("jellyfin_daily_refresh"))

        # Callback respects a disabled plan even if invoked directly.
        with patch.object(event_checker.C, "load", return_value=disabled), \
             patch("jelly.refresh_all") as refresh:
            event_checker._jellyfin_refresh_scheduled()
        refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
