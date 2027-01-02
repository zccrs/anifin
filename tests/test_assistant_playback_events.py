import json
import queue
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
        return {"action": action, "item_id": "a" * 32, "user_id": "b" * 32,
                "session_id": "session-1", "position_ticks": position,
                "runtime_ticks": 24 * TICKS_PER_MINUTE}

    def test_proxy_extracts_only_session_playback_events(self):
        body = json.dumps({"ItemId": "a" * 32, "UserId": "jf-user",
                           "PlaySessionId": "session-1", "PositionTicks": TICKS_PER_MINUTE,
                           "IsPaused": False}).encode()
        event = jfproxy._assistant_playback_event(
            "/jellyfin/Sessions/Playing/Progress?UserId=attacker", "POST", body)
        self.assertEqual(event["action"], "progress")
        self.assertEqual(event["item_id"], "a" * 32)
        self.assertEqual(event["user_id"], "")
        self.assertEqual(event["position_ticks"], TICKS_PER_MINUTE)
        standard = json.dumps({"ItemId": "a" * 32, "PlaySessionId": "s1",
                               "PositionTicks": TICKS_PER_MINUTE,
                               "RunTimeTicks": 30 * TICKS_PER_MINUTE,
                               "IsPaused": "false"}).encode()
        no_user = jfproxy._assistant_playback_event(
            "/jellyfin/Sessions/Playing/Progress", "POST", standard)
        self.assertEqual(no_user["user_id"], "")
        self.assertFalse(no_user["is_paused"])
        self.assertEqual(no_user["runtime_ticks"], 30 * TICKS_PER_MINUTE)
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
        self.assertNotIn("b" * 32, json.dumps(payload, ensure_ascii=False))
        ledger = C.load()["assistant_playback_dedupe"]
        self.assertEqual(len(ledger), 1)
        self.assertNotIn("测试番", json.dumps(ledger, ensure_ascii=False))

    def test_standard_jellyfin_payload_resolves_authenticated_user_before_metadata_lookup(self):
        user_guid = "c" * 32
        event = jfproxy._assistant_playback_event(
            "/jellyfin/Sessions/Playing/Progress", "POST",
            json.dumps({"ItemId": "a" * 32, "PlaySessionId": "session-1",
                        "PositionTicks": 12 * TICKS_PER_MINUTE,
                        "RunTimeTicks": 24 * TICKS_PER_MINUTE,
                        "IsPaused": False}).encode())
        event["_auth_token"] = "viewer-token"
        media = {"Name": "第 3 集", "SeriesName": "标准载荷测试番",
                 "ParentIndexNumber": 1, "IndexNumber": 3,
                 "RunTimeTicks": 24 * TICKS_PER_MINUTE}
        with patch.object(jfproxy, "_playback_user_id", return_value=user_guid) as identity, \
             patch.object(AST, "_playback_item", return_value=media) as item, \
             patch.object(AST, "send_callback", return_value=200) as send:
            jfproxy._dispatch_assistant_playback(event, "jf", 8096)
        identity.assert_called_once_with("viewer-token", "jf", 8096)
        item.assert_called_once()
        self.assertEqual(item.call_args.args[1], user_guid)
        payload = send.call_args.args[1]
        self.assertEqual(payload["playback"]["title"], "第 3 集")
        self.assertEqual(payload["playback"]["series_name"], "标准载荷测试番")
        self.assertEqual(payload["playback"]["episode"], 3)
        self.assertNotIn("viewer-token", json.dumps(payload, ensure_ascii=False))

    def test_playback_user_id_uses_authenticated_users_me_guid(self):
        user_guid = "e" * 32

        class Response:
            status = 200

            def read(self):
                return json.dumps({"Id": user_guid, "Policy": {}}).encode()

        class Connection:
            instances = []

            def __init__(self, *_args, **_kwargs):
                self.request_args = None
                self.instances.append(self)

            def request(self, *args, **kwargs):
                self.request_args = (args, kwargs)

            def getresponse(self):
                return Response()

            def close(self):
                pass

        with patch.object(jfproxy, "_base_path", ""), \
             patch.object(jfproxy.http.client, "HTTPConnection", Connection):
            actual = jfproxy._playback_user_id("unique-viewer-token", "jf", 8096)
        self.assertEqual(actual, user_guid)
        self.assertEqual(Connection.instances[-1].request_args[0][1], "/Users/Me")
        self.assertIn("unique-viewer-token",
                      Connection.instances[-1].request_args[1]["headers"]["Authorization"])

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

    def test_missing_real_user_guid_never_sends_or_dedupes(self):
        event = self.event()
        event["user_id"] = "anifin"
        with patch.object(AST, "send_callback") as send:
            self.assertFalse(AST.notify_playback_event(event))
        send.assert_not_called()
        self.assertFalse(C.load().get("assistant_playback_dedupe"))

    def test_missing_token_rejects_forged_body_user_id(self):
        event = self.event()
        event["user_id"] = "f" * 32
        with patch.object(jfproxy, "_playback_user_id") as resolve, \
             patch.object(AST, "notify_playback_event") as notify:
            jfproxy._dispatch_assistant_playback(event, "jf", 8096)
        resolve.assert_not_called()
        notify.assert_not_called()
        self.assertFalse(C.load().get("assistant_playback_dedupe"))

    def test_failed_token_resolution_rejects_forged_body_user_id(self):
        event = self.event()
        event["user_id"] = "f" * 32
        event["_auth_token"] = "invalid-viewer-token"
        with patch.object(jfproxy, "_playback_user_id", return_value="") as resolve, \
             patch.object(AST, "notify_playback_event") as notify:
            jfproxy._dispatch_assistant_playback(event, "jf", 8096)
        resolve.assert_called_once_with("invalid-viewer-token", "jf", 8096)
        notify.assert_not_called()
        self.assertFalse(C.load().get("assistant_playback_dedupe"))

    def test_full_playback_event_queue_drops_without_starting_worker(self):
        full_queue = queue.Queue(maxsize=1)
        full_queue.put(({}, "jf", 8096))
        with patch.object(jfproxy, "_ASSISTANT_PLAYBACK_QUEUE", full_queue), \
             patch.object(jfproxy, "_ASSISTANT_PLAYBACK_WORKER_STARTED", False), \
             patch.object(jfproxy.threading, "Thread") as thread:
            self.assertFalse(jfproxy._queue_assistant_playback(self.event(), "jf", 8096))
        thread.assert_not_called()
        self.assertEqual(full_queue.qsize(), 1)

    def test_same_item_from_distinct_users_uses_distinct_dedupe_keys(self):
        first = self.event("progress", TICKS_PER_MINUTE)
        second = dict(first, user_id="d" * 32)
        first["session_id"] = second["session_id"] = ""
        with patch.object(AST.time, "time", return_value=5000), \
             patch.object(AST, "_playback_item", return_value={"Name": "测试番"}), \
             patch.object(AST, "send_callback", return_value=200) as send:
            self.assertTrue(AST.notify_playback_event(first))
            self.assertTrue(AST.notify_playback_event(second))
        self.assertEqual(send.call_count, 2)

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
