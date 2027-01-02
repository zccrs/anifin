import io
import http.server
import json
import re
import sys
import threading
import urllib.request
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import playback_urls as P
import jfproxy
import direct_stream
import placeholder

CFG = {"public_base": "https://anifin.example", "jellyfin": {"api_key": "secret"}}
INTERNAL = "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787"
PATH = "/v/placeholder/336d316f770c/S01E01"


class PlaybackUrlsTest(unittest.TestCase):
    def test_playback_info_collapses_same_file_from_user_and_quarter_views(self):
        user_view = {
            "Id": "user-view", "Name": "1080p - 10bit",
            "Path": INTERNAL + "/v/115/m1~same-fid/user-view.mkv",
            "Container": "mkv", "MediaStreams": [{"Type": "Video", "Codec": "hevc"}],
        }
        quarter_view = {
            "Id": "quarter-view", "Name": "葬送的芙莉莲 第一季 - S01E03",
            "Path": INTERNAL + "/v/115/m1~same-fid/episode.mkv",
            "Container": "mkv", "MediaStreams": [{"Type": "Video", "Codec": "hevc"}],
        }
        response = {"MediaSources": [user_view, quarter_view]}

        self.assertTrue(P.normalize_playback_info(response, CFG))
        self.assertEqual(response["MediaSources"], [user_view])

    def test_playback_info_keeps_distinct_video_versions(self):
        low = {"Id": "low", "Path": INTERNAL + "/v/115/m1~fid-1080p/episode.mkv"}
        high = {"Id": "high", "Path": INTERNAL + "/v/115/m1~fid-2160p/episode.mkv"}
        response = {"MediaSources": [low, high]}

        self.assertFalse(P.normalize_playback_info(response, CFG))
        self.assertEqual(response["MediaSources"], [low, high])

    def test_playback_info_resolves_strm_paths_before_deduping(self):
        user_view = {"Id": "user-view", "Path": "/media/anif/user-library/动漫/episode.strm"}
        quarter_view = {"Id": "quarter-view", "Path": "/media/anif/quarter-library/动漫/2023年-夏季番/episode.strm"}
        response = {"MediaSources": [user_view, quarter_view]}

        with patch("direct_stream._source_file", side_effect=[
                INTERNAL + "/v/115/m1~same-fid/user-view.mkv",
                INTERNAL + "/v/115/m1~same-fid/episode.mkv"]):
            self.assertTrue(P.normalize_playback_info(response, CFG))

        self.assertEqual(response["MediaSources"], [user_view])

    def test_hls_playback_info_fills_placeholder_streams_and_drops_bad_alternate(self):
        cfg = dict(CFG, placeholder_video_width=1280,
                   placeholder_video_height=720)
        placeholder_source = {
            "Id": "placeholder", "Path": INTERNAL + PATH,
            "Container": "strm", "MediaStreams": [],
            "SupportsDirectPlay": True, "SupportsDirectStream": True,
        }
        data = {"MediaSources": [placeholder_source]}
        self.assertTrue(P.normalize_playback_info(data, cfg))
        self.assertEqual(placeholder_source["Container"], "m3u8")
        # Without a DeviceProfile, preserve Jellyfin's existing capability flags.
        self.assertTrue(placeholder_source["SupportsDirectPlay"])
        self.assertTrue(placeholder_source["SupportsDirectStream"])
        self.assertEqual([(s["Type"], s["Codec"]) for s in placeholder_source["MediaStreams"]],
                         [("Video", "h264"), ("Audio", "aac"), ("Subtitle", "webvtt")])
        self.assertEqual((placeholder_source["MediaStreams"][0]["Width"],
                          placeholder_source["MediaStreams"][0]["Height"]), (3840, 2160))
        self.assertEqual(placeholder_source["MediaStreams"][0]["Level"], 51)
        self.assertEqual(placeholder_source["MediaStreams"][0]["Profile"], "High")
        self.assertEqual(placeholder_source["MediaStreams"][1]["SampleRate"], 48000)

        real_source = {
            "Id": "real", "Path": INTERNAL + "/v/115/m1~fid/episode.mkv",
            "Container": "mkv", "MediaStreams": [
                {"Type": "Video", "Codec": "hevc"},
                {"Type": "Audio", "Codec": "aac"},
            ],
            "SupportsDirectPlay": True, "SupportsDirectStream": True,
        }
        data = {"MediaSources": [real_source, {
            "Id": "placeholder", "Path": INTERNAL + PATH,
            "Container": "strm", "MediaStreams": [],
        }]}
        self.assertTrue(P.normalize_playback_info(data, cfg))
        self.assertEqual(data["MediaSources"], [real_source])

    def test_hls_placeholder_advertises_senplayer_external_subtitle_stream(self):
        item_id = "a" * 32
        source_id = "placeholder-source"
        source = {"Id": source_id, "Path": INTERNAL + PATH,
                  "Container": "strm", "MediaStreams": []}
        data = {"MediaSources": [source]}
        cfg = dict(CFG, placeholder_hls_subtitles=True)

        self.assertTrue(P.normalize_playback_info(data, cfg, item_id=item_id))
        subtitle = next(s for s in source["MediaStreams"]
                        if s["Type"] == "Subtitle")
        self.assertEqual(subtitle["Codec"], "webvtt")
        self.assertEqual(subtitle["DeliveryMethod"], "Hls")
        self.assertEqual(subtitle["DeliveryUrl"], INTERNAL + PATH + "/hls/subs.m3u8")
        cfg = dict(CFG)
        self.assertTrue(P.rewrite(data, {"Host": "anifin.example"}, cfg,
                                  user_id="b" * 32, item_id=item_id))
        claims = P.claims(subtitle["DeliveryUrl"].split(P.PREFIX, 1)[1], cfg)
        self.assertEqual(claims[1:], [PATH + "/hls/subs.m3u8", item_id, "b" * 32])

        class Handler:
            command = "GET"
            def __init__(self):
                self.wfile = io.BytesIO()
                self.headers_out = []
                self.status = None
            def send_response(self, status): self.status = status
            def send_header(self, name, value): self.headers_out.append((name, value))
            def end_headers(self): pass

        session = {"ph_text": "正在离线下载 42%", "subtitle_title": "测试番剧 第 1 集"}
        key = P._subtitle_source_key(item_id, source_id, subtitle["Index"])
        with P._PLACEHOLDER_SUBTITLE_LOCK:
            P._PLACEHOLDER_SUBTITLE_SOURCES[key] = (PATH, 9999999999)
        self.addCleanup(P._PLACEHOLDER_SUBTITLE_SOURCES.pop, key, None)
        handler = Handler()
        with patch.object(placeholder, "_hls_session", return_value=session):
            self.assertTrue(P.serve_placeholder_subtitle(
                handler, item_id, source_id, subtitle["Index"]))
        self.assertEqual(handler.status, 200)
        self.assertIn(b"WEBVTT", handler.wfile.getvalue())
        self.assertIn("42%", handler.wfile.getvalue().decode())
        for flag in ("real_started", "real_done"):
            session = {"ph_text": "正在离线下载 42%", "subtitle_title": "测试番剧 第 1 集",
                       flag: True}
            ready = Handler()
            with patch.object(placeholder, "_hls_session", return_value=session):
                self.assertTrue(P.serve_placeholder_subtitle(
                    ready, item_id, source_id, subtitle["Index"]))
            text = ready.wfile.getvalue().decode()
            self.assertIn(placeholder._HLS_READY_TEXT, text)
            self.assertNotIn("42%", text)

    def test_jellyfin_standard_subtitle_stream_is_intercepted_by_anifin(self):
        item_id, source_id, index = "a" * 32, "placeholder-source", "2"
        handler = SimpleNamespace(
            path="/jellyfin/Videos/%s/%s/Subtitles/%s/Stream.webvtt" %
                 (item_id, source_id, index),
            command="GET")
        with patch.object(P, "placeholder_subtitle_registered", return_value=True), \
             patch.object(P, "serve_placeholder_subtitle", return_value=True) as serve, \
             patch.object(jfproxy, "upstream", return_value=("127.0.0.1", 8096)), \
             patch.object(direct_stream, "redirect_target", return_value=""), \
             patch.object(jfproxy, "_playback_identity", return_value="u" * 32):
            jfproxy.proxy(handler)
        serve.assert_called_once_with(handler, item_id, source_id, index)

    def test_unauthenticated_placeholder_subtitle_stream_is_rejected(self):
        item_id, source_id, index = "a" * 32, "placeholder-source", "2"
        handler = SimpleNamespace(
            path="/jellyfin/Videos/%s/%s/Subtitles/%s/Stream.webvtt" %
                 (item_id, source_id, index),
            command="GET", send_error=MagicMock())
        with patch.object(P, "placeholder_subtitle_registered", return_value=True), \
             patch.object(P, "serve_placeholder_subtitle") as serve, \
             patch.object(jfproxy, "upstream", return_value=("127.0.0.1", 8096)), \
             patch.object(direct_stream, "redirect_target", return_value=""), \
             patch.object(jfproxy, "_playback_identity", return_value=""):
            jfproxy.proxy(handler)
        serve.assert_not_called()
        handler.send_error.assert_called_once_with(403)

    def test_web_device_profile_marks_placeholder_hls_as_direct_playable(self):
        # Mirrors the direct HLS entries built by jellyfin-web's
        # browserDeviceProfile.js (Container=hls, h264 plus AAC in TS).
        web_profile = {
            "DirectPlayProfiles": [
                {"Container": "mp4", "Type": "Video", "VideoCodec": "h264",
                 "AudioCodec": "aac"},
                {"Container": "hls", "Type": "Video", "VideoCodec": "h264",
                 "AudioCodec": "aac"},
            ],
            "TranscodingProfiles": [],
        }
        for ready_mode in ("endlist", "continue"):
            with self.subTest(ready_mode=ready_mode):
                source = {"Path": INTERNAL + PATH, "Container": "strm",
                          "MediaStreams": [], "SupportsDirectPlay": False,
                          "SupportsDirectStream": False, "SupportsTranscoding": False}
                response = {"MediaSources": [source]}
                self.assertTrue(P.normalize_playback_info(
                    response, dict(CFG, vod_mode="hls",
                                   placeholder_hls_ready_mode=ready_mode),
                    device_profile=web_profile))
                self.assertEqual(source["Container"], "hls")
                self.assertTrue(source["SupportsDirectPlay"])
                self.assertFalse(source["SupportsTranscoding"])
                self.assertNotIn("TranscodingUrl", source)
                self.assertEqual({(x["Type"], x["Codec"]) for x in source["MediaStreams"]},
                                 {("Video", "h264"), ("Audio", "aac"),
                                  ("Subtitle", "webvtt")})

    def test_m3u8_device_profile_matches_and_keeps_container(self):
        source = {"Path": INTERNAL + PATH, "Container": "strm",
                  "MediaStreams": [], "SupportsDirectPlay": False,
                  "SupportsDirectStream": False}
        response = {"MediaSources": [source]}
        profile = {"DirectPlayProfiles": [
            {"Container": "m3u8", "Type": "Video", "VideoCodec": "h264",
             "AudioCodec": "aac"}]}
        self.assertTrue(P.normalize_playback_info(
            response, dict(CFG, vod_mode="hls"), device_profile=profile))
        self.assertEqual(source["Container"], "m3u8")
        self.assertTrue(source["SupportsDirectPlay"])
        self.assertTrue(source["SupportsDirectStream"])

    def test_hls_device_profile_with_omitted_codecs_is_a_playable_wildcard(self):
        # Native Jellyfin clients may advertise HLS by container only. Empty
        # optional codec lists must not make a valid H.264/AAC HLS source vanish.
        profiles = [
            {"Container": "m3u8", "Type": "Video"},
            {"Container": "hls", "Type": "Video", "VideoCodec": "h264"},
            {"Container": "hls", "Type": "Video", "VideoCodec": None,
             "AudioCodec": ""},
        ]
        for direct_profile in profiles:
            with self.subTest(profile=direct_profile):
                source = {"Path": INTERNAL + PATH, "Container": "strm",
                          "MediaStreams": [], "SupportsDirectPlay": False,
                          "SupportsDirectStream": False}
                response = {"MediaSources": [source]}
                self.assertTrue(P.normalize_playback_info(
                    response, dict(CFG, vod_mode="hls"),
                    device_profile={"DirectPlayProfiles": [direct_profile]}))
                self.assertEqual(source["Container"], direct_profile["Container"])
                self.assertTrue(source["SupportsDirectPlay"])
                self.assertTrue(source["SupportsDirectStream"])
                self.assertEqual({(stream["Type"], stream["Codec"])
                                  for stream in source["MediaStreams"]},
                                 {("Video", "h264"), ("Audio", "aac"),
                                  ("Subtitle", "webvtt")})

    def test_senplayer_hls_transcoding_profile_accepts_placeholder_hls(self):
        # Captured from SenPlayer on macOS: DirectPlayProfiles omit HLS, while
        # TranscodingProfiles advertise HLS/TS with H.264 and AAC support.
        profile = {
            "DirectPlayProfiles": [{
                "Container": "mov,mp4,mkv,webm", "Type": "Video",
                "VideoCodec": "h264,hevc,dvhe,dvh1,h264,hevc,hev1,mpeg4,vp9",
                "AudioCodec": "aac,mp3,wav,ac3,eac3,flac,truehd,dts,dca,opus",
            }],
            "TranscodingProfiles": [{
                "Container": "ts", "Type": "Video", "Protocol": "hls",
                "VideoCodec": "hevc,h264,mpeg4",
                "AudioCodec": "aac,mp3,wav,ac3,eac3,flac,opus",
            }],
        }
        source = {"Path": INTERNAL + PATH, "Container": "strm",
                  "MediaStreams": [], "SupportsDirectPlay": False,
                  "SupportsDirectStream": False, "SupportsTranscoding": False}
        response = {"MediaSources": [source]}
        self.assertTrue(P.normalize_playback_info(
            response, dict(CFG, vod_mode="hls"), device_profile=profile))
        self.assertEqual(source["Container"], "m3u8")
        self.assertTrue(source["SupportsDirectPlay"])
        self.assertTrue(source["SupportsDirectStream"])
        self.assertEqual([(stream["Type"], stream["Codec"])
                          for stream in source["MediaStreams"]],
                         [("Video", "h264"), ("Audio", "aac"),
                          ("Subtitle", "webvtt")])

    def test_senplayer_hls_profile_rejects_unsupported_codec(self):
        profile = {"DirectPlayProfiles": [{
            "Container": "mov,mp4,mkv,webm", "Type": "Video",
            "VideoCodec": "h264", "AudioCodec": "aac",
        }], "TranscodingProfiles": [{
            "Container": "ts", "Type": "Video", "Protocol": "hls",
            "VideoCodec": "hevc,mpeg4", "AudioCodec": "aac",
        }]}
        source = {"Path": INTERNAL + PATH, "Container": "strm",
                  "MediaStreams": [], "SupportsDirectPlay": True,
                  "SupportsDirectStream": True}
        response = {"MediaSources": [source]}
        self.assertTrue(P.normalize_playback_info(
            response, dict(CFG, vod_mode="hls"), device_profile=profile))
        self.assertEqual(source["Container"], "m3u8")
        self.assertFalse(source["SupportsDirectPlay"])
        self.assertFalse(source["SupportsDirectStream"])

    def test_hls_transcoding_profile_rejects_each_missing_required_codec(self):
        cases = [
            {"VideoCodec": "hevc,mpeg4", "AudioCodec": "aac"},
            {"VideoCodec": "h264,mpeg4", "AudioCodec": "mp3,opus"},
        ]
        for codecs in cases:
            with self.subTest(codecs=codecs):
                profile = {"DirectPlayProfiles": [{
                    "Container": "mp4,mkv", "Type": "Video",
                    "VideoCodec": "h264,hevc", "AudioCodec": "aac,mp3",
                }], "TranscodingProfiles": [{
                    "Container": "ts", "Type": "Video", "Protocol": "hls",
                    **codecs,
                }]}
                source = {"Path": INTERNAL + PATH, "Container": "strm",
                          "MediaStreams": [], "SupportsDirectPlay": True,
                          "SupportsDirectStream": True}
                P.normalize_playback_info(
                    {"MediaSources": [source]}, dict(CFG, vod_mode="hls"), profile)
                self.assertFalse(source["SupportsDirectPlay"])
                self.assertFalse(source["SupportsDirectStream"])

    def test_hls_profile_standard_lists_empty_container_and_case_are_supported(self):
        cases = [
            {"DirectPlayProfiles": [{"Container": " HLS , MP4 ", "Type": " video ",
                                     "VideoCodec": " HEVC, H264 ", "AudioCodec": " AAC,mp3 "}]},
            {"DirectPlayProfiles": [{"Container": "", "Type": "Video",
                                     "VideoCodec": None, "AudioCodec": ""}]},
            {"DirectPlayProfiles": [{"Container": "-mkv", "Type": "Video",
                                     "VideoCodec": "-hevc", "AudioCodec": "-mp3"}]},
            {"DirectPlayProfiles": None,
             "TranscodingProfiles": [{"Protocol": "HLS", "Type": "Video", "Container": " TS ",
                                       "VideoCodec": "h264", "AudioCodec": "aac"}]},
            {"DirectPlayProfiles": [],
             "TranscodingProfiles": [{"Protocol": "hls", "Type": "Video", "Container": None,
                                       "VideoCodec": None, "AudioCodec": None}]},
        ]
        for profile in cases:
            with self.subTest(profile=profile):
                source = {"Path": INTERNAL + PATH, "Container": "strm", "MediaStreams": [],
                          "SupportsDirectPlay": False, "SupportsDirectStream": False}
                self.assertTrue(P.normalize_playback_info(
                    {"MediaSources": [source]}, dict(CFG, vod_mode="hls"), profile))
                self.assertTrue(source["SupportsDirectPlay"])

    def test_codec_and_container_profile_conditions_use_placeholder_stream_parameters(self):
        accepted = {
            "DirectPlayProfiles": [{"Container": "hls", "Type": "Video"}],
            "CodecProfiles": [{"Type": "Video", "Codec": "h264", "Container": "hls",
                "Conditions": [
                    {"Property": "VideoProfile", "Condition": "EqualsAny",
                     "Value": "High|Constrained Baseline"},
                    {"Property": "VideoLevel", "Condition": "LessThanEqual", "Value": "51"},
                    {"Property": "Width", "Condition": "GreaterThanEqual", "Value": "1280"},
                    {"Property": "VideoFramerate", "Condition": "Equals", "Value": "24"}],
                "ApplyConditions": [{"Property": "Height", "Condition": "GreaterThanEqual",
                                     "Value": "720", "IsRequired": False}]},
                {"Type": "VideoAudio", "Codec": "aac", "Container": "hls",
                 "Conditions": [{"Property": "AudioChannels", "Condition": "LessThanEqual",
                                 "Value": "2"},
                                {"Property": "AudioSampleRate", "Condition": "EqualsAny",
                                 "Value": "44100|48000"}]}],
            "ContainerProfiles": [{"Type": "Video", "Container": "m3u8,hls",
                                    "Conditions": [{"Property": "NumStreams",
                                                    "Condition": "LessThanEqual", "Value": "2"}]}],
        }
        rejected = [
            {"CodecProfiles": [{"Type": "Video", "Codec": "h264", "Conditions": [
                {"Property": "VideoLevel", "Condition": "GreaterThanEqual", "Value": "52"}]}]},
            {"CodecProfiles": [{"Type": "VideoAudio", "Codec": "aac", "Conditions": [
                {"Property": "AudioChannels", "Condition": "LessThanEqual", "Value": "1"}]}]},
            {"ContainerProfiles": [{"Type": "Video", "Container": "hls", "Conditions": [
                {"Property": "Height", "Condition": "LessThanEqual", "Value": "480"}]}]},
        ]
        for extra, should_match in [(accepted, True), *((item, False) for item in rejected)]:
            profile = {"DirectPlayProfiles": [{"Container": "hls", "Type": "Video"}], **extra}
            source = {"Path": INTERNAL + PATH, "Container": "strm", "MediaStreams": [],
                      "SupportsDirectPlay": True, "SupportsDirectStream": True}
            P.normalize_playback_info({"MediaSources": [source]},
                                      dict(CFG, vod_mode="hls", placeholder_video_width=1280,
                                           placeholder_video_height=720), profile)
            with self.subTest(profile=profile):
                self.assertEqual(source["SupportsDirectPlay"], should_match)

    def test_optional_unknown_conditions_and_streaming_bitrate_limit(self):
        profile = {"DirectPlayProfiles": [{"Container": "hls", "Type": "Video"}],
                   "CodecProfiles": [{"Type": "Video", "Codec": "h264", "Conditions": [
                       {"Property": "RefFrames", "Condition": "LessThanEqual", "Value": "4",
                        "IsRequired": False}]}], "MaxStreamingBitrate": 1500000}
        source = {"Path": INTERNAL + PATH, "Container": "strm", "MediaStreams": [],
                  "SupportsDirectPlay": False, "SupportsDirectStream": False}
        P.normalize_playback_info({"MediaSources": [source]}, dict(CFG, vod_mode="hls"), profile)
        self.assertTrue(source["SupportsDirectPlay"])
        source["SupportsDirectPlay"] = source["SupportsDirectStream"] = True
        profile["MaxStreamingBitrate"] = 1499999
        P.normalize_playback_info({"MediaSources": [source]}, dict(CFG, vod_mode="hls"), profile)
        self.assertFalse(source["SupportsDirectPlay"])
        self.assertFalse(source["SupportsDirectStream"])

    def test_unmatched_profiles_clear_upstream_playback_flags(self):
        profiles = [
            {"DirectPlayProfiles": [
                {"Container": "mp4", "Type": "Video", "VideoCodec": "h264",
                 "AudioCodec": "aac"}]},
            {"DirectPlayProfiles": [
                {"Container": "hls", "Type": "Video", "VideoCodec": "hevc",
                 "AudioCodec": "aac"}]},
            {"DirectPlayProfiles": [
                {"Container": "hls", "Type": "Video", "VideoCodec": "h264",
                 "AudioCodec": "mp3"}]},
        ]
        for profile in profiles:
            with self.subTest(profile=profile):
                source = {"Path": INTERNAL + PATH, "Container": "strm",
                          "MediaStreams": [], "SupportsDirectPlay": True,
                          "SupportsDirectStream": True}
                response = {"MediaSources": [source]}
                self.assertTrue(P.normalize_playback_info(
                    response, dict(CFG, vod_mode="hls"), device_profile=profile))
                self.assertFalse(source["SupportsDirectPlay"])
                self.assertFalse(source["SupportsDirectStream"])

    def test_playback_info_keeps_placeholder_format_without_real_stream_switch(self):
        cfg = dict(CFG, placeholder_video_width=640,
                   placeholder_video_height=360)
        source = {"Path": INTERNAL + PATH, "Container": "strm", "MediaStreams": []}
        data = {"MediaSources": [source]}
        self.assertTrue(P.normalize_playback_info(data, cfg))
        streams = source["MediaStreams"]
        self.assertEqual(len(streams), 3)
        self.assertEqual((streams[0]["Profile"], streams[0]["Level"],
                          streams[0]["Width"], streams[0]["Height"]),
                         ("High", 51, 3840, 2160))
        self.assertEqual((streams[1]["Type"], streams[1]["Codec"]), ("Audio", "aac"))
        self.assertEqual((streams[2]["Type"], streams[2]["Codec"]),
                         ("Subtitle", "webvtt"))
        # Legacy text mode keeps explicit 640x360 dimensions and Baseline.
        legacy_cfg = dict(cfg, placeholder_hls_subtitles=False)
        legacy_source = {"Path": INTERNAL + PATH, "Container": "strm",
                         "MediaStreams": []}
        self.assertTrue(P.normalize_playback_info(
            {"MediaSources": [legacy_source]}, legacy_cfg))
        legacy_streams = legacy_source["MediaStreams"]
        self.assertEqual(len(legacy_streams), 2)
        self.assertEqual((legacy_streams[0]["Profile"], legacy_streams[0]["Level"],
                          legacy_streams[0]["Width"], legacy_streams[0]["Height"]),
                         ("Constrained Baseline", 51, 3840, 2160))

    def test_playback_info_uses_active_continue_real_stream_metadata(self):
        cfg = dict(CFG, placeholder_hls_ready_mode="continue",
                   placeholder_video_width=640, placeholder_video_height=360)
        parsed = placeholder.parse_path(PATH)
        key = placeholder._hls_key(parsed)
        placeholder._HLS_SESSIONS[key] = {
            "base_path": PATH,
            "ready_mode": "continue",
            "real_started": True,
            "real_segments": [("real_00000.ts", 2.0)],
            "real_stream_info": {
                "profile": "High", "level": 40, "width": 1920, "height": 1080,
                "frame_rate": 23.976, "pixel_format": "yuv420p10le",
                "audio_streams": 1,
            },
        }
        self.addCleanup(placeholder._HLS_SESSIONS.pop, key, None)
        source = {"Path": INTERNAL + PATH, "Container": "strm", "MediaStreams": []}
        data = {"MediaSources": [source]}
        self.assertTrue(P.normalize_playback_info(data, cfg))
        streams = source["MediaStreams"]
        self.assertEqual(len(streams), 2)
        video, audio = streams
        self.assertEqual((video["Type"], video["Codec"]), ("Video", "h264"))
        self.assertEqual((video["Profile"], video["Level"], video["Width"],
                          video["Height"]), ("High", 40, 1920, 1080))
        self.assertEqual(video["AverageFrameRate"], 23.976)
        self.assertEqual(video["RealFrameRate"], 23.976)
        self.assertEqual(video["PixelFormat"], "yuv420p10le")
        self.assertEqual((audio["Type"], audio["Codec"]), ("Audio", "aac"))

    def test_placeholder_stream_metadata_is_added_for_legacy_vod_mode_values(self):
        for legacy in (None, "wait", "hls", "invalid"):
            with self.subTest(legacy=legacy):
                data = {"MediaSources": [{"Path": INTERNAL + PATH, "Container": "strm",
                                          "MediaStreams": []}]}
                cfg = dict(CFG)
                if legacy is not None:
                    cfg["vod_mode"] = legacy
                self.assertTrue(P.normalize_playback_info(data, cfg))
                self.assertEqual(data["MediaSources"][0]["Container"], "m3u8")
                self.assertEqual(
                    [(s["Type"], s["Codec"])
                     for s in data["MediaSources"][0]["MediaStreams"]],
                    [("Video", "h264"), ("Audio", "aac"), ("Subtitle", "webvtt")])

    def test_rewrites_nested_sources_using_request_host(self):
        data = {"Items": [{"MediaSources": [{"Path": INTERNAL + PATH},
            {"Path": INTERNAL + "/v/115/m1~123/episode.mkv"},
            {"Path": INTERNAL + "/v/quark/m1~abc/video.mkv"},
            {"Path": INTERNAL + "/v/local/key/video.mkv"},
            {"Path": "https://other.example/v/115/123/a.mkv"}]}]}
        self.assertTrue(P.rewrite(data, {"Host": "anifin.zccrs.heiyu.space"}, CFG))
        sources = data["Items"][0]["MediaSources"]
        for s, expected in zip(sources, [PATH, "/v/115/m1~123/episode.mkv",
                "/v/quark/m1~abc/video.mkv", "/v/local/key/video.mkv"]):
            self.assertTrue(s["Path"].startswith("https://anifin.zccrs.heiyu.space/v/signed/"))
            self.assertEqual(P.verify(s["Path"].split(P.PREFIX)[1], CFG), expected)
            self.assertNotIn("secret", s["Path"])
        self.assertEqual(sources[-1]["Path"], "https://other.example/v/115/123/a.mkv")

    def test_signature_expiry_and_path_validation(self):
        url = P.signed_url(PATH, "https://example.test", CFG, now=100)
        token = url.split(P.PREFIX)[1]
        self.assertEqual(P.verify(token, CFG, now=101), PATH)
        self.assertFalse(P.verify(token, CFG, now=86501))
        self.assertFalse(P.verify(token[:-1] + ("0" if token[-1] != "0" else "1"), CFG))
        self.assertFalse(P.signed_url("/v/115/id/%2e%2e", "https://example.test", CFG))
        self.assertFalse(P.signed_url(PATH, "https://example.test", {}))
        # 占位路径不绑定实例 host（中立占位地址需求）；非占位路径仍拒绝外部 host。
        self.assertTrue(P.owned_url("http://evil.example" + PATH, CFG))
        self.assertFalse(P.owned_url("http://evil.example/v/115/m1~123/a.mkv", CFG))
        self.assertFalse(P.owned_url(INTERNAL + PATH + "?x=1", CFG))

    def test_host_validation_and_fallback(self):
        self.assertEqual(P.origin({"Host": "evil\r\nX: bad"}, CFG), "https://anifin.example")
        self.assertEqual(P.origin({"Host": "media.example:8080", "X-Forwarded-Proto": "http"}, CFG),
                         "http://media.example:8080")

    def test_signed_cloud_dispatch_and_invalid_rejected(self):
        url = P.signed_url("/v/115/abc/test.mkv", "https://example.test", CFG)
        h = SimpleNamespace(path=url.split("example.test")[1], command="GET", headers={},
                            send_error=MagicMock())
        with patch("config.load", return_value=CFG), patch("proxy.handle_request") as stream:
            P.serve(h)
            self.assertEqual(stream.call_args.args, (h, "115/abc/test.mkv"))
            trace = stream.call_args.kwargs["trace"]
            self.assertRegex(trace, r"^[0-9a-f]{12}$")
            h.path = P.PREFIX + "invalid"
            P.serve(h)
            h.send_error.assert_called_once_with(403)

    def test_signed_serve_traces_verify_and_shares_trace_with_proxy(self):
        url = P.signed_url("/v/115/abc/test.mkv", "https://example.test", CFG)
        h = SimpleNamespace(path=url.split("example.test")[1], command="GET", headers={},
                            send_error=MagicMock())
        output = io.StringIO()
        with patch("config.load", return_value=CFG), patch("proxy.handle_request") as stream, \
             redirect_stdout(output):
            P.serve(h)
        trace = stream.call_args.kwargs["trace"]
        stages = set(re.findall(r"stage=([a-z_]+)", output.getvalue()))
        self.assertTrue({"config_load", "signed_verify", "signed_total"}.issubset(stages))
        for line in output.getvalue().splitlines():
            self.assertIn("trace=" + trace + " ", line)

    def test_placeholder_redirect_is_signed(self):
        url = P.signed_url(PATH, "https://example.test", CFG)
        h = SimpleNamespace(path=url.split("example.test")[1], command="HEAD", headers={"Host": "anifin.example"})
        with patch("config.load", return_value=CFG), patch("placeholder.serve") as serve:
            P.serve(h)
            args, kwargs = serve.call_args
            self.assertEqual(args, (h, PATH))
            redirect = kwargs["redirect_url"](INTERNAL + "/v/115/abc/test.mkv")
            self.assertTrue(redirect.startswith("https://anifin.example/v/signed/"))
            self.assertEqual(P.verify(redirect.split(P.PREFIX)[1], CFG), "/v/115/abc/test.mkv")

    def test_hls_segment_paths_are_signed_and_do_not_trigger_playback(self):
        seg = PATH + "/hls/ph/0.ts"
        self.assertTrue(P.valid_path(seg))
        self.assertTrue(P.owned_url("http://evil.example" + seg, CFG))
        url = P.signed_url(seg, "https://example.test", CFG)
        self.assertTrue(url)
        self.assertEqual(P.verify(url.split(P.PREFIX)[1], CFG), seg)
        h = SimpleNamespace(path=url.split("example.test")[1], command="GET",
                            headers={"Host": "anifin.example"})
        with patch("config.load", return_value=CFG), \
             patch("placeholder.serve") as serve, \
             patch.object(placeholder, "on_placeholder_playback") as trigger:
            P.serve(h)
            args, kwargs = serve.call_args
            self.assertEqual(args, (h, seg))
            signed = kwargs["sign_url"](PATH + "/hls/ph/1.ts")
            self.assertTrue(signed.startswith("https://anifin.example/v/signed/"))
            self.assertEqual(P.verify(signed.split(P.PREFIX)[1], CFG),
                             PATH + "/hls/ph/1.ts")
            trigger.assert_not_called()

    def test_all_placeholder_hls_paths_are_signable_and_strict(self):
        paths = [
            PATH + "/hls/video.m3u8",
            PATH + "/hls/ts.m3u8",
            PATH + "/hls/fmp4.m3u8",
            PATH + "/hls/subs.m3u8",
            PATH + "/hls/ph/init.mp4",
            PATH + "/hls/ph/0.m4s",
            PATH + "/hls/ph/0.ts",
            PATH + "/hls/ph/0.vtt",
            PATH + "/hls/real/init.mp4",
            PATH + "/hls/real/12.m4s",
            PATH + "/hls/real/12.ts",
            PATH + "/hls/real/12.vtt",
            PATH + "/hls/sub/2.vtt",
            "/v/placeholder/336d316f770c/movie/hls/video.m3u8",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(P.valid_path(path))
                if path.endswith((".ts", ".m4s", ".vtt", "init.mp4")):
                    self.assertIsNotNone(placeholder.parse_hls_path(path))
                url = P.signed_url(path, "https://example.test", CFG, now=100)
                self.assertTrue(url)
                token = url.split(P.PREFIX, 1)[1]
                self.assertEqual(P.claims(token, CFG, now=101)[1], path)
                self.assertEqual(P.verify(token, CFG, now=101), path)

        for path in [
            PATH + "/hls/video.m3u8/extra",
            PATH + ".mp4/hls/video.m3u8",
            PATH + "/hls/../video.m3u8",
            PATH + "/hls/sub/2.ts",
            PATH + "/hls/ph/-1.ts",
            PATH + "/hls/ph/1.ts?x=1",
            PATH + "/hls/real/other.mp4",
            "/v/placeholder/336d316f770c/S01E01/hls/video.m3u8/../../x",
        ]:
            with self.subTest(path=path):
                self.assertFalse(P.valid_path(path))
                self.assertFalse(P.signed_url(path, "https://example.test", CFG))

    def test_placeholder_hls_manifests_sign_every_uri(self):
        session = {"base_path": PATH, "started": placeholder.time.time(), "ph_count": 2,
                   "subtitles": True, "width": 640, "height": 360}
        held = dict(
            session, ready=True, ready_mode="endlist",
            ready_at=placeholder.time.time() - placeholder._HLS_READY_HOLD_SECONDS - 1,
            ph_text=placeholder._HLS_READY_TEXT)
        compat = dict(session, compat_ts=True, ready_mode="continue")
        sign = lambda path: P.signed_url(path, "https://example.test", CFG)
        for entry in (session, held):
            for manifest in (placeholder._hls_manifest(entry, sign),
                             placeholder._hls_subtitle_manifest(entry, sign)):
                self.assertNotIn("#EXT-X-ENDLIST", manifest)
                uris = [line for line in manifest.splitlines()
                        if line.startswith("https://") or "URI=\"" in line]
                self.assertTrue(uris)
                for line in uris:
                    uri = (line.split('URI="', 1)[1].split('"', 1)[0]
                           if 'URI="' in line else line)
                    self.assertIn(P.PREFIX, uri)
                    self.assertTrue(P.verify(uri.split(P.PREFIX, 1)[1], CFG))
        compat_master = placeholder._hls_manifest(compat, sign)
        signed_variants = {
            P.verify(line.split(P.PREFIX, 1)[1], CFG)
            for line in compat_master.splitlines() if line.startswith("https://")
        }
        self.assertEqual(signed_variants, {
            PATH + "/hls/ts.m3u8", PATH + "/hls/fmp4.m3u8"})
        for line in compat_master.splitlines():
            if "URI=\"" in line:
                uri = line.split('URI="', 1)[1].split('"', 1)[0]
                self.assertIn(P.PREFIX, uri)
                self.assertEqual(P.verify(uri.split(P.PREFIX, 1)[1], CFG),
                                 PATH + "/hls/subs.m3u8")

    def test_signed_placeholder_submanifests_and_vtt_are_served(self):
        class Handler:
            command = "GET"
            headers = {"Host": "anifin.example"}
            def __init__(self, path):
                self.path = path
                self.wfile = io.BytesIO()
                self.responses = []
            def send_response(self, code): self.responses.append(("status", code))
            def send_header(self, name, value): self.responses.append((name, value))
            def end_headers(self): pass
            def send_error(self, code): self.responses.append(("status", code))

        parsed = placeholder.parse_path(PATH)
        key = placeholder._hls_key(parsed)
        session = {"key": key, "base_path": PATH, "started": placeholder.time.time(), "ph_count": 2,
                   "subtitles": True, "width": 640, "height": 360,
                   "real_status": "running", "real_segments": [], "real_started": False,
                   "real_done": False, "fallback": False, "ready": False}
        with patch.dict(placeholder._HLS_SESSIONS, {key: session}, clear=False), \
             patch("config.load", return_value=CFG), \
             patch.object(placeholder, "_hls_refresh_status"), \
             patch.object(placeholder, "_hls_ensure_real"):
            for resource, content_type in (
                    ("hls/video.m3u8", "application/vnd.apple.mpegurl; charset=utf-8"),
                    ("hls/subs.m3u8", "application/vnd.apple.mpegurl; charset=utf-8"),
                    ("hls/sub/0.vtt", "text/vtt; charset=utf-8"),
                    ("hls/ph/0.vtt", "text/vtt; charset=utf-8"),
                    ("hls/real/0.vtt", "text/vtt; charset=utf-8")):
                target = PATH + "/" + resource
                signed = P.signed_url(target, "https://anifin.example", CFG)
                h = Handler(signed.split("anifin.example", 1)[1])
                P.serve(h)
                self.assertIn(("status", 200), h.responses)
                self.assertIn(("Content-Type", content_type), h.responses)
                self.assertTrue(h.wfile.getvalue())

    def test_local_http_signed_master_to_video_subs_ts_and_vtt_chain(self):
        parsed = placeholder.parse_path(PATH)
        key = placeholder._hls_key(parsed)
        session = {"key": key, "base_path": PATH, "started": placeholder.time.time(),
                   "ph_count": 2, "subtitles": True, "width": 640, "height": 360,
                   "real_status": "running", "real_segments": [], "real_started": False,
                   "real_done": False, "fallback": False, "ready": False}

        class LocalHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.headers["X-Forwarded-Proto"] = "http"
                P.serve(self)
            def log_message(self, _format, *_args): pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), LocalHandler)
        base = "http://127.0.0.1:%d" % server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        original_serve = placeholder.serve

        def serve_master(handler, target, **kwargs):
            if target != PATH:
                return original_serve(handler, target, **kwargs)
            body = placeholder._hls_manifest(session, kwargs.get("sign_url")).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)

        def serve_ts(handler, _segment):
            payload = b"fixture-ts"
            handler.send_response(200)
            handler.send_header("Content-Type", "video/mp2t")
            handler.send_header("Content-Length", str(len(payload)))
            handler.end_headers()
            handler.wfile.write(payload)

        server_thread.start()
        try:
            with patch.dict(placeholder._HLS_SESSIONS, {key: session}, clear=False), \
                 patch("config.load", return_value=CFG), \
                 patch.object(placeholder, "serve", side_effect=serve_master), \
                 patch.object(placeholder, "_hls_refresh_status"), \
                 patch.object(placeholder, "_hls_ensure_real"), \
                 patch.object(placeholder, "_serve_hls_segment", side_effect=serve_ts):
                master = P.signed_url(PATH, base, CFG)
                with urllib.request.urlopen(master) as response:
                    master_text = response.read().decode()
                    self.assertEqual(response.status, 200)
                    self.assertIn("application/vnd.apple.mpegurl", response.headers["Content-Type"])
                master_uris = [line for line in master_text.splitlines()
                               if line.startswith(("http://", "https://")) or "URI=\"" in line]
                video_url = master_text.splitlines()[-1]
                subs_url = next(line.split('URI="', 1)[1].split('"', 1)[0]
                                for line in master_text.splitlines() if 'URI="' in line)
                self.assertEqual(len(master_uris), 2, master_text)
                for url in (video_url, subs_url):
                    self.assertIn(P.PREFIX, url)
                    with urllib.request.urlopen(url) as response:
                        body = response.read().decode()
                        self.assertEqual(response.status, 200)
                        self.assertIn("#EXTM3U", body)
                    if url == video_url:
                        ph_url = next(line for line in body.splitlines()
                                      if line.startswith("http://"))
                    else:
                        vtt_url = next(line for line in body.splitlines()
                                       if line.startswith("http://"))
                with urllib.request.urlopen(ph_url) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"fixture-ts")
                with urllib.request.urlopen(vtt_url) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("text/vtt", response.headers["Content-Type"])
                    self.assertIn(b"WEBVTT", response.read())
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

    def test_placeholder_direct_play_queues_work(self):
        work = {"id": "336d316f770c"}
        with patch("library.catalog_entry", return_value=work), patch.object(placeholder, "_queue_playback") as queue:
            placeholder.on_placeholder_playback(PATH)
            queue.assert_called_once_with(work, 1, 1, False)

    def test_direct_context_redirect_and_fallback(self):
        uid, iid = "a" * 32, "b" * 32
        cfg = dict(CFG, stream_mode="direct")
        data = {"MediaSources": [{"Path": INTERNAL + "/v/115/m1~123/test.mkv"}]}
        P.rewrite(data, {"Host": "anifin.example"}, cfg, user_id=uid, item_id=iid)
        url = data["MediaSources"][0]["Path"]
        h = SimpleNamespace(path=url.split("anifin.example")[1], command="GET",
            headers={"User-Agent": "player"}, send_response=MagicMock(),
            send_header=MagicMock(), end_headers=MagicMock())
        self.assertEqual(P.claims(h.path[len(P.PREFIX):], cfg)[2:], [iid, uid])
        with patch("config.load", return_value=cfg), patch.object(direct_stream, "signed_target",
                return_value="https://cdn.example/video") as resolve, patch("proxy.handle_request") as proxy:
            P.serve(h)
            self.assertEqual(resolve.call_args.args,
                             ("/v/115/m1~123/test.mkv", iid, uid, cfg, "player"))
            self.assertRegex(resolve.call_args.kwargs["trace"], r"^[0-9a-f]{12}$")
            h.send_response.assert_called_once_with(302)
            h.send_header.assert_any_call("Location", "https://cdn.example/video")
            proxy.assert_not_called()
        with patch("config.load", return_value=cfg), patch.object(direct_stream, "signed_target", return_value=""),              patch("proxy.handle_request") as proxy:
            P.serve(h)
            self.assertEqual(proxy.call_args.args, (h, "115/m1~123/test.mkv"))
            self.assertRegex(proxy.call_args.kwargs["trace"], r"^[0-9a-f]{12}$")

    def test_direct_rechecks_user_and_source(self):
        cfg = dict(CFG, jellyfin={"api_key": "secret", "url": "http://jf"})
        path = "/v/115/m1~123/test.mkv"
        with patch.object(direct_stream.jelly, "_req", side_effect=[
                (200, {"Policy": {"EnableMediaPlayback": True}}), (200, {"Path": "/media/anif/user_meta/a.strm"})]),              patch.object(direct_stream, "_source_file", return_value=INTERNAL + path),              patch.object(direct_stream, "_checked_url", return_value="https://cdn.example/video") as check:
            self.assertEqual(direct_stream.signed_target(path, "b"*32, "a"*32, cfg, "player"), "https://cdn.example/video")
            check.assert_called_once()
        with patch.object(direct_stream.jelly, "_req", return_value=(200, {"Policy": {"IsDisabled": True}})),              patch.object(direct_stream, "_checked_url") as check:
            self.assertFalse(direct_stream.signed_target(path, "b"*32, "a"*32, cfg, "player"))
            check.assert_not_called()

    def test_direct_budget_starts_before_config_load(self):
        events = []
        real_monotonic = direct_stream.time.monotonic
        def monotonic():
            events.append("deadline")
            return real_monotonic()
        def load_cfg():
            events.append("config")
            return {"stream_mode": "direct", "jellyfin": {"url": "http://jf"}}
        item_id = "b" * 32
        handler = SimpleNamespace(
            command="GET", path="/Videos/" + item_id + "/stream?static=true",
            headers={"X-Emby-Token": "user-token", "User-Agent": "player"})
        info = {"MediaSources": [{"Id": "src", "SupportsDirectPlay": True}]}
        with patch.object(direct_stream.time, "monotonic", side_effect=monotonic), \
             patch.object(direct_stream.C, "load", side_effect=load_cfg), \
             patch.object(direct_stream.jelly, "_req", side_effect=[
                 (200, {"Id": "u", "Policy": {"EnableMediaPlayback": True}}),
                 (200, info), (200, {"Path": "/media/anif/test.strm"})]), \
             patch.object(direct_stream, "_source_file", return_value=INTERNAL + "/v/115/id/file.mkv"), \
             patch.object(direct_stream, "_checked_url", return_value=""):
            self.assertEqual(direct_stream.redirect_target(handler), "")
        self.assertEqual(events[:2], ["deadline", "config"])

    def test_proxy_traces_extension_stream_route(self):
        class Response:
            status = 200
            reason = "OK"
            def __init__(self):
                self.data = io.BytesIO(b"video")
            def getheader(self, k):
                return {"Content-Type": "video/mp4", "Content-Length": "5"}.get(k)
            def getheaders(self):
                return [("Content-Type", "video/mp4"), ("Content-Length", "5")]
            def read(self, n=-1):
                return self.data.read(n)
            def read1(self, n):
                return self.data.read(n)

        handler = SimpleNamespace(
            command="GET",
            path="/jellyfin/Videos/" + "a" * 32 + "/stream.mkv?static=true",
            headers={"Host": "anifin.example"},
            rfile=io.BytesIO(), wfile=io.BytesIO(),
            send_response=MagicMock(), send_header=MagicMock(),
            end_headers=MagicMock())
        conn = MagicMock()
        conn.getresponse.return_value = Response()
        output = io.StringIO()
        with patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch("jfproxy.http.client.HTTPConnection", return_value=conn), \
             patch("direct_stream.redirect_target", return_value=""), \
             patch("config.load", return_value=CFG), \
             patch.object(jfproxy, "_dispatch_playback") as dispatch, \
             patch.object(jfproxy.threading, "Thread") as thread_cls, \
             redirect_stdout(output):
            jfproxy.proxy(handler)
        stages = set(re.findall(r"stage=([a-z_]+)", output.getvalue()))
        self.assertTrue({"jf_headers", "jf_first_chunk"}.issubset(stages), stages)
        thread_cls.assert_called_once_with(
            target=dispatch, args=(("a" * 32, ""),), daemon=True)
        thread_cls.return_value.start.assert_called_once()
        self.assertEqual(handler.wfile.getvalue(), b"video")

    def test_proxy_rewrites_json_and_preserves_binary(self):
        class Response:
            status = 200
            reason = "OK"
            def __init__(self, data, ctype):
                self.data = io.BytesIO(data)
                self.ctype = ctype
                self.length = str(len(data))
            def getheader(self, k):
                return {"Content-Type": self.ctype, "Content-Length": self.length}.get(k)
            def getheaders(self):
                return [("Content-Type", self.ctype), ("Content-Length", self.length)]
            def read(self, n=-1):
                return self.data.read(n)
            def read1(self, n):
                return self.data.read(n)
        def run(data, ctype):
            h = SimpleNamespace(command="GET", path="/jellyfin/Items", headers={"Host": "anifin.example"},
                rfile=io.BytesIO(), wfile=io.BytesIO(), send_response=MagicMock(),
                send_header=MagicMock(), end_headers=MagicMock())
            conn = MagicMock()
            conn.getresponse.return_value = Response(data, ctype)
            with patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
                 patch("jfproxy.http.client.HTTPConnection", return_value=conn), \
                 patch("direct_stream.redirect_target", return_value=""), patch("config.load", return_value=CFG),                  patch.object(jfproxy, "_playback_identity", return_value="a"*32):
                jfproxy.proxy(h)
            return h.wfile.getvalue()
        data = json.dumps({"MediaSources": [{"Path": INTERNAL + PATH}]}).encode()
        result = json.loads(run(data, "application/json"))
        self.assertIn(P.PREFIX, result["MediaSources"][0]["Path"])
        self.assertEqual(run(b"binary-video", "video/mp4"), b"binary-video")

    def test_proxy_normalizes_hls_playback_info_before_signing_sources(self):
        class Response:
            status = 200
            reason = "OK"

            def __init__(self, data):
                self.data = io.BytesIO(data)
                self.length = str(len(data))

            def getheader(self, key):
                return {"Content-Type": "application/json", "Content-Length": self.length}.get(key)

            def getheaders(self):
                return [("Content-Type", "application/json"),
                        ("Content-Length", self.length)]

            def read(self, size=-1):
                return self.data.read(size)

            def read1(self, size):
                return self.data.read(size)

        item_id = "b" * 32
        def run(sources, device_profile=None):
            body = json.dumps({"MediaSources": sources}).encode()
            request_body = (
                json.dumps({"DeviceProfile": device_profile}).encode()
                if device_profile else b"")
            handler = SimpleNamespace(
                command="POST", path=f"/jellyfin/Items/{item_id}/PlaybackInfo",
                headers={"Host": "anifin.example", "Content-Length": str(len(request_body))},
                rfile=io.BytesIO(request_body), wfile=io.BytesIO(),
                send_response=MagicMock(), send_header=MagicMock(), end_headers=MagicMock())
            conn = MagicMock()
            conn.getresponse.return_value = Response(body)
            with patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
                 patch("jfproxy.http.client.HTTPConnection", return_value=conn), \
                 patch("direct_stream.redirect_target", return_value=""), \
                 patch("config.load", return_value=dict(CFG)), \
                 patch.object(jfproxy, "_playback_identity", return_value="a" * 32):
                jfproxy.proxy(handler)
            return json.loads(handler.wfile.getvalue())

        real = {"Id": "real", "Path": INTERNAL + "/v/115/m1~fid/episode.mkv",
                "Container": "mkv", "MediaStreams": [
                    {"Type": "Video", "Codec": "hevc"},
                    {"Type": "Audio", "Codec": "aac"}],
                "SupportsDirectPlay": True, "SupportsDirectStream": True}
        placeholder_source = {"Id": "placeholder", "Path": INTERNAL + PATH,
                              "Container": "strm", "MediaStreams": [],
                              "SupportsDirectPlay": True, "SupportsDirectStream": True}
        result = run([real, placeholder_source])
        self.assertEqual(len(result["MediaSources"]), 1)
        self.assertEqual(result["MediaSources"][0]["Id"], "real")
        self.assertTrue(result["MediaSources"][0]["Path"].startswith(
            "https://anifin.example" + P.PREFIX))
        web_profile = {"DirectPlayProfiles": [
            {"Container": "hls", "Type": "Video", "VideoCodec": "h264",
             "AudioCodec": "aac"}], "TranscodingProfiles": []}
        placeholder_source["SupportsDirectPlay"] = False
        result = run([placeholder_source], web_profile)
        stream_source = result["MediaSources"][0]
        self.assertEqual(stream_source["Container"], "hls")
        self.assertTrue(stream_source["SupportsDirectPlay"])
        self.assertEqual([(s["Type"], s["Codec"]) for s in stream_source["MediaStreams"]],
                         [("Video", "h264"), ("Audio", "aac"), ("Subtitle", "webvtt")])
        self.assertTrue(stream_source["Path"].startswith(
            "https://anifin.example" + P.PREFIX))
        unsupported_profile = {"DirectPlayProfiles": [
            {"Container": "hls", "Type": "Video", "VideoCodec": "hevc",
             "AudioCodec": "aac"}]}
        placeholder_source.update({"SupportsDirectPlay": True,
                                   "SupportsDirectStream": True})
        result = run([placeholder_source], unsupported_profile)
        stream_source = result["MediaSources"][0]
        self.assertFalse(stream_source["SupportsDirectPlay"])
        self.assertFalse(stream_source["SupportsDirectStream"])


if __name__ == "__main__":
    unittest.main()
