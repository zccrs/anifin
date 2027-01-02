import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import assistant as AST
import config as C
import jfproxy
import mcp


TICKS_PER_MINUTE = 600_000_000


class AssistantPlaybackEventTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = patch.object(C, "CFG_PATH", str(Path(self.tmp.name) / "config.json"))
        self.cfg.start()
        self.addCleanup(self.cfg.stop)
        C.save({"assistant": {"share_watch_history": True,
                              "endpoint": "https://cat.example/hook",
                              "key": "mcp-secret",
                              "connection": {"connected": True, "disconnected": False,
                                             "last_seen": 5000}},
                "jellyfin": {"url": "http://jf.local", "api_key": "jf-secret"}})

    def event(self, action="started", position=0):
        return {"action": action, "item_id": "a" * 32, "user_id": "jf-user",
                "session_id": "session-1", "position_ticks": position,
                "runtime_ticks": 24 * TICKS_PER_MINUTE}

    def test_proxy_extracts_only_session_playback_events(self):
        body = json.dumps({"ItemId": "a" * 32, "UserId": "jf-user",
                           "PlaySessionId": "session-1", "PositionTicks": TICKS_PER_MINUTE,
                           "IsPaused": False}).encode()
        event = jfproxy._assistant_playback_event(
            "/jellyfin/Sessions/Playing/Progress", "POST", body)
        self.assertEqual(event["action"], "progress")
        self.assertEqual(event["item_id"], "a" * 32)
        self.assertEqual(event["user_id"], "jf-user")
        self.assertEqual(event["position_ticks"], TICKS_PER_MINUTE)
        self.assertIsNone(jfproxy._assistant_playback_event(
            "/jellyfin/Sessions/Playing/Progress", "GET", body))
        self.assertIsNone(jfproxy._assistant_playback_event(
            "/jellyfin/Users", "POST", body))

    def test_mcp_watch_history_remains_available_and_key_protected(self):
        with patch.object(mcp, "_pick_watch_user", return_value=("jf-user", "viewer")), \
             patch.object(mcp, "_jf_watch_raw", return_value=[]), \
             patch.object(mcp, "_watch_works", return_value=[]), \
             patch.object(mcp, "_watch_aggregate", return_value=[{
                 "id": "work-1", "title": "fixture show", "minutes": 12,
                 "watched_episodes": 1, "in_progress": False,
             }]):
            listed = mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                 "params": {}}, key="mcp-secret")
            names = {x["name"] for x in listed["result"]["tools"]}
            self.assertIn("anifin_watch_history", names)
            called = mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": "anifin_watch_history",
                                            "arguments": {"refresh": True}}},
                                key="mcp-secret")
            result = json.loads(called["result"]["content"][0]["text"])
            self.assertEqual(result["items"][0]["title"], "fixture show")
            denied = mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                 "params": {"name": "anifin_watch_history", "arguments": {}}},
                                key="wrong-key")
        self.assertEqual(denied["error"]["code"], -32001)

    def test_enabled_connected_event_sends_necessary_metadata_and_dedupes(self):
        media = {"Name": "第 1 集", "SeriesName": "测试番", "ParentIndexNumber": 2,
                 "IndexNumber": 1, "RunTimeTicks": 24 * TICKS_PER_MINUTE}
        with patch.object(AST.time, "time", return_value=5000), \
             patch.object(AST, "_playback_item", return_value=media), \
             patch.object(AST, "send_callback", return_value=200) as send:
            self.assertTrue(AST.notify_playback_event(self.event()))
            self.assertFalse(AST.notify_playback_event(self.event()))
        send.assert_called_once()
        endpoint, payload = send.call_args.args[:2]
        self.assertEqual(endpoint, "https://cat.example/hook")
        self.assertEqual(payload["event"], "anifin_playback")
        self.assertEqual(payload["playback"]["series_name"], "测试番")
        self.assertEqual(payload["playback"]["title"], "第 1 集")
        self.assertEqual(payload["playback"]["season"], 2)
        self.assertEqual(payload["playback"]["episode"], 1)
        self.assertNotIn("jf-secret", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("jf-user", json.dumps(payload, ensure_ascii=False))
        ledger = C.load()["assistant_playback_dedupe"]
        self.assertEqual(len(ledger), 1)
        self.assertNotIn("测试番", json.dumps(ledger, ensure_ascii=False))

    def test_progress_is_coalesced_to_one_minute_and_then_sent(self):
        with patch.object(AST.time, "time", return_value=5000), \
             patch.object(AST, "_playback_item", return_value={"Name": "测试番"}), \
             patch.object(AST, "send_callback", return_value=200) as send:
            self.assertTrue(AST.notify_playback_event(self.event("progress", 10 * TICKS_PER_MINUTE)))
            self.assertFalse(AST.notify_playback_event(
                self.event("progress", 10 * TICKS_PER_MINUTE + TICKS_PER_MINUTE - 1)))
            self.assertTrue(AST.notify_playback_event(
                self.event("progress", 11 * TICKS_PER_MINUTE)))
        self.assertEqual(send.call_count, 2)

    def test_disabled_or_disconnected_never_sends(self):
        with patch.object(AST, "send_callback") as send:
            C.patch({"assistant": {"share_watch_history": False}})
            self.assertFalse(AST.notify_playback_event(self.event()))
            C.patch({"assistant": {"share_watch_history": True,
                                   "connection": {"connected": False, "disconnected": True}}})
            self.assertFalse(AST.notify_playback_event(self.event()))
        send.assert_not_called()

    def test_failed_delivery_does_not_consume_dedupe_key(self):
        with patch.object(AST.time, "time", return_value=5000), \
             patch.object(AST, "_playback_item", return_value={"Name": "测试番"}), \
             patch.object(AST, "send_callback", side_effect=[OSError("offline"), 200]) as send:
            self.assertFalse(AST.notify_playback_event(self.event()))
            self.assertTrue(AST.notify_playback_event(self.event()))
        self.assertEqual(send.call_count, 2)

    def test_missing_session_id_dedupe_expires_and_position_reset_restarts(self):
        event = self.event("started")
        event["session_id"] = ""
        with patch.object(AST.time, "time", side_effect=[5000, 5000, 6000, 6000]), \
             patch.object(AST, "_playback_item", return_value={"Name": "测试番"}), \
             patch.object(AST, "send_callback", return_value=200) as send:
            self.assertTrue(AST.notify_playback_event(event))
            self.assertTrue(AST.notify_playback_event(event))
        self.assertEqual(send.call_count, 2)

        progress = self.event("progress", 80 * TICKS_PER_MINUTE)
        progress["session_id"] = ""
        with patch.object(AST.time, "time", side_effect=[7000, 7000, 7001, 7001]), \
             patch.object(AST, "_playback_item", return_value={"Name": "测试番"}), \
             patch.object(AST, "send_callback", return_value=200) as send:
            self.assertTrue(AST.notify_playback_event(progress))
            self.assertTrue(AST.notify_playback_event(
                dict(progress, position_ticks=0)))
        self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
