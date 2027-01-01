import sys
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import video_events as events
import video_store
import event_checker


class PlaybackPriorityTest(unittest.TestCase):
    def tearDown(self):
        events.playback_ready("work", 2, 7)

    def test_only_requested_episode_is_checked(self):
        events.request_playback("work", 2, 7)
        target = {"work": "work", "season": 2, "ep": 7,
                  "cloud_destination": {"mount_id": "m"}}
        other = {"work": "work", "season": 2, "ep": 8,
                 "cloud_destination": {"mount_id": "m"}}
        cfg = {"tasks": [other, target], "follow": []}
        with patch.object(engine.video_store, "completed", return_value=None) as completed:
            result = engine.run(cfg, log=lambda *a: None, follow_check=False, playback_only=True)
        self.assertTrue(result["ok"])
        completed.assert_called_once_with(cfg, target)
        self.assertIn(other, cfg["tasks"])
        self.assertIn(target, cfg["tasks"])

    def test_requested_cloud_retries_after_two_seconds(self):
        events.request_playback("work", 2, 7)
        task = {"work": "work", "season": 2, "ep": 7, "_115_check_at": 100}
        with patch.object(video_store.time, "time", return_value=103):
            def unavailable(_):
                raise OSError("not ready")
            self.assertFalse(video_store._ensure_cloud_ready(task, "115", "115", ["f"], unavailable))
        self.assertEqual(task["_115_check_at"], 103)
        events.playback_ready("work", 2, 7)
        with patch.object(video_store.time, "time", return_value=106):
            self.assertFalse(video_store._ensure_cloud_ready(task, "115", "115", ["f"], unavailable))
        self.assertEqual(task["_115_check_at"], 103)

    def test_same_episode_has_one_inflight_claim(self):
        claimed = engine._claim_episode("work", 2, 7)
        self.assertTrue(claimed)
        self.assertFalse(engine._claim_episode("work", 2, 7))
        engine._release_episode_claims()
        self.assertTrue(engine._claim_episode("work", 2, 7))
        engine._release_episode_claims()

    def test_same_pending_task_has_one_owner(self):
        task = {"work": "work", "season": 2, "ep": 7, "hash": "abc"}
        self.assertTrue(engine._claim_task(task))
        self.assertFalse(engine._claim_task(dict(task)))
        # A second snapshot may have resolved the same episode to a different
        # hash/task identity while the first task is already being processed.
        self.assertFalse(engine._claim_task(dict(task, hash="different-hash")))
        self.assertFalse(engine._claim_task(dict(task, downloader_id="different-id", hash="")))
        engine._release_task_claims()
        self.assertTrue(engine._claim_task(dict(task)))
        engine._release_task_claims()

    def test_interleaved_different_hash_claims_for_same_episode(self):
        first = {"work": "work", "season": 2, "ep": 7, "hash": "hash-a"}
        second = {"work": "work", "season": 2, "ep": 7, "hash": "hash-b"}
        acquired = threading.Event()
        release = threading.Event()
        outcome = []

        def claim_first():
            outcome.append(engine._claim_task(first))
            acquired.set()
            release.wait(1)
            engine._release_task_claims()

        owner = threading.Thread(target=claim_first)
        owner.start()
        self.assertTrue(acquired.wait(1))
        self.assertFalse(engine._claim_task(second))
        release.set()
        owner.join(1)
        self.assertFalse(owner.is_alive())
        self.assertEqual(outcome, [True])
        self.assertTrue(engine._claim_task(second))
        engine._release_task_claims()

    def test_playback_engine_lane_runs_while_follow_lane_is_blocked(self):
        follow_entered = threading.Event()
        release_follow = threading.Event()
        playback_entered = threading.Event()

        def run_impl(_cfg, playback_only=False, **_kwargs):
            if playback_only:
                playback_entered.set()
            else:
                follow_entered.set()
                release_follow.wait(2)
            return {"ok": True}

        with patch.object(engine, "_run_impl", side_effect=run_impl):
            follow = threading.Thread(target=lambda: engine.run({}, follow_check=True))
            playback = threading.Thread(target=lambda: engine.run(
                {}, follow_check=False, playback_only=True))
            follow.start()
            self.assertTrue(follow_entered.wait(1))
            playback.start()
            self.assertTrue(playback_entered.wait(1))
            self.assertTrue(engine.state_snapshot()["running"])
            release_follow.set()
            follow.join(2)
            playback.join(2)
        self.assertFalse(follow.is_alive())
        self.assertFalse(playback.is_alive())
        self.assertFalse(engine.state_snapshot()["running"])

    def test_concurrent_follow_playback_state_snapshots_are_consistent(self):
        previous = {"lane": "previous", "index": 7}
        with engine._STATE_LOCK:
            engine.STATE["last_run"] = 7
            engine.STATE["last_result"] = dict(previous)
            engine.STATE["log"].clear()
        result = {"lane": "playback", "index": 8}
        deepcopy_entered = threading.Event()
        allow_write = threading.Event()
        reader_done = threading.Event()
        snapshots = []
        original_deepcopy = engine.copy.deepcopy
        reader_resolved_lock_attempt = threading.Event()
        reader_was_blocked = threading.Event()
        reader_acquired_lock = threading.Event()

        class ObservedStateLock:
            def __init__(self):
                self.lock = threading.Lock()

            def __enter__(self):
                if threading.current_thread().name == "state-snapshot-reader":
                    acquired = self.lock.acquire(blocking=False)
                    if acquired:
                        reader_acquired_lock.set()
                    else:
                        reader_was_blocked.set()
                    reader_resolved_lock_attempt.set()
                    if not acquired:
                        self.lock.acquire()
                    return self
                self.lock.acquire()
                return self

            def __exit__(self, *_exc):
                self.lock.release()

        def pause_between_fields(value, *args, **kwargs):
            if value is result:
                # _record_result has written last_run but must still write the
                # matching result while retaining the state lock.
                deepcopy_entered.set()
                allow_write.wait(2)
            return original_deepcopy(value, *args, **kwargs)

        def read_once():
            snapshots.append(engine.state_snapshot())
            reader_done.set()

        with patch.object(engine, "_STATE_LOCK", ObservedStateLock()), \
                patch.object(engine.copy, "deepcopy", side_effect=pause_between_fields):
            writer = threading.Thread(target=lambda: engine._record_result(result, timestamp=8))
            writer.start()
            self.assertTrue(deepcopy_entered.wait(1))
            reader = threading.Thread(target=read_once, name="state-snapshot-reader")
            reader.start()
            self.assertTrue(reader_resolved_lock_attempt.wait(1))
            # The attempt is known to have reached the lock while the writer
            # is paused. A missing writer lock acquires immediately and fails.
            self.assertTrue(reader_was_blocked.is_set())
            self.assertFalse(reader_acquired_lock.is_set())
            allow_write.set()
            writer.join(1)
            reader.join(1)
        self.assertFalse(writer.is_alive())
        self.assertFalse(reader.is_alive())
        self.assertTrue(reader_done.is_set())
        self.assertEqual(snapshots[0]["last_run"], snapshots[0]["last_result"]["index"])

    def test_concurrent_task_fields_survive_engine_save_merge(self):
        base_task = {"work": "work", "season": 1, "ep": 7, "hash": "h",
                     "status": "running", "progress": 10}
        changed_task = dict(base_task, status="done")
        current = {"tasks": [dict(base_task, progress=65),
                             {"work": "other", "season": 1, "ep": 2,
                              "hash": "new", "status": "queued"}],
                   "history": [], "follow": []}

        def update(mutator):
            mutator(current)

        with patch.object(engine.C, "update", side_effect=update):
            engine.save_engine_changes({"tasks": [base_task], "history": [], "follow": []},
                                       {"tasks": [changed_task], "history": [], "follow": []})
        merged = current["tasks"]
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["status"], "done")
        self.assertEqual(merged[0]["progress"], 65)
        self.assertEqual(merged[1]["hash"], "new")

        removed_current = {"tasks": [], "history": [], "follow": []}

        def update_removed(mutator):
            mutator(removed_current)

        with patch.object(engine.C, "update", side_effect=update_removed):
            engine.save_engine_changes({"tasks": [base_task], "history": [], "follow": []},
                                       {"tasks": [changed_task], "history": [], "follow": []})
        self.assertEqual(removed_current["tasks"], [])

    def test_playback_request_yields_follow_scan_at_work_boundary(self):
        follows = [{"id": f"work-{i}", "name": f"work-{i}"} for i in range(6)]
        event_checker.reset()
        try:
            # Baseline: six simulated 50 ms inspections without a playback request.
            baseline_cfg = {"tasks": [], "follow": [dict(f) for f in follows]}
            with patch.object(engine, "_have_by_season",
                              side_effect=lambda *_: (time.sleep(0.05) or ({}, None))), \
                    patch.object(engine.video_store, "target_error", return_value=""):
                baseline_started = time.monotonic()
                baseline_result = engine.run(baseline_cfg, log=lambda *a: None,
                                             force=True, follow_check=True)
                baseline_elapsed = time.monotonic() - baseline_started
            self.assertTrue(baseline_result["ok"])

            cfg = {"tasks": [], "follow": [dict(f) for f in follows]}
            entered_work = threading.Event()
            finish_work = threading.Event()
            playback_ran = threading.Event()
            allow_playback_finish = threading.Event()
            landed_file = Path(tempfile.gettempdir()) / ("anifin-fake-115-%s" % id(self))
            landed_file.unlink(missing_ok=True)
            visited = []
            playback_calls = []
            follow_result = []

            def inspect_work(_meta, wid):
                visited.append(wid)
                entered_work.set()
                time.sleep(0.05)  # playback arrives while this inspection is active
                finish_work.wait(2)
                return {}, None

            def run_follow_round():
                follow_result.append(engine.run(cfg, log=lambda *a: None,
                                                force=True, follow_check=True))

            def run_playback(**kwargs):
                playback_calls.append(kwargs)
                # Fake 115 submit + task persistence boundary.
                landed_file.write_text(str(time.monotonic()), encoding="utf-8")
                playback_ran.set()
                allow_playback_finish.wait(2)
                return {"ok": True, "queued": 1, "done": 0, "works": 0, "failed": 0}

            with patch.object(engine, "_have_by_season", side_effect=inspect_work), \
                    patch.object(engine.video_store, "target_error", return_value=""), \
                    patch.object(engine, "run_and_save", side_effect=run_playback):
                follow_thread = threading.Thread(target=run_follow_round)
                follow_thread.start()
                self.assertTrue(entered_work.wait(1))
                request_started = time.monotonic()
                event_checker.request_check("playback", playback_only=True,
                                            follow_check=False, only_work="playback",
                                            jf_refresh=False)
                self.assertTrue(playback_ran.wait(1))
                landed_elapsed = float(landed_file.read_text(encoding="utf-8")) - request_started
                with event_checker._COND:
                    consumed = event_checker._PLAYBACK_BUSY
                    queued = bool(event_checker._PLAYBACK_PENDING)
                finish_work.set()
                follow_thread.join(2)
                self.assertFalse(follow_thread.is_alive())
                allow_playback_finish.set()
                self.assertTrue(event_checker.wait_idle(2))
                preempt_elapsed = time.monotonic() - request_started
                self.assertTrue(consumed)
                self.assertFalse(queued)
                self.assertLess(landed_elapsed, 0.2)
                landed_file.unlink(missing_ok=True)

            self.assertTrue(follow_result[0]["ok"])
            self.assertEqual(visited, ["work-0"])
            self.assertEqual(len(playback_calls), 1)
            self.assertTrue(playback_calls[0]["playback_only"])
            self.assertLess(landed_elapsed, baseline_elapsed)
            self.assertLess(preempt_elapsed, 0.2)
            self.assertGreater(baseline_elapsed, 0.25)
        finally:
            event_checker.reset()


if __name__ == "__main__":
    unittest.main()
