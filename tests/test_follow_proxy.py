import sys
import io
import gzip
import tempfile
import threading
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
    def __init__(self, body, status=200, content_type="text/vtt; charset=utf-8"):
        self.body = body
        self.status, self.reason = status, "OK"
        self.content_type = content_type
        self.offset = 0

    def getheader(self, name):
        if name.lower() == "content-length":
            return str(len(self.body))
        if name.lower() == "content-type":
            return self.content_type
        return None

    def getheaders(self):
        return [("Content-Type", self.content_type),
                ("Content-Length", str(len(self.body)))]

    def read(self, size=-1):
        end = len(self.body) if size is None or size < 0 else min(len(self.body), self.offset + size)
        data = self.body[self.offset:end]
        self.offset = end
        return data

    read1 = read


class ProxyConnection:
    def __init__(self, _host, _port, response=None, **_kwargs):
        self.response = response or ProxyResponse(b"JF original subtitle")
        self.requested = False
        self.request_args = None

    def request(self, *args, **kwargs):
        self.requested = True
        self.request_args = (args, kwargs)

    def getresponse(self):
        return self.response

    def close(self):
        pass


class FailingProxyConnection(ProxyConnection):
    def request(self, *_args, **_kwargs):
        raise OSError("upstream unavailable")


class FollowTests(unittest.TestCase):
    def test_status_lookup_is_placeholder_only(self):
        class Response:
            status = 200

            def __init__(self, path):
                self.path = path

            def read(self):
                import json
                return json.dumps({"Path": self.path}).encode()

        class Connection:
            def __init__(self, path):
                self.path = path

            def request(self, *_args, **_kwargs):
                pass

            def getresponse(self):
                return Response(self.path)

            def close(self):
                pass

        iid = "f" * 32
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "episode.strm"
            path.write_text("http://anifin.test/v/placeholder/abcdef123456/S01E02")
            with patch("jfproxy.http.client.HTTPConnection", return_value=Connection(str(path))), \
                 patch("config.load", return_value={}), \
                 patch("placeholder.status_for", return_value={"ok": True, "text": "正在搜索片源…"}):
                self.assertEqual(jfproxy._item_placeholder_status(
                    iid, "jf", 8096, {"Authorization": "token"}), "正在搜索片源…")
            path.write_text("http://media.test/video.mp4")
            with patch("jfproxy.http.client.HTTPConnection", return_value=Connection(str(path))), \
                 patch("config.load", return_value={}):
                self.assertIsNone(jfproxy._item_placeholder_status(
                    iid, "jf", 8096, {"Authorization": "token"}))

    def test_master_hls_placeholder_status_subtitle_rewrite(self):
        iid = "d" * 32
        self.assertEqual(jfproxy._master_hls_item(
            f"/jellyfin/Videos/{iid}/master.m3u8?api_key=x"), iid)
        self.assertEqual(jfproxy._master_hls_item(
            f"/jellyfin/Videos/{iid}/master.m3u8/"), iid)
        self.assertEqual(jfproxy._master_hls_item(f"/Videos/{iid}/stream.m3u8"), "")
        self.assertEqual(jfproxy._master_hls_item(
            f"/jellyfin-extra/Videos/{iid}/master.m3u8"), "")
        source = ("#EXTM3U\n#EXT-X-VERSION:3\n"
                  '#EXT-X-STREAM-INF:BANDWIDTH=1200000,CODECS="avc1.640028"\n'
                  "stream.m3u8\n")
        out = jfproxy._with_status_subtitle(source, iid).decode()
        self.assertIn('TYPE=SUBTITLES,GROUP-ID="anifin-status"', out)
        self.assertIn('SUBTITLES="anifin-status"', out)
        self.assertIn('CODECS="avc1.640028,wvtt"', out)
        self.assertIn(f'/jellyfin/Videos/{iid}/anifin-status.m3u8', out)
        unknown = '#EXT-X-SESSION-DATA:DATA-ID="opaque",VALUE="kept"'
        extended = ("#EXTM3U\n" + unknown + "\n"
                    '#EXT-X-STREAM-INF:BANDWIDTH=1200000,CODECS="avc1.640028,mp4a.40.2"\n'
                    "stream.m3u8?api_key=kept&DeviceId=tv\n")
        extended_out = jfproxy._with_status_subtitle(extended, iid).decode()
        self.assertIn(unknown, extended_out)
        self.assertIn("stream.m3u8?api_key=kept&DeviceId=tv", extended_out)
        multi = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\na.m3u8\n"
                 "#EXT-X-STREAM-INF:BANDWIDTH=1600000\nb.m3u8\n")
        multi_out = jfproxy._with_status_subtitle(multi, iid).decode()
        self.assertEqual(multi_out.count('SUBTITLES="anifin-status"'), 2)
        self.assertNotIn("api_key", multi_out)
        no_codecs = jfproxy._with_status_subtitle(
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\na.m3u8\n", iid).decode()
        self.assertNotIn("CODECS=", no_codecs)
        codecs_first = jfproxy._with_status_subtitle(
            '#EXTM3U\n#EXT-X-STREAM-INF:CODECS="avc1.640028,mp4a.40.2",BANDWIDTH=800000\n'
            'a.m3u8\n', iid).decode()
        self.assertIn('CODECS="avc1.640028,mp4a.40.2,wvtt",BANDWIDTH=800000', codecs_first)

    def test_master_hls_adds_webvtt_when_codecs_is_first_attribute(self):
        iid = "9" * 32
        source = ("#EXTM3U\n"
                  '#EXT-X-STREAM-INF:CODECS="avc1.640028,mp4a.40.2"\n'
                  "stream.m3u8\n")
        out = jfproxy._with_status_subtitle(source, iid).decode()
        self.assertIn('CODECS="avc1.640028,mp4a.40.2,wvtt"', out)
        self.assertIn('SUBTITLES="anifin-status"', out)
        self.assertIn('TYPE=SUBTITLES,GROUP-ID="anifin-status"', out)

    def test_hls_playlist_gzip_negotiation_and_mime(self):
        handler = ProxyHandler("/Videos/master.m3u8")
        handler.headers["Accept-Encoding"] = "gzip, identity;q=0.1"
        playlist = b"#EXTM3U\n#EXT-X-VERSION:3\n"
        jfproxy._send_hls_playlist(
            handler, 200, "OK", [("Content-Type", "text/plain"),
                                  ("Content-Length", "999"), ("Vary", "Origin")], playlist)
        sent = dict(handler.sent_headers)
        self.assertEqual(sent["Content-Type"],
                         "application/vnd.apple.mpegurl; charset=utf-8")
        self.assertEqual(sent["Content-Encoding"], "gzip")
        self.assertEqual(sent["Vary"], "Origin, Accept-Encoding")
        self.assertEqual(gzip.decompress(handler.wfile.getvalue()), playlist)

    def test_status_subtitle_vtt_escape_gzip_and_head_headers(self):
        item_id = "c" * 32
        handlers = []
        for command in ("GET", "HEAD"):
            handler = ProxyHandler(f"/Videos/{item_id}/anifin-status.vtt", command=command)
            handler.headers["Accept-Encoding"] = "gzip"
            with patch.object(jfproxy, "_item_placeholder_status",
                              return_value="A&B <tag> -->\r\n第二行"):
                jfproxy._send_status_subtitle(handler, item_id, "jf", 8096, {}, vtt=True)
            handlers.append(handler)
        get, head = handlers
        get_headers, head_headers = dict(get.sent_headers), dict(head.sent_headers)
        self.assertEqual(get_headers["Content-Type"], "text/vtt; charset=utf-8")
        self.assertEqual(get_headers["Content-Encoding"], "gzip")
        self.assertEqual(get_headers["Vary"], "Accept-Encoding")
        self.assertEqual(get_headers["Content-Length"], head_headers["Content-Length"])
        self.assertEqual(get_headers, head_headers)
        self.assertEqual(head.wfile.getvalue(), b"")
        vtt = gzip.decompress(get.wfile.getvalue()).decode("utf-8")
        self.assertTrue(vtt.startswith("WEBVTT\r\n"))
        self.assertIn("A&amp;B &lt;tag&gt; --&gt; 第二行", vtt)
        self.assertNotIn("\ufeff", vtt)

    def test_status_vtt_maps_to_first_pts_from_its_jellyfin_variant(self):
        context_id = "f" * 32
        variant_url = "http://jf:8096/Videos/%s/live.m3u8?PlaySessionId=opaque" % ("e" * 32)
        playlist = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:1.0,\nfirst.ts\n#EXT-X-ENDLIST\n"
        responses = [ProxyResponse(playlist), ProxyResponse(b"fake transport stream")]
        connections = []

        def connection(host, port, **kwargs):
            obj = ProxyConnection(host, port, response=responses[len(connections)], **kwargs)
            connections.append(obj)
            return obj

        jfproxy._register_status_pts_context(context_id, variant_url, "jf", 8096, {})
        self.addCleanup(jfproxy._STATUS_PTS_CONTEXTS.pop, context_id, None)
        with patch("jfproxy.http.client.HTTPConnection", side_effect=connection), \
             patch("placeholder._hls_first_video_pts", return_value=1027500):
            self.assertEqual(jfproxy._status_pts_for_context(context_id), 1027500)
        self.assertEqual(connections[0].request_args[0][1],
                         "/Videos/%s/live.m3u8?PlaySessionId=opaque" % ("e" * 32))
        self.assertEqual(connections[1].request_args[0][1],
                         "/Videos/%s/first.ts?PlaySessionId=opaque" % ("e" * 32))
        self.assertEqual(jfproxy._with_status_subtitle(
            '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000,CODECS="avc1.42c01e"\na.m3u8\n',
            "e" * 32, context_id=context_id).count(
                ("ContextId=" + context_id).encode("ascii")), 1)

    def test_status_vtt_response_contains_context_pts_map(self):
        context_id = "a" * 32
        handler = ProxyHandler(f"/Videos/{'b' * 32}/anifin-status.vtt?ContextId={context_id}")
        with patch.object(jfproxy, "_item_placeholder_status", return_value="状态"), \
             patch.object(jfproxy, "_status_pts_for_context", return_value=1027500):
            jfproxy._send_status_subtitle(handler, "b" * 32, "jf", 8096, {}, vtt=True)
        body = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:1027500", body)

    def test_status_pts_context_single_flight_survives_refresh(self):
        context_id = "c" * 32
        original_url = "http://jf:8096/Videos/one/live.m3u8"
        jfproxy._register_status_pts_context(context_id, original_url, "jf", 8096, {})
        self.addCleanup(jfproxy._STATUS_PTS_CONTEXTS.pop, context_id, None)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def probe(_context):
            calls.append(1)
            entered.set()
            self.assertTrue(release.wait(2))
            return 1027500

        results = []
        with patch.object(jfproxy, "_probe_status_pts_context", side_effect=probe):
            owner = threading.Thread(target=lambda: results.append(
                jfproxy._status_pts_for_context(context_id)))
            owner.start()
            self.assertTrue(entered.wait(1))
            jfproxy._register_status_pts_context(
                context_id, "http://jf:8096/Videos/two/live.m3u8", "jf", 8096, {})
            waiter = threading.Thread(target=lambda: results.append(
                jfproxy._status_pts_for_context(context_id)))
            waiter.start()
            release.set()
            owner.join(2)
            waiter.join(2)
        self.assertFalse(owner.is_alive())
        self.assertFalse(waiter.is_alive())
        self.assertEqual(sorted(results), [1027500, 1027500])
        self.assertEqual(len(calls), 1)
        self.assertEqual(jfproxy._STATUS_PTS_CONTEXTS[context_id]["variant_url"], original_url)
        self.assertGreaterEqual(jfproxy._STATUS_PTS_PROBE_BUDGET, 11)

    def test_status_pts_probe_failure_has_short_negative_cache(self):
        context_id = "d" * 32
        jfproxy._register_status_pts_context(
            context_id, "http://jf:8096/Videos/one/live.m3u8", "jf", 8096, {})
        self.addCleanup(jfproxy._STATUS_PTS_CONTEXTS.pop, context_id, None)
        with patch.object(jfproxy, "_probe_status_pts_context", side_effect=[None, 1027500]) as probe:
            self.assertEqual(jfproxy._status_pts_for_context(context_id), 0)
            self.assertEqual(jfproxy._status_pts_for_context(context_id), 0)
            self.assertEqual(probe.call_count, 1)
            with jfproxy._STATUS_PTS_LOCK:
                jfproxy._STATUS_PTS_CONTEXTS[context_id]["negative_until"] = 0
            self.assertEqual(jfproxy._status_pts_for_context(context_id), 1027500)
            self.assertEqual(probe.call_count, 2)

    def test_master_variant_resolution_rejects_cross_origin(self):
        valid = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlive.m3u8\n"
        self.assertEqual(jfproxy._hls_first_variant_url(
            valid, "http://jf:8096/Videos/id/master.m3u8?PlaySessionId=opaque",
            "jf", 8096),
            "http://jf:8096/Videos/id/live.m3u8?PlaySessionId=opaque")
        master = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n"
                  "https://elsewhere.invalid/live.m3u8\n")
        self.assertEqual(jfproxy._hls_first_variant_url(
            master, "http://jf:8096/Videos/id/master.m3u8", "jf", 8096), "")
        for malformed in ("http://jf:bad/Videos/id/master.m3u8",
                          "http://[broken/Videos/id/master.m3u8"):
            self.assertEqual(jfproxy._hls_first_variant_url(
                valid, malformed, "jf", 8096), "")

    def test_status_pts_probe_falls_back_to_zero_when_variant_unavailable(self):
        context_id = "9" * 32
        jfproxy._register_status_pts_context(
            context_id, "http://jf:8096/Videos/%s/live.m3u8" % ("e" * 32),
            "jf", 8096, {})
        self.addCleanup(jfproxy._STATUS_PTS_CONTEXTS.pop, context_id, None)
        with patch("jfproxy.http.client.HTTPConnection",
                   return_value=ProxyConnection("jf", 8096,
                                                response=ProxyResponse(b"", status=404))):
            self.assertEqual(jfproxy._status_pts_for_context(context_id), 0)

    def test_status_subtitle_playlist_has_vod_contract_and_gzip(self):
        item_id = "d" * 32
        handler = ProxyHandler(f"/Videos/{item_id}/anifin-status.m3u8")
        handler.headers["Accept-Encoding"] = "gzip"
        with patch.object(jfproxy, "_item_placeholder_status", return_value="status"):
            jfproxy._send_status_subtitle(handler, item_id, "jf", 8096, {}, vtt=False)
        headers = dict(handler.sent_headers)
        self.assertEqual(headers["Content-Type"],
                         "application/vnd.apple.mpegurl; charset=utf-8")
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertIn("#EXT-X-PLAYLIST-TYPE:VOD\n", gzip.decompress(handler.wfile.getvalue()).decode())

    def test_master_hls_preserves_all_existing_subtitle_groups(self):
        iid = "e" * 32
        source = ("#EXTM3U\n"
                  "#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID=\"jf-a\",NAME=\"中文\"\n"
                  "#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID=\"jf-b\",NAME=\"English\"\n"
                  '#EXT-X-STREAM-INF:BANDWIDTH=1200000,SUBTITLES="jf-a"\na.m3u8\n'
                  '#EXT-X-STREAM-INF:BANDWIDTH=1800000,SUBTITLES="jf-b"\nb.m3u8\n')
        self.assertEqual(jfproxy._with_status_subtitle(source, iid), source.encode())

    def test_master_hls_detects_subtitle_type_after_other_attributes(self):
        iid = "7" * 32
        source = ("#EXTM3U\n"
                  '#EXT-X-MEDIA:GROUP-ID="jf-a",NAME="中文, 简体",TYPE=SUBTITLES,DEFAULT=YES\n'
                  "#EXT-X-STREAM-INF:BANDWIDTH=1200000\na.m3u8\n")
        self.assertEqual(jfproxy._with_status_subtitle(source, iid), source.encode())

    def _run_master_proxy(self, path, response, status_text="正在搜索片源…", command="GET",
                          connection_type=ProxyConnection, accept_encoding=None):
        handler = ProxyHandler(path, command=command)
        if accept_encoding:
            handler.headers["Accept-Encoding"] = accept_encoding
        upstream = connection_type("jf", 8096, response=response)
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch("danmu_refresh.intercept", return_value=False), \
             patch("http.client.HTTPConnection", return_value=upstream), \
             patch.object(jfproxy, "_item_placeholder_status", return_value=status_text) as lookup:
            jfproxy.proxy(handler)
        return handler, lookup, upstream

    def test_proxy_hls_head_matches_gzipped_get_headers(self):
        playlist = (b"#EXTM3U\n#EXT-X-VERSION:3\n"
                    b'#EXT-X-STREAM-INF:BANDWIDTH=1200000,CODECS="avc1.640028"\n'
                    b"stream.m3u8\n#EXT-X-ENDLIST\n")
        responses = []
        item_id = "a" * 32
        for command in ("GET", "HEAD"):
            handler, _, upstream = self._run_master_proxy(
                f"/jellyfin/Videos/{item_id}/master.m3u8",
                ProxyResponse(playlist, content_type="application/vnd.apple.mpegurl"),
                command=command, accept_encoding="gzip")
            headers = dict(handler.sent_headers)
            self.assertEqual(upstream.request_args[0][0], "GET")
            self.assertEqual(headers["Content-Encoding"], "gzip")
            self.assertEqual(headers["Vary"], "Accept-Encoding")
            responses.append((headers, handler.wfile.getvalue()))
        self.assertEqual(responses[0][0]["Content-Length"],
                         responses[1][0]["Content-Length"])
        self.assertIn(b"anifin-status.m3u8", gzip.decompress(responses[0][1]))
        self.assertEqual(responses[1][1], b"")

    def test_proxy_master_placeholder_injects_status_without_copying_query(self):
        iid = "a" * 32
        playlist = ("#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000\nstream.m3u8\n").encode()
        handler, lookup, _ = self._run_master_proxy(
            f"/jellyfin/Videos/{iid}/master.m3u8?api_key=private&DeviceId=tv",
            ProxyResponse(playlist, content_type="application/vnd.apple.mpegurl"))
        out = handler.wfile.getvalue().decode()
        self.assertEqual(handler.responses, [200])
        self.assertIn("TYPE=SUBTITLES", out)
        self.assertIn('SUBTITLES="anifin-status"', out)
        self.assertIn(f"/jellyfin/Videos/{iid}/anifin-status.m3u8", out)
        self.assertNotIn("api_key", out)
        lookup.assert_called_once_with(iid, "jf", 8096, {
            "Host": "jf:8096", "Accept-Encoding": "identity"})

    def test_proxy_master_non_placeholder_bytes_are_unchanged(self):
        iid = "b" * 32
        playlist = b"#EXTM3U\r\n#EXT-X-STREAM-INF:BANDWIDTH=9\r\na.m3u8\r\n"
        handler, lookup, _ = self._run_master_proxy(
            f"/jellyfin/Videos/{iid}/master.m3u8",
            ProxyResponse(playlist, content_type="application/vnd.apple.mpegurl"),
            status_text=None)
        self.assertEqual(handler.wfile.getvalue(), playlist)
        lookup.assert_called_once()

    def test_proxy_master_over_limit_falls_back_to_original_bytes(self):
        iid = "c" * 32
        playlist = b"#EXTM3U\n" + (b"x" * (4 * 1024 * 1024))
        handler, lookup, _ = self._run_master_proxy(
            f"/jellyfin/Videos/{iid}/master.m3u8",
            ProxyResponse(playlist, content_type="application/vnd.apple.mpegurl"))
        self.assertEqual(handler.wfile.getvalue(), playlist)
        lookup.assert_not_called()

    def test_proxy_master_non_200_head_and_upstream_error(self):
        iid = "d" * 32
        playlist = b"upstream error body"
        handler, lookup, _ = self._run_master_proxy(
            f"/jellyfin/Videos/{iid}/master.m3u8",
            ProxyResponse(playlist, status=503, content_type="text/plain"))
        self.assertEqual(handler.responses, [503])
        self.assertEqual(handler.wfile.getvalue(), playlist)
        lookup.assert_not_called()

        handler, lookup, _ = self._run_master_proxy(
            f"/jellyfin/Videos/{iid}/master.m3u8/",
            ProxyResponse(
                b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1200000\nstream.m3u8\n',
                content_type="application/vnd.apple.mpegurl"),
            command="HEAD")
        self.assertEqual(handler.responses, [200])
        self.assertEqual(handler.wfile.getvalue(), b"")
        lookup.assert_called_once()
        self.assertIn(("Vary", "Accept-Encoding"), handler.sent_headers)

        handler, _, _ = self._run_master_proxy(
            f"/jellyfin/Videos/{iid}/master.m3u8",
            ProxyResponse(b""), connection_type=FailingProxyConnection)
        self.assertEqual(handler.responses, [502])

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

    def test_assistant_playback_event_dispatches_only_after_jellyfin_accepts(self):
        iid = "e" * 32
        body = ('{"ItemId":"%s","UserId":"viewer","PlaySessionId":"s1",'
                '"PositionTicks":600000000}' % iid).encode()

        class CapturedThread:
            calls = []

            def __init__(self, target=None, args=(), daemon=None):
                self.target, self.args = target, args

            def start(self):
                self.calls.append((self.target, self.args))

        for status, expected in ((204, 1), (403, 0)):
            with self.subTest(status=status):
                CapturedThread.calls = []
                handler = ProxyHandler("/jellyfin/Sessions/Playing/Progress", "POST")
                handler.headers["Content-Length"] = str(len(body))
                handler.rfile = io.BytesIO(body)
                upstream = ProxyConnection("jf", 8096)
                upstream.response = ProxyResponse(b"", status=status)
                with patch("direct_stream.redirect_target", return_value=""), \
                     patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
                     patch("danmu_refresh.intercept", return_value=False), \
                     patch("http.client.HTTPConnection", return_value=upstream), \
                     patch.object(jfproxy.threading, "Thread", CapturedThread):
                    jfproxy.proxy(handler)
                assistant_calls = [call for call in CapturedThread.calls
                                   if call[0] is jfproxy._dispatch_assistant_playback]
                self.assertEqual(len(assistant_calls), expected)
                if expected:
                    self.assertEqual(assistant_calls[0][1][0]["action"], "progress")

    def test_subtitle_stream_proxies_to_jellyfin_without_wait_intercept(self):
        iid = "d" * 32
        path = f"/jellyfin/Videos/{iid}/ms1/Subtitles/0/Stream.vtt?UserId=spoofed"
        handler = ProxyHandler(path)
        upstream = ProxyConnection("jf", 8096)
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch("danmu_refresh.intercept", return_value=False), \
             patch("http.client.HTTPConnection", return_value=upstream):
            jfproxy.proxy(handler)
        self.assertEqual(handler.responses, [200])
        self.assertEqual(handler.wfile.getvalue(), b"JF original subtitle")
        self.assertTrue(upstream.requested)
        self.assertFalse(hasattr(jfproxy, "_subtitle_stream_request"))
        self.assertFalse(hasattr(jfproxy, "_send_wait_subtitle"))

    def test_jellyfin_hls_playlist_passthrough_preserves_query_and_normalizes_type(self):
        iid = "a" * 32
        path = f"/jellyfin/Videos/{iid}/master.m3u8?api_key=private&DeviceId=tv"
        playlist = b"#EXTM3U\r\n#EXT-X-VERSION:3\r\n#EXT-X-STREAM-INF:BANDWIDTH=9\r\na.m3u8?x=1\r\n"
        handler = ProxyHandler(path)
        upstream = ProxyConnection("jf", 8096)
        upstream.response = ProxyResponse(playlist, "application/vnd.apple.mpegurl")
        with patch("direct_stream.redirect_target", return_value=""), \
             patch.object(jfproxy, "upstream", return_value=("jf", 8096)), \
             patch("danmu_refresh.intercept", return_value=False), \
             patch("http.client.HTTPConnection", return_value=upstream), \
             patch.object(jfproxy, "_item_placeholder_status", return_value=None):
            jfproxy.proxy(handler)
        self.assertEqual(handler.wfile.getvalue(), playlist)
        self.assertIn(("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8"),
                      handler.sent_headers)
        self.assertEqual(upstream.request_args[0][1],
                         f"/Videos/{iid}/master.m3u8?api_key=private&DeviceId=tv")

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
