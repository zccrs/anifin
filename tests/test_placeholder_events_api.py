"""占位点播、视频事件与下载/点播 API 单测。"""
import hashlib
import io
import gzip
import json
import math
import os
import re
import shutil
import struct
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


def assert_placeholder_hls_discontinuities(test_case, manifest):
    lines = manifest.splitlines()
    ph_positions = [i for i, line in enumerate(lines)
                    if re.search(r"/hls/ph/\d+\.(?:ts|m4s)(?:\?.*)?$", line)]
    real_positions = [i for i, line in enumerate(lines)
                      if re.search(r"/hls/real/\d+\.(?:ts|m4s)(?:\?.*)?$", line)]
    discontinuity_positions = [i for i, line in enumerate(lines)
                               if line == "#EXT-X-DISCONTINUITY"]
    expected_positions = []

    test_case.assertTrue(ph_positions)
    for index, segment_pos in enumerate(ph_positions):
        test_case.assertGreaterEqual(segment_pos, 1)
        test_case.assertTrue(lines[segment_pos - 1].startswith("#EXTINF:"))
        if index == 0:
            test_case.assertNotIn("#EXT-X-DISCONTINUITY", lines[:segment_pos])
        else:
            test_case.assertNotEqual(lines[segment_pos - 2], "#EXT-X-DISCONTINUITY")

    if real_positions:
        first_real_pos = real_positions[0]
        test_case.assertGreaterEqual(first_real_pos, 2)
        test_case.assertTrue(lines[first_real_pos - 1].startswith("#EXTINF:"))
        boundary = first_real_pos - 2
        if lines[boundary].startswith("#EXT-X-MAP:"):
            boundary -= 1
        test_case.assertEqual(lines[boundary], "#EXT-X-DISCONTINUITY")
        expected_positions.append(boundary)

    test_case.assertEqual(discontinuity_positions, expected_positions)


def _synthetic_ts(with_dts=False):
    def clock_bytes(value, prefix=2):
        value &= (1 << 33) - 1
        return bytes((
            ((prefix & 0x0f) << 4) | (((value >> 30) & 0x07) << 1) | 1,
            (value >> 22) & 0xff,
            (((value >> 15) & 0x7f) << 1) | 1,
            (value >> 7) & 0xff,
            ((value & 0x7f) << 1) | 1,
        ))

    def packet(pid, payload=b"", pcr=None, pusi=False, cc=0):
        out = bytearray(188)
        out[0] = 0x47
        out[1] = (0x40 if pusi else 0) | ((pid >> 8) & 0x1f)
        out[2] = pid & 0xff
        pos = 4
        if pcr is not None:
            base = pcr & ((1 << 33) - 1)
            out[3] = ((3 if payload else 2) << 4) | (cc & 0x0f)
            out[4] = 7
            out[5] = 0x10
            out[6:12] = bytes((
                (base >> 25) & 0xff,
                (base >> 17) & 0xff,
                (base >> 9) & 0xff,
                (base >> 1) & 0xff,
                ((base & 1) << 7) | 0x7e,
                0x00,
            ))
            pos = 12
        else:
            out[3] = (1 << 4) | (cc & 0x0f)
        out[pos:pos + len(payload)] = payload
        return bytes(out)

    def pes(pts, stream_id=0xe0, dts=None):
        if dts is None:
            header = bytearray(14)
            header[0:3] = b"\x00\x00\x01"
            header[3] = stream_id
            header[6] = 0x80
            header[7] = 0x80
            header[9:14] = clock_bytes(pts, 2)
            return bytes(header)
        header = bytearray(19)
        header[0:3] = b"\x00\x00\x01"
        header[3] = stream_id
        header[6] = 0x80
        header[7] = 0xC0
        header[9:14] = clock_bytes(pts, 3)
        header[14:19] = clock_bytes(dts, 1)
        return bytes(header)

    if with_dts:
        return b"".join((
            packet(0x100, pcr=64920, cc=5),
            packet(0x100, payload=pes(200000, dts=190000), pusi=True, cc=6),
            packet(0x100, pcr=147420, cc=7),
        ))
    return b"".join((
        packet(0x100, pcr=64920, cc=5),
        packet(0x100, payload=pes(126000), pusi=True, cc=6),
        packet(0x100, payload=pes(214170), pusi=True, cc=7),
        packet(0x100, pcr=147420, cc=8),
    ))


def _mp4_box(kind, payload):
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def _synthetic_fmp4_init(track_id=1, timescale=12288, handler=b"vide"):
    tkhd = bytes(4) + bytes(8) + struct.pack(">I", track_id)
    mdhd = bytes(4) + bytes(8) + struct.pack(">I", timescale)
    hdlr = bytes(4) + bytes(4) + handler + bytes(4)
    trak = _mp4_box(
        b"trak",
        _mp4_box(b"tkhd", tkhd) + _mp4_box(
            b"mdia", _mp4_box(b"mdhd", mdhd) + _mp4_box(b"hdlr", hdlr)))
    trex = _mp4_box(
        b"trex", bytes(4) + struct.pack(">IIIII", track_id, 1, 0, 0, 0))
    moov = _mp4_box(b"moov", _mp4_box(b"mvex", trex) + trak)
    return _mp4_box(b"ftyp", b"isom\x00\x00\x00\x00isom") + moov


def _synthetic_fmp4_fragment(start_ticks, duration_ticks, track_id=1):
    tfhd = _mp4_box(b"tfhd", bytes(4) + struct.pack(">I", track_id))
    tfdt = _mp4_box(b"tfdt", bytes(4) + struct.pack(">I", start_ticks))
    trun = _mp4_box(b"trun", bytes([0, 0, 1, 0]) +
                    struct.pack(">II", 1, duration_ticks))
    moof = _mp4_box(b"moof", _mp4_box(b"traf", tfhd + tfdt + trun))
    return moof + _mp4_box(b"mdat", b"fragment-data")


