import sys
import unittest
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
