"""占位点播、视频事件与下载/点播 API 单测。"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_history as DH
import download_manager as DM
import placeholder
import video_events
import video_manager
import videolayout as VL

WORK = {
    "id": "abcdef123456", "title": "Test", "library": "动漫", "year": "2026",
    "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
    "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第一集"}]}],
}
MOVIE = {"id": "abc123456789", "title": "电影", "library": "电影", "year": "2024",
         "path": "电影/电影 (2024)", "seasons": []}


class FakeHandler:
    def __init__(self, command="GET", headers=None, path="/", body_size=0):
        self.command = command
        self.headers = headers or {}
        self.path = path
        self.wfile = io.BytesIO()
        self.responses = []
        self.sent_headers = []
        self.errors = []
        self.ended = False
        self._length = 0

    def send_response(self, code):
        self.responses.append(code)
        self._length = 0

    def send_header(self, key, value):
        self.sent_headers.append((key, str(value)))
        if key.lower() == "content-length":
            try:
                self._length = int(value)
            except (TypeError, ValueError):
                pass

    def end_headers(self):
        self.ended = True

    def send_error(self, code):
        self.errors.append(code)

    def header(self, key):
        for k, v in self.sent_headers:
            if k.lower() == key.lower():
                return v
        return None


class PlaceholderHelpersTest(unittest.TestCase):
    def setUp(self):
        placeholder._ACTIVE_CLIPS.clear()
        placeholder._WAIT_SUBTITLE_SESSIONS.clear()
        self.addCleanup(placeholder._ACTIVE_CLIPS.clear)
        self.addCleanup(placeholder._WAIT_SUBTITLE_SESSIONS.clear)

    def test_wait_spinner_uses_packaged_asset_without_ffmpeg(self):
        with patch.object(placeholder, "_find_ffmpeg",
                          side_effect=AssertionError("packaged spinner needs no ffmpeg")):
            path = placeholder.make_long_spinner_clip()
        self.assertEqual(os.path.basename(path), "placeholder-wait-spinner.mp4")
        self.assertGreater(os.path.getsize(path), 1000)

    def test_wait_spinner_generation_fallback_for_missing_or_damaged_asset(self):
        for asset_bytes in (None, b"not an mp4"):
            with self.subTest(asset=asset_bytes), tempfile.TemporaryDirectory() as tmp:
                app_dir = Path(tmp) / "app"
                assets = app_dir / "assets"
                assets.mkdir(parents=True)
                if asset_bytes is not None:
                    (assets / "placeholder-wait-spinner.mp4").write_bytes(asset_bytes)
                ff = app_dir / "ffmpeg"
                ff.write_bytes(b"fake ffmpeg")
                spinner_ts = app_dir / "spinner.ts"
                spinner_ts.write_bytes(b"ts")
                cache = app_dir / "cache"

                def fake_run(cmd, **_kwargs):
                    Path(cmd[-1]).write_bytes(b"generated mp4" * 200)

                with patch.object(placeholder, "__file__", str(app_dir / "placeholder.py")), \
                     patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
                     patch.object(placeholder, "_hls_placeholder_ts", return_value=str(spinner_ts)), \
                     patch.object(placeholder, "_long_clip_seconds", return_value=600), \
                     patch.object(placeholder.subprocess, "run", side_effect=fake_run) as run:
                    path = placeholder.make_long_spinner_clip(cache_dir=str(cache))
                self.assertTrue(path.endswith(".mp4"))
                self.assertTrue(os.path.isfile(path))
                run.assert_called_once()

    def test_make_url_and_parse_path_edge_cases(self):
        cfg = {"public_base": "http://example.test"}
        self.assertEqual(placeholder.make_url(cfg, "ABCDEF123456", 0, -3),
                         "http://example.test/v/placeholder/ABCDEF123456/S01E01")
        self.assertEqual(placeholder.parse_path(
            "http://x/v/placeholder/ABCDEF123456/S02E03"),
            {"work_id": "abcdef123456", "movie": False, "season": 2, "episode": 3})
        self.assertEqual(placeholder.parse_path(
            "/v/placeholder/abcdef123456/movie.mp4/?x=1"),
            {"work_id": "abcdef123456", "movie": True, "season": 1, "episode": 1})
        self.assertEqual(placeholder.parse_hls_path(
            "/v/placeholder/ABCDEF123456/S02E03/hls/ph/2.ts"),
            {"work_id": "abcdef123456", "movie": False, "season": 2, "episode": 3,
             "kind": "ph", "index": 2})
        self.assertIsNone(placeholder.parse_hls_path("/v/placeholder/abcdef123456/S01E01"))
        for bad in ("/v/placeholder/xyz/S01E01", "/v/placeholder/abcdef123456/S01",
                    "/v/placeholder/abcdef123456/S01E01.mkv", "/v/placeholder/",
                    "", None):
            self.assertIsNone(placeholder.parse_path(bad), bad)
        self.assertTrue(placeholder.is_placeholder_url(
            "http://x/v/placeholder/abcdef123456/S01E01.mp4/"))
        self.assertFalse(placeholder.is_placeholder_url(
            "http://x/v/placeholder/abcdef123456/S01E01.mkv"))
        self.assertFalse(placeholder.is_placeholder_url("http://x/v/115/a/b.mkv"))

    def test_episode_from_name_patterns(self):
        self.assertEqual(placeholder.episode_from_name("Show - S02E03.mkv"), 3)
        self.assertEqual(placeholder.episode_from_name("Show - S02E03.mkv", 2), 3)
        self.assertIsNone(placeholder.episode_from_name("Show - S02E03.mkv", 1))
        self.assertEqual(placeholder.episode_from_name("番名 第12集.mkv"), 12)
        self.assertEqual(placeholder.episode_from_name("番名 第 3 话.mp4"), 3)
        self.assertEqual(placeholder.episode_from_name("Show EP04.mkv"), 4)
        self.assertEqual(placeholder.episode_from_name("Show - E4 [1080p].mkv"), 4)
        self.assertEqual(placeholder.episode_from_name("Show - 05 [1080p].mkv"), 5)
        self.assertEqual(placeholder.episode_from_name("Show - 05.mkv"), 5)
        self.assertIsNone(placeholder.episode_from_name("Show [1080p].mkv"))
        self.assertIsNone(placeholder.episode_from_name(""))

    def test_status_for_not_found_and_real_url(self):
        with patch.object(placeholder.library, "catalog_entry", return_value=None), \
             patch.object(placeholder.library, "get", return_value=None):
            st = placeholder.status_for({}, "missing")
        self.assertFalse(st["ok"])
        self.assertEqual(st["error"], "找不到作品")
        cfg = {"meta_dir": "/tmp/meta", "tasks": [], "follow": []}
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            st = placeholder.status_for(cfg, WORK["id"], 1, 1)
        self.assertTrue(st["ok"])
        self.assertEqual(st["real_url"], "http://x/real")
        self.assertEqual(st["title"], "Test")

    def test_status_for_task_progress_variants(self):
        cfg = {"meta_dir": "/tmp/meta", "tasks": [], "follow": []}
        tasks = [
            ({"progress": 45, "cloud_destination": {"mount_id": "m"}}, "115 离线下载 45%"),
            ({"progress": 30, "quark_destination": {"mount_id": "m"}}, "夸克离线下载 30%"),
            ({"progress": 60, "downloader_id": "d" * 32}, "懒猫下载器下载 60%"),
            ({}, "等待开始下载（0%）"),
            ({"progress_text": "正在整理视频目录和文件名"}, "正在整理视频目录和文件名"),
        ]
        for task, needle in tasks:
            with self.subTest(needle=needle):
                cfg["tasks"] = [dict(task, work=WORK["id"], season=1, ep=1)]
                with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
                     patch.object(placeholder, "_find_real_url", return_value=""):
                    st = placeholder.status_for(cfg, WORK["id"], 1, 1)
                self.assertTrue(st["ok"])
                self.assertIn(needle, st["text"])
                self.assertIn("正在为你试看下载这一集", st["text"])
                self.assertFalse(st["followed"])

    def test_status_for_followed_error_started_and_movie_trial(self):
        cfg = {"meta_dir": "/tmp/meta", "tasks": [], "follow": [
            {"id": WORK["id"]}], "playback_errors": {}, "playback_trials": {}}
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            st = placeholder.status_for(cfg, WORK["id"], 1, 1)
            self.assertIn("正在准备下载第 1 季整季", st["text"])
            self.assertTrue(st["followed"])
            cfg["tasks"] = [{"work": WORK["id"], "season": 1, "ep": 2, "progress": 10,
                             "cloud_destination": {"mount_id": "m"}}]
            st = placeholder.status_for(cfg, WORK["id"], 1, 1)
            self.assertIn("本季下载任务 1 个", st["text"])
            cfg["tasks"] = [{"work": WORK["id"], "season": 1, "ep": 1, "progress": 10,
                             "cloud_destination": {"mount_id": "m"}}]
            st = placeholder.status_for(cfg, WORK["id"], 1, 1)
            self.assertIn("115 离线下载 10%", st["text"])
            self.assertIn("可在 Anifin 查看整季下载进度", st["text"])

        cfg2 = {"meta_dir": "/tmp/meta", "tasks": [], "follow": [],
                "playback_errors": {"abcdef123456:1:1": {"error": "没有片源"}},
                "playback_trials": {}}
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            st = placeholder.status_for(cfg2, WORK["id"], 1, 1)
        self.assertIn("试看下载未能开始：没有片源", st["text"])
        self.assertEqual(st["error"], "没有片源")

        cfg3 = {"meta_dir": "/tmp/meta", "tasks": [], "follow": [],
                "playback_errors": {}, "playback_trials": {"abcdef123456:1:1": 123}}
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            st = placeholder.status_for(cfg3, WORK["id"], 1, 1)
        self.assertIn("已提交单集试看下载，正在等待开始", st["text"])

        # 电影试看任务也必须显示任务进度，而不是被忽略。
        movie_cfg = {"meta_dir": "/tmp/meta", "follow": [],
                     "tasks": [{"work": MOVIE["id"], "season": 1, "ep": 1, "trial": True,
                                "progress": 22, "cloud_destination": {"mount_id": "m"}}]}
        with patch.object(placeholder.library, "catalog_entry", return_value=MOVIE), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            st = placeholder.status_for(movie_cfg, MOVIE["id"], 1, 1, movie=True)
        self.assertIn("115 离线下载 22%", st["text"])
        self.assertEqual(st["task"]["progress"], 22)

    def test_status_for_uses_fallback_task_when_season_differs(self):
        cfg = {"meta_dir": "/tmp/meta", "follow": [],
               "tasks": [{"work": WORK["id"], "season": 2, "ep": 1, "progress": 33,
                          "cloud_destination": {"mount_id": "m"}}]}
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            st = placeholder.status_for(cfg, WORK["id"], 1, 1)
        self.assertIn("115 离线下载 33%", st["text"])

    def test_queue_playback_followed_adds_season_and_triggers_engine(self):
        state = {"follow": [{"id": WORK["id"], "seasons": [1]}], "tasks": []}
        patched = []
        def load():
            return json.loads(json.dumps(state))
        def patch_cfg(d):
            patched.append(d)
            if "follow" in d:
                state["follow"] = d["follow"]
        with patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(video_events, "request_playback") as request, \
             patch.object(placeholder.C, "load", side_effect=load), \
             patch.object(placeholder.C, "patch", side_effect=patch_cfg), \
             patch.object(placeholder, "_trigger_engine") as trigger:
            r = placeholder._queue_playback(WORK, 2, 1, False)
        self.assertTrue(r["ok"])
        self.assertTrue(r["followed"])
        self.assertTrue(r["whole_season"])
        request.assert_called_once_with(WORK["id"], 2, 1)
        follow = patched[-1]["follow"][0]
        self.assertEqual(follow["seasons"], [1, 2])
        self.assertEqual(follow["season_baselines"], {"2": 0})
        trigger.assert_called_once()

    def test_queue_playback_trial_success_throttle_and_failure(self):
        state = {"tasks": [], "follow": [], "playback_trials": {},
                 "playback_errors": {}}
        patched = []
        def load():
            return json.loads(json.dumps(state))
        def patch_cfg(d):
            patched.append(d)
            state.update(d)
        with patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(video_events, "request_playback"), \
             patch.object(placeholder.C, "load", side_effect=load), \
             patch.object(placeholder.C, "patch", side_effect=patch_cfg), \
             patch.object(placeholder, "_trigger_engine") as trigger, \
             patch.object(video_events, "notify") as notify, \
             patch.object(placeholder, "_record_trial_failure") as record_fail, \
             patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          return_value={"ok": True, "task": {"ep": 1}}) as enq:
            r = placeholder._queue_playback(WORK, 1, 1, False)
            self.assertTrue(r["ok"])
            self.assertIn("abcdef123456:1:1", state["playback_trials"])
            trigger.assert_called_once()
            trigger.reset_mock()
            # 60 秒内重复触发被节流
            r2 = placeholder._queue_playback(WORK, 1, 1, False)
            self.assertTrue(r2["throttled"])
            trigger.assert_not_called()
            enq.assert_called_once()

            # 失败时写 playback_errors、移除 trial、记录失败历史并通知
            state["playback_trials"] = {}
            enq.return_value = {"ok": False, "error": "没有片源"}
            r3 = placeholder._queue_playback(WORK, 1, 1, False)
            self.assertFalse(r3["ok"])
            self.assertIn("abcdef123456:1:1", state["playback_errors"])
            self.assertNotIn("abcdef123456:1:1", state["playback_trials"])
            record_fail.assert_called_once()
            notify.assert_called_once()

    def test_queue_playback_exception_records_failure(self):
        state = {"tasks": [], "follow": [], "playback_trials": {},
                 "playback_errors": {}}
        def load():
            return json.loads(json.dumps(state))
        def patch_cfg(d):
            state.update(d)
        with patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(video_events, "request_playback"), \
             patch.object(placeholder.C, "load", side_effect=load), \
             patch.object(placeholder.C, "patch", side_effect=patch_cfg), \
             patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          side_effect=RuntimeError("boom")), \
             patch.object(placeholder, "_record_trial_failure") as record_fail, \
             patch.object(video_events, "notify") as notify:
            r = placeholder._queue_playback(WORK, 1, 1, False)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "boom")
        self.assertIn("abcdef123456:1:1", state["playback_errors"])
        self.assertNotIn("abcdef123456:1:1", state["playback_trials"])
        record_fail.assert_called_once()
        notify.assert_called_once()

    def test_record_trial_failure_dedupes_within_ttl(self):
        state = {"history": []}
        def load():
            return json.loads(json.dumps(state))
        def patch_cfg(d):
            state.update(d)
        with patch.object(placeholder.C, "load", side_effect=load), \
             patch.object(placeholder.C, "patch", side_effect=patch_cfg), \
             patch.object(placeholder.time, "time", return_value=1000):
            placeholder._record_trial_failure("w", 1, 1, "boom", "Title")
            placeholder._record_trial_failure("w", 1, 1, "boom", "Title")
        self.assertEqual(len(state["history"]), 1)
        with patch.object(placeholder.C, "load", side_effect=load), \
             patch.object(placeholder.C, "patch", side_effect=patch_cfg), \
             patch.object(placeholder.time, "time", return_value=1700):
            placeholder._record_trial_failure("w", 1, 1, "boom", "Title")
        self.assertEqual(len(state["history"]), 2)

    def test_on_placeholder_playback_and_on_playback(self):
        self.assertFalse(placeholder.on_placeholder_playback("bad")["ok"])
        with patch.object(placeholder.library, "catalog_entry", return_value=None):
            self.assertFalse(placeholder.on_placeholder_playback(
                "/v/placeholder/abcdef123456/S01E01")["ok"])
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_queue_playback",
                          return_value={"ok": True}) as queue:
            placeholder.on_placeholder_playback("/v/placeholder/abcdef123456/S02E03")
        queue.assert_called_once_with(WORK, 2, 3, False)

        cfg = {"jellyfin": {"url": "http://jf", "api_key": "key"}}
        with patch.object(placeholder.C, "load", return_value={}):
            self.assertFalse(placeholder.on_playback("i1")["ok"])
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("jelly.item_with_path",
                          return_value={"Path": "/other/path.mkv"}) as item:
            self.assertEqual(placeholder.on_playback("i1"), {"ok": True, "ignored": True})
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("jelly.item_with_path",
                          return_value={"Path": "/media/anif/meta-view/" + WORK["path"]
                                                + "/Season 01/Test - S02E03.strm",
                                        "ParentIndexNumber": 2, "IndexNumber": 3}), \
             patch.object(placeholder, "_work_by_rel", return_value=WORK), \
             patch.object(placeholder, "_queue_playback",
                          return_value={"ok": True}) as queue:
            placeholder.on_playback("i1")
        queue.assert_called_once_with(WORK, 2, 3, False)

        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("jelly.item_with_path",
                          return_value={"Path": "/media/anif/meta-view/" + WORK["path"]
                                                + "/Season 01/Test - S02E03.strm",
                                        "ParentIndexNumber": 0, "IndexNumber": 0}), \
             patch.object(placeholder, "_work_by_rel", return_value=WORK), \
             patch.object(placeholder, "_queue_playback",
                          return_value={"ok": True}) as queue:
            placeholder.on_playback("i1")
        queue.assert_called_once_with(WORK, 2, 3, False)

        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("jelly.item_with_path",
                          return_value={"Path": "/media/anif/meta-view/" + MOVIE["path"]
                                                + "/电影.strm"}), \
             patch.object(placeholder, "_work_by_rel", return_value=MOVIE), \
             patch.object(placeholder, "_queue_playback",
                          return_value={"ok": True}) as queue:
            placeholder.on_playback("i1")
        queue.assert_called_once_with(MOVIE, 1, 1, True)

    def test_wrap_long_clip_seconds_and_clip_cache(self):
        self.assertEqual(placeholder._wrap("1234567890", 4), "1234\n5678\n90")
        self.assertEqual(placeholder._wrap("a\n\nb", 10), "a\nb")
        self.assertEqual(len(placeholder._wrap("\n".join(str(i) for i in range(20)), 5).splitlines()), 8)
        with patch.dict(os.environ, {"ANIFIN_PLACEHOLDER_SECONDS": "10"}):
            self.assertEqual(placeholder._long_clip_seconds(), 600)
        with patch.dict(os.environ, {"ANIFIN_PLACEHOLDER_SECONDS": "999999"}):
            self.assertEqual(placeholder._long_clip_seconds(), 86400)
        with patch.dict(os.environ, {"ANIFIN_PLACEHOLDER_SECONDS": "bad"}):
            self.assertEqual(placeholder._long_clip_seconds(), 4 * 3600)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(placeholder, "_find_ffmpeg", return_value=""):
                self.assertEqual(placeholder.make_clip("no ffmpeg", cache_dir=tmp), "")
            text = placeholder._wrap("cached")
            key = placeholder.hashlib.sha1(text.encode("utf-8")).hexdigest()
            cached = Path(tmp) / (key + ".mp4")
            cached.write_bytes(b"x" * 2000)
            with patch.object(placeholder, "_find_ffmpeg", return_value=""):
                self.assertEqual(placeholder.make_clip("cached", cache_dir=tmp), str(cached))
            long_key = placeholder.hashlib.sha1(
                (text + "\n" + str(placeholder._long_clip_seconds())).encode("utf-8")).hexdigest()
            long_out = Path(tmp) / ("long-" + long_key + "-%d.mp4" % placeholder._long_clip_seconds())
            long_out.write_bytes(b"x" * 2000)
            with patch.object(placeholder, "_find_ffmpeg", return_value=""):
                self.assertEqual(placeholder.make_long_clip("cached", cache_dir=tmp), str(long_out))

    def test_clip_text_preserves_progress_percentage(self):
        self.assertEqual(placeholder._stable_clip_text("115 离线下载 45%"), "115 离线下载 45%")
        self.assertEqual(placeholder._stable_clip_text("夸克离线下载 30%"), "夸克离线下载 30%")
        self.assertEqual(placeholder._stable_clip_text("懒猫下载器下载 60%"), "懒猫下载器下载 60%")
        self.assertEqual(placeholder._stable_clip_text("等待开始下载（0%）"), "等待开始下载（0%）")
        self.assertEqual(placeholder._stable_clip_text("第1集 115 离线下载 45%"),
                         "第1集 115 离线下载 45%")
        self.assertEqual(placeholder._stable_clip_text("《100% 恋爱》第 1 集"),
                         "《100% 恋爱》第 1 集")
        with tempfile.TemporaryDirectory() as tmp:
            text = placeholder._wrap(placeholder._stable_clip_text("115 离线下载 45%"))
            seconds = placeholder._long_clip_seconds()
            key = placeholder.hashlib.sha1((text + "\n" + str(seconds)).encode("utf-8")).hexdigest()
            cached = Path(tmp) / ("long-" + key + "-%d.mp4" % seconds)
            cached.write_bytes(b"x" * 2000)
            with patch.object(placeholder, "_find_ffmpeg", return_value=""):
                self.assertEqual(placeholder.make_long_clip("115 离线下载 45%", cache_dir=tmp),
                                 str(cached))

    def test_hls_status_subtitle_tracks_live_percent_and_default_mode(self):
        self.assertEqual(placeholder.C.DEFAULTS["vod_mode"], "hls")
        self.assertTrue(placeholder.C.DEFAULTS["placeholder_hls_subtitles"])
        self.assertEqual(placeholder.C.DEFAULTS["placeholder_video_width"], 640)
        session = {"started": time.time(), "base_path": "/v/placeholder/abcdef123456/S01E01",
                   "ph_text": "115 离线下载 42%", "subtitle_title": "《葬送的芙莉莲》第 1 集「初始」",
                   "real_done": False, "fallback": False}
        first = placeholder._hls_subtitle_vtt(session, 0)
        session["ph_text"] = "115 离线下载 53%"
        second = placeholder._hls_subtitle_vtt(session, 1)
        self.assertIn("42%", first)
        self.assertIn("《葬送的芙莉莲》第 1 集「初始」  115 离线下载 42%", first)
        self.assertIn("53%", second)
        self.assertNotIn("进行中", second)

    def test_wait_subtitle_is_generated_again_with_live_status(self):
        item_id = "a" * 32
        placeholder._register_wait_subtitle(item_id, "user1",
                                            placeholder.parse_path(
                                                "/v/placeholder/abcdef123456/S01E01"), WORK)
        cfg = {"vod_mode": "wait", "meta_dir": "/tmp/meta"}
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for", side_effect=[
                 {"task": {"progress_text": "115 离线下载 42%"}},
                 {"task": {"progress_text": "115 离线下载 53%"}}]):
            first = placeholder.wait_subtitle_for_item(item_id, "user1", "vtt")
            second = placeholder.wait_subtitle_for_item(item_id, "user1", "vtt")
        self.assertIn("《Test》第 1 集「第一集」  115 离线下载 42%", first["body"])
        self.assertIn("《Test》第 1 集「第一集」  115 离线下载 53%", second["body"])
        self.assertEqual(first["content_type"], "text/vtt; charset=utf-8")

    def test_wait_subtitle_stops_intercepting_once_real_video_exists(self):
        item_id = "b" * 32
        placeholder._register_wait_subtitle(item_id, "user1",
                                            placeholder.parse_path(
                                                "/v/placeholder/abcdef123456/S01E01"), WORK)
        with patch.object(placeholder.C, "load", return_value={"vod_mode": "wait"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value="http://jf/real.mp4"):
            self.assertIsNone(placeholder.wait_subtitle_for_item(item_id, "user1", "vtt"))
        self.assertNotIn(placeholder._wait_subtitle_key(item_id),
                         placeholder._WAIT_SUBTITLE_SESSIONS)

    def test_wait_subtitle_auth_normalizes_user_and_rejects_missing(self):
        item_id = "c" * 32
        parsed = placeholder.parse_path("/v/placeholder/abcdef123456/S01E01")
        self.assertFalse(placeholder._register_wait_subtitle("", "user1", parsed, WORK))
        self.assertFalse(placeholder._register_wait_subtitle("d" * 32, "", parsed, WORK))
        self.assertTrue(placeholder._register_wait_subtitle(
            item_id, "User-AbC", parsed, WORK))
        cfg = {"vod_mode": "wait", "meta_dir": "/tmp/meta"}
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for",
                          return_value={"task": {"progress_text": "115 离线下载 42%"}}):
            self.assertIsNotNone(placeholder.wait_subtitle_for_item(
                item_id, "userabc", "vtt"))
            self.assertIsNotNone(placeholder.wait_subtitle_for_item(
                item_id, "USER-ABC", "vtt"))
            self.assertIsNone(placeholder.wait_subtitle_for_item(item_id, "", "vtt"))
            self.assertIsNone(placeholder.wait_subtitle_for_item(
                item_id, "other-user", "vtt"))
        self.assertIn(placeholder._wait_subtitle_key(item_id),
                      placeholder._WAIT_SUBTITLE_SESSIONS)

    def test_wait_subtitle_refresh_does_not_extend_session_lifetime(self):
        item_id = "e" * 32
        parsed = placeholder.parse_path("/v/placeholder/abcdef123456/S01E01")
        placeholder._register_wait_subtitle(item_id, "user1", parsed, WORK)
        key = placeholder._wait_subtitle_key(item_id)
        session = placeholder._WAIT_SUBTITLE_SESSIONS[key]
        session["last_seen"] = time.time() - placeholder._HLS_TTL - 1
        with patch.object(placeholder.C, "load",
                          return_value={"vod_mode": "wait", "meta_dir": "/tmp/meta"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for",
                          return_value={"task": {"progress_text": "115 离线下载 42%"}}):
            self.assertIsNone(placeholder.wait_subtitle_for_item(item_id, "user1", "vtt"))
        self.assertNotIn(key, placeholder._WAIT_SUBTITLE_SESSIONS)

        placeholder._register_wait_subtitle(item_id, "user1", parsed, WORK)
        session = placeholder._WAIT_SUBTITLE_SESSIONS[key]
        last_seen = session["last_seen"]
        with patch.object(placeholder.C, "load",
                          return_value={"vod_mode": "wait", "meta_dir": "/tmp/meta"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for",
                          return_value={"task": {"progress_text": "115 离线下载 42%"}}):
            self.assertIsNotNone(placeholder.wait_subtitle_for_item(
                item_id, "user1", "vtt"))
        self.assertEqual(placeholder._WAIT_SUBTITLE_SESSIONS[key]["last_seen"], last_seen)

        placeholder._WAIT_SUBTITLE_SESSIONS[key]["started"] = (
            time.time() - placeholder._WAIT_SUBTITLE_MAX_SECONDS - 1)
        with patch.object(placeholder.C, "load",
                          return_value={"vod_mode": "wait", "meta_dir": "/tmp/meta"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for",
                          return_value={"task": {"progress_text": "115 离线下载 42%"}}):
            self.assertIsNone(placeholder.wait_subtitle_for_item(item_id, "user1", "vtt"))

    def test_wait_subtitle_transient_errors_return_retry(self):
        item_id = "f" * 32
        placeholder._register_wait_subtitle(
            item_id, "user1",
            placeholder.parse_path("/v/placeholder/abcdef123456/S01E01"), WORK)
        with patch.object(placeholder.C, "load", side_effect=RuntimeError("boom")):
            retry = placeholder.wait_subtitle_for_item(item_id, "user1", "vtt")
            self.assertTrue(retry["retry"])
            self.assertTrue(retry["session_token"])
        with patch.object(placeholder.C, "load",
                          return_value={"vod_mode": "wait", "meta_dir": "/tmp/meta"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=None), \
             patch.object(placeholder.library, "get", return_value=None):
            retry = placeholder.wait_subtitle_for_item(item_id, "user1", "vtt")
            self.assertTrue(retry["retry"])
        self.assertIn(placeholder._wait_subtitle_key(item_id),
                      placeholder._WAIT_SUBTITLE_SESSIONS)

    def test_static_hls_spinner_uses_black_background(self):
        ff = "/tmp/anifin-pr6-audit/ffmpeg"
        if not (os.path.isfile(ff) and os.access(ff, os.X_OK)):
            self.skipTest("audit ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            commands = []
            def fake_run(cmd, **_kwargs):
                commands.append(cmd)
                Path(cmd[-1]).write_bytes(b"x" * 2048)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp), \
                 patch.object(placeholder.subprocess, "run", side_effect=fake_run):
                path = placeholder._hls_placeholder_ts("", static=True, cfg={})
            self.assertTrue(path)
            cmd = commands[0]
            input_spec = cmd[cmd.index("-i") + 1]
            spinner_filter = cmd[cmd.index("-vf") + 1]
            self.assertEqual(input_spec, "color=c=0x000000:s=640x360:r=24:d=1")
            self.assertIn("0x38bdf8", spinner_filter)
            self.assertIn("iw/2", spinner_filter)
            self.assertNotIn("drawtext", spinner_filter)

    def test_hls_real_mp4_12s_integration(self):
        ff = "/tmp/anifin-pr6-audit/ffmpeg"
        source = "/tmp/anifin-pr6-audit/input-12s.mp4"
        if not (os.path.isfile(ff) and os.access(ff, os.X_OK) and os.path.isfile(source)):
            self.skipTest("12s H.264/AAC audit fixture unavailable")
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
             patch.object(placeholder, "_hls_source_url", return_value=source), \
             patch.object(placeholder, "_hls_probe_source", return_value={"ok": True}), \
             patch.object(placeholder, "_cache_dir", return_value=tmp):
            session = {"real_status": "idle", "base_path": "/v/placeholder/abcdef123456/S01E01",
                       "started": time.time(), "ph_count": 2, "ph_text": "115 离线下载 42%",
                       "subtitle_title": "《Test》第 1 集「第一集」",
                       "ph_ready_text": "", "real_started": False, "fallback": False,
                       "real_done": False, "real_segments": [], "real_dir": "", "proc": None,
                       "real_target_duration": 1, "subtitles": True}
            placeholder._hls_real_worker(session, {}, source, "integration")
            video = placeholder._hls_video_manifest(session)
            subs = placeholder._hls_subtitle_manifest(session)
            self.assertEqual(session["real_status"], "done")
            self.assertIn("/hls/real/0.ts", video)
            self.assertIn("#EXT-X-ENDLIST", video)
            self.assertIn("#EXTINF:1.000,", subs)
            spinner = placeholder._hls_placeholder_ts("must not be rendered", static=True,
                                                       cfg={"placeholder_video_width": 640,
                                                            "placeholder_video_height": 360})
            spinner_again = placeholder._hls_placeholder_ts("another title must not be rendered",
                                                             static=True,
                                                             cfg={"placeholder_video_width": 640,
                                                                  "placeholder_video_height": 360})
            self.assertEqual(spinner_again, spinner)
            frames = subprocess.run(
                [ff, "-hide_banner", "-loglevel", "error", "-i", spinner,
                 "-map", "0:v:0", "-f", "framemd5", "-"],
                capture_output=True, text=True, check=True).stdout
            hashes = {line.rsplit(",", 1)[-1].strip() for line in frames.splitlines()
                      if line.startswith("0,")}
            self.assertGreater(len(hashes), 4)
            rgb = subprocess.run(
                [ff, "-hide_banner", "-loglevel", "error", "-i", spinner,
                 "-map", "0:v:0", "-frames:v", "1", "-f", "rawvideo",
                 "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
            self.assertLessEqual(max(rgb[:3]), 2)  # top-left pixel remains pure black
            cyan = [(i // 3 % 640, i // 3 // 640) for i in range(0, len(rgb), 3)
                    if rgb[i + 2] > 130 and rgb[i + 1] > 120 and rgb[i] < 100]
            self.assertGreater(len(cyan), 100)
            self.assertTrue(all(220 <= x <= 420 and 80 <= y <= 280 for x, y in cyan))
            session["ph_text"] = "115 离线下载 53%"
            cue = placeholder._hls_subtitle_vtt(session, 0)
            self.assertIn("《Test》第 1 集「第一集」  115 离线下载 53%", cue)

    def test_long_clip_generation_and_cache_hit_with_ffmpeg(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff) or not os.access(ff, os.X_OK):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            first = placeholder.make_long_clip(
                "《Test》第 1 集\n115 离线下载 45%\n正在为你试看下载这一集", cache_dir=tmp)
            self.assertTrue(first and os.path.isfile(first))
            self.assertGreater(os.path.getsize(first), 1000)
            info = subprocess.run([ff, "-i", first], capture_output=True, text=True).stderr
            self.assertIn("Duration: 04:00:00.00", info)
            mtime = os.path.getmtime(first)
            again = placeholder.make_long_clip(
                "《Test》第 1 集\n115 离线下载 45%\n正在为你试看下载这一集", cache_dir=tmp)
            self.assertEqual(again, first)
            self.assertEqual(os.path.getmtime(first), mtime)
            changed = placeholder.make_long_clip(
                "《Test》第 1 集\n115 离线下载 90%\n正在为你试看下载这一集", cache_dir=tmp)
            self.assertNotEqual(changed, first)
            other = placeholder.make_long_clip("《Test》第 1 集\n尚未下载", cache_dir=tmp)
            self.assertNotEqual(other, first)


class PlaceholderServeTest(unittest.TestCase):
    def setUp(self):
        placeholder._ACTIVE_CLIPS.clear()
        self.addCleanup(placeholder._ACTIVE_CLIPS.clear)
        placeholder._WAIT_SUBTITLE_SESSIONS.clear()
        self.addCleanup(placeholder._WAIT_SUBTITLE_SESSIONS.clear)
        placeholder._HLS_SESSIONS.clear()
        self.addCleanup(placeholder._HLS_SESSIONS.clear)
        self._cached_ts = patch.object(placeholder, "_hls_cached_placeholder_ts", return_value="")
        self._cached_ts.start()
        self.addCleanup(self._cached_ts.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_serve_invalid_path_status_error_uses_prompt_and_real_redirect(self):
        h = FakeHandler()
        placeholder.serve(h, "/bad/path")
        self.assertEqual(h.errors, [404])
        clip = Path(placeholder.__file__).parent / "assets" / "placeholder-fallback.mp4"
        h2 = FakeHandler(command="GET")
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for", side_effect=RuntimeError("boom")), \
             patch.object(placeholder.library, "catalog_entry", return_value=None), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_prompt_clip", return_value=str(clip)):
            placeholder.serve(h2, "/v/placeholder/abcdef123456/S01E01")
        self.assertEqual(h2.responses, [200])
        self.assertEqual(h2.header("Content-Type"), "video/mp4")
        self.assertGreater(len(h2.wfile.getvalue()), 0)
        self.assertEqual(h2.wfile.getvalue()[4:8], b"ftyp")
        h3 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "real_url": "http://x/real"}):
            placeholder.serve(h3, "/v/placeholder/abcdef123456/S01E01",
                              redirect_url=lambda u: "signed:" + u)
        self.assertEqual(h3.responses, [302])
        self.assertEqual(h3.header("Location"), "signed:http://x/real")

    def test_prompt_generation_exception_falls_back_to_short_clip(self):
        clip = self.root / "short.mp4"
        clip.write_bytes(b"short-prompt-video")
        with patch.object(placeholder, "make_long_clip", side_effect=RuntimeError("ffmpeg timeout")), \
             patch.object(placeholder, "make_clip", return_value=str(clip)):
            self.assertEqual(placeholder._prompt_clip("fallback"), str(clip))

    def test_prompt_generation_uses_cached_mp4_as_last_resort(self):
        clip = self.root / "cached.mp4"
        clip.write_bytes(b"cached-prompt-video")
        with patch.object(placeholder, "make_long_clip", side_effect=RuntimeError("long failed")), \
             patch.object(placeholder, "make_clip", side_effect=RuntimeError("short failed")), \
             patch.object(placeholder, "_cache_dir", return_value=str(self.root)):
            self.assertEqual(placeholder._prompt_clip("fallback"), str(clip))

    def test_prompt_generation_uses_bundled_mp4_when_cache_is_empty(self):
        with tempfile.TemporaryDirectory() as empty_cache, \
             patch.object(placeholder, "make_long_clip", side_effect=RuntimeError("long failed")), \
             patch.object(placeholder, "make_clip", side_effect=RuntimeError("short failed")), \
             patch.object(placeholder, "_cache_dir", return_value=empty_cache):
            clip = placeholder._prompt_clip("fallback")
        self.assertTrue(clip.endswith("placeholder-fallback.mp4"), clip)
        with open(clip, "rb") as fh:
            self.assertEqual(fh.read(8)[4:8], b"ftyp")

    def test_bounded_status_work_returns_before_deadline(self):
        started = time.monotonic()
        result = placeholder._bounded_call(
            started + 0.03, lambda: (time.sleep(0.2), "late")[1], "fallback")
        self.assertEqual(result, "fallback")
        self.assertLess(time.monotonic() - started, 0.15)

    def test_prompt_file_read_error_retries_bundled_mp4(self):
        clip = self.root / "ephemeral.mp4"
        clip.write_bytes(b"dynamic-prompt")
        handler = FakeHandler()
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "error": "failed", "text": "failed"}), \
             patch.object(placeholder, "_prompt_clip", return_value=str(clip)), \
             patch.object(placeholder, "_serve_file", side_effect=[OSError("gone"), None]) as serve:
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
        self.assertEqual(serve.call_count, 2)
        self.assertEqual(serve.call_args_list[1].args[1],
                         str(Path(placeholder.__file__).parent / "assets" / "placeholder-fallback.mp4"))

    def test_prompt_file_read_error_falls_back_before_headers(self):
        clip = self.root / "unreadable.mp4"
        clip.write_bytes(b"dynamic-prompt")
        handler = FakeHandler()
        real_open = open
        failed = [False]
        def fail_dynamic_once(path, *args, **kwargs):
            if str(path) == str(clip) and not failed[0]:
                failed[0] = True
                raise OSError("removed during response")
            return real_open(path, *args, **kwargs)
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": False, "error": "failed", "text": "failed"}), \
             patch.object(placeholder, "_prompt_clip", return_value=str(clip)), \
             patch("video_events.request_playback"), \
             patch("builtins.open", side_effect=fail_dynamic_once):
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
        fallback = Path(placeholder.__file__).parent / "assets" / "placeholder-fallback.mp4"
        self.assertEqual(handler.responses, [200])
        self.assertEqual(int(handler.header("Content-Length")), fallback.stat().st_size)
        self.assertEqual(len(handler.wfile.getvalue()), fallback.stat().st_size)

    def test_stream_write_error_after_headers_does_not_send_second_response(self):
        clip = self.root / "write-failure.mp4"
        clip.write_bytes(b"prompt-video")
        handler = FakeHandler()
        class BrokenWriter:
            def write(self, data):
                raise OSError("socket write failed")
        handler.wfile = BrokenWriter()
        placeholder._serve_file(handler, str(clip))
        self.assertEqual(handler.responses, [200])
        self.assertEqual(handler.header("Content-Length"), str(clip.stat().st_size))

    def test_failed_or_exhausted_source_still_returns_prompt(self):
        clip = Path(placeholder.__file__).parent / "assets" / "placeholder-fallback.mp4"
        for failure in ("首选片源下载失败", "没有可用片源，候选已耗尽"):
            with self.subTest(failure=failure):
                handler = FakeHandler()
                with patch.object(placeholder.C, "load", return_value={}), \
                     patch.object(placeholder, "status_for",
                                  return_value={"ok": False, "error": failure, "text": failure}), \
                     patch.object(placeholder.library, "catalog_entry", return_value=None), \
                     patch("video_events.request_playback"), \
                     patch.object(placeholder, "_prompt_clip", return_value=str(clip)):
                    placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
                self.assertEqual(handler.responses, [200])
                self.assertEqual(handler.header("Content-Type"), "video/mp4")
                self.assertGreater(len(handler.wfile.getvalue()), 0)
                self.assertEqual(handler.wfile.getvalue()[4:8], b"ftyp")
                self.assertNotIn(502, handler.responses)

    def test_late_status_refresh_does_not_make_current_response_empty(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        handler = FakeHandler()
        clock_calls = [0]
        def boundary_clock():
            clock_calls[0] += 1
            if clock_calls[0] == 1:
                return 0.0  # request entry
            if clock_calls[0] == 2:
                return 9.99  # initial status lookup starts with only 10ms left
            return 10.0
        def late_status(*args):
            started.set()
            release.wait(2)
            finished.set()
            return {"ok": True, "real_url": "http://late/real"}
        try:
            with patch.object(placeholder.C, "load", return_value={}), \
                 patch.object(placeholder, "status_for", side_effect=late_status), \
                 patch.object(placeholder, "parse_path",
                              return_value={"work_id": WORK["id"], "season": 1,
                                            "episode": 1, "movie": False}), \
                 patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
                 patch("video_events.request_playback"), \
                 patch("timing.seconds", return_value=10), \
                 patch.object(placeholder.time, "monotonic", side_effect=boundary_clock):
                placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
                self.assertTrue(started.wait(1))
                self.assertEqual(handler.responses, [200])
                self.assertEqual(handler.header("Content-Type"), "video/mp4")
                self.assertGreater(len(handler.wfile.getvalue()), 0)
                self.assertEqual(handler.wfile.getvalue()[4:8], b"ftyp")
        finally:
            release.set()
        self.assertTrue(finished.wait(1))

    def test_concurrent_playback_clicks_enqueue_once(self):
        cfg_state = {"playback_trials": {}, "follow": []}
        state_lock = threading.Lock()
        calls = []
        start_barrier = threading.Barrier(6)
        stale_snapshots_ready = threading.Barrier(5)
        per_thread = threading.local()
        def load_cfg():
            count = getattr(per_thread, "loads", 0) + 1
            per_thread.loads = count
            with state_lock:
                snapshot = dict(cfg_state)
            if count <= 2:
                if count == 2:
                    stale_snapshots_ready.wait()
                return snapshot
            return snapshot
        def patch_cfg(values):
            with state_lock:
                cfg_state.update(values)
        def enqueue(*args):
            calls.append(args)
            return {"ok": True}
        def click():
            start_barrier.wait()
            placeholder._queue_playback(WORK, 1, 1, False)
        with patch.object(placeholder.C, "load", side_effect=load_cfg), \
             patch.object(placeholder.C, "patch", side_effect=patch_cfg), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch("video_events.request_playback"), \
             patch("video_manager.VideoManager.enqueue_trial_episode", side_effect=enqueue), \
             patch.object(placeholder, "_trigger_engine"):
            threads = [threading.Thread(target=click) for _ in range(5)]
            for thread in threads:
                thread.start()
            start_barrier.wait()
            for thread in threads:
                thread.join(2)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(calls), 1)

    def test_ten_second_wait_boundary_still_serves_prompt(self):
        handler = FakeHandler()
        clock = [0.0]
        waited = []
        def expire_at_deadline(version, remaining):
            waited.append(remaining)
            clock[0] = 10.0
            return version
        def timing_seconds(key, _cfg=None):
            # The request budget, rather than the wait window, ends this case.
            return 10 if key == "placeholder_request_seconds" else 30
        fallback = Path(placeholder.__file__).parent / "assets" / "placeholder-fallback.mp4"
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting", "task": {"progress": 1}}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch("video_events.request_playback"), \
             patch("video_events.version", return_value=0), \
             patch("video_events.wait", side_effect=expire_at_deadline), \
             patch("timing.seconds", side_effect=timing_seconds), \
             patch.object(placeholder.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(placeholder, "_prompt_clip") as prompt_clip:
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
        self.assertEqual(waited, [10.0])
        prompt_clip.assert_not_called()
        self.assertEqual(handler.responses, [200])
        self.assertEqual(handler.header("Content-Type"), "video/mp4")
        self.assertEqual(handler.header("Content-Length"), str(fallback.stat().st_size))
        self.assertEqual(handler.wfile.getvalue(), fallback.read_bytes())

    def test_wait_timeout_with_remaining_request_budget_serves_dynamic_clip(self):
        handler = FakeHandler()
        clock = [0.0]
        waited = []
        dynamic = self.root / "dynamic.mp4"
        dynamic.write_bytes(b"dynamic-prompt")
        def expire_at_wait_deadline(version, remaining):
            waited.append(remaining)
            clock[0] = 10.0
            return version
        def timing_seconds(key, _cfg=None):
            return {"placeholder_request_seconds": 10.5,
                    "placeholder_wait_seconds": 10}.get(key, 10)
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "115 离线下载 45%",
                                        "task": {"progress": 45}}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch("video_events.request_playback"), \
             patch("video_events.version", return_value=0), \
             patch("video_events.wait", side_effect=expire_at_wait_deadline), \
             patch("timing.seconds", side_effect=timing_seconds), \
             patch.object(placeholder.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(placeholder, "_prompt_clip", return_value=str(dynamic)) as prompt_clip, \
             patch.object(placeholder, "_serve_file") as serve_file:
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
        self.assertEqual(waited, [10.0])
        prompt_clip.assert_called_once_with("115 离线下载 45%")
        serve_file.assert_called_once()
        self.assertEqual(serve_file.call_args.args[1], str(dynamic))

    def test_serve_ignores_non_string_range_header(self):
        """Regression for ccaeae7 (v2.1.26): non-string/mocked Range header must not crash serve()."""
        key = "abcdef123456:1:1"
        cfg_state = {"playback_errors": {key: {"error": "stale", "at": 1}}}
        handler = Mock(command="GET")
        handler.headers = Mock()
        handler.headers.get.return_value = Mock()  # non-str Range header

        def apply_patch(values):
            cfg_state.update(values)
            return values

        with patch.object(placeholder.C, "load", side_effect=lambda: dict(cfg_state)), \
             patch.object(placeholder.C, "patch", side_effect=apply_patch), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "real_url": "http://x/real"}):
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
        handler.send_response.assert_called_once_with(302)
        handler.send_header.assert_any_call("Location", "http://x/real")
        self.assertNotIn(key, cfg_state.get("playback_errors") or {})

    def test_serve_no_real_triggers_queue_and_serves_clip(self):
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"x" * 100)
        h = FakeHandler()
        queued = threading.Event()
        seen = []
        def queue(*args):
            seen.append(args)
            queued.set()
            return {"ok": True}
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting", "task": None,
                                        "followed": False}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_queue_playback", side_effect=queue), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: {
                 "placeholder_request_seconds": 10,
                 "placeholder_wait_seconds": 0,
             }.get(key, 10)), \
             patch("video_events.request_playback") as request, \
             patch.object(placeholder, "make_long_clip", return_value=str(clip)), \
             patch.object(placeholder, "_serve_file") as serve_file:
            placeholder.serve(h, "/v/placeholder/abcdef123456/S01E01")
        self.assertTrue(queued.wait(2))
        self.assertEqual(seen[0][:3], (WORK, 1, 1))
        request.assert_called_once_with(WORK["id"], 1, 1)
        serve_file.assert_called_once()
        self.assertEqual(serve_file.call_args.args[1], str(clip))
        self.assertIn("/v/placeholder/abcdef123456/S01E01", placeholder._ACTIVE_CLIPS)

    def test_serve_wait_loop_redirects_when_real_appears(self):
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting",
                                        "task": {"progress": 1}, "followed": False}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url",
                          side_effect=["", "http://x/real"]), \
             patch("video_events.request_playback"), \
             patch("video_events.version", return_value=0), \
             patch("video_events.wait", return_value=1), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: 10):
            placeholder.serve(h, "/v/placeholder/abcdef123456/S01E01")
        self.assertEqual(h.responses, [302])
        self.assertEqual(h.header("Location"), "http://x/real")

    def test_serve_wait_loop_clears_stale_error_and_waits_full_timeout(self):
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"x" * 100)
        h = FakeHandler()
        key = "abcdef123456:1:1"
        cfg_state = {"playback_errors": {key: {"error": "old error", "at": 1}},
                     "playback_trials": {key: 1}}
        def apply_patch(values):
            cfg_state.update(values)
            return values
        waits = []
        start = time.monotonic()
        with patch.object(placeholder.C, "load", side_effect=lambda: dict(cfg_state)), \
             patch.object(placeholder.C, "patch", side_effect=apply_patch), \
             patch.object(placeholder, "status_for",
                          side_effect=lambda cfg, *args: {
                              "ok": True,
                              "text": "old error" if key in (cfg.get("playback_errors") or {}) else "waiting",
                              "error": "old error" if key in (cfg.get("playback_errors") or {}) else None,
                              "task": {"progress": 1}, "followed": False}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch("video_events.version", return_value=0), \
             patch("video_events.wait", side_effect=lambda ver, rem: waits.append(rem) or min(0.05, rem)), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: {
                 "placeholder_request_seconds": 10,
                 "placeholder_wait_seconds": 0.15,
             }.get(key, 10)), \
             patch.object(placeholder, "make_long_clip", return_value=str(clip)), \
             patch.object(placeholder, "_serve_file") as serve_file:
            placeholder.serve(h, "/v/placeholder/abcdef123456/S01E01")
        self.assertGreaterEqual(time.monotonic() - start, 0.12)
        self.assertGreaterEqual(len(waits), 2)
        self.assertNotIn(key, cfg_state.get("playback_errors") or {})
        serve_file.assert_called_once()

    def test_serve_wait_loop_stops_on_new_playback_error_and_serves_clip(self):
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"x" * 100)
        h = FakeHandler()
        key = "abcdef123456:1:1"
        cfg_now = {"playback_errors": {}}
        def wait_and_fail(ver, remaining):
            cfg_now["playback_errors"][key] = {"error": "no source", "at": int(time.time()) + 1}
            return ver
        with patch.object(placeholder.C, "load", side_effect=lambda: cfg_now), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting",
                                        "task": {"progress": 1}, "followed": False}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch("video_events.request_playback"), \
             patch("video_events.version", return_value=0), \
             patch("video_events.wait", side_effect=wait_and_fail), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: 10), \
             patch.object(placeholder, "make_long_clip", return_value=str(clip)), \
             patch.object(placeholder, "_serve_file") as serve_file:
            placeholder.serve(h, "/v/placeholder/abcdef123456/S01E01")
        serve_file.assert_called_once()
        self.assertNotIn(302, h.responses)

    def test_serve_range_continuation_reuses_active_clip(self):
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"x" * 100)
        path = "/v/placeholder/abcdef123456/S01E01"
        placeholder._ACTIVE_CLIPS[path] = (str(clip), time.time())
        h = FakeHandler(headers={"Range": "bytes=50-"})
        with patch.object(placeholder.C, "load", return_value={}), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting",
                                        "task": {"progress": 1}, "followed": False}), \
             patch.object(placeholder, "parse_path",
                          return_value={"work_id": WORK["id"], "season": 1,
                                        "episode": 1, "movie": False}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_serve_file") as serve_file:
            placeholder.serve(h, path)
        serve_file.assert_called_once()
        self.assertEqual(serve_file.call_args.args[1], str(clip))
        self.assertIsNotNone(serve_file.call_args.kwargs.get("wait_real"))

    def test_serve_file_range_headers_and_redirect(self):
        f = self.root / "video.mp4"
        f.write_bytes(bytes(range(256)) * 4)  # 1024 bytes
        size = f.stat().st_size

        def run(headers=None, command="GET", **kwargs):
            h = FakeHandler(command=command, headers=headers or {})
            placeholder._serve_file(h, str(f), **kwargs)
            return h

        h = run()
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Length"), str(size))
        self.assertEqual(len(h.wfile.getvalue()), size)

        h = run({"Range": "bytes=10-19"})
        self.assertEqual(h.responses, [206])
        self.assertEqual(h.header("Content-Range"), "bytes 10-19/%d" % size)
        self.assertEqual(h.wfile.getvalue(), bytes(range(10, 20)))

        h = run({"Range": "bytes=-20"})
        self.assertEqual(h.responses, [206])
        self.assertEqual(h.header("Content-Range"), "bytes 1004-1023/%d" % size)
        self.assertEqual(len(h.wfile.getvalue()), 20)

        h = run({"Range": "bytes=1000-"})
        self.assertEqual(h.header("Content-Range"), "bytes 1000-1023/%d" % size)

        h = run({"Range": "bytes=0-500"}, chunk_cap=100)
        self.assertEqual(h.header("Content-Range"), "bytes 0-99/%d" % size)
        self.assertEqual(len(h.wfile.getvalue()), 100)

        h = run({"Range": "bytes=x-y"})
        self.assertEqual(h.responses, [416])
        self.assertEqual(h.header("Content-Range"), "bytes */%d" % size)
        self.assertEqual(h.wfile.getvalue(), b"")

        h = run({"Range": "bytes=2000-"})
        self.assertEqual(h.responses, [416])

        h = run({"Range": "bytes=100-"}, command="HEAD")
        self.assertEqual(h.responses, [206])
        self.assertEqual(h.wfile.getvalue(), b"")

        h = run({"Range": "bytes=100-"}, wait_real=lambda: "http://x/real",
                redirect_url=lambda u: "signed:" + u)
        self.assertEqual(h.responses, [302])
        self.assertEqual(h.header("Location"), "signed:http://x/real")


    def _hls_cfg(self):
        return {"vod_mode": "hls",
                "timing": {"placeholder_wait_seconds": 0,
                           "placeholder_request_seconds": 20}}

    def test_hls_manifest_segment_switch_and_no_mid_session_redirect(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = self._hls_cfg()
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, path)
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl")
        body = h.wfile.getvalue().decode()
        self.assertIn("#EXTM3U", body)
        self.assertIn('TYPE=SUBTITLES', body)
        self.assertIn(path + "/hls/subs.m3u8", body)
        self.assertIn(path + "/hls/video.m3u8", body)
        video = FakeHandler()
        placeholder.serve(video, path + "/hls/video.m3u8")
        vbody = video.wfile.getvalue().decode()
        self.assertIn("#EXT-X-TARGETDURATION:1", vbody)
        self.assertIn(path + "/hls/ph/0.ts", vbody)
        self.assertIn(path + "/hls/ph/1.ts", vbody)
        self.assertNotIn("#EXT-X-DISCONTINUITY", body)
        self.assertNotIn("#EXT-X-ENDLIST", body)
        self.assertNotIn(302, h.responses)

        subs = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for", return_value={
                 "ok": True, "task": {"progress_text": "115 离线下载 42%"}}):
            placeholder.serve(subs, path + "/hls/subs.m3u8")
        subbody = subs.wfile.getvalue().decode()
        self.assertIn("#EXTINF:1.000,", subbody)
        self.assertIn(path + "/hls/sub/0.vtt", subbody)
        vtt = FakeHandler()
        placeholder.serve(vtt, path + "/hls/sub/0.vtt")
        cue = vtt.wfile.getvalue().decode()
        self.assertIn("115 离线下载 42%", cue)
        self.assertIn("《Test》第 1 集「第一集」", cue)

        hseg = FakeHandler()
        placeholder.serve(hseg, path + "/hls/ph/0.ts")
        self.assertEqual(hseg.responses, [200])
        self.assertEqual(hseg.header("Content-Type"), "video/mp2t")
        self.assertEqual(hseg.wfile.getvalue(), b"ts-placeholder")

        session = placeholder._hls_session(placeholder.parse_path(path))
        real_dir = self.root / "real"
        real_dir.mkdir()
        (real_dir / "real_00000.ts").write_bytes(b"real-segment")
        session["real_dir"] = str(real_dir)
        session["real_segments"] = [("real_00000.ts", 2.0)]
        session["real_status"] = "packaging"
        h2 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"), \
             patch.object(placeholder, "_hls_ensure_real"):
            placeholder.serve(h2, path)
        self.assertEqual(h2.responses, [200])
        body2 = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-DISCONTINUITY", body2)
        self.assertIn(path + "/hls/real/0.ts", body2)
        self.assertNotIn("#EXT-X-ENDLIST", body2)

        hreal = FakeHandler()
        placeholder.serve(hreal, path + "/hls/real/0.ts")
        self.assertEqual(hreal.responses, [200])
        self.assertEqual(hreal.wfile.getvalue(), b"real-segment")

        session["real_done"] = True
        h3 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_hls_ensure_real"):
            placeholder.serve(h3, path)
        self.assertNotIn("#EXT-X-ENDLIST", h3.wfile.getvalue().decode())
        endvideo = FakeHandler()
        placeholder.serve(endvideo, path + "/hls/video.m3u8")
        self.assertIn("#EXT-X-ENDLIST", endvideo.wfile.getvalue().decode())
        endsubs = FakeHandler()
        placeholder.serve(endsubs, path + "/hls/subs.m3u8")
        self.assertIn("#EXT-X-ENDLIST", endsubs.wfile.getvalue().decode())
        self.assertNotIn(302, h3.responses)
        # A late manifest refresh right after ENDLIST must not redirect mid-session.
        h4 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_hls_ensure_real"):
            placeholder.serve(h4, path)
        self.assertEqual(h4.responses, [200])
        # After the grace window, a fresh playback uses the native real 302.
        session["endlist_served_at"] = time.time() - 10
        h5 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK):
            placeholder.serve(h5, path)
        self.assertEqual(h5.responses, [302])
        self.assertEqual(h5.header("Location"), "http://x/real")

    def test_hls_http_master_probe_with_real_ffmpeg_and_ffprobe(self):
        """Exercise the exact HTTP master/media/segment path, not a file URL."""
        ffmpeg = os.environ.get("ANIFIN_FFMPEG") or shutil.which("ffmpeg")
        ffprobe = os.environ.get("ANIFIN_FFPROBE") or shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("real ffmpeg and ffprobe binaries are required")
        base = "/v/placeholder/abcdef123456/S01E01"
        with patch.object(placeholder, "_find_ffmpeg", return_value=ffmpeg), \
             patch.object(placeholder, "_cache_dir", return_value=str(self.root)):
            generated = placeholder._hls_placeholder_ts(
                "", static=True, cfg={"placeholder_video_width": 640,
                                      "placeholder_video_height": 360})
        self.assertTrue(generated and os.path.isfile(generated))
        ts = Path(generated)
        session = {
            "key": placeholder._hls_key(placeholder.parse_path(base)),
            "base_path": base, "work_id": "abcdef123456", "season": 1,
            "episode": 1, "movie": False, "started": time.time(),
            "last_seen": time.time(), "ph_ts": str(ts), "ph_text": "status",
            "subtitle_title": "Test", "subtitles": True, "width": 640,
            "height": 360, "ph_count": 1, "real_started": True,
            "real_status": "done", "real_done": False, "real_segments": [],
            "real_target_duration": 1, "fallback": False,
        }

        class HlsHandler(BaseHTTPRequestHandler):
            requests = []

            def do_GET(self):
                type(self).requests.append(("GET", self.path, self.headers.get("Range", "")))
                placeholder.serve(self, self.path)

            def do_HEAD(self):
                type(self).requests.append(("HEAD", self.path, self.headers.get("Range", "")))
                placeholder.serve(self, self.path)

            def log_message(self, *_args):
                pass

        key = session["key"]
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = session
        self.addCleanup(lambda: placeholder._HLS_SESSIONS.pop(key, None))
        config_patch = patch.object(placeholder.C, "load", return_value={
            "vod_mode": "hls", "timing": {"placeholder_request_seconds": 20}})
        config_patch.start()
        self.addCleanup(config_patch.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), HlsHandler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = "http://127.0.0.1:%d%s" % (server.server_port, base)

        request = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertGreater(int(response.headers["Content-Length"]), 0)
        with urllib.request.urlopen(url + "/hls/video.m3u8", timeout=5) as response:
            video_manifest = response.read().decode()
            self.assertIn("#EXTINF:1.000,", video_manifest)
            self.assertNotIn("#EXT-X-ENDLIST", video_manifest)
        range_request = urllib.request.Request(
            url + "/hls/ph/0.ts", headers={"Range": "bytes=0-187"})
        with urllib.request.urlopen(range_request, timeout=5) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(len(response.read()), 188)
            self.assertEqual(response.headers["Content-Range"],
                             "bytes 0-187/%d" % ts.stat().st_size)

        probe = subprocess.run([
            ffprobe, "-v", "error", "-rw_timeout", "5000000",
            "-show_entries", "stream=codec_name,codec_type,profile,level,width,height,pix_fmt,avg_frame_rate,sample_rate,channels",
            "-of", "json", url,
        ], capture_output=True, text=True, timeout=15)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        streams = json.loads(probe.stdout)["streams"]
        self.assertEqual({s["codec_type"] for s in streams}, {"video", "audio", "subtitle"},
                         probe.stdout + probe.stderr + repr(HlsHandler.requests))
        video = next(s for s in streams if s["codec_type"] == "video")
        audio = next(s for s in streams if s["codec_type"] == "audio")
        subtitle = next(s for s in streams if s["codec_type"] == "subtitle")
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual(video["profile"], "Constrained Baseline")
        self.assertEqual(video["level"], placeholder._hls_h264_level(640, 360))
        self.assertEqual((video["width"], video["height"]), (640, 360))
        self.assertEqual(video["avg_frame_rate"], "24/1")
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertEqual(audio["codec_name"], "aac")
        self.assertEqual(audio["profile"], "LC")
        self.assertEqual(audio["sample_rate"], "48000")
        self.assertEqual(audio["channels"], 2)
        self.assertEqual(subtitle["codec_name"], "webvtt")
        with urllib.request.urlopen(url, timeout=5) as response:
            master = response.read().decode()
        codecs_match = re.search(r'CODECS="([^"]+)"', master)
        resolution_match = re.search(r"RESOLUTION=(\d+)x(\d+)", master)
        frame_rate_match = re.search(r"FRAME-RATE=([0-9.]+)", master)
        self.assertIsNotNone(codecs_match, master)
        self.assertIsNotNone(resolution_match, master)
        self.assertIsNotNone(frame_rate_match, master)
        self.assertIn(placeholder._hls_h264_codec_string(
            video["profile"], video["level"]), codecs_match.group(1).split(","))
        self.assertIn("mp4a.40.2", codecs_match.group(1).split(","))
        self.assertEqual((int(resolution_match.group(1)), int(resolution_match.group(2))),
                         (video["width"], video["height"]))
        numerator, denominator = video["avg_frame_rate"].split("/", 1)
        self.assertAlmostEqual(float(frame_rate_match.group(1)),
                               int(numerator) / int(denominator), places=3)
        self.assertTrue(any(method == "GET" and path.endswith("/hls/video.m3u8")
                            for method, path, _rng in HlsHandler.requests))

    def test_hls_manifest_waits_until_timeout_before_placeholder(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = {"vod_mode": "hls",
               "timing": {"placeholder_wait_seconds": 3,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        waits = []
        def wait(ver, remaining):
            waits.append(remaining)
            time.sleep(min(0.03, remaining))
            return ver
        started = time.monotonic()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: (
                 0.12 if key == "placeholder_wait_seconds" else 20)), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting",
                                        "task": {"progress": 1}}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback") as request_playback, \
             patch("video_events.wait", side_effect=wait) as wait_mock, \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, path)
        self.assertGreaterEqual(time.monotonic() - started, 0.08)
        self.assertGreaterEqual(len(waits), 1)
        wait_mock.assert_called()
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl")
        request_playback.assert_called_once()
        self.assertEqual(len(placeholder._HLS_SESSIONS), 1)
        media = FakeHandler()
        placeholder.serve(media, path + "/hls/video.m3u8")
        self.assertIn("#EXT-X-TARGETDURATION:1", media.wfile.getvalue().decode())

    def test_hls_wait_returns_real_302_when_ready_during_wait(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        cfg = {"vod_mode": "hls",
               "timing": {"placeholder_wait_seconds": 3,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: (
                 3 if key == "placeholder_wait_seconds" else 20)), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting",
                                        "task": {"progress": 1}}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url",
                          side_effect=["", "http://x/real"]), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch("video_events.wait",
                   side_effect=AssertionError("real is ready on first check")) as wait, \
             patch.object(placeholder, "_hls_placeholder_ts") as make_ts:
            placeholder.serve(h, path)
        self.assertEqual(h.responses, [302])
        self.assertEqual(h.header("Location"), "http://x/real")
        wait.assert_not_called()
        make_ts.assert_not_called()
        self.assertEqual(placeholder._HLS_SESSIONS, {})

    def test_hls_explicit_wait_mode_still_waits(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        clip = self.root / "clip.mp4"
        clip.write_bytes(b"x" * 100)
        cfg = {"vod_mode": "wait",
               "timing": {"placeholder_wait_seconds": 3,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        waits = []
        def wait(ver, remaining):
            waits.append(remaining)
            time.sleep(min(0.03, remaining))
            return ver
        started = time.monotonic()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: (
                 0.12 if key == "placeholder_wait_seconds" else 20)), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting",
                                        "task": {"progress": 1}}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch("video_events.version", return_value=0), \
             patch("video_events.wait", side_effect=wait), \
             patch.object(placeholder, "make_long_spinner_clip", return_value=str(clip)) as spinner, \
             patch.object(placeholder, "_prompt_clip", side_effect=AssertionError("wait uses static spinner")):
            placeholder.serve(h, path, item_id="jf-item-1", user_id="user1")
        self.assertGreaterEqual(time.monotonic() - started, 0.08)
        self.assertGreaterEqual(len(waits), 1)
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "video/mp4")
        spinner.assert_called_once()
        self.assertIn(placeholder._wait_subtitle_key("jf-item-1"),
                      placeholder._WAIT_SUBTITLE_SESSIONS)

    def test_wait_mode_without_subtitle_session_falls_back_to_prompt_clip(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        clip = self.root / "prompt.mp4"
        clip.write_bytes(b"prompt-video")
        cfg = {"vod_mode": "wait", "meta_dir": self.tmp.name}
        cases = [
            ("empty_item", "", "", WORK, {}, "GET"),
            ("empty_user", "jf-item-1", "", WORK, {}, "GET"),
            ("missing_work", "jf-item-1", "user1", None, {}, "GET"),
            ("range_continuation", "jf-item-1", "user1", WORK,
             {"Range": "bytes=10-"}, "GET"),
        ]
        for name, item_id, user_id, work, headers, command in cases:
            with self.subTest(name=name):
                placeholder._ACTIVE_CLIPS.clear()
                placeholder._WAIT_SUBTITLE_SESSIONS.clear()
                handler = FakeHandler(command=command, headers=headers)
                with patch.object(placeholder.C, "load", return_value=cfg), \
                     patch.object(placeholder, "status_for",
                                  return_value={"ok": True,
                                                "text": "115 离线下载 45%",
                                                "task": {"progress": 45}}), \
                     patch.object(placeholder.library, "catalog_entry", return_value=work), \
                     patch.object(placeholder.library, "get", return_value=work), \
                     patch.object(placeholder, "_find_real_url", return_value=""), \
                     patch("timing.seconds", side_effect=lambda key, _cfg=None: (
                         0 if key == "placeholder_wait_seconds" else 20)), \
                     patch.object(placeholder, "make_long_spinner_clip",
                                  side_effect=AssertionError("should fall back")) as spinner, \
                     patch.object(placeholder, "_prompt_clip",
                                  return_value=str(clip)) as prompt, \
                     patch.object(placeholder, "_serve_file") as serve_file:
                    placeholder.serve(handler, path, item_id=item_id, user_id=user_id)
                spinner.assert_not_called()
                prompt.assert_called_once_with("115 离线下载 45%")
                self.assertEqual(serve_file.call_args.args[1], str(clip))
                self.assertEqual(placeholder._WAIT_SUBTITLE_SESSIONS, {})

    def test_hls_mode_does_not_register_wait_subtitle_session(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        cfg = {"vod_mode": "hls", "meta_dir": self.tmp.name}
        handler = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_serve_hls", return_value=True):
            placeholder.serve(handler, path, item_id="jf-item-1", user_id="user1")
        self.assertEqual(placeholder._WAIT_SUBTITLE_SESSIONS, {})

    def test_hls_fresh_real_keeps_native_302(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        cfg = {"vod_mode": "hls",
               "timing": {"placeholder_wait_seconds": 10,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url",
                          return_value="http://x/real") as find, \
             patch("video_events.wait") as wait, \
             patch.object(placeholder, "_hls_placeholder_ts") as make_ts:
            placeholder.serve(h, path)
        self.assertEqual(h.responses, [302])
        self.assertEqual(h.header("Location"), "http://x/real")
        self.assertEqual(find.call_count, 1)
        wait.assert_not_called()
        make_ts.assert_not_called()
        self.assertEqual(placeholder._HLS_SESSIONS, {})

    def test_hls_head_does_not_create_session_and_get_triggers_playback(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = {"vod_mode": "hls",
               "timing": {"placeholder_wait_seconds": 3,
                          "placeholder_request_seconds": 20}}
        def seconds(key, _cfg=None):
            return 3 if key == "placeholder_wait_seconds" else 20
        queued = []
        h_head = FakeHandler()
        h_head.command = "HEAD"
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("timing.seconds", side_effect=seconds), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback",
                          side_effect=lambda *a, **k: queued.append(a)), \
             patch("video_events.request_playback") as request_playback, \
             patch("video_events.wait",
                   side_effect=AssertionError("HEAD must not wait")) as wait, \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h_head, path)
        self.assertEqual(h_head.responses, [200])
        self.assertEqual(h_head.header("Content-Type"), "application/vnd.apple.mpegurl")
        wait.assert_not_called()
        request_playback.assert_not_called()
        self.assertEqual(placeholder._HLS_SESSIONS, {})

        h_get = FakeHandler()
        waits = []
        def wait(ver, remaining):
            waits.append(remaining)
            time.sleep(min(0.03, remaining))
            return ver
        started = time.monotonic()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("timing.seconds", side_effect=lambda key, _cfg=None: (
                 0.12 if key == "placeholder_wait_seconds" else 20)), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback",
                          side_effect=lambda *a, **k: queued.append(a)), \
             patch("video_events.request_playback") as request_playback, \
             patch("video_events.wait", side_effect=wait) as wait_mock, \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h_get, path)
        self.assertGreaterEqual(time.monotonic() - started, 0.08)
        self.assertGreaterEqual(len(waits), 1)
        wait_mock.assert_called()
        self.assertEqual(h_get.responses, [200])
        request_playback.assert_called_once()
        for _ in range(50):
            if queued:
                break
            time.sleep(0.01)
        self.assertGreaterEqual(len(queued), 1)
        self.assertEqual(len(placeholder._HLS_SESSIONS), 1)

    def test_hls_info_error_skips_wait(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = {"vod_mode": "hls",
               "timing": {"placeholder_wait_seconds": 10,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch("timing.seconds", return_value=10), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": False, "error": "下载失败",
                                        "text": "播放失败"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch("video_events.wait") as wait, \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, path)
        self.assertEqual(h.responses, [200])
        wait.assert_not_called()

    def test_hls_placeholder_segments_follow_latest_status(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        files = {}

        def make_ts(text):
            fp = self.root / ("ts-%d.ts" % len(files))
            if text not in files:
                files[text] = fp
                fp.write_bytes(text.encode("utf-8"))
            return str(files[text])

        cfg = dict(self._hls_cfg(), placeholder_hls_subtitles=False)
        h1 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "检索中 10%",
                                        "task": {"progress": 10,
                                                 "progress_text": "下载中 10%"}}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", side_effect=make_ts):
            placeholder.serve(h1, path)
        self.assertEqual(h1.responses, [200])
        hseg0 = FakeHandler()
        with patch.object(placeholder, "_hls_placeholder_ts", side_effect=make_ts):
            placeholder.serve(hseg0, path + "/hls/ph/0.ts")
        self.assertEqual(hseg0.wfile.getvalue(), "下载中 10%".encode("utf-8"))

        # Manifest refresh picks up the latest progress; later segments use it.
        h2 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "下载中 50%",
                                        "task": {"progress": 50,
                                                 "progress_text": "下载中 50%"}}), \
             patch.object(placeholder, "_hls_ensure_real"), \
             patch.object(placeholder, "_hls_placeholder_ts", side_effect=make_ts):
            placeholder.serve(h2, path)
        self.assertEqual(h2.responses, [200])
        session = placeholder._hls_session(placeholder.parse_path(path))
        for _ in range(100):
            if session.get("ph_ready_text") == "下载中 50%":
                break
            time.sleep(0.01)
        self.assertEqual(session.get("ph_ready_text"), "下载中 50%")
        hseg1 = FakeHandler()
        with patch.object(placeholder, "_hls_placeholder_ts", side_effect=make_ts):
            placeholder.serve(hseg1, path + "/hls/ph/1.ts")
        self.assertEqual(hseg1.wfile.getvalue(), "下载中 50%".encode("utf-8"))
        self.assertIn("下载中 10%", files)
        self.assertIn("下载中 50%", files)

    def test_hls_failure_falls_back_to_prompt_mp4(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        clip = self.root / "prompt.mp4"
        clip.write_bytes(b"x" * 100)
        cfg = self._hls_cfg()
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=""), \
             patch.object(placeholder, "_prompt_clip", return_value=str(clip)):
            placeholder.serve(h, path)
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "video/mp4")
        self.assertEqual(h.wfile.getvalue(), b"x" * 100)

    def test_hls_probe_rejects_complex_and_reports_avc_master_parameters(self):
        class Res:
            returncode = 0
            stderr = ""
            def __init__(self, streams):
                self.stdout = json.dumps({"streams": streams})
        video = {"codec_type": "video", "codec_name": "h264",
                 "profile": "Constrained Baseline", "level": 30,
                 "width": 640, "height": 360, "pix_fmt": "yuv420p",
                 "avg_frame_rate": "24/1", "bit_rate": "1500000"}
        audio = {"codec_type": "audio", "codec_name": "aac", "profile": "LC",
                 "channels": 2, "sample_rate": "48000"}
        with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
             patch.object(placeholder.subprocess, "run", return_value=Res([video, audio])):
            result = placeholder._hls_probe_source("/ff", "src")
        self.assertEqual(result["codec"], "avc1.42c01e")
        self.assertEqual(result["profile"], "Constrained Baseline")
        self.assertEqual(result["level"], 30)
        self.assertEqual((result["width"], result["height"]), (640, 360))
        self.assertEqual(result["frame_rate"], 24.0)
        cases = [
            ([dict(video, codec_name="hevc")], "不是 H.264"),
            ([video, audio, audio], "多个音轨"),
            ([video, dict(audio, codec_type="subtitle", codec_name="ass")], "内嵌字幕"),
            ([dict(video, profile="High", level=40), audio], "与占位 HLS master 不一致"),
            ([dict(video, width=1920, height=1080), audio], "与占位 HLS master 不一致"),
            ([dict(video, avg_frame_rate="24000/1001"), audio], "与占位 HLS master 不一致"),
        ]
        for streams, reason in cases:
            with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
                 patch.object(placeholder.subprocess, "run", return_value=Res(streams)):
                res = placeholder._hls_probe_source("/ff", "src")
            self.assertFalse(res["ok"])
            self.assertIn(reason, res["reason"])

    def test_hls_master_tracks_real_source_format_after_switch(self):
        session = {"base_path": "/v/placeholder/abcdef123456/S01E01",
                   "width": 640, "height": 360, "subtitles": True,
                   "real_started": True, "real_segments": ["real/0.ts"],
                   "real_stream_info": {"codec": "avc1.640028", "width": 1920,
                                       "height": 1080, "frame_rate": 23.976,
                                       "audio_streams": 1}}
        master = placeholder._hls_manifest(session)
        self.assertIn('CODECS="avc1.640028,mp4a.40.2"', master)
        self.assertIn("RESOLUTION=1920x1080", master)
        self.assertIn("FRAME-RATE=23.976", master)

    def test_hls_real_worker_success_segments_and_endlist(self):
        ff = self.root / "ff"
        ff.write_text(
            "#!/bin/sh\n"
            "playlist=\"\"\n"
            "for arg in \"$@\"; do case \"$arg\" in *.m3u8) playlist=\"$arg\" ;; esac; done\n"
            "dir=$(dirname \"$playlist\")\n"
            "printf 'SEG0' > \"$dir/real_00000.ts\"\n"
            "printf 'SEG1' > \"$dir/real_00001.ts\"\n"
            "printf '%s\\n' '#EXTM3U' '#EXT-X-VERSION:6' '#EXT-X-TARGETDURATION:2' "
            "'#EXT-X-MEDIA-SEQUENCE:0' '#EXTINF:2.000000,' 'real_00000.ts' "
            "'#EXTINF:2.000000,' 'real_00001.ts' '#EXT-X-ENDLIST' > \"$playlist\"\n"
            "exit 0\n",
            encoding="utf-8")
        ff.chmod(0o755)
        session = {"real_status": "probing"}
        with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source", return_value={"ok": True}), \
             patch.object(placeholder, "_cache_dir", return_value=str(self.root)):
            placeholder._hls_real_worker(session, {}, "http://x/real", "trace")
        self.assertEqual(session["real_status"], "done")
        self.assertTrue(session["real_done"])
        self.assertEqual([s[0] for s in session["real_segments"]],
                         ["real_00000.ts", "real_00001.ts"])
        session.update({
            "base_path": "/v/placeholder/abcdef123456/S01E01",
            "started": time.time(), "ph_count": 2, "ph_text": "x",
            "ph_ready_text": "x", "real_started": False, "fallback": False,
            "endlist_served": False, "endlist_served_at": 0.0,
            "real_target_duration": 1,
        })
        body = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-DISCONTINUITY", body)
        self.assertIn("/v/placeholder/abcdef123456/S01E01/hls/real/0.ts", body)
        self.assertIn("#EXT-X-ENDLIST", body)

    def test_hls_active_complex_session_ends_manifest(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        ff = self.root / "ff"
        ff.write_bytes(b"")
        cfg = self._hls_cfg()
        h1 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "检索中 10%",
                                        "task": {"progress": 10,
                                                 "progress_text": "下载中 10%"}}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h1, path)
        self.assertEqual(h1.responses, [200])
        session = placeholder._hls_session(placeholder.parse_path(path))
        with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source",
                          return_value={"ok": False, "reason": "多个音轨"}):
            placeholder._hls_real_worker(session, cfg, "http://x/real", "trace")
        self.assertEqual(session["real_status"], "complex")
        self.assertTrue(session["fallback"])
        h2 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_hls_ensure_real"):
            placeholder.serve(h2, path)
        self.assertEqual(h2.responses, [200])
        body = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-ENDLIST", body)
        self.assertNotIn("#EXT-X-DISCONTINUITY", body)

    def test_hls_cleanup_expired_cache_dirs(self):
        old = self.root / "hls-old"
        old.mkdir()
        active_old = self.root / "hls-active"
        active_old.mkdir()
        fresh = self.root / "hls-fresh"
        fresh.mkdir()
        old_time = time.time() - 5 * 3600
        os.utime(old, (old_time, old_time))
        os.utime(active_old, (old_time, old_time))
        session = {"key": ("x", 1, 1, False), "started": time.time(),
                   "last_seen": time.time(), "real_dir": str(active_old)}
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[("x", 1, 1, False)] = session
        old_flag = placeholder._HLS_DIR_CLEAN_AT
        placeholder._HLS_DIR_CLEAN_AT = 0.0
        try:
            with patch.object(placeholder, "_cache_dir", return_value=str(self.root)):
                placeholder._hls_cleanup_cache_dirs()
        finally:
            placeholder._HLS_DIR_CLEAN_AT = old_flag
        self.assertFalse(old.exists())
        self.assertTrue(active_old.exists())
        self.assertTrue(fresh.exists())

    def test_hls_real_worker_complex_source_falls_back(self):
        ff = self.root / "ff"
        ff.write_bytes(b"")
        session = {"real_status": "probing"}
        with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source",
                          return_value={"ok": False, "reason": "多个音轨"}):
            placeholder._hls_real_worker(session, {}, "http://x/real", "trace")
        self.assertEqual(session["real_status"], "complex")
        self.assertTrue(session["real_done"])
        self.assertTrue(session["fallback"])
        self.assertEqual(session["real_reason"], "多个音轨")


class HlsPrewarmTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()
        placeholder._HLS_SESSIONS.clear()
        self.addCleanup(placeholder._HLS_SESSIONS.clear)
        old_prewarmed = set(placeholder._HLS_PREWARMED_NAMES)
        placeholder._HLS_PREWARMED_NAMES.clear()
        def restore():
            placeholder._HLS_PREWARMED_NAMES.clear()
            placeholder._HLS_PREWARMED_NAMES.update(old_prewarmed)
        self.addCleanup(restore)

    def _fake_ffmpeg(self):
        ff = self.root / "ff"
        ff.write_text(
            "#!/bin/sh\n"
            "last=\"\"\n"
            "for arg in \"$@\"; do last=\"$arg\"; done\n"
            "head -c 2048 /dev/zero > \"$last\"\n"
            "exit 0\n",
            encoding="utf-8")
        ff.chmod(0o755)
        return ff

    def test_hls_status_text_space_is_finite_and_bucketed(self):
        texts = placeholder._hls_prewarm_texts()
        self.assertIn("正在搜索片源…", texts)
        self.assertIn("下载中 0%", texts)
        self.assertIn("下载中 40%", texts)
        self.assertIn("115 离线下载 100%", texts)
        self.assertNotIn("下载中 42%", texts)
        self.assertLessEqual(len(texts), 200)
        self.assertEqual(len(texts), len(set(texts)))
        for text in texts:
            for m in re.finditer(r"(\d{1,3})%", text):
                self.assertEqual(int(m.group(1)) % 10, 0, text)

    def test_hls_status_text_maps_status_for_branches(self):
        self.assertEqual(
            placeholder._hls_status_text({"error": "失败", "text": "试看下载未能开始：失败"}),
            "试看下载未能开始，请稍后重新点击播放")
        self.assertEqual(
            placeholder._hls_status_text({"task": {"progress_text": "115 离线下载 42%"}}),
            "115 离线下载 42%")
        self.assertEqual(
            placeholder._hls_status_text({"task": {"progress_text": "视频整理失败，等待重试（2/5）"}}),
            "视频整理失败，等待重试")
        self.assertEqual(
            placeholder._hls_status_text({"task": {"error": "网络失败"}}),
            "下载任务出错，请稍后重试")
        self.assertEqual(
            placeholder._hls_status_text({"task": {"progress": 42, "downloader_id": "d"}}),
            "懒猫下载器下载 42%")
        self.assertEqual(
            placeholder._hls_status_text({"followed": True, "text": "正在准备下载第 2 季整季"}),
            "正在准备下载整季")
        self.assertEqual(
            placeholder._hls_status_text({"followed": True, "text": "本季下载任务 2 个：第1集 下载中"}),
            "本季下载任务进行中")
        self.assertEqual(
            placeholder._hls_status_text({"text": "尚未下载"}),
            "尚未下载，请重新点击播放")

    def test_hls_placeholder_ts_prewarm_cache_hit_and_trim_protection(self):
        ff = self._fake_ffmpeg()
        with patch.object(placeholder, "_cache_dir", return_value=str(self.cache)), \
             patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_find_font", return_value=""):
            expected = placeholder._hls_ph_cache_path("115 离线下载 40%")
            path = placeholder._hls_placeholder_ts("115 离线下载 42%", prewarm=True)
        self.assertEqual(path, expected)
        self.assertTrue(os.path.isfile(path))
        self.assertGreater(os.path.getsize(path), 1000)
        self.assertIn(os.path.basename(path), placeholder._HLS_PREWARMED_NAMES)

        with patch.object(placeholder, "_cache_dir", return_value=str(self.cache)), \
             patch.object(placeholder, "_find_ffmpeg",
                          side_effect=AssertionError("cache hit must not invoke ffmpeg")):
            hit = placeholder._hls_placeholder_ts("115 离线下载 47%")
            cached = placeholder._hls_cached_placeholder_ts("115 离线下载 47%")
        self.assertEqual(hit, path)
        self.assertEqual(cached, path)

        extras = []
        for i in range(5):
            fp = self.cache / ("hls-ph-extra%d.ts" % i)
            fp.write_bytes(b"x" * 2048)
            os.utime(fp, (time.time() + i, time.time() + i))
            extras.append(fp)
        placeholder._trim_hls_ph_cache(str(self.cache), keep=1)
        self.assertTrue(os.path.isfile(path))
        remaining_extras = [p for p in extras if p.exists()]
        self.assertEqual(len(remaining_extras), 1)

    def test_hls_prewarm_worker_marks_every_text(self):
        calls = []
        def fake_ts(text, prewarm=False):
            calls.append((text, prewarm))
            return ""
        with patch.object(placeholder, "_hls_placeholder_ts", side_effect=fake_ts):
            placeholder._hls_prewarm_worker(texts=["下载中 40%", "正在搜索片源…"])
        self.assertEqual(calls, [("下载中 40%", True), ("正在搜索片源…", True)])

    def test_hls_uncovered_text_falls_back_to_on_demand(self):
        fake = self.root / "fallback.ts"
        fake.write_bytes(b"x" * 2048)
        session = {"ph_text": "未覆盖文案", "ph_ready_text": "",
                   "ph_pending_text": "", "ph_ts": ""}
        with patch.object(placeholder, "_hls_placeholder_ts",
                          return_value=str(fake)) as make:
            placeholder._hls_kick_placeholder_ts(session, "未覆盖文案")
            for _ in range(100):
                if session.get("ph_ready_text") == "未覆盖文案":
                    break
                time.sleep(0.01)
        self.assertEqual(session.get("ph_ready_text"), "未覆盖文案")
        self.assertEqual(session.get("ph_ts"), str(fake))
        make.assert_called_once_with("未覆盖文案")

    def test_hls_serve_uses_prewarmed_cache_without_generating(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "cached.ts"
        ts.write_bytes(b"x" * 2048)
        cfg = {"vod_mode": "hls", "placeholder_hls_subtitles": False,
               "timing": {"placeholder_wait_seconds": 0,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_cached_placeholder_ts",
                          return_value=str(ts)), \
             patch.object(placeholder, "_hls_placeholder_ts",
                          side_effect=AssertionError("must hit cache")):
            placeholder.serve(h, path)
        self.assertEqual(h.responses, [200])
        session = placeholder._hls_session(placeholder.parse_path(path))
        self.assertEqual(session["ph_ts"], str(ts))
        self.assertEqual(session["ph_text"], "正在搜索片源…")

    def test_hls_default_mode_skips_legacy_status_video_prewarm(self):
        with patch.object(placeholder.C, "load", return_value=dict(placeholder.C.DEFAULTS)), \
             patch.object(placeholder, "_hls_placeholder_ts") as make_ts:
            placeholder._hls_prewarm_worker()
        make_ts.assert_not_called()
        self.assertTrue(placeholder._HLS_PREWARM_DONE.is_set())


class VideoEventsTest(unittest.TestCase):
    def setUp(self):
        with video_events._COND:
            video_events._REQUESTS.clear()
            video_events._WAKE.clear()
        self.addCleanup(video_events.playback_ready, "w", 2, 3)
        self.addCleanup(video_events.playback_ready, "w", 1, 1)

    def test_request_requested_and_ready(self):
        video_events.request_playback("w", 2, 3)
        self.assertTrue(video_events.requested({"work": "w", "season": 2, "ep": 3}))
        self.assertFalse(video_events.requested({"work": "w", "season": 1, "ep": 3}))
        video_events.request_playback("", 1, 1)
        self.assertFalse(video_events.requested({"work": "", "season": 1, "ep": 1}))
        video_events.playback_ready("w", 2, 3)
        self.assertFalse(video_events.requested({"work": "w", "season": 2, "ep": 3}))
        video_events.request_playback("w", None, None)
        self.assertTrue(video_events.requested({"work": "w", "season": 1, "ep": 1}))

    def test_request_ttl_expiry(self):
        with patch.object(video_events.time, "monotonic", return_value=1000):
            video_events.request_playback("w", 2, 3)
        with patch.object(video_events.time, "monotonic", return_value=1000 + 1801):
            self.assertFalse(video_events.requested({"work": "w", "season": 2, "ep": 3}))
        self.assertNotIn(("w", "2", "3"), video_events._REQUESTS)

    def test_version_notify_and_wait(self):
        with video_events._COND:
            video_events._VERSION = 0
        self.assertEqual(video_events.version(), 0)
        video_events.notify()
        self.assertEqual(video_events.version(), 1)
        self.assertEqual(video_events.wait(0, 0.01), 1)
        self.assertEqual(video_events.wait(1, 0.01), 1)

        def later():
            time.sleep(0.05)
            video_events.notify()
        t = threading.Thread(target=later)
        t.start()
        start = time.time()
        v = video_events.wait(video_events.version(), 1.0)
        t.join()
        self.assertGreater(v, 1)
        self.assertLess(time.time() - start, 0.8)

    def test_wake_and_wait_for_request(self):
        video_events.request_playback("w", 2, 3)
        start = time.time()
        video_events.wait_for_request(0.5)
        self.assertLess(time.time() - start, 0.3)
        start = time.time()
        video_events.wait_for_request(0.05)
        self.assertGreaterEqual(time.time() - start, 0.04)
        video_events.wake()
        start = time.time()
        video_events.wait_for_request(0.5)
        self.assertLess(time.time() - start, 0.3)


class ApiEndpointsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as A
        cls.A = A
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patch_cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.patch_cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.patch_cfg.stop()
        if not cls.ready:
            cls.A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def setUp(self):
        self.A.event_checker.reset()
        Path(self.A.C.CFG_PATH).unlink(missing_ok=True)
        self.A.C.load()

    def tearDown(self):
        self.A.event_checker.wait_idle(2)
        self.A.event_checker.reset()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except ValueError:
                return e.code, {}

    def test_api_download_source_calls_manager_and_triggers_engine(self):
        done = threading.Event()
        calls = []
        def run_engine(**kwargs):
            calls.append(kwargs)
            done.set()
            return {"ok": True}
        with patch.object(video_manager.VideoManager, "download_source_season",
                          return_value={"ok": True, "added": 2, "episodes": [1, 2]}) as dl, \
             patch.object(self.A.engine, "run_and_save", side_effect=run_engine):
            status, r = self.call("/api/work/download_source",
                                  {"id": "w1", "season": "2", "source": "mikan",
                                   "group": "G1"})
            self.assertEqual(status, 200)
            self.assertTrue(r["ok"])
            self.assertTrue(done.wait(2))
        dl.assert_called_once()
        self.assertEqual(dl.call_args.args[0], "w1")
        self.assertEqual(dl.call_args.kwargs["season"], 2)
        self.assertEqual(dl.call_args.kwargs["source"], "mikan")
        self.assertEqual(dl.call_args.kwargs["group"], "G1")
        self.assertEqual(calls[0]["only_work"], "w1")
        self.assertEqual(calls[0]["only_season"], 2)
        self.assertTrue(calls[0]["force"])

        with patch.object(video_manager.VideoManager, "download_source_season",
                          return_value={"ok": False, "error": "x"}) as dl2, \
             patch.object(self.A.engine, "run_and_save",
                          return_value={"ok": True}) as run:
            status, _ = self.call("/api/work/download_source", {"id": "w2", "season": "bad"})
        self.assertEqual(status, 200)
        self.assertEqual(dl2.call_args.kwargs["season"], 1)
        self.A.event_checker.wait_idle(2)
        run.assert_not_called()

        with patch.object(video_manager.VideoManager, "download_source_season",
                          return_value={"ok": False, "error": "该来源没有可用片源"}), \
             patch.object(self.A.engine, "run_and_save") as run2:
            status, r2 = self.call("/api/work/download_source", {"id": "w3"})
            self.A.event_checker.wait_idle(2)
        self.assertFalse(r2["ok"])
        run2.assert_not_called()

    def test_api_download_episode_valid_invalid_and_trigger(self):
        done = threading.Event()
        calls = []
        def run_engine(**kwargs):
            calls.append(kwargs)
            done.set()
            return {"ok": True}
        with patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          return_value={"ok": True, "task": {"ep": 3}}) as enq, \
             patch.object(self.A.engine, "run_and_save", side_effect=run_engine):
            status, r = self.call("/api/work/download_episode",
                                  {"id": "w1", "season": 2, "ep": 3})
            self.assertEqual(status, 200)
            self.assertTrue(r["ok"])
            self.assertTrue(done.wait(2))
        enq.assert_called_once()
        self.assertEqual(enq.call_args.args[0], "w1")
        self.assertEqual(enq.call_args.kwargs["season"], 2)
        self.assertEqual(enq.call_args.kwargs["episode"], 3)
        self.assertFalse(enq.call_args.kwargs["trial"])
        self.assertEqual(calls[0]["only_work"], "w1")
        self.assertEqual(calls[0]["only_season"], 2)

        with patch.object(video_manager.VideoManager, "enqueue_trial_episode") as enq2:
            status, r2 = self.call("/api/work/download_episode",
                                   {"id": "w1", "season": 1, "ep": "abc"})
        self.assertEqual(status, 400)
        self.assertFalse(r2["ok"])
        enq2.assert_not_called()

        with patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          return_value={"ok": False, "error": "未找到这一集的片源"}), \
             patch.object(self.A.engine, "run_and_save") as run2:
            status, r3 = self.call("/api/work/download_episode",
                                   {"id": "w1", "season": 1, "ep": 2})
            self.A.event_checker.wait_idle(2)
        self.assertEqual(status, 200)
        self.assertFalse(r3["ok"])
        run2.assert_not_called()

    def test_api_complete_season_counts_and_errors(self):
        work = {"id": "w1", "title": "Test", "library": "动漫",
                "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}, {"ep": 3}]}]}
        results = {
            1: {"ok": True, "already": True},
            2: {"ok": True},
            3: {"ok": False, "error": "no source"},
        }
        def enqueue(self_vm, wid, season=1, episode=1, log=None, trial=True):
            return results[episode]
        done = threading.Event()
        with patch.object(self.A.library, "get", return_value=work), \
             patch.object(self.A.library, "catalog_entry", return_value=None), \
             patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          autospec=True, side_effect=enqueue) as enq, \
             patch.object(self.A.engine, "run_and_save",
                          side_effect=lambda **kw: done.set() or {"ok": True}):
            status, r = self.call("/api/work/complete_season", {"id": "w1", "season": 1})
            self.assertEqual(status, 200)
            self.assertTrue(done.wait(2))
        self.assertTrue(r["ok"])
        self.assertEqual((r["exist"], r["queued"], r["total"]), (1, 1, 3))
        self.assertEqual(r["errors"], ["E3:no source"])
        self.assertEqual(enq.call_count, 3)
        for c in enq.call_args_list:
            self.assertFalse(c.kwargs["trial"])

        with patch.object(self.A.library, "get", return_value=None), \
             patch.object(self.A.library, "catalog_entry", return_value=None):
            status, r = self.call("/api/work/complete_season", {"id": "missing"})
        self.assertEqual(status, 200)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "找不到作品")

        work_no_eps = {"id": "w2", "title": "Test", "library": "动漫", "seasons": []}
        with patch.object(self.A.library, "get", return_value=work_no_eps), \
             patch.object(self.A.library, "catalog_entry", return_value=None), \
             patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          return_value={"ok": False, "error": "no source"}), \
             patch.object(self.A.engine, "run_and_save") as run:
            status, r = self.call("/api/work/complete_season", {"id": "w2", "season": 1})
            self.A.event_checker.wait_idle(2)
        self.assertEqual(status, 200)
        self.assertFalse(r["ok"])
        self.assertEqual(r["total"], 1)
        self.assertIn("E1:no source", r["error"])
        run.assert_not_called()

    def test_api_complete_season_keeps_different_source_variant(self):
        work = {"id": "w1", "title": "Test", "library": "动漫", "year": "2026",
                "path": "动漫/Test (2026)",
                "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        source_title = "[GroupB] Test - 01 [1080p]"
        source = {"title": source_title, "release_title": source_title,
                  "season": 1, "episode": 1, "source": "mikan", "score": 500,
                  "infohash": "8" * 40, "magnet": "magnet:?xt=urn:btih:" + "8" * 40,
                  "quality": {"group": "GroupB"}}
        meta_dir = Path(self.A.C.CFG_PATH).parent / "meta"
        (meta_dir / work["path"] / "Season 01").mkdir(parents=True, exist_ok=True)
        cfg = {"meta_dir": str(meta_dir), "tasks": [], "follow": []}
        task = {"work": "w1", "season": 1, "ep": 1, "hash": "8" * 40}
        added = []
        done = threading.Event()
        with patch.object(self.A.C, "load", return_value=cfg), \
             patch.object(self.A.C, "patch"), \
             patch.object(self.A.library, "get", return_value=work), \
             patch.object(self.A.library, "catalog_entry", return_value=None), \
             patch.object(DM.DS, "sources_for_work", return_value=[source]), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value="http://x/real"), \
             patch.object(video_manager.VideoManager, "has_video", return_value=False) as has_video, \
             patch.object(video_manager.VideoManager, "real_video_present", return_value=True), \
             patch.object(self.A.engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": task}), \
             patch.object(self.A.engine, "run_and_save",
                          side_effect=lambda **kw: done.set() or {"ok": True}), \
             patch("video_events.wake"):
            status, result = self.call("/api/work/complete_season", {"id": "w1", "season": 1})
            self.assertTrue(done.wait(2))
        self.assertEqual(status, 200)
        self.assertEqual((result["exist"], result["queued"], result["total"]), (0, 1, 1))
        has_video.assert_called_once_with(work, 1, 1)
        self.assertEqual(added[0]["source_title"], source_title)

    def test_api_downloads_does_not_infer_name_from_strm_path(self):
        tmp = Path(self.tmp.name)
        real = tmp / "real.strm"
        real.write_text("http://x/v/quark/mq~f/Ep%20Name.mkv", encoding="utf-8")
        ph = tmp / "ph.strm"
        ph.write_text("http://x/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        real115 = tmp / "real115.strm"
        real115.write_text("http://x/v/115/m~f/Name.mkv", encoding="utf-8")
        self.A.C.patch({"history": [
            {"work": "w1", "season": 1, "ep": 1, "status": "done",
             "strm": str(real), "at": 50},
            {"work": "w2", "season": 1, "ep": 1, "status": "done",
             "strm": str(ph), "at": 40},
            {"work": "w3", "season": 1, "ep": 1, "status": "done",
             "strm": str(real115), "at": 30},
            {"work": "w4", "season": 1, "ep": 1, "status": "done", "name": "keep.mkv",
             "download_type": "local", "strm": str(real), "at": 20},
        ], "tasks": []})
        with patch.object(self.A, "_download_work_index",
                          return_value=DH.WorkIndex([])):
            status, payload = self.call("/api/downloads")
        self.assertEqual(status, 200)
        rows = {h["work"]: h for h in payload["history"]}
        self.assertNotIn("name", rows["w1"])
        self.assertEqual(rows["w1"]["download_type"], "quark")
        self.assertNotIn("name", rows["w2"])
        self.assertNotIn("download_type", rows["w2"])
        self.assertNotIn("name", rows["w3"])
        self.assertEqual(rows["w3"]["download_type"], "115")
        self.assertEqual(rows["w4"]["name"], "keep.mkv")
        self.assertEqual(rows["w4"]["download_type"], "local")

    def test_api_downloads_marks_stale_queued_and_filters_done_tasks(self):
        self.A.C.patch({
            "history": [
                {"work": "w1", "season": 1, "ep": 1, "status": "queued",
                 "title": "stale", "at": 100},
                {"work": "w2", "season": 1, "ep": 1, "status": "done",
                 "hash": "h2", "at": 90},
            ],
            "tasks": [
                {"work": "w2", "season": 1, "ep": 1, "hash": "h2"},
                {"work": "w3", "season": 1, "ep": 2, "hash": "h3"},
            ],
        })
        with patch.object(self.A, "_download_work_index",
                          return_value=DH.WorkIndex([])):
            status, payload = self.call("/api/downloads")
        self.assertEqual(status, 200)
        rows = {h["work"]: h for h in payload["history"]}
        self.assertEqual(rows["w1"]["status"], "failed")
        self.assertIn("中断", rows["w1"]["error"])
        self.assertEqual([t["work"] for t in payload["tasks"]], ["w3"])

    def test_retry_downloads_backend_flow(self):
        # 前端 retryDownloads 读取失败历史后用 work/season/ep 调用下载单集接口。
        self.A.C.patch({
            "history": [{"work": "w1", "season": 2, "ep": 3, "status": "failed",
                         "error": "boom", "title": "release", "at": 10}],
            "tasks": [],
        })
        with patch.object(self.A, "_download_work_index",
                          return_value=DH.WorkIndex([])):
            status, payload = self.call("/api/downloads")
        row = payload["history"][0]
        self.assertEqual((row["work"], row["season"], row["ep"]), ("w1", 2, 3))
        done = threading.Event()
        with patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          return_value={"ok": True, "task": {"ep": 3}}) as enq, \
             patch.object(self.A.engine, "run_and_save",
                          side_effect=lambda **kw: done.set() or {"ok": True}):
            status, r = self.call("/api/work/download_episode",
                                  {"id": row["work"], "season": row["season"], "ep": row["ep"]})
            self.assertTrue(done.wait(2))
        self.assertTrue(r["ok"])
        self.assertEqual(enq.call_args.kwargs["season"], 2)
        self.assertEqual(enq.call_args.kwargs["episode"], 3)
        self.assertFalse(enq.call_args.kwargs["trial"])


class SeasonDirectoryTest(unittest.TestCase):
    def test_video_layout_keeps_seasons_in_separate_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"video_dir": tmp}
            VL.ensure_video_layout(cfg)
            work = {"title": "Test", "library": "动漫", "year": "2026", "tmdb": "1"}
            p1 = VL.target_path(cfg, work, season=1, episode=1)
            p2 = VL.target_path(cfg, work, season=2, episode=1)
            self.assertNotEqual(Path(p1).parent, Path(p2).parent)
            self.assertEqual(Path(p1).parent.name, "Season 01")
            self.assertEqual(Path(p2).parent.name, "Season 02")
            d2 = VL.ensure_work_dir(cfg, work, 2)
            self.assertTrue((Path(d2) / "Season 02").is_dir())
            self.assertFalse((Path(d2) / "Season 01").exists())
            d1 = VL.ensure_work_dir(cfg, work, 1)
            self.assertTrue((Path(d1) / "Season 01").is_dir())
            self.assertTrue((Path(d2) / "Season 02").is_dir())


if __name__ == "__main__":
    unittest.main()
