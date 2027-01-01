"""Offline HTTP-level regression for the local downloader -> playable .strm flow."""
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tools" / "local_lazy_drive_probe.py"
VIDEO = ROOT / "tests" / "fixtures" / "handshake.webm"


class LocalDownloaderMcpFlowTest(unittest.TestCase):
    def test_local_mcp_download_is_normalized_streamed_and_recorded(self):
        completed = subprocess.run(
            [sys.executable, "-B", str(PROBE), "--video", str(VIDEO)],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
            env={**os.environ, "HTTP_PROXY": "http://127.0.0.1:1",
                 "HTTPS_PROXY": "http://127.0.0.1:1", "ALL_PROXY": "http://127.0.0.1:1",
                 "NO_PROXY": ""})
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        report = json.loads(completed.stdout)

        self.assertEqual(report["mode"], "local-mcp-simulation")
        self.assertFalse(report["external_network_used"])
        self.assertEqual(report["video"]["name"], "handshake.webm")
        self.assertEqual(report["video"]["bytes"], 213645)
        self.assertRegex(report["task"]["id"], re.compile(r"^[0-9a-f]{32}$"))
        self.assertEqual(report["task"]["status_sequence"],
                         ["waiting", "downloading", "completed"])
        self.assertEqual(report["task"]["progress_sequence"], [0, 50, 100])
        self.assertEqual(report["task"]["done"], 1)
        self.assertEqual(report["task"]["failed"], 0)
        self.assertEqual(report["callbacks"]["history_status"], "done")
        self.assertEqual(report["callbacks"]["history_download_type"], "local")
        self.assertEqual(report["callbacks"]["notification_count"], 1)
        self.assertEqual(report["callbacks"]["file_landed_count"], 1)
        self.assertTrue(report["callbacks"]["playback_ready_advanced"])
        self.assertEqual(report["strm"]["playback_url_provider"], "local")
        self.assertEqual(report["strm"]["stream_status"], 200)
        self.assertTrue(report["strm"]["stream_matches_video"])
        self.assertTrue(report["file"]["sha1_matches"])
        self.assertTrue(report["file"]["source_removed_by_finish_transfer"])
        self.assertTrue(report["mcp"]["all_requests_authorized"])

        calls = [request["tool"] for request in report["mcp"]["requests"] if request["tool"]]
        self.assertEqual(calls.count("list_download_tasks"), 1)
        self.assertEqual(calls.count("create_download_task"), 1)
        self.assertEqual(calls.count("get_download_task"), 3)
        self.assertNotIn("local-probe-ticket-only", completed.stdout)


if __name__ == "__main__":
    unittest.main()
