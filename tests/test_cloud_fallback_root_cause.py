import io
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import proxy
import quark_offline
import video_manager
import video_store

HASH = "a" * 40
MAGNET = "magnet:?xt=urn:btih:" + HASH


class Stale115TaskTest(unittest.TestCase):
    def test_stale_completed_task_is_resubmitted_instead_of_reused(self):
        client = Mock()
        client.fs_dir_getid2.return_value = {"data": {"file_id": "900"}}
        client.fs_mkdir.side_effect = [{"state": True, "cid": "111"},
                                       {"state": True, "cid": "222"}]
        client.clouddownload_task_list.return_value = {
            "tasks": [{"wp_path_id": "333333", "status": 2, "info_hash": HASH}]
        }
        client.clouddownload_task_add_url.side_effect = [
            {"state": False, "errcode": 10008, "error_msg": "任务已存在"},
            {"state": True, "info_hash": HASH},
        ]
        client.clouddownload_task_del.return_value = {"state": True}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "_list_115_files", return_value=[]):
            result = video_store._submit_115(
                {}, {"mount_id": "m1", "cid": "0"}, MAGNET)
        self.assertEqual(result["cloud_destination"]["task_cid"], "222")
        client.clouddownload_task_del.assert_called_once_with(HASH)
        self.assertEqual(client.clouddownload_task_add_url.call_count, 2)
        self.assertIn(call("111"), client.fs_delete.call_args_list)
        self.assertIn(call("333333"), client.fs_delete.call_args_list)

    def test_reused_completed_task_recovers_existing_standard_video(self):
        client = Mock()
        client.clouddownload_task_list.return_value = {
            "tasks": [{"wp_path_id": "444444", "status": 2, "info_hash": HASH}]
        }
        task = {
            "cloud_destination": {"mount_id": "m1", "cid": "root", "type": "115",
                                  "task_cid": "444444"},
            "reused_existing": True,
            "work": "w1",
            "layout": {"title": "相反的你和我", "year": "2026",
                       "tmdb": "278043", "library": "动漫"},
            "rel": "动漫/2026年-冬季番/相反的你和我 (2026)",
            "season": 2, "ep": 2,
        }
        hit = {"fid": "newfid", "pc": "newpc", "name": "S02E02.mkv", "size": 123}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "_list_115_files", return_value=[]), \
             patch.object(video_manager.VideoManager, "find_existing_video",
                          return_value=hit) as find:
            files = video_store._completed_115({}, task)
        self.assertEqual(files, [{"fid": "newfid", "pc": "newpc",
                                  "n": "S02E02.mkv", "s": 123}])
        self.assertEqual(find.call_args.args[1], task["layout"] | {
            "id": "w1", "path": task["rel"]})


class QuarkAuthExpiredTest(unittest.TestCase):
    def test_auth_expired_stream_failure_fails_immediately(self):
        task = {"_quark_ready_since": 100}
        with patch.object(video_store.time, "time", return_value=101), \
             patch.object(proxy, "open_stream_quark",
                          side_effect=RuntimeError(quark_offline.AUTH_EXPIRED_ERROR)):
            with self.assertRaises(video_store.CloudTaskFailed) as cm:
                video_store.ensure_quark_ready(task, {}, "mount", ["video"])
        self.assertIn("夸克网页登录已过期", str(cm.exception))
        self.assertIn("网页扫码登录", str(cm.exception))

    def test_proxy_detects_cdn_auth_expired_body(self):
        body = (b'<?xml version="1.0"?><Error><Code>RequestDeniedByCallback</Code>'
                b'<Message>Callback deny this request reason: require login [auth expired]'
                b'</Message></Error>')
        err = urllib.error.HTTPError("https://dl-pc-zb.pds.quark.cn/x", 403,
                                     "Forbidden", {}, io.BytesIO(body))
        cfg = {
            "storage": {"quark": {"cookies": "web=1"}},
            "mounts": [{"id": "mq", "type": "quark", "name": "夸克", "cookies": "web=1"}],
        }
        with patch.object(video_store, "quark_url",
                          return_value=("https://dl-pc-zb.pds.quark.cn/x", "web=1", "")), \
             patch.object(proxy.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as cm:
                proxy.open_stream_quark(cfg, "mq~f1", "bytes=0-0", timeout=1)
        self.assertEqual(str(cm.exception), quark_offline.AUTH_EXPIRED_ERROR)


class PrecheckAndFallbackVisibilityTest(unittest.TestCase):
    def test_has_video_propagates_storage_error_instead_of_missing(self):
        work = {"title": "Test", "library": "动漫", "year": "2026", "tmdb": "1"}
        cfg = {
            "mounts": [{"id": "m1", "type": "115", "name": "115", "cookies": "c"}],
            "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                             "virtual": "/115/视频"},
        }
        with patch.object(video_store, "cookies", side_effect=RuntimeError("115 限流")):
            with self.assertRaises(RuntimeError):
                video_manager.VideoManager(cfg).has_video(work, 2, 2)

    def test_fallback_failure_keeps_primary_error_in_history(self):
        cfg = {
            "video_target": {"mount_id": "m1", "cid": "1", "type": "115"},
            "video_fallback_target": {"mount_id": "m2", "cid": "2", "type": "quark"},
            "tasks": [{
                "cloud_destination": {"mount_id": "m1", "cid": "1", "type": "115",
                                      "task_cid": "123"},
                "cloud_hash": HASH,
                "hash": HASH,
                "source_url": MAGNET,
                "title": "Demo", "work": "w1", "season": 2, "ep": 2,
                "storage_role": "primary",
            }],
            "follow": [],
        }
        primary = "115 离线任务已完成，但 30 分钟内未在下载目录找到匹配视频"
        with patch.object(video_store, "completed", side_effect=[
                video_store.CloudTaskFailed(primary),
                video_store.CloudTaskFailed(quark_offline.AUTH_EXPIRED_ERROR)]), \
             patch.object(video_store, "submit", return_value={
                "cloud_destination": {"mount_id": "m2", "cid": "2", "type": "quark",
                                      "task_cid": "q1"},
                "cloud_hash": HASH}) as submit:
            first = engine.run(cfg, log=lambda *a: None)
        self.assertEqual(first["failed"], 0)
        self.assertEqual(len(cfg["tasks"]), 1)
        task = cfg["tasks"][0]
        self.assertTrue(task["using_fallback"])
        self.assertIn(primary, task["primary_error"])
        self.assertEqual(submit.call_args.args[1], cfg["video_fallback_target"])
        with patch.object(video_store, "completed",
                          side_effect=video_store.CloudTaskFailed(
                              quark_offline.AUTH_EXPIRED_ERROR)):
            second = engine.run(cfg, log=lambda *a: None)
        self.assertEqual(second["failed"], 1)
        self.assertEqual(cfg["tasks"], [])
        entry = cfg["history"][0]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("夸克网页登录已过期", entry["error"])
        self.assertIn(primary, entry["error"])


if __name__ == "__main__":
    unittest.main()
