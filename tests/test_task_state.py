import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import config
import engine
import task_state as TS


class TaskStateTransitionsTest(unittest.TestCase):
    def test_legal_full_chain(self):
        rec = {}
        TS.init_record(rec, "searching", now=100)
        self.assertEqual(rec["task_state"], "searching")
        self.assertEqual(rec["status"], "searching")
        for nxt, now in (("queued", 101), ("downloading", 102), ("verifying", 103),
                         ("moving", 104), ("done", 105)):
            self.assertTrue(TS.record_transition(rec, nxt, now=now))
            self.assertEqual(TS.current_state(rec), nxt)
            self.assertEqual(rec["state_updated"], now)
        self.assertEqual(rec["status"], "done")

    def test_verifying_keeps_legacy_downloading_status(self):
        rec = {"task_state": "downloading", "status": "downloading", "retries": 0}
        self.assertTrue(TS.record_transition(rec, "verifying", now=10))
        self.assertEqual(rec["task_state"], "verifying")
        self.assertEqual(rec["status"], "downloading")
        self.assertTrue(TS.record_transition(rec, "moving", now=11))
        self.assertEqual(rec["status"], "downloading")
        self.assertTrue(TS.record_transition(rec, "done", now=12))
        self.assertEqual(rec["status"], "done")

    def test_illegal_transitions_rejected_and_record_unchanged(self):
        rec = {"task_state": "searching", "status": "searching", "retries": 0}
        with self.assertRaises(TS.InvalidTransition):
            TS.record_transition(rec, "moving", now=1)
        with self.assertRaises(TS.InvalidTransition):
            TS.record_transition(rec, "done", now=1)
        self.assertEqual(rec["task_state"], "searching")
        self.assertEqual(rec["status"], "searching")
        rec2 = {"task_state": "done", "status": "done", "retries": 0}
        with self.assertRaises(TS.InvalidTransition):
            TS.record_transition(rec2, "downloading", now=2)
        self.assertEqual(rec2["task_state"], "done")
        # 非严格模式：允许写入但返回 False
        self.assertFalse(TS.record_transition(rec2, "queued", now=3, strict=False))
        self.assertEqual(rec2["task_state"], "queued")

    def test_unknown_state_raises(self):
        with self.assertRaises(ValueError):
            TS.record_transition({"task_state": "queued"}, "weird")

    def test_failed_allows_retry_but_done_is_terminal(self):
        rec = {"task_state": "downloading", "status": "downloading", "retries": 0,
               "cooldown_until": 0}
        self.assertTrue(TS.record_transition(rec, "failed", now=1000, error="boom",
                                             cooldown=60))
        self.assertEqual(TS.current_state(rec), "failed")
        self.assertEqual(rec["retries"], 1)
        self.assertEqual(rec["cooldown_until"], 1060)
        self.assertEqual(rec["error"], "boom")
        self.assertTrue(TS.in_cooldown(rec, now=1059))
        self.assertFalse(TS.can_retry(rec, now=1059))
        self.assertTrue(TS.can_retry(rec, now=1060))
        self.assertTrue(TS.record_transition(rec, "queued", now=1060))
        self.assertNotIn("cooldown_until", rec)
        self.assertEqual(rec["retries"], 1)
        rec_done = {"task_state": "done", "status": "done"}
        with self.assertRaises(TS.InvalidTransition):
            TS.record_transition(rec_done, "failed", now=2000)

    def test_retry_limit_and_backoff(self):
        rec = {"task_state": "searching", "status": "searching", "retries": 0}
        now = 100
        for i in range(1, 4):
            self.assertTrue(TS.record_transition(rec, "failed", now=now, cooldown=10))
            self.assertEqual(rec["retries"], i)
            self.assertEqual(rec["cooldown_until"], now + TS.cooldown_seconds(i, 10))
            self.assertTrue(TS.record_transition(rec, "searching", now=now + 1))
            now += 1000
        self.assertFalse(TS.can_retry(rec, now=now))
        self.assertEqual(TS.cooldown_seconds(1, 10), 10)
        self.assertEqual(TS.cooldown_seconds(2, 10), 20)
        self.assertEqual(TS.cooldown_seconds(3, 10), 40)
        self.assertEqual(TS.cooldown_seconds(10, 10), 80)

    def test_legacy_status_aliases(self):
        self.assertEqual(TS.state_from_status("pending"), "searching")
        self.assertEqual(TS.state_from_status("strm_fail"), "failed")
        self.assertEqual(TS.state_from_status("preexisting"), "done")
        self.assertEqual(TS.current_state({"status": "pending"}), "searching")
        rec = {"status": "pending", "work": "w", "season": 1, "ep": 2}
        TS.normalize_record(rec, now=50)
        self.assertEqual(rec["task_state"], "searching")
        self.assertEqual(rec["status"], "pending")
        self.assertEqual(rec["work"], "w")


class TaskStatePersistenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg_path = os.path.join(self.tmp.name, "config.json")
        self._orig = config.CFG_PATH
        config.CFG_PATH = self.cfg_path
        self._env = patch.dict(os.environ, {"CHASEANIME_CFG": self.cfg_path})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        config.CFG_PATH = self._orig
        self.tmp.cleanup()

    def test_restart_preserves_state_and_retry_metadata(self):
        cfg = config.load()
        cfg["tasks"] = [{"hash": "h1", "title": "ep1", "work": "w", "season": 1,
                         "ep": 1, "added": 100, "custom": "keep"}]
        cfg["history"] = [{"work": "w", "season": 1, "ep": 1, "status": "searching",
                           "task_state": "searching", "at": 100}]
        config.save(cfg)

        loaded = TS.load()
        self.assertEqual(loaded["tasks"][0]["task_state"], "queued")
        self.assertEqual(loaded["tasks"][0]["custom"], "keep")
        rec = loaded["history"][0]
        self.assertEqual(rec["task_state"], "searching")

        self.assertTrue(TS.record_transition(rec, "queued", now=110))
        self.assertTrue(TS.record_transition(rec, "downloading", now=120))
        self.assertTrue(TS.record_transition(rec, "failed", now=130, error="net",
                                             cooldown=30))
        loaded = TS.load()
        loaded["history"][0].update(rec)
        config.save(loaded)

        # 模拟进程重启：重新从磁盘读取
        cfg2 = TS.load()
        h = cfg2["history"][0]
        self.assertEqual(h["task_state"], "failed")
        self.assertEqual(h["status"], "failed")
        self.assertEqual(h["retries"], 1)
        self.assertEqual(h["cooldown_until"], 160)
        self.assertEqual(h["error"], "net")
        self.assertEqual(cfg2["tasks"][0]["task_state"], "queued")

    def test_cleanup_dedupes_and_trims_history(self):
        now = 100000
        cfg = {"tasks": [
            {"hash": "a", "task_state": "queued"},
            {"hash": "a", "task_state": "queued"},
            {"work": "w", "season": 1, "ep": 1, "task_state": "searching"},
            {"work": "w", "season": 1, "ep": 1, "task_state": "searching"},
        ], "history": [
            {"work": "w", "season": 1, "ep": 1, "status": "done", "at": now - 10},
            {"work": "w", "season": 1, "ep": 2, "status": "failed",
             "task_state": "failed", "retries": 3, "error": "x",
             "state_updated": now - TS.DEFAULT_FAILED_TTL_SECONDS - 1},
            {"work": "w", "season": 1, "ep": 3, "status": "done", "at": now - 5},
        ]}
        stats = TS.cleanup(cfg, now=now, max_history=2, failed_ttl=TS.DEFAULT_FAILED_TTL_SECONDS,
                           persist=False)
        self.assertEqual(stats["deduped"], 2)
        self.assertEqual(stats["expired"], 1)
        self.assertEqual(len(cfg["tasks"]), 2)
        self.assertEqual(len(cfg["history"]), 2)
        self.assertEqual([h["ep"] for h in cfg["history"]], [1, 3])

    def test_cleanup_keeps_retryable_failed_record(self):
        now = 100000
        cfg = {"tasks": [], "history": [
            {"work": "w", "season": 1, "ep": 2, "status": "failed",
             "task_state": "failed", "retries": 1, "state_updated": now - 500},
        ]}
        stats = TS.cleanup(cfg, now=now, failed_ttl=60, persist=False)
        self.assertEqual(stats["expired"], 0)
        self.assertEqual(len(cfg["history"]), 1)

    def test_load_accepts_cfg_without_saving(self):
        cfg = {"tasks": [{"status": "done", "work": "w"}], "history": []}
        out = TS.load(cfg)
        self.assertIs(out, cfg)
        self.assertEqual(cfg["tasks"][0]["task_state"], "done")
        self.assertEqual(cfg["tasks"][0]["status"], "done")
        self.assertFalse(os.path.exists(self.cfg_path))


class TaskStateDedupeTest(unittest.TestCase):
    def test_find_duplicate_by_hash_and_coord(self):
        recs = [{"hash": "h1", "source_url": "magnet:x"},
                {"work": "w", "season": 1, "ep": 2, "source_url": "https://a/1"}]
        self.assertIsNotNone(TS.find_duplicate(recs, {"hash": "h1"}))
        self.assertIsNotNone(TS.find_duplicate(
            recs, {"work": "w", "season": 1, "ep": 2, "source_url": "https://a/1"}))
        self.assertIsNone(TS.find_duplicate(
            recs, {"work": "w", "season": 1, "ep": 3, "source_url": "https://a/2"}))
        self.assertEqual(TS.dedupe_key({"cloud_hash": "c9"}), ("hash", "c9", "", "", ""))
        self.assertEqual(TS.dedupe_key({"work": "w", "season": 2, "ep": 4}),
                         ("coord", "", "w", "2", "4"))

    def test_engine_dedupe_still_matches_normalized_records(self):
        cfg = {"tasks": [], "history": [
            {"status": "done", "work": "w", "season": 1, "ep": 2,
             "source_url": "https://x/file", "hash": "h2"},
        ]}
        TS.load(cfg)
        self.assertEqual(TS.current_state(cfg["history"][0]), "done")
        hit = engine._task_dedupe_match(cfg, "", "https://x/file", "w", 1, 2)
        self.assertEqual(hit["status"], "done")
        self.assertIsNone(engine._task_dedupe_match(cfg, "", "https://x/other", "w", 1, 2))

    def test_engine_run_normalizes_and_cleans_history(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"meta_dir": d, "storage": {}, "follow": [], "history": [
                {"work": "w", "season": 1, "ep": 1, "status": "pending", "at": 1},
            ], "tasks": [], "engine": {}}
            with patch.object(engine.video_store, "rebind_targets"), \
                 patch.object(engine.video_store, "target_error", return_value=""):
                r = engine.run(cfg, log=lambda *_: None, follow_check=False)
            self.assertTrue(r.get("ok"))
            self.assertEqual(cfg["history"][0]["task_state"], "searching")
            self.assertEqual(cfg["history"][0]["retries"], 0)


if __name__ == "__main__":
    unittest.main()
