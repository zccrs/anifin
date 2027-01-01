import sys
import threading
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
                playback_ran.set()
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
                deadline = time.monotonic() + 1
                consumed = False
                while time.monotonic() < deadline:
                    with event_checker._COND:
                        consumed = bool(event_checker._ACTIVE_REQ
                                        and event_checker._ACTIVE_REQ["playback_only"])
                    if consumed:
                        break
                    time.sleep(0.005)
                # The worker consumed the request; it now waits for engine access.
                with event_checker._COND:
                    queued = bool(event_checker._PENDING)
                finish_work.set()
                follow_thread.join(2)
                self.assertFalse(follow_thread.is_alive())
                self.assertTrue(playback_ran.wait(2))
                preempt_elapsed = time.monotonic() - request_started
                self.assertTrue(consumed)
                self.assertFalse(queued)

            self.assertTrue(follow_result[0]["ok"])
            self.assertEqual(visited, ["work-0"])
            self.assertEqual(len(playback_calls), 1)
            self.assertTrue(playback_calls[0]["playback_only"])
            self.assertLess(preempt_elapsed, baseline_elapsed)
            self.assertLess(preempt_elapsed, 0.2)
            self.assertGreater(baseline_elapsed, 0.25)
        finally:
            event_checker.reset()


if __name__ == "__main__":
    unittest.main()
