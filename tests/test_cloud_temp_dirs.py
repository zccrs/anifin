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


    def test_115_submit_cleans_dir_when_add_task_raises(self):
        cfg = {"storage": {"115": {"cookies": "cookie"}}}
        dest = {"mount_id": "m", "cid": "100", "type": "115"}
        calls = []
        def fake_call(cookie, client, method, *args, **kwargs):
            calls.append((method, args))
            if method == "fs_dir_getid2":
                return {"data": {"file_id": "900"}}
            if method == "fs_mkdir":
                return {"state": True, "cid": "777"}
            if method == "clouddownload_task_add_url":
                raise RuntimeError("boom")
            return {"state": True}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=Mock()), \
             patch.object(video_store.v115, "call", side_effect=fake_call):
            with self.assertRaises(RuntimeError):
                video_store._submit_115(cfg, dest, "magnet:?xt=urn:btih:abc")
        self.assertIn(("fs_delete", ("777",)), calls)

    def test_115_resubmit_cleans_old_failed_task_dir(self):
        cfg = {"storage": {"115": {"cookies": "cookie"}}}
        dest = {"mount_id": "m", "cid": "100", "type": "115"}
        created = []
        deleted = []
        def fake_call(cookie, client, method, *args, **kwargs):
            if method == "fs_dir_getid2":
                return {"data": {"file_id": "900"}}
            if method == "fs_mkdir":
                cid = "111" if not created else "222"
                created.append(cid)
                return {"state": True, "cid": cid}
            if method == "clouddownload_task_add_url":
                if len(created) == 1:
                    return {"state": False, "errcode": 10008, "error_msg": "任务已存在"}
                return {"state": True, "info_hash": "a" * 40}
            if method == "clouddownload_task_list":
                return {"tasks": [{"wp_path_id": "333", "status": "-1",
                                   "info_hash": "a" * 40}]}
            if method == "fs_delete":
                deleted.append(args[0])
                return {"state": True}
            if method == "clouddownload_task_del":
                return {"state": True}
            return {"state": True}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=Mock()), \
             patch.object(video_store.v115, "call", side_effect=fake_call):
            out = video_store._submit_115(cfg, dest, "magnet:?xt=urn:btih:" + "a" * 40)
        self.assertEqual(out["cloud_destination"]["task_cid"], "222")
        self.assertIn("111", deleted)
        self.assertIn("333", deleted)

    def test_quark_submit_failure_cleans_task_dir(self):
        cfg = {"storage": {"quark": {"cookies": "cookie"}}}
        dest = {"mount_id": "mq", "cid": "200", "type": "quark"}
        cases = [
            ("parse_raises", patch.object(video_store.quark_offline, "parse_url",
                                          side_effect=RuntimeError("parse fail")), RuntimeError),
            ("no_files", patch.object(video_store.quark_offline, "parse_url",
                                      return_value={"token": "tok", "files": []}), ValueError),
            ("no_task", patch.object(video_store.quark_offline, "parse_url",
                                     return_value={"token": "tok", "files": [{"file_no": 1}]}),
             ValueError),
        ]
        for name, parse_patch, exc in cases:
            with self.subTest(name):
                with patch.object(video_store, "quark_cookie", return_value="cookie"), \
                     patch.object(video_store.quark_offline, "ensure_dir", return_value="910"), \
                     patch.object(video_store.quark_offline, "mkdir", return_value="920"), \
                     parse_patch, \
                     patch.object(video_store.quark_offline, "selected_file_nos",
                                  return_value=[1]), \
                     patch.object(video_store.quark_offline, "submit",
                                  return_value={"task_id": ""}), \
                     patch.object(video_store.quark_offline, "delete_items",
                                  return_value=True) as delete:
                    with self.assertRaises(exc):
                        video_store._submit_quark(cfg, dest, "https://example.com/a.mp4")
                delete.assert_called_once_with("cookie", ["920"])

    def test_cleanup_force_deletes_nonempty_115_dir_and_guards_roots(self):
        task = {"cloud_destination": {"mount_id": "m", "cid": "100", "type": "115",
                                       "task_cid": "901", "temp_root_cid": "900"}}
        client = Mock()
        client.fs_delete.return_value = {"state": True}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "_list_115_files") as list_files:
            self.assertTrue(video_store.cleanup_cloud_temp({}, task, force=True))
        list_files.assert_not_called()
        client.fs_file.assert_not_called()
        client.fs_delete.assert_called_once_with("901")

        for protected in ("100", "900"):
            guarded = {"cloud_destination": dict(task["cloud_destination"],
                                                 task_cid=protected)}
            client.reset_mock()
            with patch.object(video_store, "cookies", return_value="cookie"), \
                 patch.object(video_store.v115, "client", return_value=client):
                self.assertFalse(video_store.cleanup_cloud_temp({}, guarded, force=True))
            client.fs_delete.assert_not_called()

    def test_cleanup_quark_deletes_parse_and_task_dirs_once(self):
        import quark_offline
        task = {"cloud_destination": {"mount_id": "mq", "type": "quark",
                                       "cid": "root", "temp_root_fid": "tr",
                                       "parse_fid": "task-1", "task_pdir_fid": "task-1"}}
        with patch.object(video_store, "quark_cookie", return_value="cookie"), \
             patch.object(quark_offline, "delete_items", return_value=True) as delete:
            self.assertTrue(video_store.cleanup_cloud_temp({}, task, force=True))
        delete.assert_called_once_with("cookie", ["task-1"])

    def test_sweep_cloud_temp_115_only_unreferenced_old_anifin_dirs(self):
        now = 1800000000
        cfg = {
            "video_target": {"mount_id": "m", "type": "115", "cid": "root"},
            "tasks": [{"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root",
                                             "task_cid": "1001", "temp_root_cid": "900"}}],
            "history": [{"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root",
                                               "task_cid": "1002", "temp_root_cid": "900"}}],
        }
        entries = [
            {"cid": "1001", "n": "Anifin-protected", "t": str(now - 100000)},
            {"cid": "1002", "n": "Anifin-old", "t": str(now - 100000)},
            {"cid": "1003", "n": "Anifin-new", "t": str(now - 10)},
            {"cid": "1004", "n": "Anifin-inflight", "t": str(now - 100000)},
            {"cid": "1005", "n": "备份-保留", "t": str(now - 100000)},
            {"cid": "1006", "n": "Anifin-no-time"},
        ]
        deleted = []
        def fake_call(cookie, client, method, *args, **kwargs):
            if method == "fs_delete":
                deleted.append(args[0])
                return {"state": True}
            return {}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=Mock()), \
             patch.object(video_store.v115, "list_dir", return_value=entries), \
             patch.object(video_store.v115, "call", side_effect=fake_call), \
             patch.object(video_store, "offline_rows",
                          return_value=[{"wp_path_id": "1004", "status": "1"}]):
            stats = video_store.sweep_cloud_temp(cfg, now=now, min_age=3600)
        self.assertEqual(stats["115"], 1)
        self.assertEqual(deleted, ["1002"])

    def test_sweep_cloud_temp_quark_only_unreferenced_old_anifin_dirs(self):
        now = 1800000000
        cfg = {
            "video_target": {"mount_id": "mq", "type": "quark", "cid": "qroot"},
            "tasks": [{"cloud_destination": {"type": "quark", "mount_id": "mq",
                                             "cid": "qroot", "task_pdir_fid": "p1",
                                             "temp_root_fid": "qtr"}}],
            "history": [{"cloud_destination": {"type": "quark", "mount_id": "mq",
                                               "cid": "qroot", "task_pdir_fid": "p2",
                                               "temp_root_fid": "qtr"}}],
        }
        files = [
            {"fid": "p1", "name": "Anifin-protected", "is_dir": True,
             "raw": {"l_updated_at": (now - 100000) * 1000}},
            {"fid": "p2", "name": "Anifin-old", "is_dir": True,
             "raw": {"l_updated_at": (now - 100000) * 1000}},
            {"fid": "p3", "name": "Anifin-new", "is_dir": True,
             "raw": {"l_updated_at": (now - 10) * 1000}},
            {"fid": "p4", "name": "备份-保留", "is_dir": True,
             "raw": {"l_updated_at": (now - 100000) * 1000}},
            {"fid": "p5", "name": "Anifin-no-time", "is_dir": True, "raw": {}},
        ]
        with patch.object(video_store, "quark_cookie", return_value="cookie"), \
             patch.object(video_store.quark_offline, "list_dir",
                          return_value={"files": files}), \
             patch.object(video_store.quark_offline, "delete_items",
                          return_value=True) as delete:
            stats = video_store.sweep_cloud_temp(cfg, now=now, min_age=3600)
        self.assertEqual(stats["quark"], 1)
        delete.assert_called_once_with("cookie", ["p2"])


if __name__ == "__main__":
    unittest.main()
