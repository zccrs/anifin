import datetime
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
            timing.validate({"network_seconds":12,"segment_delay_seconds":0})
            config.patch({"timing":{"network_seconds":12}})
            self.assertEqual(timing.seconds("network_seconds"),12)
            for value in (0,601,True,"12"):
                with self.assertRaises(ValueError):timing.validate({"network_seconds":value})
            with self.assertRaises(ValueError):timing.validate({"unknown":1})

    def test_daily_timezone_and_once(self):
        eng={"schedule_mode":"daily","daily_time":"09:00","timezone":"Asia/Shanghai"}
        timing.validate_engine(eng)
        before=datetime.datetime(2026,12,20,0,59,tzinfo=datetime.timezone.utc)
        after=datetime.datetime(2026,12,20,1,0,tzinfo=datetime.timezone.utc)
        self.assertEqual(timing.daily_due(eng,before),"")
        self.assertEqual(timing.daily_due(eng,after),"2026-12-20")
        self.assertEqual(timing.daily_due(dict(eng,last_daily="2026-12-20"),after),"")
        for invalid in ({"daily_time":"25:00"},{"timezone":"Invalid/Zone"},{"interval_minutes":0},{"schedule_mode":"bad"}):
            with self.assertRaises(ValueError):timing.validate_engine(invalid)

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
    def test_daily_due_and_interval_keep_download_polling(self):
        import main
        import copy
        for enabled, mode, due, expected_force, expected_follow in (
            (True,"daily","2026-12-20",True,True),(True,"daily","",False,False),
            (True,"interval","",False,True),(False,"daily","2026-12-20",False,False)):
            cfg={"engine":{"enabled":enabled,"schedule_mode":mode,"daily_time":"09:00",
                           "timezone":"Asia/Shanghai"},"follow":[{"id":"x"}],"tasks":[{}]}
            with patch.object(main.time,"sleep",side_effect=[None,StopIteration]), \
                 patch.object(main.timing,"seconds",return_value=60), \
                 patch.object(main.timing,"daily_due",return_value=due), \
                 patch.object(main.C,"load",side_effect=lambda:copy.deepcopy(cfg)), \
                 patch.object(main.C,"patch") as save, \
                 patch.object(main,"_merge_engine_save"), \
                 patch.object(main.engine,"run",return_value={"ok":True}) as run:
                with self.assertRaises(StopIteration):main.engine_loop()
                self.assertEqual(run.call_args.kwargs["force"],expected_force)
                self.assertEqual(run.call_args.kwargs["follow_check"],expected_follow)
                self.assertEqual(save.called, bool(due) and enabled and mode=="daily")
