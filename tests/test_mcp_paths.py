import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import config as C
import follow_ops
import mcp


class McpPathsTest(unittest.TestCase):
    def setUp(self):
        mcp.event_checker.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = patch.object(C, "CFG_PATH", self.tmp.name + "/config.json")
        self.cfg.start()
        C.load()
        self.target_ok = patch.object(mcp.video_store, "target_error", return_value="")
        self.target_ok.start()

    def tearDown(self):
        mcp.event_checker.wait_idle(2)
        mcp.event_checker.reset()
        self.target_ok.stop()
        self.cfg.stop()
        self.tmp.cleanup()

    def rpc(self, method, params=None):
        return mcp.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def test_protocol_and_unknown_tools(self):
        self.assertIn("protocolVersion", self.rpc("initialize")["result"])
        listed = self.rpc("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in listed}, set(mcp.DISPATCH))
        self.assertIn("result", self.rpc("ping"))
        self.assertEqual(self.rpc("missing")["error"]["code"], -32601)
        self.assertTrue(self.rpc("tools/call", {"name": "missing"})["result"]["isError"])
        self.assertIsNone(self.rpc("notifications/initialized"))

    def test_follow_uses_same_copy_workflow_as_ui(self):
        with patch.object(follow_ops, "start_follow", return_value={"ok": False, "error": "冲突"}):
            self.assertFalse(mcp.t_follow_start({"id": "work"})["ok"])
        self.assertEqual(C.load()["follow"], [])
        with patch.object(follow_ops, "start_follow", return_value={"ok": True}) as start:
            self.assertTrue(mcp.t_follow_start({"id": "work", "name": "作品", "channels": ["dmhy"]})["ok"])
            start.assert_called_once()
        self.assertEqual(C.load()["follow"][0]["channels"], ["dmhy"])
        self.assertTrue(mcp.t_follow_remove({"id": "work"})["ok"])

    def test_mcp_follow_rejects_missing_video_target_without_writing(self):
        with patch.object(mcp.video_store, "target_error", return_value="请先在设置中选择视频存储目录"), \
             patch.object(follow_ops, "start_follow") as start:
            result = mcp.t_follow_start({"id": "work"})
        self.assertFalse(result["ok"])
        self.assertIn("视频存储目录", result["error"])
        self.assertEqual(C.load().get("follow") or [], [])
        start.assert_not_called()

    def test_video_download_triggers_engine_immediately(self):
        task = {"hash": "a" * 40, "work": "w", "season": 1, "ep": 1}
        with patch.object(mcp.video_manager.VideoManager, "add_video_download",
                          return_value={"ok": True, "task": task}), \
             patch.object(C, "patch") as patch_cfg, \
             patch.object(mcp.engine, "run_and_save",
                          return_value={"ok": True}) as run:
            r = mcp.t_video_download({"title": "Demo", "url": "magnet:?xt=urn:btih:" + "a" * 40})
            self.assertTrue(mcp.event_checker.wait_idle(2))
        self.assertTrue(r["ok"])
        patch_cfg.assert_called_once()
        run.assert_called_once()

    def test_removed_credential_settings_are_rejected(self):
        for key in ("tmdb", "omdb", "bangumi"):
            with self.subTest(key=key):
                self.assertFalse(mcp.t_settings_set({"patch": {key: {"api_key": "x"}}})["ok"])
        self.assertFalse(mcp.t_settings_set({"mounts": []})["ok"])
        self.assertTrue(mcp.t_settings_set({"patch": {"public_base": "https://example.test"}})["ok"])
        self.assertEqual(C.load()["public_base"], "https://example.test")


if __name__ == "__main__":
    unittest.main()
