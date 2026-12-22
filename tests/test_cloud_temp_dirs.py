import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import video_store


class CloudTempDirTests(unittest.TestCase):
    def test_115_offline_uses_dedicated_temp_root(self):
        cfg = {"storage": {"115": {"cookies": "cookie"}}}
        dest = {"mount_id": "m", "cid": "100", "type": "115"}
        client = Mock()
        client.fs_dir_getid2.return_value = {"data": {"file_id": "900"}}
        client.fs_mkdir.return_value = {"state": True, "cid": "901"}
        client.clouddownload_task_add_url.return_value = {"state": True, "info_hash": "abc"}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client):
            out = video_store._submit_115(cfg, dest, "magnet:?xt=urn:btih:abc")
        client.fs_dir_getid2.assert_called_once_with(
            {"path": video_store.TEMP_ROOT_NAME, "parent_id": "100", "is_create": 1})
        self.assertEqual(client.fs_mkdir.call_args.kwargs["pid"], "900")
        saved = out["cloud_destination"]
        self.assertEqual(saved["cid"], "100")
        self.assertEqual(saved["task_cid"], "901")
        self.assertEqual(saved["temp_root_cid"], "900")

    def test_quark_offline_uses_dedicated_temp_root(self):
        cfg = {"storage": {"quark": {"cookies": "cookie"}}}
        dest = {"mount_id": "m", "cid": "200", "type": "quark"}
        with patch.object(video_store, "quark_cookie", return_value="cookie"), \
             patch.object(video_store.quark_offline, "ensure_dir", return_value="910") as ensure, \
             patch.object(video_store.quark_offline, "mkdir", return_value="920") as mkdir, \
             patch.object(video_store.quark_offline, "parse_url", return_value={
                 "token": "tok", "title": "t", "files": [{"file_no": 1}]}), \
             patch.object(video_store.quark_offline, "selected_file_nos", return_value=[1]), \
             patch.object(video_store.quark_offline, "submit", return_value={
                 "task_id": "tid", "dir_fid": "930", "fid": "940"}) as submit:
            out = video_store._submit_quark(cfg, dest, "https://example.com/a.mp4")
        ensure.assert_called_once_with("cookie", "200", video_store.TEMP_ROOT_NAME)
        mkdir.assert_called_once()
        self.assertEqual(mkdir.call_args.args[1], "910")
        self.assertTrue(mkdir.call_args.args[2].startswith("Anifin-"))
        self.assertEqual(submit.call_args.args[2], "920")
        saved = out["cloud_destination"]
        self.assertEqual(saved["cid"], "200")
        self.assertEqual(saved["task_pdir_fid"], "920")
        self.assertEqual(saved["temp_root_fid"], "910")

    def test_cleanup_deletes_only_empty_115_temp_dir(self):
        task = {"cloud_destination": {"mount_id": "m", "cid": "100",
                                       "task_cid": "901", "type": "115"}}
        client = Mock()
        client.fs_file.return_value = {"data": {"fc": 0}}
        client.fs_delete.return_value = {"state": True}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "_list_115_files", return_value=[]):
            self.assertTrue(video_store.cleanup_cloud_temp({}, task))
        client.fs_delete.assert_called_once_with("901")

        client.reset_mock()
        client.fs_file.return_value = {"data": {"fc": 1}}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "_list_115_files", return_value=[]):
            self.assertFalse(video_store.cleanup_cloud_temp({}, task))
        client.fs_delete.assert_not_called()

    def test_cleanup_deletes_quark_task_folder(self):
        import quark_offline
        task = {"cloud_destination": {"mount_id": "mq", "type": "quark",
                                       "task_pdir_fid": "task-1", "cid": "root"}}
        with patch.object(video_store, "quark_cookie", return_value="cookie"), \
             patch.object(quark_offline, "delete_items", return_value=True) as delete:
            self.assertTrue(video_store.cleanup_cloud_temp({}, task))
        delete.assert_called_once_with("cookie", ["task-1"])

        with patch.object(quark_offline, "_api_call",
                          return_value=({"status": 200, "code": 0}, {})) as api:
            self.assertTrue(quark_offline.delete_items("cookie", ["task-1"]))
        self.assertEqual(api.call_args.kwargs["body"],
                         {"filelist": ["task-1"], "action_type": 1})


if __name__ == "__main__":
    unittest.main()
