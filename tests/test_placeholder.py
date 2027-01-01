import io
import os
import re
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import library
import placeholder


class PlaceholderTest(unittest.TestCase):
    def test_serve_trace_groups_response_and_background_queue(self):
        class Handler:
            command = "GET"
            path = "/v/placeholder/abcdef123456/S01E01"
            headers = {"User-Agent": "private-agent"}
            def send_error(self, *_args):
                raise AssertionError("unexpected error response")

        cfg = {"timing": {"placeholder_request_seconds": 20,
                          "placeholder_wait_seconds": 0},
               "playback_trials": {}, "playback_errors": {}, "follow": [], "tasks": []}
        work = {"id": "abcdef123456", "title": "Fixture"}
        queue_done = threading.Event()
        original_queue = placeholder._queue_playback
        def run_queue(*args, **kwargs):
            try:
                return original_queue(*args, **kwargs)
            finally:
                queue_done.set()

        output = io.StringIO()
        import video_events
        import video_manager
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.C, "patch"), \
             patch.object(placeholder, "status_for", return_value={"ok": True, "text": "waiting"}), \
             patch.object(library, "catalog_entry", return_value=work), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", side_effect=run_queue), \
             patch.object(placeholder, "_bounded_call", side_effect=lambda _d, fn, default=None: fn()), \
             patch.object(placeholder, "_prompt_clip", return_value="fixture.mp4"), \
             patch.object(placeholder, "_serve_file"), \
             patch.object(video_events, "request_playback"), \
             patch.object(video_manager.VideoManager, "enqueue_trial_episode", return_value={"ok": True}), \
             patch.object(placeholder, "_trigger_engine"), \
             redirect_stdout(output):
            placeholder.serve(Handler(), Handler.path)
            self.assertTrue(queue_done.wait(2), "background playback enqueue did not finish")

        lines = [line for line in output.getvalue().splitlines()
                 if line.startswith("[playback-timing]")]
        line_pattern = re.compile(
            r"^\[playback-timing\] trace=[0-9a-f]{12} stage=[a-z_]+"
            r"(?: count=\d+)? elapsed_ms=[0-9.]+$")
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, line_pattern)
            self.assertEqual(line.count("[playback-timing]"), 1)
        traces = set(re.findall(r"trace=([0-9a-f]{12})", "\n".join(lines)))
        self.assertEqual(len(traces), 1, output.getvalue())
        trace = next(iter(traces))
        stages = set(re.findall(r"stage=([a-z_]+)", "\n".join(lines)))
        self.assertTrue({"status_lookup", "find_real_url", "clip_generate",
                         "placeholder_response", "placeholder_total"}.issubset(stages), stages)
        self.assertGreaterEqual(sum("stage=config_load " in line for line in lines), 2)
        for secret in ("private-agent", "abcdef123456", "http"):
            self.assertNotIn(secret, output.getvalue().lower())

    def test_serve_skips_duplicate_real_lookup_after_wait(self):
        class Handler:
            command = "GET"
            path = "/v/placeholder/abcdef123456/S01E01"
            headers = {}

        cfg = {"timing": {"placeholder_wait_seconds": 1,
                          "placeholder_request_seconds": 23},
               "playback_errors": {}, "follow": [],
               "tasks": [{"id": "fixture-task", "work": "abcdef123456",
                          "season": 1, "ep": 1, "progress": 25}]}
        work = {"id": "abcdef123456", "title": "Fixture", "seasons": []}
        ticks = iter((100, 100.02, 100.03, 100.04))
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(library, "catalog_entry", return_value=work), \
             patch.object(library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value="") as resolve, \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("timing.seconds", return_value=0.01), \
             patch.object(placeholder, "_prompt_clip", return_value="fixture.mp4"), \
             patch.object(placeholder, "_serve_file"), \
             patch.object(placeholder.time, "monotonic", side_effect=lambda: next(ticks, 100.03)), \
             patch.object(placeholder, "_bounded_call", side_effect=lambda _d, fn, default=None: fn()) as bounded:
            placeholder.serve(Handler(), Handler.path)
        # Real status_for() resolves once initially, then the wait loop checks
        # once. Its final status refresh skips the duplicate URL resolution.
        # The previous flow made 3 full resolver calls for this fixture.
        self.assertEqual(resolve.call_count, 2)
        self.assertEqual(bounded.call_args_list[0].args[0], 100.01)

    def test_url_parse_and_movie(self):
        u = placeholder.make_url({"public_base": "http://example.test"}, "4b0b3b2e4f0a", 2, 3)
        self.assertEqual(u, "http://example.test/v/placeholder/4b0b3b2e4f0a/S02E03")
        self.assertEqual(placeholder.parse_path(u), {"work_id": "4b0b3b2e4f0a", "movie": False, "season": 2, "episode": 3})
        m = placeholder.make_url({"public_base": "http://example.test"}, "4b0b3b2e4f0a", movie=True)
        self.assertEqual(placeholder.parse_path(m), {"work_id": "4b0b3b2e4f0a", "movie": True, "season": 1, "episode": 1})
        self.assertTrue(placeholder.is_placeholder_url(u))
        self.assertFalse(placeholder.is_placeholder_url("http://example.test/v/115/123/a.mkv"))

    def test_placeholder_strm_is_not_owned_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "动漫/2026年-春季番/Test (2026) {tmdb-1}"
            wd = root / rel
            season = wd / "Season 01"
            season.mkdir(parents=True)
            (wd / "tvshow.nfo").write_text("<tv><title>Test</title><year>2026</year></tv>", encoding="utf-8")
            (season / "Test - S01E01.nfo").write_text("<episodedetails><title>One</title><season>1</season><episode>1</episode></episodedetails>", encoding="utf-8")
            (season / "Test - S01E01.strm").write_text(
                "http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
            (season / "Test - S01E02.strm").write_text("http://example.test/v/115/fid/Test.mkv", encoding="utf-8")
            w = library._scan_work(str(wd), rel, episode_detail=True)
            eps = w["seasons"][0]["episodes"]
            self.assertEqual([e["ep"] for e in eps], [1, 2])
            self.assertEqual(eps[0]["file"], "")
            self.assertTrue(eps[0]["placeholder"])
            self.assertTrue(eps[1]["file"])

    def test_status_prefers_real_and_reports_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "动漫/Test (2026)"
            wd = root / rel
            season = wd / "Season 01"
            season.mkdir(parents=True)
            work = {"id": "abcdef123456", "title": "Test", "path": rel, "library": "动漫", "year": "2026",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "One"}]}]}
            cfg = {"meta_dir": str(root), "tasks": [], "follow": []}
            with patch.object(library, "catalog_entry", return_value=work), \
                 patch.object(library, "builtin_dir", return_value=str(root)):
                st = placeholder.status_for(cfg, "abcdef123456", 1, 1)
                self.assertIn("尚未下载", st["text"])
                (season / "Test - S01E01.strm").write_text("http://example.test/v/115/abc/a.mp4", encoding="utf-8")
                st2 = placeholder.status_for(cfg, "abcdef123456", 1, 1)
                self.assertEqual(st2["real_url"], "http://example.test/v/115/abc/a.mp4")
            (season / "Test - S01E01.strm").unlink()
            cfg["tasks"] = [{"work": "abcdef123456", "ep": 1, "cloud_destination": {"mount_id": "m"}}]
            with patch.object(library, "catalog_entry", return_value=work), \
                 patch.object(library, "builtin_dir", return_value=str(root)):
                st3 = placeholder.status_for(cfg, "abcdef123456", 1, 1)
                self.assertIn("115 离线下载", st3["text"])

    def test_dynamic_clip_renders_if_ffmpeg_available(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff) or not os.access(ff, os.X_OK):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            p = placeholder.make_clip("测试：正在下载 45%\n请稍候", cache_dir=tmp)
            self.assertTrue(p and os.path.isfile(p))
            with open(p, "rb") as fh:
                self.assertIn(b"ftyp", fh.read(64))

    def test_enqueue_trial_episode_queues_one_episode(self):
        work = {"id": "abcdef123456", "title": "Trial", "path": "动漫/Trial", "library": "动漫", "year": "2026"}
        cfg = {"meta_dir": "/tmp/meta", "tasks": [], "follow": []}
        src = [{"title": "Trial S01E02", "magnet": "magnet:?xt=urn:btih:" + "a" * 40}]
        with patch.object(library, "catalog_entry", return_value=work), \
             patch.object(engine.DS, "sources_for_work", return_value={}), \
             patch.object(engine, "_items_from_sidecars", return_value=[{
                 "title": "Trial S01E02", "magnet": src[0]["magnet"], "ep": 2,
                 "season": 1, "infohash": "a" * 40}]), \
             patch.object(engine, "_find_real_url", return_value="", create=True) if hasattr(engine, "_find_real_url") else patch("placeholder._find_real_url", return_value=""), \
             patch.object(engine.follow_ops, "ensure_meta_reference", return_value={"ok": True}) if hasattr(engine, "follow_ops") else patch("follow_ops.ensure_meta_reference", return_value={"ok": True}), \
             patch.object(engine, "add_video_download", return_value={"ok": True, "task": {"work": "abcdef123456", "ep": 2}}) as add, \
             patch.object(engine.C, "patch") if hasattr(engine, "C") else patch("config.patch"):
            r = engine.enqueue_trial_episode(cfg, "abcdef123456", 1, 2)
        self.assertTrue(r["ok"])
        args = add.call_args.args[1]
        self.assertEqual(args["episode"], 2)
        self.assertTrue(args["trial"])
        v = args["magnet"] if "magnet" in args else args["url"]
        self.assertTrue(v.startswith("magnet:?xt=urn:btih:" + "a" * 40))


if __name__ == "__main__":
    unittest.main()
