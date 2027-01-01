import sys
import io
import re
import socket
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import direct_stream as D
import video_store


class DirectStreamTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {"stream_mode": "direct", "jellyfin": {"url": "http://jf"},
                    "public_base": "https://anifin.example"}
        self.handler = SimpleNamespace(command="GET",
            path="/jellyfin/Videos/" + "a" * 32 + "/stream?static=true",
            headers={"Authorization": 'MediaBrowser Token="user-token"', "User-Agent": "player"})

    def test_no_auth_or_transcode_never_redirects(self):
        with patch.object(D.jelly, "_req") as req:
            self.handler.headers = {"User-Agent": "player"}
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "")
            self.handler.path = self.handler.path.replace("true", "false")
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "")
            req.assert_not_called()

    def test_direct_probe_uses_configured_total_budget(self):
        self.cfg["timing"] = {"playback_direct_budget_seconds": 37}
        with patch.object(D.jelly, "_req", return_value=(200, {"Id": "u"})) as req:
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "")
        self.assertGreater(req.call_args.kwargs["timeout"], 36.9)
        self.assertLessEqual(req.call_args.kwargs["timeout"], 37)

    def test_disabled_user_and_mismatched_source_fall_back(self):
        with patch.object(D.jelly, "_req", return_value=(200, {"Id": "u", "Policy": {"IsDisabled": True}})), patch.object(D, "_resolve") as resolve:
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "")
            resolve.assert_not_called()
        self.handler.path += "&MediaSourceId=other"
        with patch.object(D.jelly, "_req", side_effect=[
            (200, {"Id": "u"}), (200, {"MediaSources": [{"Id": "one", "SupportsDirectPlay": True}]})
        ]), patch.object(D, "_resolve") as resolve:
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "")
            resolve.assert_not_called()

    def test_authorized_user_and_validated_link(self):
        response = MagicMock()
        response.status = 206
        response.geturl.return_value = "https://cdn.example/video"
        response.read.return_value = b"x"
        with patch.object(D.jelly, "_req", side_effect=[
            (200, {"Id": "u"}), (200, {"MediaSources": [{"Id": "s", "SupportsDirectPlay": True}]}),
            (200, {"Path": "/media/anif/user_meta/video.strm"})
        ]) as req, patch.object(D, "_source_file", return_value="https://anifin.example/v/115/m1~123/video"), patch.object(D, "_resolve", return_value="https://cdn.example/video") as resolve, patch.object(D.urllib.request, "urlopen") as opener:
            opener.return_value.__enter__.return_value = response
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "https://cdn.example/video")
            self.assertTrue(all(call.args[1] == "user-token" for call in req.call_args_list))
            self.assertEqual(resolve.call_args.args[2], "player")

    def test_direct_trace_groups_stages_and_changes_per_request_without_secrets(self):
        response = MagicMock()
        response.status = 206
        response.geturl.return_value = "https://cdn.example/video"
        response.read.return_value = b"x"
        output = io.StringIO()
        with patch.object(D.jelly, "_req", side_effect=[
                (200, {"Id": "private-alice"}),
                (200, {"MediaSources": [{"Id": "s", "SupportsDirectPlay": True}]}),
                (200, {"Path": "/media/anif/user_meta/video.strm"}),
                (200, {"Id": "private-alice"}),
                (200, {"MediaSources": [{"Id": "s", "SupportsDirectPlay": True}]}),
                (200, {"Path": "/media/anif/user_meta/video.strm"}),
        ]), patch.object(D, "_source_file", return_value="https://anifin.example/v/115/m1~123/video"), \
             patch.object(D, "_resolve", return_value="https://cdn.example/video"), \
             patch.object(D.urllib.request, "urlopen") as opener, \
             redirect_stdout(output):
            opener.return_value.__enter__.return_value = response
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "https://cdn.example/video")
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "https://cdn.example/video")

        lines = [line for line in output.getvalue().splitlines()
                 if line.startswith("[playback-timing]")]
        self.assertTrue(lines)
        traces = {re.search(r"trace=([0-9a-f]{12})", line).group(1) for line in lines}
        self.assertEqual(len(traces), 2)
        stages_by_trace = {
            trace: {re.search(r"stage=([a-z_]+)", line).group(1)
                    for line in lines if "trace=" + trace + " " in line}
            for trace in traces
        }
        expected = {"jellyfin_user", "playback_info", "item_path", "source_file",
                    "resolve_url", "url_probe", "direct_total"}
        self.assertEqual(set(stages_by_trace), traces)
        for stages in stages_by_trace.values():
            self.assertTrue(expected.issubset(stages), stages)
        self.assertNotIn("user-token", output.getvalue())
        self.assertNotIn("private-alice", output.getvalue())
        self.assertNotIn("http", output.getvalue().lower())

    def test_signed_target_traces_placeholder_resolution_and_checked_url(self):
        output = io.StringIO()
        cfg = {"jellyfin": {"url": "https://jf.example", "api_key": "private-api-key"},
               "public_base": "https://anifin.example"}
        placeholder_url = "https://anifin.example/v/placeholder/abcdef123456/S01E01"
        real_url = "https://anifin.example/v/115/m1~123/video.mkv"
        with patch.object(D.jelly, "_req", side_effect=[
                (200, {"Policy": {}}),
                (200, {"Path": "/media/anif/user_meta/video.strm"})]), \
             patch.object(D, "_source_file", return_value=placeholder_url), \
             patch("placeholder.status_for", return_value={"real_url": real_url}) as status, \
             patch.object(D, "_checked_url", return_value="https://cdn.example/video") as checked, \
             redirect_stdout(output):
            self.assertEqual(D.signed_target("/v/115/m1~123/video.mkv", "item", "private-alice",
                                             cfg, "private-agent"), "https://cdn.example/video")
        line = output.getvalue()
        traces = set(re.findall(r"trace=([0-9a-f]{12})", line))
        self.assertEqual(len(traces), 1, line)
        trace = next(iter(traces))
        stages = set(re.findall(r"stage=([a-z_]+)", line))
        self.assertTrue({"jellyfin_user", "item_path", "source_file", "status_lookup",
                         "direct_total"}.issubset(stages), stages)
        status.assert_called_once()
        self.assertEqual(status.call_args.kwargs["trace"], trace)
        self.assertEqual(checked.call_args.kwargs["trace"], trace)
        for secret in ("private-api-key", "private-alice", "private-agent", "http"):
            self.assertNotIn(secret, line.lower())

    def test_checked_url_does_not_wait_for_upstream_body(self):
        response = MagicMock()
        response.status = 206
        response.geturl.return_value = "https://cdn.example/video"
        response.read.side_effect = AssertionError("probe must not wait for body")
        response.__enter__.return_value = response
        source = "https://anifin.example/v/115/m1~123/video"
        with patch.object(D, "_resolve", return_value="https://cdn.example/video"), \
             patch.object(D.urllib.request, "urlopen", return_value=response) as opener:
            self.assertEqual(D._checked_url(self.cfg, source, "player"),
                             "https://cdn.example/video")
        response.read.assert_not_called()
        self.assertEqual(opener.call_args.kwargs["timeout"], D._PROBE_TIMEOUT_SECONDS)

    def test_checked_url_treats_connect_timeout_as_usable_without_retry(self):
        source = "https://anifin.example/v/115/m1~123/video"
        exc = D.urllib.error.URLError(socket.timeout("connect timed out"))
        output = io.StringIO()
        with patch.object(D, "_resolve", return_value="https://cdn.example/video") as resolve, \
             patch.object(D.urllib.request, "urlopen", side_effect=exc), \
             patch.object(D.v115, "clear_download_cache") as clearer, \
             redirect_stdout(output):
            self.assertEqual(D._checked_url(self.cfg, source, "player"),
                             "https://cdn.example/video")
        self.assertEqual(resolve.call_count, 1)
        clearer.assert_not_called()
        self.assertIn("stage=url_probe_optimistic", output.getvalue())

    def test_checked_url_treats_header_timeout_as_usable_without_retry(self):
        source = "https://anifin.example/v/115/m1~123/video"
        exc = socket.timeout("response headers timed out")
        output = io.StringIO()
        with patch.object(D, "_resolve", return_value="https://cdn.example/video") as resolve, \
             patch.object(D.urllib.request, "urlopen", side_effect=exc), \
             patch.object(D.v115, "clear_download_cache") as clearer, \
             redirect_stdout(output):
            self.assertEqual(D._checked_url(self.cfg, source, "player"),
                             "https://cdn.example/video")
        self.assertEqual(resolve.call_count, 1)
        clearer.assert_not_called()
        self.assertIn("stage=url_probe_optimistic", output.getvalue())

    def test_playback_info_strm_path_skips_serial_item_lookup(self):
        info = {"MediaSources": [{"Id": "s", "SupportsDirectPlay": True,
                                  "Path": "/media/anif/user_meta/video.strm"}]}
        with patch.object(D.jelly, "_req", side_effect=[
                (200, {"Id": "u"}), (200, info)]) as req, \
             patch.object(D, "_source_file", return_value="https://anifin.example/v/115/m1~123/video") as source, \
             patch.object(D, "_checked_url", return_value="https://cdn.example/video"):
            self.assertEqual(D.redirect_target(self.handler, self.cfg), "https://cdn.example/video")
        self.assertEqual(req.call_count, 2)
        self.assertEqual(source.call_args.args[1], "/media/anif/user_meta/video.strm")

    def test_cloud_accounts_are_selected_from_stream_id(self):
        cfg = {"mounts": [{"id": "m1", "type": "quark", "access_token": "account-one"}],
               "storage": {"quark": {"access_token": "global"}}}
        self.assertEqual(video_store.quark_account(cfg, "m1")["access_token"], "account-one")
        self.assertEqual(video_store.quark_account(cfg)["access_token"], "global")
        with self.assertRaises(ValueError):
            video_store.quark_account(cfg, "missing")

    def test_unsafe_urls_are_rejected(self):
        for url in ("http://cdn.example/file", "https://127.0.0.1/file", "https://localhost/file",
                    "https://user@cdn.example/file", "https://cdn.example/file\r\nX: bad"):
            self.assertFalse(D._https_public(url))


if __name__ == "__main__":
    unittest.main()
