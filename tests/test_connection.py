import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import assistant as AST
import config as C
import mcp


class ConnectionStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / "config.json"
        self.p1 = patch.object(C, "CFG_PATH", str(self.cfg))
        self.p1.start()
        self.addCleanup(self.p1.stop)
        C.save({"assistant": {
            "key": "valid-key",
            "connection": {"connected": True, "last_seen": 1000, "client": "hermes 1.0"},
        }})

    def test_stale_connection_is_not_connected(self):
        st = AST.connection_status(C.load(), now=2000)
        self.assertFalse(st["connected"])
        self.assertFalse(st["online"])
        self.assertTrue(st["raw_connected"])
        self.assertEqual(st["status"], "offline")
        self.assertEqual(st["offline_reason"], "stale")

    def test_recent_connection_is_online(self):
        st = AST.connection_status(C.load(), now=1100)
        self.assertTrue(st["connected"])
        self.assertTrue(st["online"])
        self.assertEqual(st["status"], "online")

    def test_wrong_key_marks_key_invalid(self):
        res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                         key="old-key")
        self.assertIn("error", res)
        self.assertIn("key", res["error"]["message"])
        st = AST.connection_status(C.load(), now=1001)
        # 客户端探测缺 key 只拒绝本次请求，不推翻服务端有效连接状态
        self.assertTrue(st["connected"])
        self.assertEqual(st["status"], "online")

    def test_keyless_report_key_invalid_and_online(self):
        r = AST.report_client_status({"state": "key_invalid", "client": "hermes 1.0", "detail": "401"}, now=1050)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"]["client_report"]["state"], "key_invalid")
        self.assertEqual(r["status"]["status"], "online")
        self.assertTrue(r["status"]["connected"])
        r2 = AST.report_client_status({"state": "online", "client": "hermes 1.0"}, now=1060)
        self.assertTrue(r2["status"]["online"])
        self.assertTrue(r2["status"]["connected"])
        self.assertEqual(r2["status"]["client_report"]["state"], "online")

    def test_valid_key_clears_offline_reason(self):
        C.patch({"assistant": {"connection": {"connected": False, "offline_reason": "key_invalid",
                                               "last_seen": 0, "client": "hermes"}}})
        # key 未变时允许重新连接
        mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, key="valid-key")
        st = AST.connection_status(C.load())
        self.assertTrue(st["online"])
        self.assertEqual(st["offline_reason"], "")


    def test_ping_client_sends_probe_to_endpoint_and_records(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        resp = MagicMock()
        resp.__enter__.return_value = resp
        with patch.object(AST.urllib.request, "urlopen", return_value=resp) as send:
            r = AST.ping_client(now=3000)
        self.assertTrue(r["ok"])
        self.assertTrue(r["sent"])
        self.assertTrue(r["endpoint"])
        payload = AST.json.loads(send.call_args.args[0].data)
        self.assertEqual(payload["event"], "assistant_ping")
        self.assertIn("/api/assistant/status", payload["status_url"])
        lp = C.load()["assistant"]["connection"]["last_ping"]
        self.assertEqual(lp["at"], 3000)
        self.assertTrue(lp["sent"])

    def test_ping_client_without_endpoint(self):
        r = AST.ping_client(now=3001)
        self.assertTrue(r["ok"])
        self.assertFalse(r["sent"])
        self.assertFalse(r["endpoint"])


if __name__ == "__main__":
    unittest.main()
