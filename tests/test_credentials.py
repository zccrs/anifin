import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import bgm
import config as C
import v115
import video_store


class CredentialsTest(unittest.TestCase):
    def test_bangumi_token_is_only_sent_when_configured(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = b'{"id": 1}'
        with patch.object(bgm, "_OPENER", opener), patch.object(C, "load", return_value={"bangumi": {"token": "test-token"}}):
            self.assertEqual(bgm._req("/v0/me")["id"], 1)
        self.assertEqual(opener.open.call_args.args[0].get_header("Authorization"), "Bearer test-token")
        with patch.object(bgm, "_OPENER", opener), patch.object(C, "load", return_value={}):
            bgm._req("/v0/me")
        self.assertIsNone(opener.open.call_args.args[0].get_header("Authorization"))

    def test_115_open_api_fallback(self):
        client = MagicMock()
        client.download_url.side_effect = RuntimeError("file too large")
        client.download_url_open.return_value = {"url": "https://cdn.example/video", "headers": {"User-Agent": "player"}}
        with patch.object(v115, "client", return_value=client):
            url, headers = v115.download_link("cookie", "pickcode")
        self.assertEqual(url, "https://cdn.example/video")
        self.assertEqual(headers["user-agent"], "player")
        client.download_url_open.assert_called_once()

    def test_quark_mount_uses_its_own_credentials(self):
        cfg = {"mounts": [{"id": "m1", "type": "quark", "access_token": "private", "device_id": "device"}],
               "storage": {"quark": {"access_token": "global"}}}
        with patch.object(video_store.vquark, "_tv_download_url_raw", return_value="https://cdn.example/video") as resolve:
            url, token, device = video_store.quark_url(cfg, "m1~fid")
        self.assertEqual((token, device), ("private", "device"))
        resolve.assert_called_once_with("private", "device", "fid")


if __name__ == "__main__":
    unittest.main()
