"""Offline HTTP-level regression for the local downloader -> playable .strm flow."""
import json
import http.server
import os
import re
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tools" / "local_lazy_drive_probe.py"
VIDEO = ROOT / "tests" / "fixtures" / "handshake.webm"
sys.path.insert(0, str(ROOT / "app"))
import lazy_drive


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

    def test_rpc_rejects_invalid_ticket_with_clear_authorization_error(self):
        received_tickets = []

        class UnauthorizedHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                received_tickets.append(self.headers.get("X-HC-USER-TICKET"))
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UnauthorizedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(lazy_drive, "HOST", "127.0.0.1"), \
                    patch.object(lazy_drive, "MCP_PORT", server.server_address[1]):
                with self.assertRaisesRegex(ValueError, "懒猫下载器授权失效"):
                    lazy_drive.rpc("invalid-local-ticket", "tools/list", {})
            self.assertEqual(received_tickets, ["invalid-local-ticket"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
