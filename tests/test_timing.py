import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
import config
import timing
import library

class TimingTest(unittest.TestCase):
    def test_limits_and_persistence(self):
        with tempfile.TemporaryDirectory() as d, patch.object(config,"CFG_PATH",d+"/config.json"):
            timing.validate({"network_seconds":12})
            config.patch({"timing":{"network_seconds":12}})
            self.assertEqual(timing.seconds("network_seconds"),12)
            for value in (0,601,True,"12"):
                with self.assertRaises(ValueError):timing.validate({"network_seconds":value})
            with self.assertRaises(ValueError):timing.validate({"unknown":1})
            # 已移除的调度内部时间项不再接受配置。
            for removed in ("scheduler_poll_seconds", "pending_retry_seconds",
                            "segment_delay_seconds", "placeholder_wait_seconds"):
                with self.assertRaises(ValueError):
                    timing.validate({removed:10})

    def test_engine_validation_and_internal_constants(self):
        timing.validate_engine({"enabled": True, "follow_history_threshold": 30})
        with self.assertRaises(ValueError): timing.validate_engine({"enabled": "yes"})
        for bad in (0, 10000, True, "30"):
            with self.assertRaises(ValueError):
                timing.validate_engine({"follow_history_threshold": bad})
        # 旧配置里的调度字段在 validate_engine 中不炸，但由 config 层清理。
        timing.validate_engine({"schedule_mode": "daily", "daily_time": "09:00",
                                "timezone": "Asia/Shanghai", "interval_minutes": 60})
        self.assertNotIn("scheduler_poll_seconds", timing.LIMITS)
        self.assertNotIn("pending_retry_seconds", timing.LIMITS)
        self.assertNotIn("segment_delay_seconds", timing.LIMITS)
        self.assertNotIn("placeholder_wait_seconds", timing.LIMITS)
        self.assertEqual(timing.seconds("scheduler_poll_seconds"),
                         timing.META_MARKER_WATCH_SECONDS)
        self.assertEqual(timing.DEFAULT_FOLLOW_INTERVAL_MINUTES, 120)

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