class PlaceholderHelpersTest(unittest.TestCase):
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
             "kind": "ph", "index": 2, "ext": "ts"})
        self.assertEqual(placeholder.parse_hls_path(
            "/v/placeholder/ABCDEF123456/S02E03/hls/real/2.vtt"),
            {"work_id": "abcdef123456", "movie": False, "season": 2, "episode": 3,
             "kind": "real", "index": 2, "ext": "vtt"})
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

    def test_webvtt_timestamp_map_uses_first_pts_of_actual_placeholder_ts(self):
        ff = placeholder._find_ffmpeg()
        fp = placeholder._find_ffprobe(ff) if ff else ""
        if not ff or not fp:
            self.skipTest("ffmpeg/ffprobe runtime unavailable")
        with tempfile.TemporaryDirectory() as cache, patch.dict(os.environ, {
                "ANIFIN_FFMPEG": ff, "ANIFIN_PLACEHOLDER_CACHE": cache}):
            ts_path = placeholder._hls_placeholder_ts(
                "ignored", static=True, cfg={"placeholder_video_width": 640,
                                               "placeholder_video_height": 360})
            if not ts_path:
                self.skipTest("could not generate an MPEG-TS test segment")
            session = {"ph_ts": ts_path, "ph_count": 3,
                       "ph_text": "status", "subtitle_title": "title"}
            # HLS subtitles use the same 6s segment boundaries as video, so
            # VTT segment k maps to video segment k's first video PTS.
            for index in (0, 1, 2):
                seg_path = os.path.join(cache, "rewritten-%d.ts" % index)
                with open(seg_path, "wb") as stream:
                    stream.write(placeholder._hls_ts_segment_bytes(ts_path, index))
                result = subprocess.run(
                    [fp, "-v", "error", "-show_packets", "-select_streams", "v:0",
                     "-show_entries", "packet=pts", "-of", "csv=p=0",
                     "-read_intervals", "%+0.05", seg_path],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    timeout=10, env=placeholder._ffmpeg_env(fp), check=True)
                first_video_pts = next(
                    int(line.split(",", 1)[0]) for line in result.stdout.splitlines()
                    if line.split(",", 1)[0].strip().lstrip("-").isdigit()) % (1 << 33)
                vtt = placeholder._hls_subtitle_vtt(session, index)
                match = re.search(r"MPEGTS:(\d+)", vtt)
                self.assertIsNotNone(match, vtt)
                self.assertEqual(int(match.group(1)), first_video_pts)
                self.assertIn("00:00:00.000 --> 00:00:03.000", vtt)

    def test_placeholder_vtt_gzip_mime_and_head_match_get(self):
        path = "/v/placeholder/abcdef123456/S01E01/hls/sub/0.vtt"
        parsed = placeholder.parse_path("/v/placeholder/abcdef123456/S01E01")
        key = placeholder._hls_key(parsed)
        previous = placeholder._HLS_SESSIONS.get(key)
        session = {"ph_ts": "/unused/not-an-ts.ts", "ph_count": 2,
                   "ph_text": "A&B <tag>\nnext -->", "subtitle_title": "Title",
                   "base_path": "/v/placeholder/abcdef123456/S01E01", "started": time.time()}
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = session
        try:
            handlers = []
            for command in ("GET", "HEAD"):
                handler = FakeHandler(command, headers={"Accept-Encoding": "gzip"}, path=path)
                with patch.object(placeholder, "_hls_first_video_pts", return_value=127920):
                    placeholder.serve(handler, path)
                handlers.append(handler)
            get, head = handlers
            self.assertEqual(get.header("Content-Type"), "text/vtt; charset=utf-8")
            self.assertEqual(get.header("Content-Encoding"), "gzip")
            self.assertEqual(get.header("Vary"), "Accept-Encoding")
            self.assertEqual(get.header("Content-Length"), head.header("Content-Length"))
            self.assertEqual(get.sent_headers, head.sent_headers)
            self.assertEqual(head.wfile.getvalue(), b"")
            body = gzip.decompress(get.wfile.getvalue()).decode("utf-8")
            self.assertIn("MPEGTS:127920", body)
            self.assertIn("Title\nA&amp;B &lt;tag&gt;\nnext --&gt;", body)
        finally:
            with placeholder._HLS_LOCK:
                if previous is None:
                    placeholder._HLS_SESSIONS.pop(key, None)
                else:
                    placeholder._HLS_SESSIONS[key] = previous

    def test_hls_video_and_subtitle_discontinuities_match(self):
        def discontinuity_times(manifest):
            total = 0.0
            pending = False
            positions = []
            for line in manifest.splitlines():
                if line == "#EXT-X-DISCONTINUITY":
                    pending = True
                elif line.startswith("#EXTINF:"):
                    if pending:
                        positions.append(round(total, 6))
                    pending = False
                    total += float(line.split(":", 1)[1].rstrip(","))
            return positions

        session = {"started": time.time(), "ph_count": 3, "base_path": "/fixture",
                   "real_started": False, "real_segments": [], "ready_mode": "continue"}
        video = placeholder._hls_video_manifest(session)
        subtitles = placeholder._hls_subtitle_manifest(session)
        self.assertEqual(discontinuity_times(video), [])
        self.assertEqual(discontinuity_times(subtitles), [])
        session.update({"ph_count": 2, "real_segments": [("real_00000.ts", 2.0),
                                                             ("real_00001.ts", 2.0)],
                        "real_started": True, "real_target_duration": 2})
        video = placeholder._hls_video_manifest(session)
        subtitles = placeholder._hls_subtitle_manifest(session)
        self.assertEqual(discontinuity_times(video), [6.0])
        self.assertEqual(discontinuity_times(subtitles), [6.0])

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

    def test_placeholder_replay_with_real_skips_download_queue(self):
        state = {"tasks": [], "follow": [], "playback_trials": {},
                 "playback_errors": {}}
        with patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"), \
             patch.object(placeholder.C, "load", return_value=state), \
             patch.object(video_events, "request_playback") as request, \
             patch.object(placeholder, "_trigger_engine") as trigger:
            self.assertEqual(
                placeholder.on_placeholder_playback(
                    "/v/placeholder/abcdef123456/S01E01"),
                {"ok": True, "real": True})
        request.assert_not_called()
        trigger.assert_not_called()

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

    def test_hls_status_subtitle_tracks_live_percent_and_default_mode(self):
        self.assertNotIn("vod_mode", placeholder.C.DEFAULTS)
        self.assertTrue(placeholder.C.DEFAULTS["placeholder_hls_subtitles"])
        self.assertNotIn("placeholder_video_width", placeholder.C.DEFAULTS)
        self.assertNotIn("placeholder_video_height", placeholder.C.DEFAULTS)
        for cfg in ({}, {"placeholder_video_width": "bad"},
                    {"placeholder_video_width": 640, "placeholder_video_height": 360},
                    {"placeholder_video_width": 1280, "placeholder_video_height": 720},
                    {"placeholder_video_width": 640, "placeholder_video_height": 360,
                     "placeholder_hls_subtitles": False},
                    {"placeholder_video_width": 640, "placeholder_video_height": 360,
                     "placeholder_legacy_text_video": True}):
            self.assertEqual(placeholder._hls_dimensions(cfg), (3840, 2160))
        self.assertEqual(placeholder._hls_h264_level(3840, 2160), 51)
        session = {"started": time.time(), "base_path": "/v/placeholder/abcdef123456/S01E01",
                   "ph_text": "115 离线下载 42%", "subtitle_title": "《葬送的芙莉莲》第 1 集「初始」",
                   "real_done": False, "fallback": False}
        first = placeholder._hls_subtitle_vtt(session, 0)
        session["ph_text"] = "115 离线下载 53%"
        second = placeholder._hls_subtitle_vtt(session, 1)
        self.assertIn("42%", first)
        self.assertIn("《葬送的芙莉莲》第 1 集「初始」\n115 离线下载 42%", first)
        self.assertIn("53%", second)
        self.assertIn("X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0", second)
        self.assertIn("00:00:00.000 --> 00:00:03.000", second)
        self.assertNotIn("进行中", second)
        session["ready"] = True
        ready_cue = placeholder._hls_subtitle_vtt(session, 2)
        self.assertIn("视频已就绪，请重新点击播放", ready_cue)

    def test_config_load_leaves_legacy_dimension_keys_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            legacy = dict(placeholder.C.DEFAULTS)
            legacy.update(placeholder_video_width=640, placeholder_video_height=360,
                          vod_mode="wait")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(legacy, fh)
            with patch.object(placeholder.C, "CFG_PATH", cfg_path):
                loaded = placeholder.C.load()
        # Legacy 640x360 config is ignored without reading, migrating or
        # rewriting user config: placeholder output is always 4K.
        self.assertEqual((loaded.get("placeholder_video_width"),
                          loaded.get("placeholder_video_height")), (640, 360))
        self.assertNotIn("vod_mode", loaded)
        self.assertEqual(placeholder._hls_dimensions(loaded), (3840, 2160))
        # Legacy text mode / old keys are ignored for dimensions too.
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, "config.json")
            legacy = dict(placeholder.C.DEFAULTS)
            legacy.update(placeholder_video_width=640, placeholder_video_height=360,
                          placeholder_hls_subtitles=False)
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump(legacy, fh)
            with patch.object(placeholder.C, "CFG_PATH", cfg_path):
                loaded = placeholder.C.load()
        self.assertEqual((loaded.get("placeholder_video_width"),
                          loaded.get("placeholder_video_height")), (640, 360))
        self.assertEqual(placeholder._hls_dimensions(loaded), (3840, 2160))

    def test_static_hls_placeholder_uses_bundled_asset_and_silent_aac(self):
        with tempfile.TemporaryDirectory() as tmp:
            ff = os.path.join(tmp, "ffmpeg")
            Path(ff).write_bytes(b"#!/bin/sh\n")
            Path(ff).chmod(0o755)
            commands = []
            def fake_run(cmd, **_kwargs):
                commands.append(cmd)
                Path(cmd[-1]).write_bytes(b"x" * 2048)
            old_key = hashlib.sha1(("hls-ph-spinner-v8|%.1fs|%dx%d" % (
                placeholder._HLS_SEG_DURATION, 3840, 2160)).encode("utf-8")).hexdigest()
            old_path = os.path.join(tmp, "hls-ph-static-%s.ts" % old_key)
            Path(old_path).write_bytes(b"old" * 1024)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp), \
                 patch.object(placeholder.subprocess, "run", side_effect=fake_run):
                path = placeholder._hls_placeholder_ts("", static=True, cfg={})
                ignored_640 = placeholder._hls_placeholder_ts(
                    "", static=True,
                    cfg={"placeholder_video_width": 640,
                         "placeholder_video_height": 360})
                ignored_custom = placeholder._hls_placeholder_ts(
                    "", static=True,
                    cfg={"placeholder_video_width": 1280,
                         "placeholder_video_height": 720})
            self.assertTrue(path and ignored_640 and ignored_custom)
            self.assertNotEqual(path, old_path)
            self.assertEqual(ignored_640, path)
            self.assertEqual(ignored_custom, path)
            cmd = commands[0]
            self.assertNotIn("-stream_loop", cmd)
            self.assertEqual(cmd[cmd.index("-i") + 1],
                             placeholder._hls_placeholder_asset_path())
            self.assertIn("anullsrc=r=48000:cl=stereo", cmd)
            self.assertEqual(cmd[cmd.index("-map") + 1], "0:v:0")
            self.assertEqual(cmd[cmd.index("-map") + 3], "1:a:0")
            self.assertEqual(cmd[cmd.index("-t") + 1], "3")
            self.assertEqual(cmd[cmd.index("-frames:v") + 1], "72")
            self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
            self.assertIn("atrim=end=2.9", cmd[cmd.index("-af") + 1])
            self.assertIn("-muxdelay", cmd)
            self.assertIn("-muxpreload", cmd)
            self.assertNotIn("drawtext", cmd)
            expected_key = hashlib.sha1(("%s|%.1fs|%dx%d" % (
                placeholder._HLS_SPINNER_CACHE_VERSION,
                placeholder._HLS_SEG_DURATION, 3840, 2160)).encode("utf-8")).hexdigest()
            self.assertEqual(os.path.basename(path), "hls-ph-static-%s.ts" % expected_key)
            self.assertEqual(placeholder._HLS_SPINNER_CACHE_VERSION, "hls-ph-spinner-v10")
            self.assertEqual(len(commands), 1)
            self.assertEqual(
                placeholder._hls_placeholder_asset_path(),
                os.path.join(os.path.dirname(placeholder.__file__),
                             "assets", "placeholder-loop.mp4"))

    def test_placeholder_asset_file_is_bundled(self):
        asset = placeholder._hls_placeholder_asset_path()
        self.assertTrue(os.path.isfile(asset), asset)
        self.assertGreater(os.path.getsize(asset), 800 * 1024)
        with open(asset, "rb") as fh:
            header = fh.read(12)
        self.assertIn(b"ftyp", header)
        self.assertEqual(placeholder._HLS_SPINNER_CACHE_VERSION,
                         "hls-ph-spinner-v10")

    def test_placeholder_asset_ts_has_h264_high_aac_and_continuous_segments(self):
        ff = placeholder._find_ffmpeg()
        fp = placeholder._find_ffprobe(ff) if ff else ""
        if not ff or not fp:
            self.skipTest("ffmpeg/ffprobe runtime unavailable")
        with tempfile.TemporaryDirectory() as cache, \
             patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
             patch.object(placeholder, "_cache_dir", return_value=cache):
            asset_probe = subprocess.run(
                [fp, "-v", "error", "-show_entries",
                 "format=duration:stream=codec_name,profile,level,codec_type,"
                 "width,height,avg_frame_rate,nb_frames,pix_fmt",
                 "-of", "json", placeholder._hls_placeholder_asset_path()],
                capture_output=True, text=True, timeout=15, check=True)
            asset_streams = json.loads(asset_probe.stdout)["streams"]
            self.assertEqual([s["codec_type"] for s in asset_streams], ["video"])
            asset_video = asset_streams[0]
            self.assertEqual(asset_video["codec_name"], "h264")
            self.assertEqual(asset_video["profile"], "High")
            self.assertEqual(asset_video["level"], 51)
            self.assertEqual((asset_video["width"], asset_video["height"]),
                             (3840, 2160))
            self.assertEqual(asset_video["avg_frame_rate"], "24/1")
            self.assertEqual(asset_video["nb_frames"], "144")
            self.assertEqual(asset_video["pix_fmt"], "yuv420p")
            self.assertAlmostEqual(
                float(json.loads(asset_probe.stdout)["format"]["duration"]),
                6.0, places=3)
            ts_path = placeholder._hls_placeholder_ts("", static=True, cfg={})
            if not ts_path:
                self.skipTest("could not generate asset placeholder TS")
            probe = subprocess.run(
                [fp, "-v", "error", "-show_entries",
                 "stream=codec_name,profile,level,codec_type,width,height,"
                 "avg_frame_rate,pix_fmt,sample_rate,channels",
                 "-of", "json", ts_path],
                capture_output=True, text=True, timeout=15, check=True)
            streams = json.loads(probe.stdout)["streams"]
            self.assertEqual({s["codec_type"] for s in streams},
                             {"video", "audio"})
            video = next(s for s in streams if s["codec_type"] == "video")
            audio = next(s for s in streams if s["codec_type"] == "audio")
            self.assertEqual(video["codec_name"], "h264")
            self.assertEqual(video["profile"], "High")
            self.assertEqual(video["level"], placeholder._hls_h264_level(3840, 2160))
            self.assertEqual((video["width"], video["height"]), (3840, 2160))
            self.assertEqual(video["avg_frame_rate"], "24/1")
            self.assertEqual(video["pix_fmt"], "yuv420p")
            packets_count = subprocess.run(
                [fp, "-v", "error", "-select_streams", "v:0",
                 "-count_packets", "-show_entries", "stream=nb_read_packets",
                 "-of", "csv=p=0", ts_path],
                capture_output=True, text=True, timeout=15, check=True)
            counts = [line.strip() for line in packets_count.stdout.splitlines()
                      if line.strip()]
            self.assertTrue(counts)
            self.assertEqual(set(counts), {"72"})
            self.assertEqual(audio["codec_name"], "aac")
            self.assertEqual(audio["profile"], "LC")
            self.assertEqual(audio["sample_rate"], "48000")
            self.assertEqual(audio["channels"], 2)

            packets = subprocess.run(
                [fp, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "packet=pts,flags", "-of", "csv=p=0", ts_path],
                capture_output=True, text=True, timeout=15, check=True)
            key_pts = [int(line.split(",", 1)[0]) for line in packets.stdout.splitlines()
                       if ",K" in line]
            # A 3s segment starts on exactly one IDR; the next segment repeats it.
            self.assertEqual(len(key_pts), 1)

            decoded = subprocess.run(
                [ff, "-v", "error", "-i", ts_path, "-f", "null", "-"],
                capture_output=True, text=True, timeout=20)
            self.assertEqual(decoded.returncode, 0, decoded.stderr[-500:])
            self.assertNotIn("Packet corrupt", decoded.stderr)
            self.assertNotIn("Invalid", decoded.stderr)

            meta = placeholder._hls_ts_analyze(open(ts_path, "rb").read())
            self.assertIsNotNone(meta)
            step = int(round(placeholder._HLS_SEG_DURATION * 90000))
            offset = meta["first_video_pts"] - meta["min_pts"]
            blobs = []
            for index in range(3):
                blob = placeholder._hls_ts_segment_bytes(ts_path, index)
                blobs.append(blob)
                seg_path = os.path.join(cache, "asset-rw-%d.ts" % index)
                with open(seg_path, "wb") as stream:
                    stream.write(blob)
                first = subprocess.run(
                    [fp, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "packet=pts", "-of", "csv=p=0",
                     "-read_intervals", "%+0.05", seg_path],
                    capture_output=True, text=True, timeout=15, check=True)
                first_pts = int(first.stdout.splitlines()[0].split(",", 1)[0])
                self.assertEqual(first_pts, index * step + offset)
            merged = os.path.join(cache, "asset-all.ts")
            with open(merged, "wb") as stream:
                stream.write(b"".join(blobs))
            full = subprocess.run(
                [ff, "-v", "error", "-i", merged, "-f", "null", "-"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(full.returncode, 0, full.stderr[-500:])
            self.assertNotIn("Packet corrupt", full.stderr)
            self.assertNotIn("Invalid", full.stderr)

    def test_hls_text_placeholder_ignores_legacy_dimensions_and_versions_cache(self):
        """Old 640x360 keys are not read/migrated; text TS cache varies by text/version."""
        ffmpeg = os.environ.get("ANIFIN_FFMPEG") or shutil.which("ffmpeg")
        ffprobe = os.environ.get("ANIFIN_FFPROBE") or shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("real ffmpeg and ffprobe binaries are required")
        text = "正在搜索片源…"
        legacy_cfg = {"placeholder_video_width": 640, "placeholder_video_height": 360,
                      "placeholder_hls_subtitles": False}
        with tempfile.TemporaryDirectory() as cache_dir, \
             patch.object(placeholder, "_find_ffmpeg", return_value=ffmpeg), \
             patch.object(placeholder, "_find_font", return_value=""), \
             patch.object(placeholder, "_cache_dir", return_value=cache_dir):
            old_normalized = placeholder._wrap(placeholder._hls_status_text(text))
            old_key = hashlib.sha1(("hls-ph-v3-1s|" + old_normalized).encode("utf-8")).hexdigest()
            old_path = os.path.join(cache_dir, "hls-ph-%s.ts" % old_key)
            with open(old_path, "wb") as fh:
                fh.write(b"x" * 2048)
            self.assertEqual(placeholder._hls_cached_placeholder_ts(text, legacy_cfg), "")

            legacy_path = placeholder._hls_placeholder_ts(text, cfg=legacy_cfg)
            default_path = placeholder._hls_placeholder_ts(text, cfg={})
            self.assertTrue(legacy_path and os.path.isfile(legacy_path))
            self.assertEqual(legacy_path, default_path)
            self.assertNotEqual(os.path.basename(legacy_path), os.path.basename(old_path))
            self.assertEqual(placeholder._hls_cached_placeholder_ts(text, legacy_cfg), legacy_path)
            self.assertEqual(placeholder._hls_cached_placeholder_ts(text, {}), default_path)
            self.assertGreater(os.path.getsize(legacy_path), 1000)
            probe = subprocess.run([
                ffprobe, "-v", "error",
                "-show_entries", "stream=codec_name,level,width,height",
                "-of", "json", legacy_path,
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            video = next(s for s in json.loads(probe.stdout)["streams"]
                         if s.get("codec_name") == "h264")
            self.assertEqual((video["width"], video["height"]), (3840, 2160))
            self.assertEqual(video["level"], placeholder._hls_h264_level(3840, 2160))

    def test_hls_real_mp4_12s_integration(self):
        ff = os.environ.get("ANIFIN_FFMPEG") or shutil.which("ffmpeg")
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
                       "ph_ready_text": "", "fallback": False,
                       "real_done": False, "subtitles": True,
                       "ready_mode": "endlist"}
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "endlist"},
                source, "integration")
            self.assertEqual(session["real_status"], "ready")
            self.assertTrue(session["ready"])
            self.assertGreater(session["ready_at"], 0)
            self.assertEqual(session["ph_text"], "视频已就绪，请重新点击播放")
            self.assertNotIn("real_segments", session)
            video = placeholder._hls_video_manifest(session)
            subs = placeholder._hls_subtitle_manifest(session)
            self.assertNotIn("#EXT-X-ENDLIST", video)
            self.assertNotIn("#EXT-X-ENDLIST", subs)
            assert_placeholder_hls_discontinuities(self, video)
            self.assertNotIn("/hls/real/", video)
            self.assertIn("视频已就绪，请重新点击播放", placeholder._hls_subtitle_vtt(session, 0))
            session["ready_at"] = time.time() - placeholder._HLS_READY_HOLD_SECONDS - 0.1
            video = placeholder._hls_video_manifest(session)
            subs = placeholder._hls_subtitle_manifest(session)
            self.assertNotIn("#EXT-X-ENDLIST", video)
            self.assertNotIn("#EXT-X-ENDLIST", subs)
            self.assertIn("#EXTINF:3.000000,", subs)
            assert_placeholder_hls_discontinuities(self, video)
            self.assertNotIn("/hls/real/", video)
            self.assertIn("视频已就绪，请重新点击播放",
                          placeholder._hls_subtitle_vtt(session, 0))
            spinner = placeholder._hls_placeholder_ts("must not be rendered", static=True,
                                                       cfg={"placeholder_video_width": 640,
                                                            "placeholder_video_height": 360})
            spinner_again = placeholder._hls_placeholder_ts("another title must not be rendered",
                                                             static=True,
                                                             cfg={"placeholder_video_width": 640,
                                                                  "placeholder_video_height": 360})
            self.assertEqual(spinner_again, spinner)
            self.assertGreater(os.path.getsize(spinner), 100 * 1024)
            frames = subprocess.run(
                [ff, "-hide_banner", "-loglevel", "error", "-i", spinner,
                 "-map", "0:v:0", "-f", "framemd5", "-"],
                capture_output=True, text=True, check=True).stdout
            hashes = {line.rsplit(",", 1)[-1].strip() for line in frames.splitlines()
                      if line.startswith("0,")}
            self.assertGreater(len(hashes), 4)
            status_session = {"started": time.time(),
                              "ph_text": "115 离线下载 53%",
                              "subtitle_title": "《Test》第 1 集「第一集」"}
            cue = placeholder._hls_subtitle_vtt(status_session, 0)
            self.assertIn("《Test》第 1 集「第一集」\n115 离线下载 53%", cue)

    def test_hls_real_ffmpeg_continue_slicing_with_generated_source(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff) or not os.access(ff, os.X_OK):
            self.skipTest("ffmpeg unavailable")
        fp = placeholder._find_ffprobe(ff)
        if not fp or not os.path.isfile(fp):
            self.skipTest("ffprobe unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "source.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=3840x2160:r=24:d=6",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                "-t", "6", "-c:v", "libx264", "-preset", "superfast", "-crf", "30",
                "-profile:v", "high", "-level:v", "5.1", "-pix_fmt", "yuv420p",
                "-g", "24", "-c:a", "aac", "-ar", "48000", "-ac", "1",
                "-movflags", "+faststart", source,
            ], capture_output=True, text=True)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate H.264/AAC source: " +
                              gen.stderr[-200:])
            session = {"real_status": "probing", "ready_mode": "continue",
                       "base_path": "/v/placeholder/abcdef123456/S01E01",
                       "started": time.time(), "ph_count": 2,
                       "ph_text": "下载中 10%", "ph_ready_text": "下载中 10%",
                       "subtitle_title": "《Test》第 1 集", "subtitles": True,
                       "fallback": False, "real_done": False,
                       "endlist_served": False, "endlist_served_at": 0.0}
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "continue"},
                    source, "integration-continue")
            self.assertEqual(session["real_status"], "done")
            self.assertTrue(session["real_done"])
            self.assertFalse(session.get("fallback"))
            self.assertFalse(session.get("ready"))
            self.assertGreaterEqual(len(session["real_segments"]), 2)
            for name, duration in session["real_segments"]:
                fpth = os.path.join(session["real_dir"], name)
                self.assertTrue(os.path.isfile(fpth), fpth)
                self.assertGreater(os.path.getsize(fpth), 0)
                self.assertGreater(duration, 0)
            video = placeholder._hls_video_manifest(session)
            self.assertIn("#EXT-X-DISCONTINUITY", video)
            self.assertIn("/hls/real/0.ts", video)
            self.assertIn("#EXT-X-ENDLIST", video)
            master = placeholder._hls_manifest(session)
            self.assertIn("RESOLUTION=3840x2160", master)
            placeholder._hls_cleanup_session_resources(session)

    def test_hls_ts_rewrite_lays_repeated_segment_on_continuous_timeline(self):
        data = _synthetic_ts()
        meta = placeholder._hls_ts_analyze(data)
        self.assertEqual(meta["min_pts"], 126000)
        self.assertEqual(meta["max_pts"], 214170)
        self.assertEqual(meta["min_pcr"], 64920)
        self.assertEqual(meta["max_pcr"], 147420)
        seg0 = placeholder._hls_ts_rewrite(data, meta, 0)
        seg1 = placeholder._hls_ts_rewrite(data, meta, 1)
        self.assertEqual(len(seg0), len(data))
        self.assertEqual(len(seg1), len(data))
        a0 = placeholder._hls_ts_analyze(seg0)
        a1 = placeholder._hls_ts_analyze(seg1)
        self.assertEqual((a0["min_pts"], a0["max_pts"]), (0, 88170))
        self.assertEqual((a0["min_pcr"], a0["max_pcr"]), (0, 82500))
        step = int(placeholder._HLS_SEG_DURATION * 90000)
        self.assertEqual((a1["min_pts"], a1["max_pts"]),
                         (step, step + 88170))
        self.assertEqual((a1["min_pcr"], a1["max_pcr"]),
                         (step, step + 82500))

        def payload_ccs(blob):
            out = []
            for off in range(0, len(blob), 188):
                if blob[off] != 0x47:
                    continue
                pid = ((blob[off + 1] & 0x1f) << 8) | blob[off + 2]
                afc = (blob[off + 3] >> 4) & 3
                if pid == 0x100 and (afc & 1):
                    out.append(blob[off + 3] & 0x0f)
            return out

        self.assertEqual(payload_ccs(seg0), [0, 1])
        self.assertEqual(payload_ccs(seg1), [2, 3])
        self.assertEqual(placeholder._hls_ts_rewrite(b"not-ts", None, 3), b"not-ts")

    def test_hls_ts_rewrite_shifts_pts_and_dts_together(self):
        data = _synthetic_ts(with_dts=True)
        meta = placeholder._hls_ts_analyze(data)
        self.assertEqual(meta["min_pts"], 190000)
        self.assertEqual(meta["max_pts"], 200000)
        self.assertEqual(meta["first_video_pts"], 200000)
        step = int(placeholder._HLS_SEG_DURATION * 90000)

        def pes_clocks(blob):
            clocks = []
            for off in range(0, len(blob), 188):
                if blob[off] != 0x47:
                    continue
                afc = (blob[off + 3] >> 4) & 3
                if not ((blob[off + 1] & 0x40) and (afc & 1)):
                    continue
                pos = off + 4
                if afc & 2:
                    pos = off + 5 + blob[off + 4]
                payload = blob[pos:off + 188]
                if payload[0:3] != b"\x00\x00\x01":
                    continue
                flags = (payload[7] >> 6) & 3
                if flags == 3:
                    clocks.append((
                        (payload[9] >> 4) & 0x0f,
                        placeholder._hls_ts_read_clock(payload[9:14]),
                        (payload[14] >> 4) & 0x0f,
                        placeholder._hls_ts_read_clock(payload[14:19]),
                    ))
            return clocks

        seg0 = placeholder._hls_ts_rewrite(data, meta, 0)
        seg1 = placeholder._hls_ts_rewrite(data, meta, 1)
        self.assertEqual(pes_clocks(seg0), [(3, 10000, 1, 0)])
        self.assertEqual(pes_clocks(seg1),
                         [(3, step + 10000, 1, step)])

    def test_hls_continue_fallback_never_endlists_and_real_media_ends(self):
        """Regression {{SECRET_4q6s3f8a}} / v2.1.126: continue mode must keep
        the placeholder playlist alive forever when no real segment is
        published, and only emit ENDLIST after real media was published."""
        base = "/v/placeholder/abcdef123456/S01E01"
        now = time.time()
        seg = placeholder._HLS_SEG_DURATION

        def count_ph(body):
            return body.count("#EXTINF:%.3f," % seg)

        # continue/ready without real segments never ends and keeps growing.
        session = {"base_path": base, "started": now - 6.1, "ph_count": 2,
                   "ready_mode": "continue", "ready": True, "ready_at": now,
                   "subtitles": True,
                   "ph_text": "视频已就绪，请重新点击播放",
                   "ph_ready_text": "视频已就绪，请重新点击播放"}
        body = placeholder._hls_video_manifest(session)
        self.assertNotIn("#EXT-X-ENDLIST", body)
        self.assertEqual(count_ph(body), 4)
        session["started"] = now - 20.0
        body = placeholder._hls_video_manifest(session)
        self.assertNotIn("#EXT-X-ENDLIST", body)
        self.assertEqual(count_ph(body), 8)
        session["started"] = now - 6.1
        session["ready_at"] = now - placeholder._HLS_READY_HOLD_SECONDS - 0.1
        body = placeholder._hls_video_manifest(session)
        self.assertNotIn("#EXT-X-ENDLIST", body)
        self.assertEqual(count_ph(body), 8)
        subs = placeholder._hls_subtitle_manifest(session)
        self.assertNotIn("#EXT-X-ENDLIST", subs)
        self.assertEqual(subs.count("#EXTINF:3.000000,"), 8)

        # continue fallback / real_done without real segments keep the
        # placeholder growing (infinite placeholder; no auto-next).
        for flag in ("fallback", "real_done"):
            held = {"base_path": base, "started": now - 30.0,
                    "ph_count": 2, "ready_mode": "continue",
                    flag: True, "subtitles": True}
            first = placeholder._hls_video_manifest(held)
            self.assertNotIn("#EXT-X-ENDLIST", first)
            self.assertEqual(count_ph(first), 12)
            held["started"] = now - 100.0
            later = placeholder._hls_video_manifest(held)
            self.assertNotIn("#EXT-X-ENDLIST", later)
            self.assertEqual(count_ph(later), 35)
            self.assertNotIn("#EXT-X-ENDLIST",
                             placeholder._hls_subtitle_manifest(held))

        # Real media actually published: ENDLIST is allowed and freezes span.
        ended = {"base_path": base, "started": now - 100.0, "ph_count": 2,
                 "ready_mode": "continue", "real_done": True,
                 "real_segments": [("real_00000.m4s", 2.0)],
                 "subtitles": True, "real_segment_format": "fmp4"}
        first = placeholder._hls_video_manifest(ended)
        self.assertIn("#EXT-X-ENDLIST", first)
        self.assertEqual(count_ph(first), 2)
        self.assertIn("/hls/real/", first)
        # Once ENDLIST was served the playlist must never grow again.
        served = {"base_path": base, "started": now - 100.0,
                  "ph_count": 2, "endlist_served": True, "subtitles": True}
        first = placeholder._hls_video_manifest(served)
        self.assertIn("#EXT-X-ENDLIST", first)
        self.assertEqual(count_ph(first), 2)
        # PR #59 endlist hold mode keeps growing the placeholder playlist (so
        # the spinner and ready prompt stay alive) and never emits ENDLIST.
        hold = {"base_path": base, "started": now - 30.0, "ph_count": 2,
                "ready_mode": "endlist", "ready": True,
                "ready_at": now - placeholder._HLS_READY_HOLD_SECONDS - 1,
                "subtitles": True}
        held = placeholder._hls_video_manifest(hold)
        self.assertNotIn("#EXT-X-ENDLIST", held)
        self.assertEqual(count_ph(held), 12)
        self.assertNotIn("#EXT-X-ENDLIST",
                         placeholder._hls_subtitle_manifest(hold))
        hold["started"] = now - 36.0
        self.assertEqual(count_ph(placeholder._hls_video_manifest(hold)), 14)
        fallback = {"base_path": base, "started": now - 30.0, "ph_count": 2,
                    "ready_mode": "endlist", "fallback": True, "real_done": True,
                    "ready": True, "subtitles": True}
        fallback_body = placeholder._hls_video_manifest(fallback)
        self.assertNotIn("#EXT-X-ENDLIST", fallback_body)
        self.assertEqual(count_ph(fallback_body), 12)

    def test_legacy_text_base_switch_keeps_ts_cc_continuous(self):
        base_path = "/v/placeholder/abcdef123456/S01E01"
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "text-a.ts"
            b = Path(tmp) / "text-b.ts"
            raw = _synthetic_ts()
            a.write_bytes(raw)
            # Different base TS with a different per-PID payload packet count.
            b.write_bytes(raw + raw[188:376])
            session = {"ph_ts": str(a), "ph_count": 3, "subtitles": False,
                       "ph_text": "下载中 10%", "ph_ready_text": "下载中 10%",
                       "base_path": base_path, "started": time.time()}

            def fetch(index):
                handler = FakeHandler()
                with patch.object(placeholder, "_hls_session",
                                  return_value=session):
                    placeholder.serve(handler, base_path + "/hls/ph/%d.ts" % index)
                self.assertEqual(handler.responses, [200])
                return handler.wfile.getvalue()

            def payload_ccs(blob):
                out = []
                for off in range(0, len(blob), 188):
                    if blob[off] != 0x47:
                        continue
                    pid = ((blob[off + 1] & 0x1f) << 8) | blob[off + 2]
                    if pid == 0x100 and ((blob[off + 3] >> 4) & 1):
                        out.append(blob[off + 3] & 0x0f)
                return out

            seg0 = fetch(0)
            self.assertEqual(payload_ccs(seg0), [0, 1])
            session["ph_ts"] = str(b)
            session["ph_text"] = "下载中 50%"
            session["ph_ready_text"] = "下载中 50%"
            seg1 = fetch(1)
            self.assertEqual(payload_ccs(seg1), [2, 3, 4])
            seg2 = fetch(2)
            self.assertEqual(payload_ccs(seg2), [5, 6, 7])
            # Retrying an already planned segment returns the same CC start.
            self.assertEqual(payload_ccs(fetch(1)), [2, 3, 4])

    def test_real_generated_placeholder_ts_rewrites_continuously(self):
        ff = placeholder._find_ffmpeg()
        fp = placeholder._find_ffprobe(ff) if ff else ""
        if not ff or not fp:
            self.skipTest("ffmpeg/ffprobe runtime unavailable")
        with tempfile.TemporaryDirectory() as cache, patch.dict(os.environ, {
                "ANIFIN_FFMPEG": ff, "ANIFIN_PLACEHOLDER_CACHE": cache}):
            ts_path = placeholder._hls_placeholder_ts(
                "ignored", static=True, cfg={"placeholder_video_width": 640,
                                               "placeholder_video_height": 360})
            if not ts_path:
                self.skipTest("could not generate an MPEG-TS test segment")
            with open(ts_path, "rb") as stream:
                meta = placeholder._hls_ts_analyze(stream.read())
            self.assertIsNotNone(meta)
            self.assertIsNotNone(meta["first_video_pts"])
            step = int(round(placeholder._HLS_SEG_DURATION * 90000))
            offset = meta["first_video_pts"] - meta["min_pts"]
            blobs = []
            for index in range(3):
                blob = placeholder._hls_ts_segment_bytes(ts_path, index)
                blobs.append(blob)
                seg_path = os.path.join(cache, "rewritten-%d.ts" % index)
                with open(seg_path, "wb") as stream:
                    stream.write(blob)
                result = subprocess.run(
                    [fp, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "packet=pts", "-of", "csv=p=0",
                     "-read_intervals", "%+0.05", seg_path],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    timeout=10, env=placeholder._ffmpeg_env(fp), check=True)
                first_video_pts = next(
                    int(line.split(",", 1)[0]) for line in result.stdout.splitlines()
                    if line.split(",", 1)[0].strip().lstrip("-").isdigit()) % (1 << 33)
                self.assertEqual(
                    first_video_pts,
                    (index * step + offset) % (1 << 33))
                self.assertEqual(
                    placeholder._hls_placeholder_vtt_pts(ts_path, index),
                    first_video_pts)
            merged = os.path.join(cache, "all.ts")
            with open(merged, "wb") as stream:
                stream.write(b"".join(blobs))
            decoded = subprocess.run(
                [ff, "-v", "error", "-i", merged, "-f", "null", "-"],
                capture_output=True, text=True, timeout=15)
            self.assertEqual(decoded.returncode, 0, decoded.stderr[-500:])
            self.assertNotIn("Packet corrupt", decoded.stderr)
            self.assertNotIn("Invalid", decoded.stderr)

    def test_hls_placeholder_segment_serves_rewritten_ts_and_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts = Path(tmp) / "synthetic.ts"
            ts.write_bytes(_synthetic_ts())
            session = {"ph_ts": str(ts), "ph_text": "x", "ph_ready_text": "",
                       "ph_pending_text": "", "subtitles": True}
            handler = FakeHandler()
            with patch.object(placeholder, "_hls_session", return_value=session):
                placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01/hls/ph/1.ts")
            expected = placeholder._hls_ts_segment_bytes(str(ts), 1)
            self.assertEqual(handler.responses, [200])
            self.assertEqual(handler.wfile.getvalue(), expected)
            self.assertNotEqual(expected, ts.read_bytes())
            head = FakeHandler(command="HEAD")
            with patch.object(placeholder, "_hls_session", return_value=session):
                placeholder.serve(head, "/v/placeholder/abcdef123456/S01E01/hls/ph/1.ts")
            self.assertEqual(head.responses, [200])
            self.assertEqual(head.header("Content-Length"), str(len(expected)))
            ranged = FakeHandler(headers={"Range": "bytes=0-187"})
            with patch.object(placeholder, "_hls_session", return_value=session):
                placeholder.serve(ranged, "/v/placeholder/abcdef123456/S01E01/hls/ph/1.ts")
            self.assertEqual(ranged.responses, [206])
            self.assertEqual(ranged.wfile.getvalue(), expected[:188])
            self.assertEqual(ranged.header("Content-Range"),
                             "bytes 0-187/%d" % len(expected))

    def test_hls_6s_video_and_subtitle_playlist_aligned_cadence(self):
        base = "/v/placeholder/abcdef123456/S01E01"
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            ts = Path(tmp) / "synthetic.ts"
            ts.write_bytes(_synthetic_ts())
            session = {"base_path": base, "started": now, "ph_count": 2,
                       "ph_text": "下载中 10%", "ph_ready_text": "下载中 10%",
                       "subtitle_title": "《Test》第 1 集", "subtitles": True,
                       "real_segments": [], "real_done": False, "fallback": False,
                       "ph_ts": str(ts)}
            video = placeholder._hls_video_manifest(session)
            subs = placeholder._hls_subtitle_manifest(session)
            # Apple HLS 5.5/5.6: live subtitle rendition shares the video
            # target duration, segment duration and content span.
            self.assertIn("#EXT-X-TARGETDURATION:3", video)
            self.assertIn("#EXT-X-TARGETDURATION:3", subs)
            self.assertEqual(video.count("#EXTINF:3.000,"), 2)
            self.assertEqual(subs.count("#EXTINF:3.000000,"), 2)
            self.assertNotIn("#EXT-X-DISCONTINUITY", video)
            self.assertNotIn("#EXT-X-DISCONTINUITY", subs)

            session["started"] = time.time() - 3.2
            subs3 = placeholder._hls_subtitle_manifest(session)
            self.assertEqual(subs3.count("#EXTINF:3.000000,"), 3)
            session["ph_text"] = "下载中 50%"
            self.assertIn("下载中 50%", placeholder._hls_subtitle_vtt(session, 1))
            session["started"] = time.time() - 7.2
            video7 = placeholder._hls_video_manifest(session)
            self.assertEqual(video7.count("#EXTINF:3.000,"), 4)
            self.assertNotIn("#EXT-X-DISCONTINUITY", video7)
            subs7 = placeholder._hls_subtitle_manifest(session)
            self.assertIn("#EXT-X-TARGETDURATION:3", subs7)
            self.assertEqual(subs7.count("#EXTINF:3.000000,"), 4)
            session["ph_text"] = "下载中 90%"
            cue = placeholder._hls_subtitle_vtt(session, 2)
            self.assertIn("下载中 90%", cue)
            self.assertIn("MPEGTS:540000", cue)
            self.assertIn("00:00:00.000 --> 00:00:03.000", cue)

    def test_hls_real_fmp4_stream_publishes_progressively(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init = _synthetic_fmp4_init()
            seg0 = _synthetic_fmp4_fragment(0, 24576)
            seg1 = _synthetic_fmp4_fragment(24576, 43008)
            seg2 = _synthetic_fmp4_fragment(67584, 24576)
            (root / "p0.bin").write_bytes(init + seg0)
            (root / "p1.bin").write_bytes(seg1)
            (root / "p2.bin").write_bytes(seg2)
            ff = root / "ffmpeg"
            ff.write_text(
                "#!/bin/sh\n"
                "d=$(dirname \"$0\")\n"
                "cat \"$d/p0.bin\"\n"
                "sleep 0.4\n"
                "cat \"$d/p1.bin\"\n"
                "sleep 0.4\n"
                "cat \"$d/p2.bin\"\n",
                encoding="utf-8")
            ff.chmod(0o755)
            base = "/v/placeholder/abcdef123456/S01E01"
            key = placeholder._hls_key(placeholder.parse_path(base))
            session = {
                "key": key, "base_path": base, "work_id": "abcdef123456",
                "season": 1, "episode": 1, "movie": False,
                "started": time.time(), "last_seen": time.time(),
                "ph_count": 2, "ph_text": "waiting", "subtitles": True,
                "fmp4_media": True, "real_status": "probing",
                "ready_mode": "fmp4", "real_segments": [], "fallback": False,
                "real_done": False, "real_started": False,
                "real_target_duration": 1, "endlist_served": False,
                "endlist_served_at": 0.0, "real_stream_info": {},
                "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            done = threading.Event()
            def run_worker():
                try:
                    placeholder._hls_real_worker(
                        session, {"placeholder_hls_ready_mode": "fmp4"},
                        "http://x/real", "trace")
                finally:
                    done.set()
            with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
                 patch.object(placeholder, "_hls_source_url", return_value="src"), \
                 patch.object(placeholder, "_hls_probe_source", return_value={
                     "ok": True, "duration": 7.5, "codec_name": "h264",
                     "audio_streams": 1, "width": 1920, "height": 1080}), \
                 patch.object(placeholder, "_cache_dir", return_value=str(root)):
                worker = threading.Thread(target=run_worker, daemon=True)
                worker.start()
                saw_partial = False
                seen_counts = []
                deadline = time.monotonic() + 5
                while not done.is_set():
                    body = placeholder._hls_video_manifest(session)
                    self.assertIn("#EXT-X-TARGETDURATION:12", body)
                    urls = [line for line in body.splitlines()
                            if "/hls/real/" in line and not line.startswith("#")]
                    idxs = [int(re.search(r"/hls/real/(\d+)\.m4s", url).group(1))
                            for url in urls]
                    self.assertEqual(idxs, list(range(len(idxs))))
                    seen_counts.append(len(idxs))
                    if len(idxs) == 1 and not session.get("real_done"):
                        saw_partial = True
                        self.assertIn("#EXT-X-DISCONTINUITY", body)
                        self.assertIn('#EXT-X-MAP:URI="%s/hls/real/init.mp4"' % base, body)
                        self.assertNotIn("#EXT-X-ENDLIST", body)
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                worker.join(2)
            self.assertTrue(saw_partial, "first fragment was not exposed before completion")
            self.assertEqual(sorted(seen_counts), seen_counts)
            self.assertEqual(session["real_status"], "done")
            self.assertTrue(session["real_done"])
            self.assertFalse(session["fallback"])
            self.assertEqual([name for name, _duration in session["real_segments"]],
                             ["real_00000.m4s", "real_00001.m4s", "real_00002.m4s"])
            self.assertEqual([round(duration, 3)
                              for _name, duration in session["real_segments"]],
                             [2.0, 3.5, 2.0])
            body = placeholder._hls_video_manifest(session)
            self.assertIn("#EXT-X-TARGETDURATION:12", body)
            self.assertIn("#EXT-X-ENDLIST", body)
            self.assertIn("#EXTINF:2.000,", body)
            self.assertIn("#EXTINF:3.500,", body)
            seg = FakeHandler(headers={"Range": "bytes=0-3"})
            placeholder.serve(seg, base + "/hls/real/0.m4s")
            self.assertEqual(seg.responses, [206])
            self.assertEqual(seg.header("Content-Type"), "video/mp4")
            self.assertEqual(seg.wfile.getvalue(), seg0[:4])
            self.assertTrue(seg.header("Content-Range").startswith("bytes 0-3/"))
            init_resp = FakeHandler(command="HEAD")
            placeholder.serve(init_resp, base + "/hls/real/init.mp4")
            self.assertEqual(init_resp.responses, [200])
            self.assertEqual(init_resp.header("Content-Length"), str(len(init)))
            self.assertEqual(init_resp.wfile.getvalue(), b"")

    def test_hls_real_fmp4_worker_with_real_ffmpeg(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "src.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:d=6",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
                "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                "-shortest", source,
            ], capture_output=True, text=True)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate H.264/AAC source: " +
                              gen.stderr[-200:])
            base = "/v/placeholder/abcdef123456/S01E01"
            key = placeholder._hls_key(placeholder.parse_path(base))
            session = {
                "key": key, "base_path": base, "work_id": "abcdef123456",
                "season": 1, "episode": 1, "movie": False,
                "started": time.time(), "last_seen": time.time(),
                "ph_count": 2, "ph_text": "waiting", "subtitles": True,
                "subtitle_title": "《Test》第 1 集",
                "fmp4_media": True, "real_status": "probing",
                "ready_mode": "fmp4", "real_segments": [], "fallback": False,
                "real_done": False, "real_started": False,
                "real_target_duration": 1, "endlist_served": False,
                "endlist_served_at": 0.0, "real_stream_info": {},
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    source, "integration-fmp4")
            self.assertEqual(session["real_status"], "done")
            self.assertTrue(session["real_done"])
            self.assertFalse(session["fallback"])
            segments = session["real_segments"]
            self.assertGreaterEqual(len(segments), 2)
            rdir = session["real_dir"]
            init_path = os.path.join(rdir, "init.mp4")
            self.assertTrue(os.path.isfile(init_path))
            tracks, _defaults = placeholder._hls_mp4_parse_init(
                Path(init_path).read_bytes())
            self.assertEqual({info["handler"] for info in tracks.values()},
                             {b"vide", b"soun"})
            for index, (name, duration) in enumerate(segments):
                self.assertEqual(name, "real_%05d.m4s" % index)
                self.assertTrue(os.path.isfile(os.path.join(rdir, name)))
                self.assertGreater(duration, 0)
                self.assertLessEqual(duration, 4.1)
            body = placeholder._hls_video_manifest(session)
            self.assertIn("#EXT-X-MAP:URI=\"%s/hls/real/init.mp4\"" % base, body)
            self.assertIn("#EXT-X-ENDLIST", body)
            target = int(re.search(r"#EXT-X-TARGETDURATION:(\d+)", body).group(1))
            max_duration = max(duration for _name, duration in segments)
            self.assertGreaterEqual(target, max(3, math.ceil(max_duration)))
            playback = [base + "/hls/real/%d.m4s" % index
                        for index in range(len(segments))]
            for url in playback:
                self.assertIn(url, body)
            merged = os.path.join(tmp, "merged.mp4")
            with open(merged, "wb") as out:
                out.write(Path(init_path).read_bytes())
                for name, _duration in segments:
                    out.write(Path(os.path.join(rdir, name)).read_bytes())
            decoded = subprocess.run([ff, "-v", "error", "-i", merged, "-f", "null", "-"],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(decoded.returncode, 0, decoded.stderr[-500:])
            self.assertNotIn("Invalid data", decoded.stderr)
            ranged = FakeHandler(headers={"Range": "bytes=4-11"})
            placeholder.serve(ranged, base + "/hls/real/0.m4s")
            self.assertEqual(ranged.responses, [206])
            sample = Path(os.path.join(rdir, segments[0][0])).read_bytes()
            self.assertEqual(ranged.wfile.getvalue(), sample[4:12])
            self.assertEqual(ranged.header("Content-Range"),
                             "bytes 4-11/%d" % len(sample))

    def test_placeholder_fmp4_two_halves_loop_and_timestamps(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff):
                init = os.path.join(tmp, "init.mp4")
                for index, (offset, source_offset) in enumerate(
                        ((0.0, 0.0), (3.0, 3.0), (6.0, 0.0))):
                    self.assertTrue(placeholder._hls_make_fmp4(
                        placeholder._hls_placeholder_asset_path(), init,
                        os.path.join(tmp, "%d.m4s" % index),
                        offset=offset, source_offset=source_offset,
                        limit_duration=3.0,
                        silent_audio=True, timeout=30))
            init_data = Path(init).read_bytes()
            tracks, defaults = placeholder._hls_mp4_parse_init(init_data)
            self.assertEqual({info["handler"] for info in tracks.values()},
                             {b"vide", b"soun"})
            self.assertNotIn(b"sbtl", {info["handler"] for info in tracks.values()})
            self.assertTrue(any(info["handler"] == b"vide" for info in tracks.values()))
            video_track = next(tid for tid, info in tracks.items()
                               if info["handler"] == b"vide")
            timescale = tracks[video_track]["timescale"]
            seg_paths = [os.path.join(tmp, "%d.m4s" % index) for index in range(3)]
            durations = []
            for index, seg_path in enumerate(seg_paths):
                data = Path(seg_path).read_bytes()
                durations.append(placeholder._hls_mp4_fragment_duration(
                    data, tracks, defaults))
                found = None
                for kind, body, end in placeholder._hls_mp4_children(data, 0, len(data)):
                    if kind != b"moof":
                        continue
                    for k2, b2, e2 in placeholder._hls_mp4_children(data, body, end):
                        if k2 != b"traf":
                            continue
                        tid = None
                        tfdt = None
                        for k3, b3, e3 in placeholder._hls_mp4_children(data, b2, e2):
                            if k3 == b"tfhd":
                                tid = struct.unpack_from(">I", data, b3 + 4)[0]
                            elif k3 == b"tfdt":
                                version = data[b3]
                                tfdt = (struct.unpack_from(">Q", data, b3 + 4)[0]
                                        if version == 1 else
                                        struct.unpack_from(">I", data, b3 + 4)[0])
                        if tid == video_track:
                            found = tfdt
                self.assertEqual(found, int(round(index * 3.0 * timescale)))
            for duration in durations:
                self.assertAlmostEqual(duration, 3.0, delta=0.08)
            fp = placeholder._find_ffprobe(ff)
            if not fp:
                self.skipTest("ffprobe unavailable")
            asset_packets = subprocess.run(
                [fp, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0",
                 placeholder._hls_placeholder_asset_path()],
                capture_output=True, text=True, timeout=30, check=True).stdout
            asset_keys = [round(float(line.split(",", 1)[0]), 3)
                          for line in asset_packets.splitlines()
                          if ",K" in line]
            self.assertEqual(asset_keys, [0.0, 3.0])
            for index, seg_path in enumerate(seg_paths):
                joined = os.path.join(tmp, "joined-%d.mp4" % index)
                Path(joined).write_bytes(init_data + Path(seg_path).read_bytes())
                first_packet = subprocess.run(
                    [fp, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0",
                     "-read_intervals", "%+0.02", joined],
                    capture_output=True, text=True, timeout=30, check=True).stdout
                first = first_packet.strip().splitlines()[0]
                self.assertIn("K", first.split(",", 1)[1], first)
            merged = os.path.join(tmp, "merged.mp4")
            with open(merged, "wb") as out:
                out.write(init_data)
                for seg_path in seg_paths:
                    out.write(Path(seg_path).read_bytes())
            decoded = subprocess.run([ff, "-v", "error", "-i", merged, "-f", "null", "-"],
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(decoded.returncode, 0, decoded.stderr[-500:])
            self.assertNotIn("Invalid data", decoded.stderr)


    def test_hls_real_fmp4_oversize_fragment_falls_back_before_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init = _synthetic_fmp4_init()
            oversize = _synthetic_fmp4_fragment(
                0, int((placeholder._HLS_FMP4_TARGET_DURATION + 1) * 12288))
            (root / "part.bin").write_bytes(init + oversize)
            ff = root / "ffmpeg"
            ff.write_text(
                "#!/bin/sh\ncat \"$(dirname \"$0\")/part.bin\"\n",
                encoding="utf-8")
            ff.chmod(0o755)
            base = "/v/placeholder/abcdef123456/S01E01"
            key = placeholder._hls_key(placeholder.parse_path(base))
            session = {
                "key": key, "base_path": base, "work_id": "abcdef123456",
                "season": 1, "episode": 1, "movie": False,
                "started": time.time(), "last_seen": time.time(),
                "ph_count": 2, "ph_text": "waiting", "subtitles": True,
                "fmp4_media": True, "real_status": "probing",
                "ready_mode": "fmp4", "real_segments": [], "fallback": False,
                "real_done": False, "real_started": False,
                "real_target_duration": 1, "endlist_served": False,
                "endlist_served_at": 0.0, "real_stream_info": {},
                "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
                 patch.object(placeholder, "_hls_source_url", return_value="src"), \
                 patch.object(placeholder, "_hls_probe_source", return_value={
                     "ok": True, "duration": 20.0, "codec_name": "h264",
                     "audio_streams": 1}), \
                 patch.object(placeholder, "_cache_dir", return_value=str(root)):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    "http://x/real", "trace")
            self.assertEqual(session["real_status"], "failed")
            self.assertTrue(session["fallback"])
            self.assertTrue(session["real_done"])
            self.assertEqual(session.get("real_segments"), [])
            self.assertIn("exceeds target duration",
                          session.get("real_error") or "")
            body = placeholder._hls_video_manifest(session)
            self.assertIn("#EXT-X-TARGETDURATION:12", body)
            self.assertNotIn("/hls/real/", body)

    def test_hls_real_fmp4_long_gop_is_keyframe_aligned_and_target_stable(self):
        ff = placeholder._find_ffmpeg()
        fp = placeholder._find_ffprobe(ff) if ff else ""
        if not ff or not os.path.isfile(ff) or not fp or not os.path.isfile(fp):
            self.skipTest("ffmpeg/ffprobe unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "long-gop.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=25:d=12",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=12",
                "-t", "12", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                "-g", "250", "-keyint_min", "250", "-sc_threshold", "0",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                "-shortest", source,
            ], capture_output=True, text=True)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate long-GOP source: " +
                              gen.stderr[-200:])
            base = "/v/placeholder/abcdef123456/S01E01"
            key = placeholder._hls_key(placeholder.parse_path(base))
            session = {
                "key": key, "base_path": base, "work_id": "abcdef123456",
                "season": 1, "episode": 1, "movie": False,
                "started": time.time(), "last_seen": time.time(),
                "ph_count": 2, "ph_text": "waiting", "subtitles": True,
                "fmp4_media": True, "real_status": "probing",
                "ready_mode": "fmp4", "real_segments": [], "fallback": False,
                "real_done": False, "real_started": False,
                "real_target_duration": 1, "endlist_served": False,
                "endlist_served_at": 0.0, "real_stream_info": {},
                "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            initial = placeholder._hls_video_manifest(session)
            self.assertIn("#EXT-X-TARGETDURATION:12", initial)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    source, "integration-long-gop")
            self.assertEqual(session["real_status"], "done")
            self.assertFalse(session["fallback"])
            segments = session["real_segments"]
            self.assertGreaterEqual(len(segments), 2)
            body = placeholder._hls_video_manifest(session)
            self.assertIn("#EXT-X-TARGETDURATION:12", body)
            rdir = session["real_dir"]
            init_path = os.path.join(rdir, "init.mp4")
            init_data = Path(init_path).read_bytes()
            for index, (_name, duration) in enumerate(segments):
                self.assertLessEqual(duration, placeholder._HLS_FMP4_TARGET_DURATION)
                name = "real_%05d.m4s" % index
                joined = os.path.join(tmp, "long-%d.mp4" % index)
                Path(joined).write_bytes(
                    init_data + Path(os.path.join(rdir, name)).read_bytes())
                first_packet = subprocess.run(
                    [fp, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0",
                     "-read_intervals", "%+0.02", joined],
                    capture_output=True, text=True, timeout=30, check=True).stdout
                first = first_packet.strip().splitlines()[0]
                self.assertIn("K", first.split(",", 1)[1], first)

    def test_hls_legacy_config_with_fmp4_real_uses_mp4_urls_and_content_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = "/v/placeholder/abcdef123456/S01E01"
            key = placeholder._hls_key(placeholder.parse_path(base))
            ph_ts = root / "ph.ts"
            ph_ts.write_bytes(b"ts-placeholder")
            rdir = root / "real"
            rdir.mkdir()
            init_bytes = _synthetic_fmp4_init()
            seg_bytes = _synthetic_fmp4_fragment(0, 24576)
            (rdir / "init.mp4").write_bytes(init_bytes)
            (rdir / "real_00000.m4s").write_bytes(seg_bytes)
            session = {
                "key": key, "base_path": base, "started": time.time(),
                "ph_count": 2, "ph_ts": str(ph_ts), "subtitles": False,
                "fmp4_media": False, "real_format": "fmp4",
                "real_segment_format": "fmp4", "real_dir": str(rdir),
                "real_segments": [("real_00000.m4s", 2.0)],
                "real_started": True, "subtitle_title": "Test",
                "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            manifest = placeholder._hls_video_manifest(session)
            self.assertIn(base + "/hls/ph/0.ts", manifest)
            self.assertNotIn(base + "/hls/ph/0.m4s", manifest)
            self.assertIn('#EXT-X-MAP:URI="%s/hls/real/init.mp4"' % base, manifest)
            self.assertIn(base + "/hls/real/0.m4s", manifest)
            self.assertNotIn(base + "/hls/real/0.ts", manifest)
            self.assertIn("#EXT-X-TARGETDURATION:12", manifest)
            for path, expected, content_type in (
                    (base + "/hls/ph/0.ts", b"ts-placeholder", "video/mp2t"),
                    (base + "/hls/real/init.mp4", init_bytes, "video/mp4"),
                    (base + "/hls/real/0.m4s", seg_bytes, "video/mp4")):
                handler = FakeHandler()
                placeholder.serve(handler, path)
                self.assertEqual(handler.responses, [200], path)
                self.assertEqual(handler.header("Content-Type"), content_type, path)
                self.assertEqual(handler.wfile.getvalue(), expected, path)
            # Legacy continue + fMP4 placeholder: TS real segments remain
            # video/mp2t (not video/mp4 just because the placeholder is fMP4).
            ts_dir = root / "continue-real"
            ts_dir.mkdir()
            (ts_dir / "real_00000.ts").write_bytes(b"ts-real")
            continue_session = {
                "key": key, "base_path": base, "started": time.time(),
                "ph_count": 1, "subtitles": True, "fmp4_media": True,
                "real_format": "mpegts", "real_segment_format": "mpegts",
                "real_dir": str(ts_dir), "real_segments": [("real_00000.ts", 2.0)],
                "real_started": True, "subtitle_title": "Test",
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = continue_session
            ts_handler = FakeHandler()
            placeholder.serve(ts_handler, base + "/hls/real/0.ts")
            self.assertEqual(ts_handler.responses, [200])
            self.assertEqual(ts_handler.header("Content-Type"), "video/mp2t")
            self.assertEqual(ts_handler.wfile.getvalue(), b"ts-real")

    def test_hls_fmp4_target_duration_stays_fixed_and_rejects_oversize_fragment(self):
        base = "/v/placeholder/abcdef123456/S01E01"
        key = placeholder._hls_key(placeholder.parse_path(base))
        session = {
            "key": key, "base_path": base, "started": time.time(),
            "ph_count": 2, "subtitles": True, "fmp4_media": True,
            "real_segment_format": "fmp4", "real_segments": [],
            "real_started": False, "ready_mode": "fmp4",
            "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
        }
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = session
        self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
        before = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-TARGETDURATION:12", before)
        session["real_segments"] = [("real_00000.m4s", 3.2)]
        after = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-TARGETDURATION:12", after)
        self.assertIn("#EXTINF:3.200,", after)


class PlaceholderServeTest(unittest.TestCase):
    def setUp(self):
        placeholder._HLS_SESSIONS.clear()
        self.addCleanup(placeholder._HLS_SESSIONS.clear)
        self._cached_ts = patch.object(placeholder, "_hls_cached_placeholder_ts", return_value="")
        self._cached_ts.start()
        self.addCleanup(self._cached_ts.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_serve_invalid_path_status_error_uses_hls_and_real_redirect(self):
        h = FakeHandler()
        placeholder.serve(h, "/bad/path")
        self.assertEqual(h.errors, [404])
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = {"timing": {"placeholder_wait_seconds": 0,
                          "placeholder_request_seconds": 20}}
        h2 = FakeHandler(command="GET")
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for", side_effect=RuntimeError("boom")), \
             patch.object(placeholder.library, "catalog_entry", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h2, "/v/placeholder/abcdef123456/S01E01")
        self.assertEqual(h2.responses, [200])
        self.assertEqual(h2.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")
        self.assertIn("#EXTM3U", h2.wfile.getvalue().decode())
        placeholder._HLS_SESSIONS.clear()
        h3 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            placeholder.serve(h3, "/v/placeholder/abcdef123456/S01E01",
                              redirect_url=lambda u: "signed:" + u)
        self.assertEqual(h3.responses, [302])
        self.assertEqual(h3.header("Location"), "signed:http://x/real")

    def test_bounded_status_work_returns_before_deadline(self):
        started = time.monotonic()
        result = placeholder._bounded_call(
            started + 0.03, lambda: (time.sleep(0.2), "late")[1], "fallback")
        self.assertEqual(result, "fallback")
        self.assertLess(time.monotonic() - started, 0.15)

    def test_failed_or_exhausted_source_still_returns_hls_placeholder(self):
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = {"timing": {"placeholder_wait_seconds": 0,
                          "placeholder_request_seconds": 20}}
        for failure in ("首选片源下载失败", "没有可用片源，候选已耗尽"):
            with self.subTest(failure=failure):
                placeholder._HLS_SESSIONS.clear()
                handler = FakeHandler()
                with patch.object(placeholder.C, "load", return_value=cfg), \
                     patch.object(placeholder, "status_for",
                                  return_value={"ok": False, "error": failure, "text": failure}), \
                     patch.object(placeholder.library, "catalog_entry", return_value=None), \
                     patch.object(placeholder, "_find_real_url", return_value=""), \
                     patch("video_events.request_playback"), \
                     patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
                    placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
                self.assertEqual(handler.responses, [200])
                self.assertEqual(handler.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")
                self.assertIn("#EXTM3U", handler.wfile.getvalue().decode())
                self.assertNotIn(502, handler.responses)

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
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")
        handler.send_response.assert_called_once_with(302)
        handler.send_header.assert_any_call("Location", "http://x/real")
        self.assertNotIn(key, cfg_state.get("playback_errors") or {})

    def test_serve_wait_loop_clears_stale_error_and_waits_full_timeout(self):
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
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
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, "/v/placeholder/abcdef123456/S01E01")
        self.assertGreaterEqual(time.monotonic() - start, 0.12)
        self.assertGreaterEqual(len(waits), 2)
        self.assertNotIn(key, cfg_state.get("playback_errors") or {})
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")

    def test_serve_wait_loop_stops_on_new_playback_error_and_serves_hls(self):
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        h = FakeHandler()
        key = "abcdef123456:1:1"
        cfg_now = {"playback_errors": {}}
        def wait_and_fail(ver, remaining):
            cfg_now["playback_errors"][key] = {"error": "no source", "at": int(time.time()) + 1}
            return ver
        with patch.object(placeholder.C, "load", side_effect=lambda: dict(cfg_now)), \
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
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, "/v/placeholder/abcdef123456/S01E01")
        self.assertNotIn(302, h.responses)
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")

    def _hls_cfg(self):
        return {"timing": {"placeholder_wait_seconds": 0,
                           "placeholder_request_seconds": 20}}

    def test_hls_ph_segment_keeps_static_spinner_when_status_changes(self):
        path = "/v/placeholder/abcdef123456/S01E01/hls/ph/0.ts"
        spinner = self.root / "spinner.ts"
        spinner.write_bytes(b"static-spinner-ts")
        session = {"ph_ts": str(spinner), "ph_text": "试看下载未能开始，请稍后重新点击播放",
                   "ph_ready_text": "已提交单集试看下载，正在等待开始",
                   "subtitles": True, "width": 640, "height": 360}
        handler = FakeHandler()
        with patch.object(placeholder, "_hls_session", return_value=session), \
             patch.object(placeholder, "_hls_kick_placeholder_ts") as kick:
            placeholder._serve_hls_segment(
                handler, placeholder.parse_hls_path(path))
        self.assertEqual(handler.responses, [200])
        self.assertEqual(handler.wfile.getvalue(), b"static-spinner-ts")
        self.assertEqual(session["ph_ts"], str(spinner))
        kick.assert_not_called()

        # Legacy mode keeps updating the text-burned TS as status changes.
        legacy = dict(session, subtitles=False)
        legacy_handler = FakeHandler()
        with patch.object(placeholder, "_hls_session", return_value=legacy), \
             patch.object(placeholder, "_hls_kick_placeholder_ts") as kick:
            placeholder._serve_hls_segment(
                legacy_handler, placeholder.parse_hls_path(path))
        self.assertEqual(legacy_handler.responses, [200])
        kick.assert_called_once_with(legacy, legacy["ph_text"])

    def test_legacy_text_video_flag_keeps_burned_status_ts(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "legacy.ts"
        ts.write_bytes(b"burned-status-ts")
        cfg = dict(self._hls_cfg(), placeholder_hls_subtitles=True,
                   placeholder_legacy_text_video=True)
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for", return_value={
                 "ok": False, "error": "legacy status"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)) as render:
            placeholder.serve(h, path)
            session = placeholder._hls_session(placeholder.parse_path(path))
            segment = FakeHandler()
            placeholder.serve(segment, path + "/hls/ph/0.ts")
        self.assertFalse(session["subtitles"])
        render.assert_called_once_with("试看下载未能开始，请稍后重新点击播放", cfg=cfg)
        self.assertEqual(segment.wfile.getvalue(), b"burned-status-ts")

    def test_hls_legacy_video_manifest_refreshes_status(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "legacy.ts"
        ts.write_bytes(b"burned-status-ts")
        cfg = dict(self._hls_cfg(), placeholder_hls_subtitles=False)
        h = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "下载中 10%"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch("video_events.request_playback"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, path)
        session = placeholder._hls_session(placeholder.parse_path(path))
        self.assertEqual(session["ph_text"], "正在搜索片源…")
        video = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "下载中 50%"}), \
             patch.object(placeholder, "_hls_ensure_real"), \
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(video, path + "/hls/video.m3u8")
        self.assertEqual(video.responses, [200])
        self.assertEqual(session["ph_text"], "下载中 50%")

    def test_hls_placeholder_manifest_and_segments(self):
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
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")
        body = h.wfile.getvalue().decode()
        self.assertIn("#EXTM3U", body)
        self.assertIn('CODECS="avc1.640033,mp4a.40.2,wvtt"', body)
        self.assertIn("#EXT-X-MEDIA:TYPE=SUBTITLES", body)
        self.assertIn(path + "/hls/subs.m3u8", body)
        self.assertIn('SUBTITLES="status"', body)
        self.assertIn(path + "/hls/video.m3u8", body)
        video = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            placeholder.serve(video, path + "/hls/video.m3u8")
        vbody = video.wfile.getvalue().decode()
        self.assertIn("#EXT-X-VERSION:7", vbody)
        self.assertIn("#EXT-X-TARGETDURATION:12", vbody)
        self.assertIn("#EXTINF:3.000,", vbody)
        self.assertIn('#EXT-X-MAP:URI="%s/hls/ph/init.mp4"' % path, vbody)
        self.assertEqual(vbody.count("#EXT-X-DISCONTINUITY"), 0)
        self.assertIn(path + "/hls/ph/0.m4s", vbody)
        self.assertIn(path + "/hls/ph/1.m4s", vbody)
        assert_placeholder_hls_discontinuities(self, vbody)
        self.assertNotIn("#EXT-X-ENDLIST", vbody)
        self.assertNotIn("/hls/real/", vbody)
        self.assertNotIn(302, h.responses)
        self.assertIsNotNone(placeholder.parse_hls_path(path + "/hls/real/0.m4s"))
        self.assertIsNotNone(placeholder.parse_hls_path(path + "/hls/ph/init.mp4"))
        real_route = FakeHandler()
        placeholder.serve(real_route, path + "/hls/real/0.m4s")
        self.assertEqual(real_route.errors, [404])

        session = placeholder._hls_session(placeholder.parse_path(path))
        session["status_refresh_at"] = 0
        subs = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for", return_value={
                 "ok": True, "task": {"progress_text": "115 离线下载 42%"}}):
            placeholder.serve(subs, path + "/hls/subs.m3u8")
        subbody = subs.wfile.getvalue().decode()
        self.assertIn("#EXT-X-TARGETDURATION:12", subbody)
        self.assertIn("#EXTINF:3.000000,", subbody)
        self.assertIn(path + "/hls/sub/0.vtt", subbody)
        self.assertNotIn("#EXT-X-ENDLIST", subbody)
        vtt = FakeHandler()
        placeholder.serve(vtt, path + "/hls/sub/0.vtt")
        cue = vtt.wfile.getvalue().decode()
        self.assertIn("115 离线下载 42%", cue)
        self.assertIn("《Test》第 1 集「第一集」", cue)

        session = placeholder._hls_session(placeholder.parse_path(path))
        hseg = FakeHandler()
        placeholder.serve(hseg, path + "/hls/ph/0.m4s")
        self.assertEqual(hseg.responses, [200])
        self.assertEqual(hseg.header("Content-Type"), "video/mp4")
        segment_file = os.path.join(session["ph_dir"], "0.m4s")
        self.assertEqual(hseg.wfile.getvalue(), Path(segment_file).read_bytes())
        init = FakeHandler()
        placeholder.serve(init, path + "/hls/ph/init.mp4")
        self.assertEqual(init.responses, [200])
        self.assertEqual(init.header("Content-Type"), "video/mp4")
        self.assertEqual(init.wfile.getvalue(),
                         Path(session["ph_init"]).read_bytes())
        ranged = FakeHandler(headers={"Range": "bytes=0-187"})
        placeholder.serve(ranged, path + "/hls/ph/0.m4s")
        self.assertEqual(ranged.responses, [206])
        self.assertEqual(len(ranged.wfile.getvalue()), 188)
        self.assertTrue(ranged.header("Content-Range").startswith("bytes 0-187/"))

    def test_hls_ready_prompt_holds_without_endlist_and_replay_302(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        ff = self.root / "ff"
        ff.write_bytes(b"#!/bin/sh\n")
        cfg = dict(self._hls_cfg(), placeholder_hls_ready_mode="endlist")
        real = "http://x/real"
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
        session = placeholder._hls_session(placeholder.parse_path(path))
        # While the placeholder is playing, a media playlist refresh detects
        # the real video and switches the session into the ready state.
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=real), \
             patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source",
                          return_value={"ok": True}):
            video = FakeHandler()
            placeholder.serve(video, path + "/hls/video.m3u8")
            for _ in range(200):
                if session.get("ready"):
                    break
                time.sleep(0.01)
            self.assertTrue(session.get("ready"), "real readiness was not detected")
        self.assertEqual(session["real_status"], "ready")
        self.assertEqual(session["ph_text"], "视频已就绪，请重新点击播放")
        # Prompt is visible in the subtitle stream and no ENDLIST is emitted.
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=real):
            v1 = FakeHandler()
            placeholder.serve(v1, path + "/hls/video.m3u8")
            s1 = FakeHandler()
            placeholder.serve(s1, path + "/hls/subs.m3u8")
            vtt = FakeHandler()
            placeholder.serve(vtt, path + "/hls/sub/0.vtt")
        self.assertNotIn("#EXT-X-ENDLIST", v1.wfile.getvalue().decode())
        self.assertNotIn("#EXT-X-ENDLIST", s1.wfile.getvalue().decode())
        assert_placeholder_hls_discontinuities(self, v1.wfile.getvalue().decode())
        self.assertNotIn("/hls/real/", v1.wfile.getvalue().decode())
        self.assertIn("视频已就绪，请重新点击播放", vtt.wfile.getvalue().decode())
        # The prompt must stay without ENDLIST even well past the old 2s hold.
        session["ready_at"] = time.time() - placeholder._HLS_READY_HOLD_SECONDS - 0.1
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=real):
            v2 = FakeHandler()
            placeholder.serve(v2, path + "/hls/video.m3u8")
            s2 = FakeHandler()
            placeholder.serve(s2, path + "/hls/subs.m3u8")
            vtt2 = FakeHandler()
            placeholder.serve(vtt2, path + "/hls/sub/0.vtt")
        v2body = v2.wfile.getvalue().decode()
        s2body = s2.wfile.getvalue().decode()
        self.assertNotIn("#EXT-X-ENDLIST", v2body)
        self.assertNotIn("#EXT-X-ENDLIST", s2body)
        assert_placeholder_hls_discontinuities(self, v2body)
        self.assertNotIn("/hls/real/", v2body)
        self.assertIn("视频已就绪，请重新点击播放", vtt2.wfile.getvalue().decode())
        self.assertIsNotNone(placeholder._hls_session(placeholder.parse_path(path)))
        # The next playback goes through the existing real-video 302 path.
        replay = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=real):
            placeholder.serve(replay, path, redirect_url=lambda u: "signed:" + u)
        self.assertEqual(replay.responses, [302])
        self.assertEqual(replay.header("Location"), "signed:" + real)
        self.assertIsNone(placeholder._hls_session(placeholder.parse_path(path)))

    def test_hls_continue_mode_worker_slices_real_segments(self):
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
        session = {"real_status": "probing", "ready_mode": "continue",
                   "base_path": "/v/placeholder/abcdef123456/S01E01",
                   "started": time.time(), "ph_count": 2, "ph_text": "下载中 10%",
                   "ph_ready_text": "下载中 10%", "subtitle_title": "《Test》第 1 集",
                   "subtitles": True, "fallback": False, "real_done": False,
                   "endlist_served": False, "endlist_served_at": 0.0}
        probe = {"ok": True,
                 "codec": placeholder._hls_h264_codec_string("Constrained Baseline", 30),
                 "profile": "Constrained Baseline",
                 "level": 30, "width": 640, "height": 360, "frame_rate": 24.0,
                 "pixel_format": "yuv420p", "audio_streams": 1}
        with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source", return_value=probe), \
             patch.object(placeholder, "_cache_dir", return_value=str(self.root)):
            placeholder._hls_real_worker(session, {"placeholder_hls_ready_mode": "continue"},
                                         "http://x/real", "trace")
        self.assertEqual(session["real_status"], "done")
        self.assertTrue(session["real_done"])
        self.assertFalse(session.get("ready"))
        self.assertEqual([s[0] for s in session["real_segments"]],
                         ["real_00000.ts", "real_00001.ts"])
        self.assertIn("real_stream_info", session)
        video = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-DISCONTINUITY", video)
        self.assertIn("/v/placeholder/abcdef123456/S01E01/hls/real/0.ts", video)
        self.assertIn("/v/placeholder/abcdef123456/S01E01/hls/real/1.ts", video)
        self.assertIn("#EXT-X-ENDLIST", video)
        self.assertNotIn("视频已就绪，请重新点击播放",
                         placeholder._hls_subtitle_vtt(session, 0))
        master = placeholder._hls_manifest(session)
        self.assertIn("RESOLUTION=640x360", master)
        # In continue mode the master tracks real stream metadata once real
        # segments are being served (preserved from the original behavior).
        session.update({
            "real_started": True,
            "real_segments": ["real/0.ts"],
            "real_stream_info": {
                "codec": "avc1.640028", "width": 1920, "height": 1080,
                "frame_rate": 23.976, "audio_streams": 1,
            },
        })
        switched = placeholder._hls_manifest(session)
        self.assertIn('CODECS="avc1.640028,mp4a.40.2,wvtt"', switched)
        self.assertIn("RESOLUTION=1920x1080", switched)
        self.assertIn("FRAME-RATE=23.976", switched)
        # Endlist mode never serves real segments, so it keeps placeholder format.
        endlist_session = {"base_path": "/v/placeholder/abcdef123456/S01E01",
                           "width": 640, "height": 360, "subtitles": True,
                           "ready": True, "ready_at": time.time(),
                           "ph_text": "视频已就绪，请重新点击播放"}
        end_master = placeholder._hls_manifest(endlist_session)
        self.assertIn("RESOLUTION=640x360", end_master)
        self.assertIn("FRAME-RATE=24.000", end_master)

    def test_hls_continue_inband_probe_failure_never_ends_playlist(self):
        """Regression {{SECRET_4q6s3f8a}} / v2.1.126: continue mode with the
        default in-band fMP4 placeholder ended with ENDLIST when the legacy
        4K-format probe rejected a normal 1080p real source, so players
        auto-advanced after ~20-30s of placeholder playback."""
        base = "/v/placeholder/abcdef123456/S01E01"
        key = placeholder._hls_key(placeholder.parse_path(base))
        session = {"key": key, "real_status": "probing", "ready_mode": "continue",
                   "fmp4_media": True, "subtitles": True,
                   "base_path": base, "started": time.time(), "ph_count": 2,
                   "ph_text": "下载中 10%", "fallback": False,
                   "real_done": False, "endlist_served": False,
                   "endlist_served_at": 0.0}
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = session
        self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
        probe = {"ok": False,
                 "reason": "真实 H.264 参数与占位 HLS master 不一致"}
        with patch.object(placeholder, "_find_ffmpeg", return_value="/bin/sh"), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source", return_value=probe):
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "continue"},
                "http://x/real", "trace")
        self.assertTrue(session["fallback"])
        self.assertTrue(session["real_done"])
        self.assertFalse(session.get("real_segments"))
        self.assertFalse(session.get("ready"))
        for started_ago in (10.0, 30.0, 120.0):
            session["started"] = time.time() - started_ago
            video = placeholder._hls_video_manifest(session)
            subs = placeholder._hls_subtitle_manifest(session)
            self.assertNotIn("#EXT-X-ENDLIST", video)
            self.assertNotIn("#EXT-X-ENDLIST", subs)
            self.assertIn("/hls/ph/", video)
            self.assertNotIn("/hls/real/", video)
        self.assertEqual(session["ph_count"], 42)

    def test_hls_continue_inband_real_source_uses_progressive_fmp4(self):
        """Regression {{SECRET_4q6s3f8a}} / v2.1.126: continue mode with the
        in-band fMP4 placeholder must continue with progressive fMP4 real
        segments (no legacy 4K format match requirement)."""
        base = "/v/placeholder/abcdef123456/S01E01"
        key = placeholder._hls_key(placeholder.parse_path(base))
        session = {
            "key": key, "real_status": "probing", "ready_mode": "continue",
            "fmp4_media": True, "subtitles": True, "base_path": base,
            "started": time.time(), "ph_count": 2, "ph_text": "下载中 10%",
            "fallback": False, "real_done": False, "endlist_served": False,
            "endlist_served_at": 0.0, "real_segments": [],
            "real_target_duration": 1,
            "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
        }
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = session
        self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
        self.addCleanup(placeholder._hls_cleanup_session_resources, session)
        probe = {"ok": True, "codec": "avc1.640028", "profile": "High",
                 "level": 40, "width": 1920, "height": 1080,
                 "frame_rate": 23.976, "pixel_format": "yuv420p",
                 "audio_streams": 1}
        seen = {}

        def fake_probe(ff, source, cfg=None, require_placeholder_format=False,
                       require_h264=False):
            seen["require"] = require_placeholder_format
            seen["h264"] = require_h264
            return probe

        def fake_stream(sess, ff, source, probe_info, rdir, timeout=None):
            os.makedirs(rdir, exist_ok=True)
            Path(rdir, "init.mp4").write_bytes(b"init")
            Path(rdir, "real_00000.m4s").write_bytes(b"seg0")
            with placeholder._HLS_LOCK:
                sess["real_segments"] = [("real_00000.m4s", 2.0)]
            return 1, 0, "", False

        with patch.object(placeholder, "_find_ffmpeg", return_value="/bin/sh"), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source", side_effect=fake_probe), \
             patch.object(placeholder, "_hls_real_fmp4_stream",
                          side_effect=fake_stream), \
             patch.object(placeholder, "_cache_dir", return_value=str(self.root)):
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "continue"},
                "http://x/real", "trace")
        self.assertFalse(seen["require"])
        self.assertFalse(seen["h264"])
        self.assertEqual(session["real_segment_format"], "fmp4")
        self.assertEqual(session["real_status"], "done")
        self.assertTrue(session["real_done"])
        self.assertFalse(session["fallback"])
        video = placeholder._hls_video_manifest(session)
        self.assertIn("#EXT-X-TARGETDURATION:12", video)
        self.assertIn('#EXT-X-MAP:URI="%s/hls/real/init.mp4"' % base, video)
        self.assertIn(base + "/hls/real/0.m4s", video)
        self.assertIn("#EXT-X-ENDLIST", video)
        master = placeholder._hls_manifest(session)
        self.assertIn("RESOLUTION=1920x1080", master)

    def test_hls_continue_fallback_fresh_playback_follows_real_path(self):
        """Regression {{SECRET_4q6s3f8a}}: an infinite fallback placeholder
        must still let a fresh playback request use the real video path."""
        path = "/v/placeholder/abcdef123456/S01E01"
        cfg = self._hls_cfg()
        key = placeholder._hls_key(placeholder.parse_path(path))
        session = {
            "key": key, "base_path": path, "ready_mode": "continue",
            "fallback": True, "real_done": True, "real_segments": [],
            "started": time.time(), "last_seen": time.time(),
            "subtitles": True, "fmp4_media": True,
        }
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = session
        self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
        handler = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            placeholder.serve(handler, path, redirect_url=lambda u: "signed:" + u)
        self.assertEqual(handler.responses, [302])
        self.assertEqual(handler.header("Location"), "signed:http://x/real")
        self.assertIsNone(placeholder._hls_session(placeholder.parse_path(path)))

    def test_hls_continue_mode_active_session_and_grace_redirect(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = dict(self._hls_cfg(), placeholder_hls_ready_mode="continue")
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
        session = placeholder._hls_session(placeholder.parse_path(path))
        self.assertEqual(session["ready_mode"], "continue")
        rdir = self.root / "real"
        rdir.mkdir()
        (rdir / "real_00000.ts").write_bytes(b"real-segment")
        session["real_dir"] = str(rdir)
        session["real_segments"] = [("real_00000.ts", 2.0)]
        session["real_target_duration"] = 2
        session["real_status"] = "packaging"
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            video = FakeHandler()
            placeholder.serve(video, path + "/hls/video.m3u8")
        vbody = video.wfile.getvalue().decode()
        self.assertIn("#EXT-X-DISCONTINUITY", vbody)
        self.assertIn(path + "/hls/real/0.ts", vbody)
        self.assertNotIn("#EXT-X-ENDLIST", vbody)
        hreal = FakeHandler()
        placeholder.serve(hreal, path + "/hls/real/0.ts")
        self.assertEqual(hreal.responses, [200])
        self.assertEqual(hreal.wfile.getvalue(), b"real-segment")
        session["real_done"] = True
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            endvideo = FakeHandler()
            placeholder.serve(endvideo, path + "/hls/video.m3u8")
        self.assertIn("#EXT-X-ENDLIST", endvideo.wfile.getvalue().decode())
        # Within the grace window the active session still serves its master
        # (no mid-stream redirect).
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            hbase = FakeHandler()
            placeholder.serve(hbase, path)
        self.assertEqual(hbase.responses, [200])
        session["endlist_served_at"] = time.time() - 10
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            hreplay = FakeHandler()
            placeholder.serve(hreplay, path, redirect_url=lambda u: "signed:" + u)
        self.assertEqual(hreplay.responses, [302])
        self.assertEqual(hreplay.header("Location"), "signed:http://x/real")
        self.assertFalse(rdir.exists())

    def test_hls_fallback_holds_placeholder_without_endlist_in_all_modes(self):
        ff = self.root / "ff"
        ff.write_bytes(b"#!/bin/sh\n")
        for mode in ("endlist", "continue", "fmp4"):
            for kind in ("complex", "missing_ffmpeg"):
                with self.subTest(mode=mode, kind=kind):
                    session = {"real_status": "probing", "ready_mode": mode,
                               "base_path": "/v/placeholder/abcdef123456/S01E01",
                               "started": time.time() - 30.0, "ph_count": 2,
                               "ph_text": "下载中 10%", "fallback": False,
                               "real_done": False, "subtitles": True}
                    if kind == "complex":
                        patches = (
                            patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)),
                            patch.object(placeholder, "_hls_source_url", return_value="src"),
                            patch.object(placeholder, "_hls_probe_source",
                                         return_value={"ok": False, "reason": "多个音轨"}))
                    else:
                        patches = (
                            patch.object(placeholder, "_find_ffmpeg", return_value=""),)
                    from contextlib import ExitStack
                    with ExitStack() as stack:
                        for p in patches:
                            stack.enter_context(p)
                        placeholder._hls_real_worker(session, {}, "http://x/real", "trace")
                    self.assertTrue(session["fallback"])
                    self.assertTrue(session["real_done"])
                    self.assertNotIn("real_segments", session)
                    video = placeholder._hls_video_manifest(session)
                    subs = placeholder._hls_subtitle_manifest(session)
                    assert_placeholder_hls_discontinuities(self, video)
                    self.assertNotIn("/hls/real/", video)
                    self.assertNotIn("#EXT-X-ENDLIST", video)
                    self.assertNotIn("#EXT-X-ENDLIST", subs)
                    self.assertEqual(video.count("#EXTINF:3.000,"), 12)
                    self.assertEqual(subs.count("#EXTINF:3.000000,"), 12)
                    if mode == "endlist":
                        self.assertTrue(session.get("ready"))
                        self.assertEqual(session["ph_text"],
                                         placeholder._HLS_READY_TEXT)
                        self.assertIn(placeholder._HLS_READY_TEXT,
                                      placeholder._hls_subtitle_vtt(session, 0))
                    else:
                        self.assertFalse(session.get("ready"))
                        self.assertEqual(session["ph_text"], "下载中 10%")

    def test_hls_ready_mode_default_and_session_selection(self):
        self.assertEqual(placeholder._hls_ready_mode({}), "fmp4")
        self.assertEqual(placeholder._hls_ready_mode(
            {"placeholder_hls_ready_mode": "continue"}), "continue")
        self.assertEqual(placeholder._hls_ready_mode(
            {"placeholder_hls_ready_mode": "endlist"}), "endlist")
        self.assertEqual(placeholder._hls_ready_mode(
            {"placeholder_hls_ready_mode": "invalid"}), "fmp4")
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
        session = placeholder._hls_session(placeholder.parse_path(path))
        self.assertEqual(session["ready_mode"], "fmp4")
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS.clear()

    def test_hls_legacy_640_config_serves_4k_asset_and_aligned_subtitles(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = dict(self._hls_cfg(), placeholder_video_width=640,
                   placeholder_video_height=360)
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
        master = h.wfile.getvalue().decode()
        self.assertIn("RESOLUTION=3840x2160", master)
        self.assertIn('CODECS="avc1.640033,mp4a.40.2,wvtt"', master)
        self.assertIn("#EXT-X-MEDIA:TYPE=SUBTITLES", master)
        self.assertIn(path + "/hls/subs.m3u8", master)
        session = placeholder._hls_session(placeholder.parse_path(path))
        self.assertEqual((session["width"], session["height"]), (3840, 2160))
        self.assertTrue(session["fmp4_media"])
        video = placeholder._hls_video_manifest(session)
        subs = placeholder._hls_subtitle_manifest(session)
        self.assertIn("#EXT-X-TARGETDURATION:12", video)
        self.assertIn("#EXT-X-TARGETDURATION:12", subs)
        self.assertEqual(video.count("#EXTINF:3.000,"),
                         subs.count("#EXTINF:3.000000,"))
        self.assertIn("#EXTINF:3.000000,", subs)

    def test_hls_text_mode_serve_4k_baseline_with_real_ffmpeg(self):
        ffmpeg = os.environ.get("ANIFIN_FFMPEG") or shutil.which("ffmpeg")
        ffprobe = os.environ.get("ANIFIN_FFPROBE") or shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            self.skipTest("real ffmpeg and ffprobe binaries are required")
        self._cached_ts.stop()
        self.addCleanup(self._cached_ts.start)
        cfg = {
            "placeholder_video_width": 640, "placeholder_video_height": 360,
            "placeholder_hls_subtitles": False,
            "timing": {"placeholder_wait_seconds": 0,
                       "placeholder_request_seconds": 20},
        }
        path = "/v/placeholder/abcdef123456/S01E01"
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
             patch.object(placeholder, "_find_ffmpeg", return_value=ffmpeg), \
             patch.object(placeholder, "_find_font", return_value=""), \
             patch.object(placeholder, "_cache_dir", return_value=str(self.root)), \
             patch("video_events.request_playback"):
            h = FakeHandler()
            placeholder.serve(h, path)
            self.assertEqual(h.responses, [200])
            session = placeholder._hls_session(placeholder.parse_path(path))
            self.assertEqual((session["width"], session["height"]), (3840, 2160))
            self.assertFalse(session["subtitles"])
            ts = session["ph_ts"]
            self.assertTrue(ts and os.path.isfile(ts))
            probe = subprocess.run([
                ffprobe, "-v", "error",
                "-show_entries", "stream=codec_name,level,width,height",
                "-of", "json", ts,
            ], capture_output=True, text=True, timeout=15)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            video = next(s for s in json.loads(probe.stdout)["streams"]
                         if s.get("codec_name") == "h264")
            self.assertEqual((video["width"], video["height"]), (3840, 2160))
            self.assertEqual(video["level"], placeholder._hls_h264_level(3840, 2160))
            self.assertIn("/hls/ph/0.ts", h.wfile.getvalue().decode())
            self.assertEqual(placeholder._hls_manifest(session),
                             placeholder._hls_video_manifest(session))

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
                "", static=True, cfg={})
        self.assertTrue(generated and os.path.isfile(generated))
        ts = Path(generated)
        self.assertGreaterEqual(ts.stat().st_size, 300 * 1024)
        self.assertLess(ts.stat().st_size, 2 * 1024 * 1024)
        session = {
            "key": placeholder._hls_key(placeholder.parse_path(base)),
            "base_path": base, "work_id": "abcdef123456", "season": 1,
            "episode": 1, "movie": False, "started": time.time(),
            "last_seen": time.time(), "ph_ts": str(ts), "ph_text": "status",
            "subtitle_title": "Test", "subtitles": True, "width": 3840,
            "height": 2160, "ph_count": 1,
            "real_status": "ready", "real_done": False, "ready": False,
            "ready_at": 0.0, "fallback": False,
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
            "timing": {"placeholder_request_seconds": 20}})
        config_patch.start()
        self.addCleanup(config_patch.stop)
        compat_patch = patch.object(
            placeholder, "_hls_request_compat_ts", return_value=False)
        compat_patch.start()
        self.addCleanup(compat_patch.stop)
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
            self.assertIn("#EXTINF:3.000,", video_manifest)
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
        self.assertEqual(video["profile"], "High")
        self.assertEqual(video["level"], placeholder._hls_h264_level(3840, 2160))
        self.assertEqual((video["width"], video["height"]), (3840, 2160))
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

    def test_hls_compat_variant_master_and_session_isolation(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph-compat.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = self._hls_cfg()
        made = []

        def fake_make_fmp4(_asset, init_path, seg_path, **_kw):
            os.makedirs(os.path.dirname(seg_path), exist_ok=True)
            with open(init_path, "wb") as fh:
                fh.write(b"ftyp-init")
            with open(seg_path, "wb") as fh:
                fh.write(b"segment-" + os.path.basename(seg_path).encode())
            made.append(seg_path)
            return True

        def serve_ok(handler):
            with patch.object(placeholder.C, "load", return_value=cfg), \
                 patch.object(placeholder, "status_for",
                              return_value={"ok": True, "text": "waiting"}), \
                 patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
                 patch.object(placeholder.library, "get", return_value=None), \
                 patch.object(placeholder, "_find_real_url", return_value=""), \
                 patch.object(placeholder, "_queue_playback", return_value={"ok": True}), \
                 patch("video_events.request_playback"), \
                 patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)), \
                 patch.object(placeholder, "_hls_make_fmp4", side_effect=fake_make_fmp4):
                placeholder.serve(handler, path)

        compat_master = FakeHandler(headers={"Icy-MetaData": "1"})
        serve_ok(compat_master)
        self.assertEqual(compat_master.responses, [200])
        master = compat_master.wfile.getvalue().decode()
        variants = re.findall(r"#EXT-X-STREAM-INF:([^\n]+)\n([^\n]+)", master)
        self.assertEqual(len(variants), 2, master)
        self.assertIn("/hls/ts.m3u8", variants[0][1])
        self.assertIn("/hls/fmp4.m3u8", variants[1][1])
        ts_bw = int(re.search(r"BANDWIDTH=(\d+)", variants[0][0]).group(1))
        fmp4_bw = int(re.search(r"BANDWIDTH=(\d+)", variants[1][0]).group(1))
        self.assertGreater(ts_bw, fmp4_bw)
        self.assertIn('CODECS="avc1.640033,mp4a.40.2,wvtt"', variants[0][0])
        self.assertIn('SUBTITLES="status"', variants[0][0])
        self.assertIn("#EXT-X-MEDIA:TYPE=SUBTITLES", master)
        self.assertIn(path + "/hls/subs.m3u8", master)
        self.assertNotIn("#EXT-X-ENDLIST", master)
        self.assertEqual(len(made), 2)

        base_key = placeholder._hls_key(placeholder.parse_path(path))
        compat_key = placeholder._hls_compat_key(base_key)
        self.assertIn(compat_key, placeholder._HLS_SESSIONS)
        self.assertNotIn(base_key, placeholder._HLS_SESSIONS)
        session = placeholder._HLS_SESSIONS[compat_key]
        self.assertTrue(session["compat_ts"])
        self.assertTrue(session["subtitles"])
        self.assertEqual(session["ready_mode"], "continue")
        self.assertFalse(session["fmp4_media"])
        self.assertEqual(session["playlist_target_duration"],
                         placeholder._HLS_FMP4_TARGET_DURATION)

        def serve_aux(aux, headers):
            handler = FakeHandler(headers=headers)
            with patch.object(placeholder.C, "load", return_value=cfg):
                placeholder.serve(handler, path + aux)
            return handler.wfile.getvalue().decode()

        ts_body = serve_aux("/hls/ts.m3u8", {"Icy-MetaData": "1"})
        self.assertIn("#EXT-X-INDEPENDENT-SEGMENTS", ts_body)
        self.assertIn("/hls/ph/0.ts", ts_body)
        self.assertNotIn("#EXT-X-MAP", ts_body)
        self.assertNotIn("#EXT-X-ENDLIST", ts_body)
        self.assertIn("#EXT-X-TARGETDURATION:12", ts_body)

        session["real_segment_format"] = "mpegts"
        session["real_segments"] = [("real_00000.ts", 2.0)]
        ts_real = serve_aux("/hls/ts.m3u8", {"Icy-MetaData": "1"})
        self.assertIn("#EXT-X-DISCONTINUITY", ts_real)
        self.assertIn("/hls/real/0.ts", ts_real)
        self.assertNotIn("#EXT-X-MAP", ts_real)
        self.assertNotIn("#EXT-X-ENDLIST", ts_real)

        subs_body = serve_aux("/hls/subs.m3u8", {"Icy-MetaData": "1"})
        self.assertIn("#EXT-X-TARGETDURATION:12", subs_body)
        self.assertIn("/hls/sub/0.vtt", subs_body)
        self.assertNotIn("#EXT-X-ENDLIST", subs_body)

        fmp4_body = serve_aux("/hls/fmp4.m3u8", {"Icy-MetaData": "1"})
        self.assertIn('#EXT-X-MAP:URI="%s/hls/ph/init.mp4"' % path, fmp4_body)
        self.assertIn("/hls/ph/0.m4s", fmp4_body)
        self.assertIn("/hls/ph/1.m4s", fmp4_body)
        self.assertNotIn("/hls/real/", fmp4_body)
        self.assertIn("#EXT-X-ENDLIST", fmp4_body)

        browser_master = FakeHandler(headers={"User-Agent": "Mozilla/5.0 Chrome/120"})
        serve_ok(browser_master)
        browser_body = browser_master.wfile.getvalue().decode()
        self.assertEqual(browser_body.count("#EXT-X-STREAM-INF"), 1)
        self.assertIn("/hls/video.m3u8", browser_body)
        self.assertIn(base_key, placeholder._HLS_SESSIONS)
        self.assertIn(compat_key, placeholder._HLS_SESSIONS)
        self.assertEqual(len(placeholder._HLS_SESSIONS), 2)
        browser_video = serve_aux("/hls/video.m3u8",
                                  {"User-Agent": "Mozilla/5.0 Chrome/120"})
        self.assertIn("/hls/ph/0.m4s", browser_video)
        self.assertNotIn("/hls/ts.m3u8", browser_video)
        browser_master_text = placeholder._hls_manifest(
            placeholder._HLS_SESSIONS[base_key])
        self.assertIn('CODECS="avc1.640033,mp4a.40.2,wvtt"',
                      browser_master_text)

    def test_hls_compat_worker_skips_placeholder_format_probe(self):
        seen = {}

        def fake_probe(ff, source, cfg, require_placeholder_format=False,
                       require_h264=False):
            seen["require"] = require_placeholder_format
            seen["h264"] = require_h264
            return {"ok": False, "reason": "stop-after-probe"}

        session = {
            "base_path": "/v/placeholder/abcdef123456/S01E01",
            "work_id": "abcdef123456", "season": 1, "episode": 1,
            "movie": False, "compat_ts": True, "ready_mode": "continue",
            "real_status": "probing", "real_done": False, "fallback": False,
        }
        with patch.object(placeholder, "_find_ffmpeg", return_value="/bin/true"), \
             patch.object(placeholder, "_hls_source_url", return_value="http://x/src.mp4"), \
             patch.object(placeholder, "_hls_probe_source", side_effect=fake_probe):
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "fmp4"},
                "http://x/src.mp4", "compat-probe")
        self.assertIs(seen.get("require"), False)
        self.assertIs(seen.get("h264"), True)
        self.assertTrue(session["fallback"])

    def test_hls_compat_ts_real_worker_with_real_ffmpeg(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "src.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:d=6",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
                "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
                "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000", "-ac", "2",
                "-shortest", source,
            ], capture_output=True, text=True)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate H.264/AAC source: " +
                              gen.stderr[-200:])
            base = "/v/placeholder/abcdef123456/S01E01"
            key = placeholder._hls_compat_key(
                placeholder._hls_key(placeholder.parse_path(base)))
            session = {
                "key": key, "compat_ts": True, "base_path": base,
                "work_id": "abcdef123456", "season": 1, "episode": 1,
                "movie": False, "started": time.time(),
                "last_seen": time.time(), "ph_count": 2,
                "ph_text": "waiting", "subtitles": False,
                "fmp4_media": False, "subtitle_title": "Test",
                "real_status": "probing", "ready_mode": "continue",
                "real_segments": [], "fallback": False, "real_done": False,
                "real_started": False, "real_target_duration": 1,
                "endlist_served": False, "endlist_served_at": 0.0,
                "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
                "real_stream_info": {},
            }
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    source, "integration-compat-ts")
            self.assertEqual(session["real_status"], "done")
            self.assertTrue(session["real_done"])
            self.assertFalse(session["fallback"])
            self.assertEqual(session["real_segment_format"], "mpegts")
            segments = session["real_segments"]
            self.assertGreaterEqual(len(segments), 2)
            for index, (name, duration) in enumerate(segments):
                self.assertEqual(name, "real_%05d.ts" % index)
                self.assertTrue(os.path.isfile(
                    os.path.join(session["real_dir"], name)))
                self.assertGreater(duration, 0)
            body = placeholder._hls_ts_variant_manifest(session)
            self.assertIn("/hls/ph/0.ts", body)
            self.assertIn("#EXT-X-DISCONTINUITY", body)
            self.assertIn("/hls/real/0.ts", body)
            self.assertNotIn("#EXT-X-MAP", body)
            self.assertIn("#EXT-X-TARGETDURATION:12", body)

    def _compat_session_fixture(self, tmp, base):
        ff = placeholder._find_ffmpeg()
        self.assertTrue(ff and os.path.isfile(ff))
        with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
             patch.object(placeholder, "_cache_dir", return_value=tmp):
            ph_ts = placeholder._hls_placeholder_ts("", static=True, cfg={})
        self.assertTrue(ph_ts and os.path.isfile(ph_ts))
        ph_dir = os.path.join(tmp, "ph")
        os.makedirs(ph_dir, exist_ok=True)
        ph_init = os.path.join(ph_dir, "init.mp4")
        for index in range(2):
            self.assertTrue(placeholder._hls_make_fmp4(
                placeholder._hls_placeholder_asset_path(), ph_init,
                os.path.join(ph_dir, "%d.m4s" % index),
                offset=index * 3, source_offset=index * 3,
                limit_duration=3, silent_audio=True, timeout=30))
        placeholder._hls_disable_mp4_tkhd_enabled(ph_init)
        key = placeholder._hls_compat_key(
            placeholder._hls_key(placeholder.parse_path(base)))
        session = {
            "key": key, "compat_ts": True, "base_path": base,
            "work_id": "abcdef123456", "season": 1, "episode": 1,
            "movie": False, "started": time.time(),
            "last_seen": time.time(), "ph_ts": ph_ts,
            "ph_dir": ph_dir, "ph_init": ph_init, "ph_count": 2,
            "ph_text": "waiting", "ph_ready_text": "waiting",
            "subtitles": True, "fmp4_media": False, "subtitle_title": "Test",
            "width": 3840, "height": 2160, "real_status": "probing",
            "ready_mode": "continue", "real_segments": [],
            "fallback": False, "real_done": False, "real_started": False,
            "real_target_duration": 1, "endlist_served": False,
            "endlist_served_at": 0.0,
            "playlist_target_duration": placeholder._HLS_FMP4_TARGET_DURATION,
            "real_stream_info": {}, "proc": None,
        }
        return ff, key, session

    def test_hls_compat_rejects_hevc_and_ffmpeg_decodes_fallback(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        base = "/v/placeholder/abcdef123456/S01E01"
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "hevc.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:d=3",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
                "-t", "3", "-c:v", "libx265", "-preset", "ultrafast",
                "-x265-params", "log-level=error", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest", source,
            ], capture_output=True, text=True, timeout=30)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate HEVC source: " +
                              gen.stderr[-200:])
            ff, key, session = self._compat_session_fixture(tmp, base)
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    source, "integration-compat-hevc")
            self.assertEqual(session["real_status"], "complex")
            self.assertTrue(session["fallback"])
            self.assertEqual(session["real_segments"], [])
            self.assertIn("H.264", session["real_error"])

            class HlsHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    placeholder.serve(self, self.path)
                def do_HEAD(self):
                    placeholder.serve(self, self.path)
                def log_message(self, *_args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), HlsHandler)
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            url = "http://127.0.0.1:%d%s" % (server.server_port, base)
            with patch.object(placeholder.C, "load", return_value={
                    "timing": {"placeholder_request_seconds": 20}}), \
                 patch.object(placeholder, "status_for",
                              return_value={"ok": True, "text": "waiting"}):
                ts_req = urllib.request.Request(
                    url + "/hls/ts.m3u8", headers={"Icy-MetaData": "1"})
                with urllib.request.urlopen(ts_req, timeout=5) as response:
                    ts_manifest = response.read().decode()
                self.assertNotIn("#EXT-X-ENDLIST", ts_manifest)
                self.assertNotIn("/hls/real/", ts_manifest)
                self.assertNotIn("#EXT-X-MAP", ts_manifest)
                session["started"] -= 12.0
                grown = placeholder._hls_ts_variant_manifest(session)
                self.assertGreater(grown.count("#EXTINF:"),
                                   ts_manifest.count("#EXTINF:"))
                probe = subprocess.run([
                    ff, "-v", "error", "-rw_timeout", "5000000",
                    "-i", url, "-t", "3", "-f", "null", "-",
                ], capture_output=True, text=True, timeout=20)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertNotIn("Failed to parse header of NALU", probe.stderr)
            self.assertNotIn("Error submitting packet to decoder", probe.stderr)

    def test_hls_compat_real_ts_norm_uses_actual_placeholder_cc_totals(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        base = "/v/placeholder/abcdef123456/S01E01"
        with tempfile.TemporaryDirectory() as tmp:
            _ff, _key, session = self._compat_session_fixture(tmp, base)
            rdir = os.path.join(tmp, "real")
            os.makedirs(rdir)
            real_path = os.path.join(rdir, "real_00000.ts")
            Path(real_path).write_bytes(Path(session["ph_ts"]).read_bytes())
            ph_meta, _data = placeholder._hls_ts_meta(session["ph_ts"])
            counts = ph_meta.get("counts") or {}
            self.assertTrue(counts)
            actual = {
                pid: (int(count) * 3 + 5) & 0x0f
                for pid, count in counts.items()
            }
            session["ph_cc_totals"] = dict(actual)
            state = placeholder._hls_compat_real_ts_norm(
                session, rdir, [("real_00000.ts", 2.0)])
            self.assertIsNotNone(state)
            for pid in counts:
                self.assertEqual(state["totals"][pid], actual[pid] & 0x0f)
            session["ph_cc_totals"] = {
                pid: (value + 1) & 0x0f for pid, value in actual.items()
            }
            updated = placeholder._hls_compat_real_ts_norm(
                session, rdir, [("real_00000.ts", 2.0)])
            self.assertIsNot(updated, state)
            for pid in counts:
                self.assertEqual(
                    updated["totals"][pid], (actual[pid] + 1) & 0x0f)

    def test_hls_compat_rejects_long_gop_segment(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        base = "/v/placeholder/abcdef123456/S01E01"
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "longgop.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=160x90:rate=25:d=16",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=16",
                "-t", "16", "-c:v", "libx264", "-preset", "ultrafast",
                "-crf", "30", "-g", "375", "-keyint_min", "375",
                "-sc_threshold", "0", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest", source,
            ], capture_output=True, text=True, timeout=30)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate long-GOP source: " +
                              gen.stderr[-200:])
            ff, key, session = self._compat_session_fixture(tmp, base)
            session["real_started"] = True
            session["real_segments"] = [("real_00000.ts", 2.0)]
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            self.assertIn("/hls/real/0.ts",
                          placeholder._hls_ts_variant_manifest(session))
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    source, "integration-compat-long-gop")
            self.assertTrue(session["fallback"])
            self.assertFalse(session["real_started"])
            self.assertEqual(session["real_segments"], [])
            self.assertIn("超过目标上限", session["real_error"])
            body = placeholder._hls_ts_variant_manifest(session)
            self.assertIn("#EXT-X-TARGETDURATION:12", body)
            self.assertNotIn("/hls/real/", body)
            self.assertNotIn("#EXTINF:15.000,", body)
            self.assertNotIn("#EXT-X-ENDLIST", body)
            sub_body = placeholder._hls_subtitle_manifest(session)
            self.assertNotIn("#EXT-X-ENDLIST", sub_body)
            self.assertNotIn("#EXT-X-DISCONTINUITY", sub_body)
            old_ts_count = body.count("#EXTINF:")
            old_sub_count = sub_body.count("#EXTINF:")
            session["started"] -= 12.0
            self.assertGreater(
                placeholder._hls_ts_variant_manifest(session).count("#EXTINF:"),
                old_ts_count)
            self.assertGreater(
                placeholder._hls_subtitle_manifest(session).count("#EXTINF:"),
                old_sub_count)
            # Defensive manifest guard: stale oversize segments are hidden too.
            session["real_segments"] = [("real_00000.ts", 15.0)]
            session["real_started"] = True
            session["fallback"] = False
            session["real_done"] = False
            body = placeholder._hls_ts_variant_manifest(session)
            self.assertNotIn("/hls/real/", body)
            self.assertNotIn("#EXT-X-ENDLIST", body)
            self.assertFalse(session["real_started"])
            self.assertTrue(session["fallback"])
            self.assertNotIn("#EXT-X-ENDLIST",
                             placeholder._hls_subtitle_manifest(session))

    def test_hls_compat_ts_ffmpeg_xerror_across_transition(self):
        ff = placeholder._find_ffmpeg()
        if not ff or not os.path.isfile(ff):
            self.skipTest("ffmpeg unavailable")
        base = "/v/placeholder/abcdef123456/S01E01"
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "src.mp4")
            gen = subprocess.run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:d=8",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=8",
                "-t", "8", "-c:v", "libx264", "-preset", "ultrafast",
                "-profile:v", "baseline", "-bf", "0", "-crf", "30",
                "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", "48000",
                "-ac", "2", "-shortest", source,
            ], capture_output=True, text=True, timeout=30)
            if gen.returncode != 0 or not os.path.isfile(source):
                self.skipTest("ffmpeg cannot generate source: " + gen.stderr[-200:])
            ff, key, session = self._compat_session_fixture(tmp, base)
            with placeholder._HLS_LOCK:
                placeholder._HLS_SESSIONS[key] = session
            self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
            self.addCleanup(placeholder._hls_cleanup_session_resources, session)
            with patch.object(placeholder, "_find_ffmpeg", return_value=ff), \
                 patch.object(placeholder, "_hls_source_url", return_value=source), \
                 patch.object(placeholder, "_cache_dir", return_value=tmp):
                placeholder._hls_real_worker(
                    session, {"placeholder_hls_ready_mode": "fmp4"},
                    source, "integration-compat-xerror")
            self.assertEqual(session["real_status"], "done")
            segments = session["real_segments"]
            real_pts = []
            for real_index in (0, 1):
                blob = placeholder._hls_compat_real_ts_bytes(
                    session, session["real_dir"], segments, real_index)
                self.assertIsNotNone(blob)
                seg_path = os.path.join(tmp, "served-real-%d.ts" % real_index)
                Path(seg_path).write_bytes(blob)
                real_pts.append(placeholder._hls_first_video_pts(seg_path))
            vtt_pts = []
            for sub_index in (2, 3):
                vtt = placeholder._hls_subtitle_vtt(session, sub_index)
                match = re.search(r"MPEGTS:(\d+)", vtt)
                self.assertIsNotNone(match, vtt)
                vtt_pts.append(int(match.group(1)))
            self.assertEqual(vtt_pts, real_pts)
            self.assertGreater(vtt_pts[1], vtt_pts[0])
            requests = []

            class HlsHandler(BaseHTTPRequestHandler):
                def do_GET(self):
                    requests.append(self.path)
                    placeholder.serve(self, self.path)
                def do_HEAD(self):
                    placeholder.serve(self, self.path)
                def log_message(self, *_args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), HlsHandler)
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            url = "http://127.0.0.1:%d%s" % (server.server_port, base)
            with patch.object(placeholder.C, "load", return_value={
                    "timing": {"placeholder_request_seconds": 20}}), \
                 patch.object(placeholder, "status_for",
                              return_value={"ok": True, "text": "waiting"}):
                decoded = subprocess.run([
                    ff, "-v", "error", "-xerror", "-rw_timeout", "5000000",
                    "-i", url, "-t", "9", "-f", "null", "-",
                ], capture_output=True, text=True, timeout=30)
            self.assertEqual(decoded.returncode, 0, decoded.stderr)
            self.assertEqual(decoded.stderr, "")
            self.assertTrue(any("/hls/ph/0.ts" in path for path in requests))
            self.assertTrue(any("/hls/real/0.ts" in path for path in requests))
            # The full replay with WebVTT mapped must also decode without
            # subtitle timestamp regressions.
            with patch.object(placeholder.C, "load", return_value={
                    "timing": {"placeholder_request_seconds": 20}}), \
                 patch.object(placeholder, "status_for",
                              return_value={"ok": True, "text": "waiting"}):
                sub_mapped = subprocess.run([
                    ff, "-v", "error", "-xerror", "-rw_timeout", "5000000",
                    "-i", url, "-map", "0:1", "-map", "0:2",
                    "-map", "0:0?", "-c:s", "copy", "-f", "null", "-",
                ], capture_output=True, text=True, timeout=30)
            self.assertEqual(sub_mapped.returncode, 0, sub_mapped.stderr)
            self.assertNotIn("Non-monotonically", sub_mapped.stderr)
            self.assertNotIn("non monotonically", sub_mapped.stderr)

    def test_hls_disable_mp4_tkhd_enabled_clears_flag_only(self):
        init = bytearray(b"\x00\x00\x00\x20tkhd\x00\x00\x00\x03" + b"x" * 16)
        path = self.root / "init.mp4"
        path.write_bytes(init)
        self.assertTrue(placeholder._hls_disable_mp4_tkhd_enabled(str(path)))
        data = path.read_bytes()
        idx = data.find(b"tkhd") + 4
        self.assertEqual(data[idx:idx + 4], b"\x00\x00\x00\x02")
        self.assertFalse(placeholder._hls_disable_mp4_tkhd_enabled(str(path)))

    def test_hls_manifest_waits_until_timeout_before_placeholder(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        cfg = {"timing": {"placeholder_wait_seconds": 1,
                          "placeholder_request_seconds": 20}}
        h = FakeHandler()
        waits = []
        def wait(ver, remaining):
            waits.append(remaining)
            time.sleep(min(0.03, remaining))
            return ver
        started = time.monotonic()
        with patch.object(placeholder.C, "load", return_value=cfg), \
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
        self.assertGreaterEqual(time.monotonic() - started, 0.8)
        self.assertGreaterEqual(len(waits), 1)
        wait_mock.assert_called()
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")
        request_playback.assert_called_once()
        self.assertEqual(len(placeholder._HLS_SESSIONS), 1)
        media = FakeHandler()
        placeholder.serve(media, path + "/hls/video.m3u8")
        self.assertIn("#EXT-X-TARGETDURATION:12", media.wfile.getvalue().decode())

    def test_hls_wait_returns_real_302_when_ready_during_wait(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        cfg = {"timing": {"placeholder_wait_seconds": 3,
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

    def test_legacy_wait_vod_mode_uses_hls_placeholder(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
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
             patch.object(placeholder, "_hls_placeholder_ts", return_value=str(ts)):
            placeholder.serve(h, path)
        self.assertGreaterEqual(time.monotonic() - started, 0.08)
        self.assertGreaterEqual(len(waits), 1)
        self.assertEqual(h.responses, [200])
        self.assertEqual(h.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")
        self.assertIn("#EXTM3U", h.wfile.getvalue().decode())

    def test_wait_mode_helpers_removed(self):
        for name in ("wait_subtitle_for_item", "_register_wait_subtitle",
                     "_touch_wait_subtitle", "_clear_wait_subtitle",
                     "make_long_spinner_clip", "_prompt_clip", "_serve_file",
                     "make_long_clip", "make_clip"):
            self.assertFalse(hasattr(placeholder, name), name)
        self.assertFalse(hasattr(placeholder, "_WAIT_SUBTITLE_SESSIONS"))
        self.assertFalse(hasattr(placeholder, "_ACTIVE_CLIPS"))

    def test_hls_fresh_real_keeps_native_302(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        cfg = {"timing": {"placeholder_wait_seconds": 10,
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
        cfg = {"timing": {"placeholder_wait_seconds": 3,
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
        self.assertEqual(h_head.header("Content-Type"), "application/vnd.apple.mpegurl; charset=utf-8")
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
        cfg = {"timing": {"placeholder_wait_seconds": 10,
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

        def make_ts(text, cfg=None):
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

    def test_hls_generation_failure_returns_503_without_mp4_fallback(self):
        path = "/v/placeholder/abcdef123456/S01E01"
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
             patch.object(placeholder, "_hls_make_fmp4", return_value=False):
            placeholder.serve(h, path)
        self.assertEqual(h.errors, [503])
        self.assertEqual(h.responses, [])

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
        self.assertEqual(result["codec"],
                         placeholder._hls_h264_codec_string("Constrained Baseline", 30))
        self.assertEqual(result["profile"], "Constrained Baseline")
        self.assertEqual(result["level"], 30)
        self.assertEqual((result["width"], result["height"]), (640, 360))
        self.assertEqual(result["frame_rate"], 24.0)
        cases = [
            ([dict(video, codec_name="vp9")], "暂不支持 vp9"),
            ([video, video], "多个视频流"),
            ([video, audio, audio], "多个音轨"),
            ([video, dict(audio, codec_type="subtitle", codec_name="ass")], "内嵌字幕"),
        ]
        for streams, reason in cases:
            with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
                 patch.object(placeholder.subprocess, "run", return_value=Res(streams)):
                res = placeholder._hls_probe_source("/ff", "src")
            self.assertFalse(res["ok"])
            self.assertIn(reason, res["reason"])
        # Normal H.264 resolution/profile/frame-rate differences are playable
        # by the original path and must still trigger the ready state.
        for streams in (
                [dict(video, profile="High", level=40), audio],
                [dict(video, width=1920, height=1080), audio],
                [dict(video, avg_frame_rate="24000/1001"), audio],
                [dict(video, pix_fmt="yuv420p10le"), audio]):
            with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
                 patch.object(placeholder.subprocess, "run", return_value=Res(streams)):
                res = placeholder._hls_probe_source("/ff", "src")
            self.assertTrue(res["ok"], res)
        # Continue mode still splices real segments into the placeholder
        # playlist and therefore requires placeholder format compatibility.
        for streams in (
                [dict(video, profile="High", level=40), audio],
                [dict(video, width=1920, height=1080), audio],
                [dict(video, avg_frame_rate="24000/1001"), audio],
                [dict(video, pix_fmt="yuv420p10le"), audio]):
            with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
                 patch.object(placeholder.subprocess, "run", return_value=Res(streams)):
                res = placeholder._hls_probe_source(
                    "/ff", "src", {}, require_placeholder_format=True)
            self.assertFalse(res["ok"])
            self.assertIn("与占位 HLS master 不一致", res["reason"])
        with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
             patch.object(placeholder.subprocess, "run", return_value=Res([video, audio])):
            res = placeholder._hls_probe_source(
                "/ff", "src", {"placeholder_video_width": 640,
                                "placeholder_video_height": 360},
                require_placeholder_format=True)
        self.assertFalse(res["ok"], res)
        self.assertIn("与占位 HLS master 不一致", res["reason"])
        ok_video = dict(video, profile="High", level=51, width=3840, height=2160)
        with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
             patch.object(placeholder.subprocess, "run",
                          return_value=Res([ok_video, audio])):
            res = placeholder._hls_probe_source(
                "/ff", "src", {}, require_placeholder_format=True)
        self.assertTrue(res["ok"], res)
        # Legacy dimension keys are ignored: 4K asset format still expected.
        with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
             patch.object(placeholder.subprocess, "run",
                          return_value=Res([ok_video, audio])):
            res = placeholder._hls_probe_source(
                "/ff", "src", {"placeholder_video_width": 640,
                                "placeholder_video_height": 360},
                require_placeholder_format=True)
        self.assertTrue(res["ok"], res)
        with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
             patch.object(placeholder.subprocess, "run",
                          return_value=Res([dict(video, profile="High"), audio])):
            res = placeholder._hls_probe_source(
                "/ff", "src", {"placeholder_video_width": 640,
                                "placeholder_video_height": 360},
                require_placeholder_format=True)
        self.assertFalse(res["ok"], res)
        # Legacy text mode expects 4K Constrained Baseline placeholder format.
        baseline4k = dict(video, level=51, width=3840, height=2160)
        with patch.object(placeholder, "_find_ffprobe", return_value="/ffprobe"), \
             patch.object(placeholder.subprocess, "run",
                          return_value=Res([baseline4k, audio])):
            res = placeholder._hls_probe_source(
                "/ff", "src", {"placeholder_video_width": 640,
                                "placeholder_video_height": 360,
                                "placeholder_hls_subtitles": False},
                require_placeholder_format=True)
        self.assertTrue(res["ok"], res)

    def test_hls_master_keeps_placeholder_format_after_ready(self):
        session = {"base_path": "/v/placeholder/abcdef123456/S01E01",
                   "width": 640, "height": 360, "subtitles": True,
                   "ready": True, "ready_at": time.time(),
                   "ph_text": "视频已就绪，请重新点击播放"}
        master = placeholder._hls_manifest(session)
        self.assertIn('CODECS="%s,mp4a.40.2,wvtt"' % (
            placeholder._hls_h264_codec_string("High", 30)), master)
        self.assertIn("RESOLUTION=640x360", master)
        self.assertIn("FRAME-RATE=24.000", master)
        self.assertIn("AVERAGE-BANDWIDTH=1500000", master)
        self.assertIn("CLOSED-CAPTIONS=NONE", master)
        self.assertIn('FORCED=NO,LANGUAGE="zh"', master)
        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", placeholder._hls_video_manifest(session))
        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", placeholder._hls_subtitle_manifest(session))

    def test_hls_manifest_marks_placeholder_to_real_boundary(self):
        session = {
            "base_path": "/v/placeholder/abcdef123456/S01E01",
            "started": time.time(),
            "ph_count": 2,
            "real_started": True,
            "real_segments": [("real_00000.ts", 2.0), ("real_00001.ts", 2.0)],
            "real_target_duration": 2,
        }

        manifest = placeholder._hls_video_manifest(session)
        lines = manifest.splitlines()
        assert_placeholder_hls_discontinuities(self, manifest)
        self.assertEqual(
            [line for line in lines if line == "#EXT-X-DISCONTINUITY"],
            ["#EXT-X-DISCONTINUITY"])
        self.assertEqual(
            [line for line in lines if "/hls/" in line and line.endswith(".ts")],
            ["/v/placeholder/abcdef123456/S01E01/hls/ph/0.ts",
             "/v/placeholder/abcdef123456/S01E01/hls/ph/1.ts",
             "/v/placeholder/abcdef123456/S01E01/hls/real/0.ts",
             "/v/placeholder/abcdef123456/S01E01/hls/real/1.ts"])
        boundary = lines.index("/v/placeholder/abcdef123456/S01E01/hls/real/0.ts")
        self.assertEqual(lines[boundary - 2], "#EXT-X-DISCONTINUITY")
        self.assertEqual(lines[boundary - 1], "#EXTINF:2.000,")
        self.assertEqual(lines[boundary + 1], "#EXTINF:2.000,")
        self.assertEqual(lines[boundary + 2],
                         "/v/placeholder/abcdef123456/S01E01/hls/real/1.ts")

    def test_hls_real_target_duration_rounds_up_and_bandwidth_uses_segments(self):
        rdir = self.root / "real"
        rdir.mkdir()
        (rdir / "real.m3u8").write_text(
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.125,\nreal_0.ts\n"
            "#EXT-X-ENDLIST\n", encoding="utf-8")
        (rdir / "real_0.ts").write_bytes(b"x" * 1000)
        segments, target, ended = placeholder._hls_parse_real_playlist(str(rdir))
        self.assertEqual(target, 2)
        self.assertTrue(ended)
        self.assertEqual(segments[0][1], 2.125)
        session = {
            "base_path": "/v/placeholder/abcdef123456/S01E01",
            "started": time.time(), "ph_count": 2, "real_started": True,
            "real_segments": segments, "real_target_duration": target,
            "real_dir": str(rdir), "subtitles": True,
        }
        video_manifest = placeholder._hls_video_manifest(session)
        subtitle_manifest = placeholder._hls_subtitle_manifest(session)
        self.assertIn("#EXT-X-TARGETDURATION:3", video_manifest)
        self.assertIn("#EXT-X-TARGETDURATION:3", subtitle_manifest)
        self.assertIn("#EXTINF:3.000000,", subtitle_manifest)
        bandwidth, average = placeholder._hls_bandwidths({
            "ph_ts": "", "real_dir": str(rdir), "real_segments": segments}, 0)
        self.assertEqual(average, 3765)
        self.assertGreaterEqual(bandwidth, average)

    def test_hls_ready_holds_prompt_without_endlist_or_real_segments(self):
        ff = self.root / "ff"
        ff.write_bytes(b"#!/bin/sh\n")
        session = {"real_status": "probing", "subtitles": True,
                   "base_path": "/v/placeholder/abcdef123456/S01E01",
                   "started": time.time(), "ph_count": 2, "ph_text": "x",
                   "ph_ready_text": "x", "fallback": False,
                   "endlist_served": False, "endlist_served_at": 0.0}
        with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source", return_value={"ok": True}), \
             patch.object(placeholder, "_hls_kick_placeholder_ts") as kick:
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "endlist"},
                "http://x/real", "trace")
        kick.assert_not_called()
        self.assertEqual(session["real_status"], "ready")
        self.assertTrue(session["ready"])
        self.assertEqual(session["ph_text"], "视频已就绪，请重新点击播放")
        self.assertNotIn("real_segments", session)
        body = placeholder._hls_video_manifest(session)
        self.assertNotIn("#EXT-X-ENDLIST", body)
        assert_placeholder_hls_discontinuities(self, body)
        self.assertIn("视频已就绪，请重新点击播放",
                      placeholder._hls_subtitle_vtt(session, 0))
        session["ready_at"] = time.time() - placeholder._HLS_READY_HOLD_SECONDS - 0.1
        body = placeholder._hls_video_manifest(session)
        self.assertNotIn("#EXT-X-ENDLIST", body)
        assert_placeholder_hls_discontinuities(self, body)
        self.assertNotIn("/hls/real/", body)
        self.assertNotIn("#EXT-X-ENDLIST",
                         placeholder._hls_subtitle_manifest(session))
        self.assertIn("视频已就绪，请重新点击播放",
                      placeholder._hls_subtitle_vtt(session, 2))

    def test_hls_active_complex_session_holds_until_replay(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "ph.ts"
        ts.write_bytes(b"ts-placeholder")
        ff = self.root / "ff"
        ff.write_bytes(b"")
        cfg = dict(self._hls_cfg(), placeholder_hls_ready_mode="endlist")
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
        self.assertTrue(session["ready"])
        video = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""):
            placeholder.serve(video, path + "/hls/video.m3u8")
        vbody = video.wfile.getvalue().decode()
        self.assertNotIn("#EXT-X-ENDLIST", vbody)
        assert_placeholder_hls_discontinuities(self, vbody)
        self.assertNotIn("/hls/real/", vbody)
        subs = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(placeholder, "status_for",
                          return_value={"ok": True, "text": "waiting"}):
            placeholder.serve(subs, path + "/hls/subs.m3u8")
        self.assertNotIn("#EXT-X-ENDLIST", subs.wfile.getvalue().decode())
        # The next playback uses the original real-video path.
        h2 = FakeHandler()
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder.library, "catalog_entry", return_value=WORK), \
             patch.object(placeholder.library, "get", return_value=None), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            placeholder.serve(h2, path)
        self.assertEqual(h2.responses, [302])
        self.assertEqual(h2.header("Location"), "http://x/real")
        self.assertIsNone(placeholder._hls_session(placeholder.parse_path(path)))

    def test_hls_cleanup_drops_ready_endlist_session_after_ttl(self):
        key = ("z", 1, 1, False)
        now = time.time()
        ready = {"key": key, "started": now, "last_seen": now,
                 "ready": True, "ready_mode": "endlist",
                 "ready_at": now - placeholder._HLS_READY_HOLD_SECONDS - 1}
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = ready
        self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
        placeholder._hls_cleanup_stale(now + placeholder._HLS_ENDLIST_GRACE + 1)
        self.assertIn(key, placeholder._HLS_SESSIONS)
        placeholder._hls_cleanup_stale(now + placeholder._HLS_TTL + 1)
        self.assertNotIn(key, placeholder._HLS_SESSIONS)

    def test_hls_cleanup_drops_ended_session_after_grace(self):
        key = ("x", 1, 1, False)
        ended = {"key": key, "started": time.time(), "last_seen": time.time(),
                 "endlist_served": True,
                 "endlist_served_at": time.time() - placeholder._HLS_ENDLIST_GRACE - 1}
        fresh = {"key": ("y", 1, 1, False), "started": time.time(),
                 "last_seen": time.time()}
        with placeholder._HLS_LOCK:
            placeholder._HLS_SESSIONS[key] = ended
            placeholder._HLS_SESSIONS[("y", 1, 1, False)] = fresh
        placeholder._hls_cleanup_stale()
        self.assertNotIn(key, placeholder._HLS_SESSIONS)
        self.assertIn(("y", 1, 1, False), placeholder._HLS_SESSIONS)
        placeholder._HLS_SESSIONS.pop(("y", 1, 1, False), None)

    def test_hls_real_worker_complex_source_holds_ready(self):
        ff = self.root / "ff"
        ff.write_bytes(b"")
        session = {"real_status": "probing"}
        with patch.object(placeholder, "_find_ffmpeg", return_value=str(ff)), \
             patch.object(placeholder, "_hls_source_url", return_value="src"), \
             patch.object(placeholder, "_hls_probe_source",
                          return_value={"ok": False, "reason": "多个音轨"}):
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "endlist"},
                "http://x/real", "trace")
        self.assertEqual(session["real_status"], "complex")
        self.assertTrue(session["real_done"])
        self.assertTrue(session["fallback"])
        self.assertEqual(session["real_reason"], "多个音轨")
        self.assertNotIn("real_segments", session)
        self.assertTrue(session.get("ready"))
        self.assertEqual(session["ph_text"], placeholder._HLS_READY_TEXT)
        body = placeholder._hls_video_manifest(dict(
            session, base_path="/v/placeholder/abcdef123456/S01E01",
            started=time.time(), ph_count=2, ready_mode="endlist"))
        self.assertNotIn("#EXT-X-ENDLIST", body)
        assert_placeholder_hls_discontinuities(self, body)

    def test_hls_real_worker_ffmpeg_unavailable_holds_ready(self):
        session = {"real_status": "probing"}
        with patch.object(placeholder, "_find_ffmpeg", return_value=""):
            placeholder._hls_real_worker(
                session, {"placeholder_hls_ready_mode": "endlist"},
                "http://x/real", "trace")
        self.assertEqual(session["real_status"], "failed")
        self.assertTrue(session["real_done"])
        self.assertTrue(session["fallback"])
        self.assertTrue(session.get("ready"))
        self.assertEqual(session["ph_text"], placeholder._HLS_READY_TEXT)
        body = placeholder._hls_video_manifest(dict(
            session, base_path="/v/placeholder/abcdef123456/S01E01",
            started=time.time(), ph_count=2, ready_mode="endlist"))
        self.assertNotIn("#EXT-X-ENDLIST", body)
        assert_placeholder_hls_discontinuities(self, body)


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
        self.assertEqual(
            placeholder._hls_status_text({"refreshing": True, "text": "已触发来源刷新，正在刷新"}),
            "已触发来源刷新，正在刷新")
        self.assertEqual(
            placeholder._hls_status_text({"error": "来源刷新完成，未找到可下载的这一集片源"}),
            "来源刷新完成，未找到可下载片源")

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
        def fake_ts(text, prewarm=False, cfg=None):
            calls.append((text, prewarm, cfg))
            return ""
        cfg = dict(placeholder.C.DEFAULTS,
                   placeholder_video_width=640, placeholder_video_height=360)
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_hls_placeholder_ts", side_effect=fake_ts):
            placeholder._hls_prewarm_worker(texts=["下载中 40%", "正在搜索片源…"])
        self.assertEqual(calls, [("下载中 40%", True, cfg), ("正在搜索片源…", True, cfg)])

    def test_hls_uncovered_text_falls_back_to_on_demand(self):
        fake = self.root / "fallback.ts"
        fake.write_bytes(b"x" * 2048)
        session = {"ph_text": "未覆盖文案", "ph_ready_text": "",
                   "ph_pending_text": "", "ph_ts": ""}
        cfg = {"placeholder_video_width": 640, "placeholder_video_height": 360}
        with patch.object(placeholder.C, "load", return_value=cfg), \
             patch.object(placeholder, "_hls_placeholder_ts",
                          return_value=str(fake)) as make:
            placeholder._hls_kick_placeholder_ts(session, "未覆盖文案")
            for _ in range(100):
                if session.get("ph_ready_text") == "未覆盖文案":
                    break
                time.sleep(0.01)
        self.assertEqual(session.get("ph_ready_text"), "未覆盖文案")
        self.assertEqual(session.get("ph_ts"), str(fake))
        make.assert_called_once_with("未覆盖文案", cfg=cfg)

    def test_hls_serve_uses_prewarmed_cache_without_generating(self):
        path = "/v/placeholder/abcdef123456/S01E01"
        ts = self.root / "cached.ts"
        ts.write_bytes(b"x" * 2048)
        cfg = {"placeholder_hls_subtitles": False,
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
                          return_value=str(ts)) as cached, \
             patch.object(placeholder, "_hls_placeholder_ts",
                          side_effect=AssertionError("must hit cache")):
            placeholder.serve(h, path)
        cached.assert_called_once_with("正在搜索片源…", cfg)
        self.assertEqual(h.responses, [200])
        session = placeholder._hls_session(placeholder.parse_path(path))
        self.assertEqual(session["ph_ts"], str(ts))
        self.assertEqual(session["ph_text"], "正在搜索片源…")

    def test_hls_default_mode_prewarms_static_spinner(self):
        with patch.object(placeholder.C, "load", return_value=dict(placeholder.C.DEFAULTS)), \
             patch.object(placeholder, "_hls_placeholder_ts") as make_ts:
            placeholder._hls_prewarm_worker()
        make_ts.assert_called_once_with("", prewarm=True, static=True,
                                        cfg=placeholder.C.DEFAULTS)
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

        refreshing = {"ok": True, "refreshing": True,
                      "message": "已触发来源刷新，正在刷新"}
        with patch.object(video_manager.VideoManager, "enqueue_trial_episode",
                          return_value=refreshing), \
             patch.object(self.A.event_checker, "download_requested") as kick:
            status, r4 = self.call("/api/work/download_episode",
                                   {"id": "w1", "season": 1, "ep": 2})
        self.assertEqual(status, 200)
        self.assertEqual(r4, refreshing)
        kick.assert_not_called()

    def test_api_complete_season_counts_and_errors(self):
        work = {"id": "w1", "title": "Test", "library": "动漫",
                "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}, {"ep": 3}]}]}
        result = {"ok": True, "exist": 1, "queued": 1, "pending": 0,
                  "errors": ["E3:no source"], "total": 3, "error": ""}
        done = threading.Event()
        with patch.object(self.A.library, "get", return_value=work), \
             patch.object(self.A.library, "catalog_entry", return_value=None), \
             patch.object(video_manager.VideoManager, "enqueue_trial_season",
                          return_value=result) as enq, \
             patch.object(self.A.engine, "run_and_save",
                          side_effect=lambda **kw: done.set() or {"ok": True}):
            status, r = self.call("/api/work/complete_season", {"id": "w1", "season": 1})
            self.assertEqual(status, 200)
            self.assertTrue(done.wait(2))
        self.assertEqual(r, result)
        self.assertEqual(r["errors"], ["E3:no source"])
        enq.assert_called_once()
        self.assertEqual(enq.call_args.kwargs["episodes"], [1, 2, 3])

        with patch.object(self.A.library, "get", return_value=None), \
             patch.object(self.A.library, "catalog_entry", return_value=None):
            status, r = self.call("/api/work/complete_season", {"id": "missing"})
        self.assertEqual(status, 200)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "找不到作品")

        work_no_eps = {"id": "w2", "title": "Test", "library": "动漫", "seasons": []}
        with patch.object(self.A.library, "get", return_value=work_no_eps), \
             patch.object(self.A.library, "catalog_entry", return_value=None), \
             patch.object(video_manager.VideoManager, "enqueue_trial_season",
                          return_value={"ok": False, "total": 1,
                                        "errors": ["E1:no source"],
                                        "error": "E1:no source"}), \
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
