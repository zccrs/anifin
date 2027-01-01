import os
import sys
import io
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import follow_ops as F
import jfproxy
import placeholder


class ProxyHandler:
    def __init__(self, path, command="GET"):
        self.path, self.command = path, command
        self.request_version = "HTTP/1.1"
        self.headers = {"Host": "anifin.test"}
        self.rfile = io.BytesIO()
        self.wfile = io.BytesIO()
        self.responses = []
        self.sent_headers = []
        self.close_connection = False

    def send_response(self, status, _reason=None):
        self.responses.append(status)

    def send_header(self, name, value):
        self.sent_headers.append((name, str(value)))

    def end_headers(self):
        pass

    def flush(self):
        pass

    def send_error(self, status):
        self.responses.append(status)


class ProxyResponse:
    status, reason = 200, "OK"

    def __init__(self, body):
        self.body = body
        self.sent = False

    def getheader(self, name):
        return str(len(self.body)) if name.lower() == "content-length" else None

    def getheaders(self):
        return [("Content-Type", "text/vtt; charset=utf-8"),
                ("Content-Length", str(len(self.body)))]

    def read(self, _size=-1):
        if self.sent:
            return b""
        self.sent = True
        return self.body


class ProxyConnection:
    def __init__(self, _host, _port, **_kwargs):
        self.response = ProxyResponse(b"JF original subtitle")
        self.requested = False

    def request(self, *_args, **_kwargs):
        self.requested = True

    def getresponse(self):
        return self.response

    def close(self):
        pass


def _decode_chunks(raw):
    out = bytearray()
    pos = 0
    while pos < len(raw):
        end = raw.find(b"\r\n", pos)
        if end < 0:
            break
        size = int(raw[pos:end], 16)
        pos = end + 2
        if size == 0:
            break
        out.extend(raw[pos:pos + size])
        pos += size + 2
    return out.decode("utf-8")


def _vtt_seconds(value):
    h, m, s = value.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


