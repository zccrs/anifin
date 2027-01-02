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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import library
import placeholder


class PlaceholderTest(unittest.TestCase):
    def test_vtt_requests_refresh_status_and_throttle_repeated_requests(self):
        class Handler:
            command = "GET"
            headers = {}
            def __init__(self):
                self.wfile = io.BytesIO()
                self.status = None
            def send_response(self, status):
                self.status = status
            def send_header(self, *_args):
                pass
            def end_headers(self):
                pass
            def send_error(self, status):
                self.status = status

        parsed = {"work_id": "abcdef123456", "season": 1, "episode": 1,
                  "movie": False, "kind": "sub", "index": 0, "ext": "vtt"}
        session = {"key": placeholder._hls_key(parsed), "subtitles": True,
                   "ph_text": "尚未下载，请重新点击播放", "ph_count": 2,
                   "ph_ts": "", "subtitle_title": "Fixture", "real_segments": [],
                   "real_dir": "", "ready": False, "last_seen": 0,
                   "status_refresh_at": 0}
        placeholder._HLS_SESSIONS[session["key"]] = session
        calls = []
        info = {"task": {"progress_text": "下载中 41%"}}
        try:
            with patch.object(placeholder.C, "load", return_value={}), \
                 patch.object(placeholder, "status_for", side_effect=lambda *a, **k: calls.append(1) or info):
                first = Handler()
                placeholder._serve(first, "/v/placeholder/abcdef123456/S01E01/hls/sub/0.vtt",
                                    None, None, time.monotonic(), "a" * 12)
                self.assertEqual(first.status, 200)
                self.assertIn("41%", first.wfile.getvalue().decode("utf-8"))
                second = Handler()
                placeholder._serve(second, "/v/placeholder/abcdef123456/S01E01/hls/sub/1.vtt",
                                    None, None, time.monotonic(), "a" * 12)
                self.assertEqual(len(calls), 1)
                session["status_refresh_at"] = time.monotonic() - 1
                third = Handler()
                placeholder._serve(third, "/v/placeholder/abcdef123456/S01E01/hls/sub/2.vtt",
                                    None, None, time.monotonic(), "a" * 12)
                self.assertEqual(len(calls), 2)
        finally:
            placeholder._HLS_SESSIONS.pop(session["key"], None)

    def test_hls_progress_buckets_are_fine_for_vtt_and_coarse_for_ts(self):
        info = {"task": {"progress_text": "下载中 47%"}}
        self.assertEqual(placeholder._hls_status_text(info, progress_step=1), "下载中 47%")
        self.assertEqual(placeholder._hls_status_text(info, progress_step=10), "下载中 40%")

    def test_serve_trace_groups_response_and_background_queue(self):
        class Handler:
            command = "GET"
            path = "/v/placeholder/abcdef123456/S01E01"
            headers = {"User-Agent": "private-agent"}
            wfile = io.BytesIO()
            def send_response(self, *_args):
                pass
            def send_header(self, *_args):
                pass
            def end_headers(self):
                pass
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
        with tempfile.TemporaryDirectory() as tmp:
            ts = Path(tmp) / "ph.ts"
            ts.write_bytes(b"ts-placeholder")
            with patch.object(placeholder.C, "load", return_value=cfg), \
                 patch.object(placeholder.C, "patch"), \
                 patch.object(placeholder, "status_for", return_value={"ok": True, "text": "waiting"}), \
                 patch.object(library, "catalog_entry", return_value=work), \
                 patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
                 patch.object(placeholder, "_queue_playback", side_effect=run_queue), \
                 patch.object(placeholder, "_bounded_call", side_effect=lambda _d, fn, default=None: fn()), \
                 patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)), \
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
        self.assertTrue({"config_load", "find_real_url",
                         "placeholder_total"}.issubset(stages), stages)
        self.assertGreaterEqual(sum("stage=config_load " in line for line in lines), 2)
        for secret in ("private-agent", "abcdef123456", "http"):
            self.assertNotIn(secret, output.getvalue().lower())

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

    def test_wrap_counts_fullwidth_as_two_columns_and_keeps_breaks(self):
        self.assertEqual(placeholder._display_width("中文A"), 5)
        self.assertEqual(placeholder._wrap("中文中文", width=6), "中文中\n文")
        self.assertEqual(placeholder._wrap("ab cd ef", width=5), "ab cd\nef")
        self.assertEqual(placeholder._wrap("第一行\n第二行", width=40),
                         "第一行\n第二行")

    def test_hls_subtitle_caption_wraps_long_title_and_keeps_status_line(self):
        title = "《飙马野郎 JOJO的奇妙冒险 第二&第三赛段》第 5 集「杰洛·齐贝林的宿命」"
        caption = placeholder._hls_subtitle_caption(title, "115 离线下载 100%")
        lines = caption.split("\n")
        self.assertGreaterEqual(len(lines), 3)
        self.assertEqual(lines[-1], "115 离线下载 100%")
        self.assertTrue(lines[0].startswith("《飙马野郎"))
        self.assertNotIn("115 离线下载 100%", lines[0])
        for line in lines:
            self.assertLessEqual(placeholder._display_width(line),
                                 placeholder._HLS_SUBTITLE_WIDTH, line)

    def test_srt_cue_and_webvtt_preserve_line_breaks(self):
        import hls_utils
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / "cue.srt"
            placeholder._hls_write_srt_cue(
                str(srt), "第一行标题\n第二行状态", 3.0)
            body = srt.read_text(encoding="utf-8")
        self.assertIn("第一行标题\n第二行状态", body)
        vtt = hls_utils.webvtt_segment("第一行\n第二行", 3.0, 0)
        self.assertIn("第一行\n第二行", vtt)

    def test_fmp4_soft_subtitle_preserves_line_breaks(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            init = os.path.join(tmp, "init.mp4")
            seg = os.path.join(tmp, "0.m4s")
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff):
                ok = placeholder._hls_make_fmp4(
                    placeholder._hls_placeholder_asset_path(),
                    "第一行标题\n第二行状态", init, seg,
                    cue_duration=3.0, limit_duration=3.0,
                    silent_audio=True, timeout=60)
            self.assertTrue(ok)
            data = Path(seg).read_bytes()
        self.assertIn("第一行标题\n第二行状态".encode("utf-8"), data)

    def test_completed_115_task_never_reports_zero_progress(self):
        for task in (
                {"progress_text": "115 离线下载 0%", "cloud_status": "2"},
                {"progress_text": "115 离线下载 0%", "progress": 100}):
            self.assertEqual(placeholder._task_progress(task),
                             "115 离线下载 100%")
            self.assertEqual(
                placeholder._hls_task_status_text(task, progress_step=1),
                "115 离线下载 100%")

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
