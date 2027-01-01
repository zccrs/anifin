import datetime
import io
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
import config
import timing
import library

class TimingTest(unittest.TestCase):
    def test_limits_and_persistence(self):
        with tempfile.TemporaryDirectory() as d, patch.object(config,"CFG_PATH",d+"/config.json"):
            restored = {"pending_retry_seconds": 123, "segment_delay_seconds": 15,
                        "placeholder_wait_seconds": 20,
                        "playback_direct_budget_seconds": 17,
                        "placeholder_request_seconds": 23}
            timing.validate(dict({"network_seconds": 12}, **restored))
            config.patch({"timing": dict({"network_seconds": 12}, **restored)})
            self.assertEqual(timing.seconds("network_seconds"), 12)
            for key, value in restored.items():
                self.assertEqual(timing.seconds(key), value)
            self.assertEqual(timing.seconds("playback_direct_budget_seconds", {}), 20)
            self.assertEqual(timing.seconds("placeholder_request_seconds", {"timing": {
                "placeholder_request_seconds": 19}}), 19)
            for key in ("playback_direct_budget_seconds", "placeholder_request_seconds"):
                self.assertEqual(timing.seconds(key, {"timing": {key: 1}}), 1)
                self.assertEqual(timing.seconds(key, {"timing": {key: 120}}), 120)
                for invalid in (0, 121, True, "20", None):
                    self.assertEqual(timing.seconds(key, {"timing": {key: invalid}}), 20)
                    with self.assertRaises(ValueError):
                        timing.validate({key: invalid})
                timing.validate({key: 1})
                timing.validate({key: 120})
            for value in (0,601,True,"12"):
                with self.assertRaises(ValueError):timing.validate({"network_seconds":value})
            for key, value in (("pending_retry_seconds", 4),
                               ("segment_delay_seconds", -1),
                               ("placeholder_wait_seconds", 121),
                               ("playback_direct_budget_seconds", 0),
                               ("playback_direct_budget_seconds", 121),
                               ("placeholder_request_seconds", 0),
                               ("placeholder_request_seconds", 121)):
                with self.assertRaises(ValueError):
                    timing.validate({key: value})
            with self.assertRaises(ValueError):timing.validate({"unknown":1})
            # 只有纯调度器内部轮询节拍移除，不再接受为设置。
            with self.assertRaises(ValueError):
                timing.validate({"scheduler_poll_seconds": 10})

    def test_daily_timezone_and_engine_validation(self):
        eng={"enabled": True, "interval_minutes": 60,
             "schedule_mode":"daily","daily_time":"09:00","timezone":"Asia/Shanghai"}
        timing.validate_engine(eng)
        before=datetime.datetime(2026,12,20,0,59,tzinfo=datetime.timezone.utc)
        after=datetime.datetime(2026,12,20,1,0,tzinfo=datetime.timezone.utc)
        self.assertEqual(timing.daily_due(eng,before),"")
        self.assertEqual(timing.daily_due(eng,after),"2026-12-20")
        self.assertEqual(timing.daily_due(dict(eng,last_daily="2026-12-20"),after),"")
        for invalid in ({"daily_time":"25:00"},{"timezone":"Invalid/Zone"},
                        {"interval_minutes":0},{"schedule_mode":"bad"},
                        {"enabled":"yes"},{"follow_history_threshold":0}):
            with self.assertRaises(ValueError):timing.validate_engine(invalid)
        # 只有纯调度器内部轮询节拍移除，但保留内部常量兼容读取；
        # 后台重试、扫描延迟、点播等待仍为用户可调行为参数。
        self.assertNotIn("scheduler_poll_seconds", timing.LIMITS)
        self.assertEqual(timing.DEFAULTS["pending_retry_seconds"], 300)
        self.assertEqual(timing.DEFAULTS["segment_delay_seconds"], 12)
        self.assertEqual(timing.DEFAULTS["placeholder_wait_seconds"], 3)
        self.assertEqual(timing.DEFAULTS["playback_direct_budget_seconds"], 20)
        self.assertEqual(timing.DEFAULTS["placeholder_request_seconds"], 20)
        self.assertEqual(timing.seconds("scheduler_poll_seconds"),
                         timing.META_MARKER_WATCH_SECONDS)
        self.assertEqual(timing.META_MARKER_WATCH_SECONDS, 60)
        self.assertEqual(timing.DEFAULT_FOLLOW_INTERVAL_MINUTES, 120)

    def test_placeholder_wait_default_for_legacy_config(self):
        with tempfile.TemporaryDirectory() as d, patch.object(config, "CFG_PATH", d + "/config.json"):
            self.assertEqual(timing.seconds("placeholder_wait_seconds"), 3)
            config.patch({"timing": {"placeholder_wait_seconds": 0}})
            self.assertEqual(timing.seconds("placeholder_wait_seconds"), 0)
            config.patch({"timing": {"placeholder_wait_seconds": 20}})
            self.assertEqual(timing.seconds("placeholder_wait_seconds"), 20)

    def test_playback_timing_lines_are_atomic_under_concurrency(self):
        class SlowStream(io.StringIO):
            def write(self, text):
                # Make each record a sequence of independently visible writes.
                # The lock in timing.emit must keep these chunks from other
                # threads out until the full line has been written.
                for start in range(0, len(text), 4):
                    super().write(text[start:start + 4])
                    time.sleep(0.0001)
                return len(text)

        output = SlowStream()
        per_thread = 20
        thread_count = 8
        errors = []

        def worker(n):
            trace = "%012x" % (n + 1)
            stage = "stage_%s" % chr(ord("a") + n)
            try:
                for i in range(per_thread):
                    timing.timed(trace, stage, lambda: None)
                    timing.emit(trace, "config_load_wait", 1.5, count=i)
            except Exception as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        with redirect_stdout(output):
            threads = [threading.Thread(target=worker, args=(n,))
                       for n in range(thread_count)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
                self.assertFalse(thread.is_alive(), "timing worker did not finish")
        self.assertEqual(errors, [])
        own_traces = {"%012x" % (n + 1) for n in range(thread_count)}
        all_lines = output.getvalue().splitlines()
        timing_lines = [line for line in all_lines if "[playback-timing]" in line]
        pattern = re.compile(
            r"^\[playback-timing\] trace=([0-9a-f]{12}) stage=[a-z_]+"
            r"(?: count=\d+)? elapsed_ms=[0-9.]+$")
        # Full-suite runs can have unrelated background playback traces; only
        # count this test's own traces while still checking every line shape.
        lines = []
        for line in all_lines:
            match = pattern.match(line)
            if match and match.group(1) in own_traces:
                lines.append(line)
        self.assertEqual(len(lines), thread_count * per_thread * 2)
        # redirect_stdout is process-wide. Other suite threads may write
        # unrelated output into the captured stream, so validate every line
        # carrying our marker and leave unrelated output out of this check.
        for line in timing_lines:
            self.assertRegex(line, pattern)
            self.assertEqual(line.count("[playback-timing]"), 1)

        exact = io.StringIO()
        with redirect_stdout(exact):
            timing.emit("a" * 12, "config_load_wait", 1.5, count=3)
            timing.emit("b" * 12, "direct_total", 2.5)
        exact_lines = [line for line in exact.getvalue().splitlines()
                       if "[playback-timing]" in line]
        self.assertEqual(exact_lines, [
            "[playback-timing] trace=%s stage=config_load_wait count=3 elapsed_ms=1.5" % ("a" * 12),
            "[playback-timing] trace=%s stage=direct_total elapsed_ms=2.5" % ("b" * 12),
        ])

    def test_jellyfin_refresh_validation(self):
        timing.validate_jellyfin_refresh({"enabled": True, "time": "02:00"})
        timing.validate_jellyfin_refresh({"enabled": False})
        timing.validate_jellyfin_refresh({"time": "23:59"})
        for invalid in ({"enabled": "yes"}, {"enabled": 1},
                        {"time": "2:00"}, {"time": "24:00"},
                        {"time": "02:60"}, {"time": None}, [], "02:00"):
            with self.assertRaises(ValueError):
                timing.validate_jellyfin_refresh(invalid)

    def test_invalidation_during_scan_discards_old_result(self):
        started=threading.Event();finish=threading.Event()
        def scan(_):
            started.set();finish.wait(5);return [{"id":"old"}]
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"CHASEANIME_CFG":d+"/config.json"}), \
             patch.object(library,"_scan_all",side_effect=scan), patch.object(library,"_canonicalize_ids",side_effect=lambda x:x):
            library._CACHE.update(ts=0,data=None,dir=None,stale=True)
            library._SCAN["on"]=False
            library.ensure(d+"/meta")
            self.assertTrue(started.wait(5))
            library.invalidate();finish.set()
            for _ in range(500):
                if not library._SCAN["on"]:break
                threading.Event().wait(.01)
            self.assertFalse(library._SCAN["on"],"后台扫描未在 5s 内结束")
            self.assertIsNone(library._CACHE["data"])
            self.assertFalse(os.path.exists(d+"/library_cache.json"))
            library.ensure(d+"/meta")
            for _ in range(500):
                if not library._SCAN["on"]:break
                threading.Event().wait(.01)
            self.assertFalse(library._SCAN["on"],"后台扫描未在 5s 内结束")
            self.assertEqual(library._CACHE["data"],[{"id":"old"}])

class SchedulerLoopTest(unittest.TestCase):
    def test_engine_loop_replaced_by_scheduler_and_event_checker(self):
        import main
        import scheduler
        import event_checker
        self.assertFalse(hasattr(main, "engine_loop"))
        self.assertFalse(hasattr(main, "playback_loop"))
        self.assertTrue(callable(scheduler.schedule))
        self.assertTrue(callable(event_checker.start))
