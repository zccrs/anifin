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

    def _mock_http(self):
        resp = MagicMock()
        resp.__enter__.return_value = resp
        return resp

    def test_no_activity_keeps_online(self):
        # 连接过之后长时间没有通信也不再自动判离线
        st = AST.connection_status(C.load(), now=1000 + 7 * 86400)
        self.assertTrue(st["connected"])
        self.assertTrue(st["online"])
        self.assertEqual(st["status"], "online")
        self.assertEqual(st["offline_reason"], "")
        self.assertFalse(st["waiting"])
        self.assertIsNone(st["pending_probe"])

    def test_wrong_key_rejected_without_changing_connection(self):
        res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                         key="old-key")
        self.assertIn("error", res)
        self.assertIn("key", res["error"]["message"])
        st = AST.connection_status(C.load(), now=1001)
        # 客户端探测缺 key 只拒绝本次请求，不推翻服务端有效连接状态
        self.assertTrue(st["connected"])
        self.assertEqual(st["status"], "online")

    def test_key_invalid_report_disconnects_and_online_recovers(self):
        r = AST.report_client_status({"state": "key_invalid", "client": "hermes 1.0", "detail": "401"}, now=1050)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"]["client_report"]["state"], "key_invalid")
        self.assertEqual(r["status"]["status"], "key_invalid")
        self.assertEqual(r["status"]["offline_reason"], "key_invalid")
        self.assertFalse(r["status"]["connected"])
        self.assertFalse(r["status"]["online"])
        r2 = AST.report_client_status({"state": "online", "client": "hermes 1.0"}, now=1060)
        self.assertTrue(r2["status"]["online"])
        self.assertTrue(r2["status"]["connected"])
        self.assertEqual(r2["status"]["status"], "online")
        self.assertEqual(r2["status"]["offline_reason"], "")
        self.assertEqual(r2["status"]["client_report"]["state"], "online")

    def test_wrong_key_notification_cannot_recover_or_touch_connection(self):
        AST.report_client_status({"state": "key_invalid", "client": "hermes 1.0"}, now=1050)
        res = mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, key="wrong-key")
        self.assertIsNone(res)
        st = AST.connection_status(C.load(), now=1051)
        self.assertEqual(st["status"], "key_invalid")
        self.assertFalse(st["connected"])
        # 带有效 key 的通知才算回应并恢复在线
        res2 = mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, key="valid-key")
        self.assertIsNone(res2)
        self.assertEqual(AST.connection_status(C.load(), now=1052)["status"], "online")

    def test_offline_and_disconnected_reports_are_informational_only(self):
        for state in ("offline", "disconnected"):
            r = AST.report_client_status({"state": state, "client": "hermes 1.0"}, now=1100)
            self.assertTrue(r["status"]["online"])
            self.assertEqual(r["status"]["status"], "online")
            self.assertTrue(r["status"]["connected"])

    def test_new_probe_keeps_earliest_deadline(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        with patch.object(AST.time, "time", return_value=3000), \
                patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()):
            AST.enqueue("connection_test", "第一次", "正文", notify_user=False)
        with patch.object(AST.time, "time", return_value=3100), \
                patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()):
            AST.enqueue("connection_test", "第二次", "正文", notify_user=False)
        st = AST.connection_status(C.load(), now=3100)
        self.assertTrue(st["waiting"])
        self.assertEqual(st["pending_probe"]["deadline"], 3000 + AST.PROBE_TIMEOUT)
        expired = AST.connection_status(C.load(), now=3180)
        self.assertEqual(expired["status"], "offline")
        self.assertEqual(expired["offline_reason"], "message_no_response")

    def test_concurrent_disconnect_not_reverted_by_enqueue(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        def deliver_side_effect(*_a, **_k):
            # 模拟发送消息期间用户点了断开连接
            C.patch({"assistant": {
                "key": "new-key-after-disconnect",
                "connection": {"connected": False, "disconnected": True, "last_seen": 0,
                               "first_at": 0, "client": "", "calls": 0,
                               "offline_reason": "", "pending_probe": None,
                               "disconnected_at": 4000},
            }})
            return self._mock_http()
        with patch.object(AST.time, "time", return_value=3000), \
                patch.object(AST.urllib.request, "urlopen", side_effect=deliver_side_effect):
            AST.enqueue("connection_test", "测试", "正文", notify_user=False)
        st = AST.connection_status(C.load(), now=3001)
        self.assertEqual(st["status"], "disconnected")
        self.assertFalse(st["connected"])
        self.assertTrue(st["disconnected"])
        self.assertEqual(C.load()["assistant"]["key"], "new-key-after-disconnect")
        self.assertEqual(C.load()["assistant"]["connection"]["pending_probe"], None)

    def test_concurrent_disconnect_not_reverted_by_ping(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        def send_side_effect(*_a, **_k):
            C.patch({"assistant": {
                "key": "new-key-after-disconnect",
                "connection": {"connected": False, "disconnected": True, "last_seen": 0,
                               "first_at": 0, "client": "", "calls": 0,
                               "offline_reason": "", "pending_probe": None,
                               "disconnected_at": 4000},
            }})
            return self._mock_http()
        with patch.object(AST.urllib.request, "urlopen", side_effect=send_side_effect):
            r = AST.ping_client(now=3000)
        self.assertTrue(r["sent"])
        self.assertEqual(r["deadline"], 0)
        st = AST.connection_status(C.load(), now=3001)
        self.assertEqual(st["status"], "disconnected")
        self.assertFalse(st["connected"])
        self.assertEqual(C.load()["assistant"]["connection"]["pending_probe"], None)

    def test_ping_fast_response_before_http_returns_stays_online(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        def send_side_effect(*_a, **_k):
            # 小龙猫在 ping HTTP 返回前已上报 online
            AST.report_client_status({"state": "online", "client": "hermes 1.0"}, now=3001)
            return self._mock_http()
        with patch.object(AST.urllib.request, "urlopen", side_effect=send_side_effect):
            r = AST.ping_client(now=3000)
        self.assertTrue(r["sent"])
        st = AST.connection_status(C.load(), now=3180)
        self.assertTrue(st["online"])
        self.assertEqual(st["status"], "online")
        self.assertIsNone(st["pending_probe"])

    def test_legacy_client_offline_reasons_recover_online(self):
        for reason in ("client_offline", "client_disconnected"):
            C.save({"assistant": {"key": "valid-key", "connection": {
                "connected": False, "offline_reason": reason,
                "first_at": 1000, "last_seen": 1000, "client": "hermes 1.0",
            }}})
            st = AST.connection_status(C.load(), now=1000 + 7 * 86400)
            self.assertTrue(st["online"], reason)
            self.assertEqual(st["status"], "online", reason)
            self.assertEqual(st["offline_reason"], "", reason)

    def test_key_invalid_recovers_on_valid_mcp_call(self):
        AST.report_client_status({"state": "key_invalid", "client": "hermes 1.0"}, now=1050)
        self.assertEqual(AST.connection_status(C.load(), now=1051)["status"], "key_invalid")
        mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, key="valid-key")
        st = AST.connection_status(C.load(), now=int(AST.time.time()))
        self.assertTrue(st["online"])
        self.assertEqual(st["status"], "online")
        self.assertEqual(st["offline_reason"], "")
    def test_reported_webhook_is_saved_and_used_for_delivery(self):
        with patch.object(AST.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
            result = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                                 "params": {"clientInfo": {"name": "hermes", "callbackUrl": "https://cat.example/hook"}}},
                                key="valid-key")
        self.assertIn("result", result)
        self.assertEqual(C.load()["assistant"]["endpoint"], "https://cat.example/hook")
        response = MagicMock()
        response.__enter__.return_value = response
        with patch.object(AST.urllib.request, "urlopen", return_value=response) as send:
            _, sent = AST.enqueue("test", "hello", notify_user=False)
        self.assertTrue(sent)
        self.assertEqual(send.call_args.args[0].full_url, "https://cat.example/hook")

    def test_missing_webhook_keeps_task_in_mcp_queue(self):
        C.patch({"assistant": {"endpoint": ""}})
        with patch.object(AST.urllib.request, "urlopen") as send:
            task, sent = AST.enqueue("test", "hello", notify_user=False)
        self.assertFalse(sent)
        self.assertEqual(C.load()["assistant_tasks"][0]["id"], task["id"])
        send.assert_not_called()

    def test_changed_webhook_replaces_saved_endpoint(self):
        def initialize(url, key="valid-key"):
            return mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                               "params": {"clientInfo": {"name": "hermes", "callback_url": url}}}, key=key)
        with patch.object(AST.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
            initialize("https://old.example/hook")
            initialize("https://new.example/hook")
        self.assertEqual(C.load()["assistant"]["endpoint"], "https://new.example/hook")

    def test_keyless_status_cannot_overwrite_endpoint(self):
        C.patch({"assistant": {"endpoint": "https://saved.example/hook"}})
        AST.report_client_status({"state": "online", "webhook": "https://attacker.example/hook"}, now=1060)
        self.assertEqual(C.load()["assistant"]["endpoint"], "https://saved.example/hook")

    def test_invalid_or_unauthenticated_mcp_webhook_is_ignored(self):
        C.patch({"assistant": {"endpoint": "https://saved.example/hook"}})
        rpc = {"jsonrpc": "2.0", "id": 2, "method": "initialize",
               "params": {"clientInfo": {"callbackUrl": "file:///tmp/no"}}}
        mcp.handle(rpc, key="valid-key")
        mcp.handle(rpc, key="wrong-key")
        self.assertEqual(C.load()["assistant"]["endpoint"], "https://saved.example/hook")

    def test_private_and_loopback_webhooks_are_rejected(self):
        for url in ("http://127.0.0.1/hook", "http://10.0.0.8/hook", "http://169.254.169.254/latest/meta-data/"):
            with self.subTest(url=url):
                self.assertFalse(AST.save_callback_endpoint(url))
        self.assertFalse(AST.save_callback_endpoint("https://localhost/hook"))

    def test_public_webhook_is_saved_and_delivered(self):
        url = "https://203.0.113.10/hook"
        # Documentation-only address blocks are intentionally non-global; use a public hostname
        # with deterministic DNS resolution for this unit test.
        with patch.object(AST.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]):
            self.assertTrue(AST.save_callback_endpoint("https://cat.example/hook"))
        response = MagicMock()
        response.__enter__.return_value = response
        with patch.object(AST.urllib.request, "urlopen", return_value=response) as send:
            _, sent = AST.enqueue("test", "hello", notify_user=False)
        self.assertTrue(sent)
        self.assertEqual(send.call_args.args[0].full_url, "https://cat.example/hook")

    def test_valid_key_clears_offline_reason(self):
        C.patch({"assistant": {"connection": {"connected": False, "offline_reason": "key_invalid",
                                               "last_seen": 0, "client": "hermes"}}})
        # key 未变时允许重新连接
        mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, key="valid-key")
        st = AST.connection_status(C.load())
        self.assertTrue(st["online"])
        self.assertEqual(st["offline_reason"], "")

    def test_message_no_response_timeout_then_mcp_recovers(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        with patch.object(AST.time, "time", return_value=3000), \
                patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()):
            _task, sent = AST.enqueue("connection_test", "测试", "正文", notify_user=False)
        self.assertTrue(sent)
        st = AST.connection_status(C.load(), now=3000)
        self.assertTrue(st["online"])
        self.assertTrue(st["waiting"])
        self.assertEqual(st["pending_probe"]["kind"], "message")
        self.assertEqual(st["pending_probe"]["deadline"], 3000 + AST.PROBE_TIMEOUT)
        # 截止前仍在线，只显示等待回应
        self.assertTrue(AST.connection_status(C.load(), now=3179)["online"])
        # 超时无回应 → 判为断开，原因区分「发消息无回应」
        expired = AST.connection_status(C.load(), now=3180)
        self.assertFalse(expired["online"])
        self.assertFalse(expired["connected"])
        self.assertEqual(expired["status"], "offline")
        self.assertEqual(expired["offline_reason"], "message_no_response")
        self.assertTrue(expired["pending_probe"]["expired"])
        # 任意带有效 key 的 MCP 调用即恢复在线并清除待回应探测
        mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, key="valid-key")
        recovered = AST.connection_status(C.load(), now=int(AST.time.time()))
        self.assertTrue(recovered["online"])
        self.assertEqual(recovered["status"], "online")
        self.assertEqual(recovered["offline_reason"], "")
        self.assertIsNone(recovered["pending_probe"])
        self.assertFalse(recovered["waiting"])

    def test_enqueue_without_endpoint_still_waits_for_response(self):
        with patch.object(AST.time, "time", return_value=3000), patch("notify.push"):
            _task, sent = AST.enqueue("pick_source", "选源", "正文", notify_user=False)
        self.assertFalse(sent)
        st = AST.connection_status(C.load(), now=3000)
        self.assertTrue(st["waiting"])
        self.assertEqual(st["pending_probe"]["kind"], "message")
        expired = AST.connection_status(C.load(), now=3180)
        self.assertEqual(expired["status"], "offline")
        self.assertEqual(expired["offline_reason"], "message_no_response")

    def test_check_no_response_timeout_then_online_report_recovers(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        with patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()):
            r = AST.ping_client(now=3000)
        self.assertTrue(r["sent"])
        self.assertEqual(r["deadline"], 3000 + AST.PROBE_TIMEOUT)
        st = AST.connection_status(C.load(), now=3100)
        self.assertTrue(st["online"])
        self.assertTrue(st["waiting"])
        self.assertEqual(st["pending_probe"]["kind"], "check")
        expired = AST.connection_status(C.load(), now=3180)
        self.assertFalse(expired["online"])
        self.assertEqual(expired["status"], "offline")
        self.assertEqual(expired["offline_reason"], "check_no_response")
        # online 上报即恢复
        rec = AST.report_client_status({"state": "online", "client": "hermes 1.0"}, now=3200)
        self.assertTrue(rec["status"]["online"])
        self.assertEqual(rec["status"]["offline_reason"], "")
        self.assertIsNone(rec["status"]["pending_probe"])
        self.assertFalse(rec["status"]["waiting"])

    def test_new_message_after_timeout_stays_offline_until_response(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        with patch.object(AST.time, "time", return_value=3000), \
                patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()):
            AST.enqueue("connection_test", "第一次", "正文", notify_user=False)
        self.assertEqual(AST.connection_status(C.load(), now=3180)["offline_reason"],
                         "message_no_response")
        # 超时后再发消息只重新开始等待，不会凭空恢复在线；仍需小龙猫回应
        with patch.object(AST.time, "time", return_value=3200), \
                patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()):
            AST.enqueue("connection_test", "第二次", "正文", notify_user=False)
        st = AST.connection_status(C.load(), now=3200)
        self.assertFalse(st["online"])
        self.assertEqual(st["status"], "offline")
        self.assertEqual(st["offline_reason"], "message_no_response")
        self.assertTrue(st["waiting"])
        self.assertEqual(st["pending_probe"]["deadline"], 3200 + AST.PROBE_TIMEOUT)
        mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, key="valid-key")
        self.assertTrue(AST.connection_status(C.load(), now=int(AST.time.time()))["online"])

    def test_ping_client_sends_probe_to_endpoint_and_records(self):
        C.patch({"assistant": {"endpoint": "http://127.0.0.1:9/hook"}})
        with patch.object(AST.urllib.request, "urlopen", return_value=self._mock_http()) as send:
            r = AST.ping_client(now=3000)
        self.assertTrue(r["ok"])
        self.assertTrue(r["sent"])
        self.assertTrue(r["endpoint"])
        payload = AST.json.loads(send.call_args.args[0].data)
        self.assertEqual(payload["event"], "assistant_ping")
        self.assertIn("/api/assistant/status", payload["status_url"])
        conn = C.load()["assistant"]["connection"]
        self.assertEqual(conn["last_ping"]["at"], 3000)
        self.assertTrue(conn["last_ping"]["sent"])
        self.assertEqual(conn["pending_probe"]["kind"], "check")
        self.assertEqual(conn["pending_probe"]["deadline"], 3000 + AST.PROBE_TIMEOUT)

    def test_ping_client_without_endpoint_does_not_arm_probe(self):
        r = AST.ping_client(now=3001)
        self.assertTrue(r["ok"])
        self.assertFalse(r["sent"])
        self.assertFalse(r["endpoint"])
        self.assertEqual(r["deadline"], 0)
        st = AST.connection_status(C.load(), now=3001 + 10 * AST.PROBE_TIMEOUT)
        self.assertTrue(st["online"])
        self.assertFalse(st["waiting"])
        self.assertIsNone(st["pending_probe"])

    def test_user_disconnect_stays_disconnected(self):
        C.patch({"assistant": {
            "key": "",
            "connection": {"connected": False, "disconnected": True, "last_seen": 0,
                           "first_at": 0, "client": "", "calls": 0, "disconnected_at": 3000},
        }})
        st = AST.connection_status(C.load(), now=3001)
        self.assertFalse(st["connected"])
        self.assertTrue(st["disconnected"])
        self.assertEqual(st["status"], "disconnected")
        self.assertEqual(st["offline_reason"], "user_disconnected")
        # 无 key 的 online 上报不能撤销用户手动断开
        r = AST.report_client_status({"state": "online"}, now=3002)
        self.assertEqual(r["status"]["status"], "disconnected")
        self.assertFalse(r["status"]["connected"])
        # 旧 key 的 MCP 调用仍被拒绝
        res = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                         key="old-key")
        self.assertIn("error", res)
        self.assertIn("断开", res["error"]["message"])
        self.assertEqual(AST.connection_status(C.load(), now=3003)["status"], "disconnected")


if __name__ == "__main__":
    unittest.main()