class FollowTests(unittest.TestCase):
    def test_proxy_uses_detected_base(self):
        with patch.object(jfproxy, "_base_path", ""):
            path = "/jellyfin/Users/Me?x=1"
            jfproxy.set_upstream_base("http://jf/")
            self.assertEqual(jfproxy.fwd_path(path), "/Users/Me?x=1")
            jfproxy.set_upstream_base("http://jf/jellyfin/")
            self.assertEqual(jfproxy.fwd_path(path), path)

    def test_playback_start_item_detection(self):
        iid = "c" * 32
        self.assertEqual(
            jfproxy._playback_start_item(f"/jellyfin/Items/{iid}/PlaybackInfo", "POST"),
            iid,
        )
        self.assertEqual(
            jfproxy._playback_start_item(f"/jellyfin/Videos/{iid}/PlaybackInfo", "GET"),
            iid,
        )
        self.assertEqual(
            jfproxy._playback_start_item(f"/jellyfin/Videos/{iid}/stream", "GET"), "")
        self.assertEqual(
            jfproxy._playback_event(f"/jellyfin/Videos/{iid}/stream.mkv?static=true", "GET"),
            (iid, ""))
        body = ('{"ItemId":"%s"}' % iid).encode()
        self.assertEqual(
            jfproxy._playback_start_item("/jellyfin/Sessions/Playing", "POST", body),
            iid,
        )
        self.assertEqual(
            jfproxy._playback_start_item(
                "/jellyfin/Sessions/Playing/Progress", "POST", body), "")
        self.assertEqual(
            jfproxy._playback_start_item(
                "/jellyfin/Sessions/Playing/Stopped", "POST", body), "")
        self.assertEqual(
            jfproxy._playback_start_item(
                "/jellyfin/Sessions/Playing", "POST", b'{"ItemId":"bad"}'), "")

    def test_subtitle_stream_route_detects_supported_jf_formats(self):
        iid = "c" * 32
        self.assertEqual(jfproxy._subtitle_stream_request(
            f"/jellyfin/Videos/{iid}/ms1/Subtitles/0/Stream.vtt?UserId=user", "GET"),
            (iid, "user", "vtt"))
        self.assertEqual(jfproxy._subtitle_stream_request(
            f"/Videos/{iid}/ms1/Subtitles/2/Stream.ass", "HEAD"),
            (iid, "", "ass"))
        self.assertIsNone(jfproxy._subtitle_stream_request(
            f"/jellyfin/Videos/{iid}/stream.mkv", "GET"))
        self.assertIsNone(jfproxy._subtitle_stream_request(
            f"/jellyfin/Videos/{iid}/ms1/Subtitles/0/Stream.vtt", "POST"))

    def test_proxy_serves_wait_subtitle_and_preserves_non_placeholder_subtitle(self):
        iid = "d" * 32
        path = f"/jellyfin/Videos/{iid}/ms1/Subtitles/0/Stream.vtt?UserId=spoofed"
        generated = ProxyHandler(path)
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch.object(jfproxy, "_playback_identity", return_value="real-user") as identity, \
             patch.object(placeholder, "wait_subtitle_for_item", side_effect=[
                 {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                  "text": "status 42%"},
                 {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                  "text": "status 53%"},
                 None]) as wait, \
             patch("jfproxy.time.sleep"):
            jfproxy.proxy(generated)
        self.assertEqual(generated.responses, [200])
        self.assertIn(("Transfer-Encoding", "chunked"), generated.sent_headers)
        self.assertFalse(any(name.lower() == "content-length"
                             for name, _ in generated.sent_headers))
        self.assertIn(b"status 42%", generated.wfile.getvalue())
        self.assertIn(b"status 53%", generated.wfile.getvalue())
        self.assertIn(("Cache-Control",
                       "no-store, no-cache, must-revalidate, no-transform"),
                      generated.sent_headers)
        self.assertIn(("X-Accel-Buffering", "no"), generated.sent_headers)
        identity.assert_called_once()
        self.assertEqual(wait.call_args_list[0].args[:2], (iid, "real-user"))
        # Every refresh gets a fresh trace instead of reusing the request trace.
        traces = [call.kwargs.get("trace") for call in wait.call_args_list]
        self.assertEqual(len(traces), 3)
        self.assertEqual(len(set(traces)), 3)

        # Unauthenticated subtitle requests must not be intercepted.
        placeholder._WAIT_SUBTITLE_SESSIONS.clear()
        unauthenticated = ProxyHandler(path)
        upstream = ProxyConnection("jf", 8096)
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch.object(jfproxy, "_playback_identity", return_value=""), \
             patch.object(placeholder, "wait_subtitle_for_item") as wait, \
             patch("danmu_refresh.intercept", return_value=False), \
             patch("http.client.HTTPConnection", return_value=upstream):
            jfproxy.proxy(unauthenticated)
        wait.assert_not_called()
        self.assertEqual(unauthenticated.responses, [200])
        self.assertEqual(unauthenticated.wfile.getvalue(), b"JF original subtitle")
        self.assertTrue(upstream.requested)

        # Without an active placeholder session, preserve the Jellyfin response.
        normal = ProxyHandler(path)
        upstream = ProxyConnection("jf", 8096)
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch.object(jfproxy, "_playback_identity", return_value="real-user"), \
             patch.object(placeholder, "wait_subtitle_for_item", return_value=None), \
             patch("danmu_refresh.intercept", return_value=False), \
             patch("http.client.HTTPConnection", return_value=upstream):
            jfproxy.proxy(normal)
        self.assertEqual(normal.responses, [200])
        self.assertEqual(normal.wfile.getvalue(), b"JF original subtitle")
        self.assertTrue(upstream.requested)

        # A transient initial failure (retry marker) must not start an empty
        # subtitle stream; forward to JF instead.
        retrying = ProxyHandler(path)
        upstream = ProxyConnection("jf", 8096)
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch.object(jfproxy, "_playback_identity", return_value="real-user"), \
             patch.object(placeholder, "wait_subtitle_for_item",
                          return_value={"retry": True, "format": "vtt",
                                        "session_token": "tok"}), \
             patch("danmu_refresh.intercept", return_value=False), \
             patch("http.client.HTTPConnection", return_value=upstream):
            jfproxy.proxy(retrying)
        self.assertEqual(retrying.responses, [200])
        self.assertEqual(retrying.wfile.getvalue(), b"JF original subtitle")
        self.assertTrue(upstream.requested)

    def test_wait_subtitle_cues_track_monotonic_time_during_slow_refresh(self):
        response = {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                    "text": "status 1", "start_offset": 0}
        refreshed = {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                     "text": "status 2", "start_offset": 0}
        release = threading.Event()
        calls = []

        def refresh():
            calls.append(time.monotonic())
            if len(calls) == 1:
                release.wait(0.05)
                return refreshed
            return None

        def releaser():
            time.sleep(0.05)
            release.set()

        threading.Thread(target=releaser, daemon=True).start()
        handler = ProxyHandler("/jellyfin/Videos/" + "a" * 32 + "/ms/Subtitles/0/Stream.vtt")
        started = time.monotonic()
        jfproxy._send_wait_subtitle(handler, response, refresh=refresh,
                                    refresh_interval=0.02)
        elapsed = time.monotonic() - started
        body = _decode_chunks(handler.wfile.getvalue())
        self.assertIn("status 2", body)
        cues = [(m.group(1), m.group(2), m.group(3)) for m in re.finditer(
            r"(\d\d:\d\d:\d\d\.\d\d\d) --> (\d\d:\d\d:\d\d\.\d\d\d)\n([^\n]+)", body)]
        self.assertGreaterEqual(len(cues), 4)
        starts = [_vtt_seconds(c[0]) for c in cues]
        ends = [_vtt_seconds(c[1]) for c in cues]
        # Timestamps follow real monotonic time, not an index++ counter.
        self.assertLess(starts[-1], elapsed + 0.1)
        for idx in range(1, len(cues)):
            self.assertGreaterEqual(starts[idx], ends[idx - 1] - 0.002)
            self.assertLessEqual(starts[idx], ends[idx - 1] + 0.1)
        self.assertTrue(handler.wfile.getvalue().endswith(b"0\r\n\r\n"))

    def test_wait_subtitle_refresh_errors_retry_and_terminate(self):
        response = {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                    "text": "status 1", "start_offset": 0}
        refreshed = {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                     "text": "status 2", "start_offset": 0}
        attempts = []

        def refresh():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("transient")
            if len(attempts) == 2:
                return refreshed
            return None

        handler = ProxyHandler("/jellyfin/Videos/" + "b" * 32 + "/ms/Subtitles/0/Stream.vtt")
        jfproxy._send_wait_subtitle(handler, response, refresh=refresh,
                                    refresh_interval=0.01)
        body = _decode_chunks(handler.wfile.getvalue())
        self.assertIn("status 1", body)
        self.assertIn("status 2", body)
        self.assertTrue(handler.wfile.getvalue().endswith(b"0\r\n\r\n"))

        failing = ProxyHandler("/jellyfin/Videos/" + "c" * 32 + "/ms/Subtitles/0/Stream.vtt")
        with patch.object(jfproxy, "_WAIT_SUBTITLE_MAX_REFRESH_ERRORS", 2):
            jfproxy._send_wait_subtitle(
                failing, response,
                refresh=lambda: (_ for _ in ()).throw(RuntimeError("persistent")),
                refresh_interval=0.005)
        self.assertTrue(failing.wfile.getvalue().endswith(b"0\r\n\r\n"))
        self.assertTrue(failing.close_connection)

    def test_wait_subtitle_disconnect_closes_and_clears_session(self):
        item_id = "e" * 32
        parsed = placeholder.parse_path("/v/placeholder/abcdef123456/S01E01")
        self.assertTrue(placeholder._register_wait_subtitle(
            item_id, "user1", parsed, {"id": "abcdef123456", "title": "Test",
                                       "seasons": []}))
        session = placeholder._WAIT_SUBTITLE_SESSIONS[placeholder._wait_subtitle_key(item_id)]
        token = session["token"]

        class BrokenWfile:
            def __init__(self):
                self.writes = 0

            def write(self, _data):
                self.writes += 1
                if self.writes > 1:
                    raise BrokenPipeError("gone")

            def flush(self):
                pass

        handler = ProxyHandler("/jellyfin/Videos/" + item_id + "/ms/Subtitles/0/Stream.vtt")
        handler.wfile = BrokenWfile()
        jfproxy._send_wait_subtitle(
            handler, {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                      "text": "status", "start_offset": 0},
            refresh=None, item_id=item_id, session_token=token)
        self.assertTrue(handler.close_connection)
        self.assertNotIn(placeholder._wait_subtitle_key(item_id),
                         placeholder._WAIT_SUBTITLE_SESSIONS)

    def test_wait_subtitle_disconnect_does_not_wait_for_stuck_refresh(self):
        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def stuck_refresh():
            refresh_started.set()
            release_refresh.wait(5)
            return None

        class BrokenAfterWrites:
            def __init__(self, limit, ready):
                self.writes = 0
                self.limit = limit
                self.ready = ready

            def write(self, _data):
                self.writes += 1
                if self.writes > self.limit:
                    self.ready.wait(0.5)
                    raise BrokenPipeError("gone")

            def flush(self):
                pass

        handler = ProxyHandler("/jellyfin/Videos/" + "e" * 32 + "/ms/Subtitles/0/Stream.vtt")
        # VTT header (3 writes) + first cue (3 writes) succeed; the next tick
        # disconnects while refresh is still blocked.
        handler.wfile = BrokenAfterWrites(6, refresh_started)
        started = time.monotonic()
        try:
            jfproxy._send_wait_subtitle(
                handler, {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                          "text": "status", "start_offset": 0},
                refresh=stuck_refresh, refresh_interval=0.01)
        finally:
            release_refresh.set()
        elapsed = time.monotonic() - started
        self.assertTrue(refresh_started.is_set())
        self.assertLess(elapsed, 0.2)
        self.assertTrue(handler.close_connection)

    def test_wait_subtitle_head_and_ass_headers_and_text(self):
        response = {
            "content_type": "text/x-ssa; charset=utf-8", "format": "ass",
            "header": "[Script Info]\nScriptType: v4.00+\n",
            "text": "《T》第 1 集  status\r\nsecond,line", "start_offset": 0,
        }
        head = ProxyHandler("/jellyfin/Videos/" + "f" * 32 + "/ms/Subtitles/0/Stream.ass",
                            command="HEAD")
        get = ProxyHandler("/jellyfin/Videos/" + "f" * 32 + "/ms/Subtitles/0/Stream.ass")
        jfproxy._send_wait_subtitle(head, response)
        jfproxy._send_wait_subtitle(get, response)
        self.assertEqual(head.responses, [200])
        self.assertEqual(get.responses, [200])
        self.assertEqual(head.sent_headers, get.sent_headers)
        self.assertIn(("Transfer-Encoding", "chunked"), head.sent_headers)
        self.assertFalse(any(name.lower() == "content-length"
                             for name, _ in head.sent_headers))
        self.assertIn(("X-Accel-Buffering", "no"), head.sent_headers)
        self.assertTrue(any(name == "Cache-Control" and "no-transform" in value
                            for name, value in head.sent_headers))
        self.assertEqual(head.wfile.getvalue(), b"")
        body = _decode_chunks(get.wfile.getvalue())
        self.assertIn("[Script Info]", body)
        self.assertIn(
            "Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,"
            "《T》第 1 集  status\\Nsecond，line", body)
        self.assertTrue(get.wfile.getvalue().endswith(b"0\r\n\r\n"))
        vtt = jfproxy._wait_subtitle_cue("line1\r\nline2 --> x", 0, 1, "vtt")
        self.assertEqual(vtt, "00:00:00.000 --> 00:00:01.000\nline1 line2 → x\n\n")

    def test_wait_subtitle_refresh_interval_is_one_second(self):
        handler = ProxyHandler("/jellyfin/Videos/" + "1" * 32 + "/ms/Subtitles/0/Stream.vtt")
        sleeps = []
        with patch.object(jfproxy.time, "sleep", side_effect=lambda delay: sleeps.append(delay)):
            jfproxy._send_wait_subtitle(
                handler, {"content_type": "text/vtt; charset=utf-8", "format": "vtt",
                          "text": "status", "start_offset": 0},
                refresh=lambda: None)
        self.assertTrue(sleeps)
        self.assertAlmostEqual(sleeps[0], 1.0, delta=0.05)
        self.assertTrue(handler.wfile.getvalue().endswith(b"0\r\n\r\n"))

    def test_proxy_routes(self):
        uid, iid = "a" * 32, "b" * 32
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/Users/{uid}/FavoriteItems/{iid}", "POST"))
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}?userId={uid}", "POST"))
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}", "POST"))
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}", "DELETE"))
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/Items/{iid}", "POST"))

    def test_follow_references_meta_without_copying(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            meta, user = base / "meta", base / "user"
            rel = "动漫/2024/作品"
            source = meta / rel
            source.mkdir(parents=True)
            (source / "tvshow.nfo").write_text("<tvshow/>")
            (source / "cover.jpg").write_bytes(b"poster")
            (source / "video.strm").write_text("url")
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel, "title": "作品"}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id")
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            self.assertTrue(result.get("symlinked"))
            dest = user / rel
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.resolve(), source.resolve())
            self.assertEqual((dest / "cover.jpg").read_bytes(), b"poster")
            self.assertFalse((dest / "tvshow.nfo").is_symlink())

    def test_existing_overlay_reference_is_reused(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            meta, user = base / "meta", base / "user"
            rel = "动漫/2024/作品"
            (meta / rel).mkdir(parents=True)
            (user / rel).mkdir(parents=True)
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel, "title": "作品"}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id")
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            self.assertTrue(result.get("referenced"))

    def test_follow_reference_does_not_copy_broken_links(self):
        with tempfile.TemporaryDirectory() as d:
            meta, user = Path(d) / "meta", Path(d) / "user"
            rel = "动漫/季度/作品"
            (meta / rel).mkdir(parents=True)
            (meta / rel / "broken").symlink_to(Path(d) / "missing")
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id")
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            self.assertTrue((user / rel).is_symlink())
            self.assertEqual([p.name for p in (user / rel).iterdir()], ["broken"])

    def test_conflict_returns_without_copy(self):
        with tempfile.TemporaryDirectory() as d:
            meta, user = Path(d) / "meta", Path(d) / "user"
            rel = "电影/2024/作品"
            (meta / rel).mkdir(parents=True)
            (user / rel).mkdir(parents=True)
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel, "title": "作品"}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id", follow_existing=[])
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])

    def test_path_matching_avoids_name_collisions(self):
        items = [{"Id": "wrong", "Path": "/other/作品", "Type": "Series"},
                 {"Id": "meta", "Path": "/media/anif/meta/动漫/季度/作品", "Type": "Series"},
                 {"Id": "user", "Path": "/media/anif/user_meta/动漫/季度/作品", "Type": "Series"}]
        with patch.object(F.jelly, "find_items", return_value=items):
            u, m = F._find_jf_pair("url", "key", "作品", "/data/user_meta/动漫/季度/作品",
                                  "/data/meta/动漫/季度/作品", "uid")
        self.assertEqual((u["Id"], m["Id"]), ("user", "meta"))
        self.assertFalse(F._path_match("/x/work/Season 1", "/x/work", "Series"))

    def test_transfer_only_after_user_item_exists(self):
        with patch.object(F.C, "load", return_value={"jellyfin": {"url": "url", "api_key": "key"}}), \
             patch.object(F.jelly, "favorite") as favorite:
            result = F.jf_sync_after_follow("/data/user_meta", "动漫/x", "title", user_id="uid", original_id="old")
        self.assertTrue(result["disabled"])
        favorite.assert_not_called()

    def test_cleanup_duplicate_favorites_removes_quarter_and_meta_copies(self):
        items = [
            {"Id": "keep", "Name": "作品", "Path": "/media/anif/user-library/动漫/作品 (2026)"},
            {"Id": "qdup", "Name": "作品",
             "Path": "/media/anif/quarter-library/动漫/2026年-秋季番/作品 (2026)"},
            {"Id": "mdup", "Name": "作品",
             "Path": "/media/anif/meta-view/动漫/2026年-秋季番/作品 (2026)"},
            {"Id": "other", "Name": "别的",
             "Path": "/media/anif/quarter-library/动漫/2026年-冬季番/别的 (2026)"},
        ]
        with patch.object(F.jelly, "_req") as request, \
             patch.object(F.jelly, "favorite") as fav:
            removed = F._cleanup_duplicate_favorites(
                "url", "key", "kt", "动漫/2026年-秋季番/作品 (2026)", "作品", keep_id="keep")
        self.assertEqual(removed, [])
        request.assert_not_called()
        fav.assert_not_called()

    def test_jellyfin_event_does_not_register_follow(self):
        cfg = {"follow": []}
        with patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req") as request, \
             patch.object(F.C, "patch") as save:
            self.assertTrue(F.follow_from_jellyfin("item", "uid")["ignored"])
            request.assert_not_called()
            save.assert_not_called()

    def test_jellyfin_favorite_without_placeholder_still_does_not_follow(self):
        with patch.object(F.jelly, "_req") as request, patch.object(F.C, "patch") as save:
            result = F.follow_from_jellyfin("item", "uid")
        self.assertTrue(result["ignored"])
        request.assert_not_called()
        save.assert_not_called()

    def test_jf_rel_path_supports_meta_view_and_legacy(self):
        self.assertEqual(F._jf_rel_path("/media/anif/meta-view/动漫/季度/作品"), "动漫/季度/作品")
        self.assertEqual(F._jf_rel_path("/media/anif/meta/动漫/季度/作品"), "动漫/季度/作品")
        self.assertEqual(F._jf_rel_path("/media/anif/user_meta/动漫/季度/作品"), "动漫/季度/作品")


if __name__ == "__main__":
    unittest.main()
