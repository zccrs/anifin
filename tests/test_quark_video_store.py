import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import video_store


class QuarkTargetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {
            "meta_dir": self.tmp.name,
            "public_base": "http://test",
            "mounts": [
                {"id": "m115", "type": "115", "name": "115网盘", "cookies": "c=1"},
                {"id": "mq", "type": "quark", "name": "夸克", "root": "0", "cookies": "web=1"},
            ],
            "storage": {"quark": {"cookies": "global=1"}},
        }

    def test_target_accepts_quark_mount(self):
        with patch.object(video_store.mounts, "list_children",
                          return_value=[{"name": "电影", "id": "cid-movie"}]):
            dest = video_store.target(self.cfg, {"X-HC-User-Role": "ADMIN"}, "/夸克/电影")
        self.assertEqual(dest, {"mode": "mount", "type": "quark", "mount_id": "mq",
                                "cid": "cid-movie", "virtual": "/夸克/电影"})

    def test_submit_dispatches_to_quark_protocol(self):
        dest = {"mode": "mount", "type": "quark", "mount_id": "mq", "cid": "cid-movie"}
        parsed = {"token": "parse-token", "title": "Example",
                  "files": [{"file_no": 0, "file_name": "ep1.mkv"},
                            {"file_no": "1", "file_name": "ep2.mkv"}]}
        with patch.object(video_store.quark_offline, "parse_url", return_value=parsed) as parse, \
             patch.object(video_store.quark_offline, "ensure_dir", return_value="tmp-root") as ensure, \
             patch.object(video_store.quark_offline, "mkdir", return_value="tmp-task") as mkdir, \
             patch.object(video_store.quark_offline, "submit",
                          return_value={"task_id": "t1", "dir_fid": "d1", "fid": "f1"}) as submit:
            result = video_store.submit(self.cfg, dest, "magnet:?xt=urn:btih:abc")
        ensure.assert_called_once_with("web=1", "cid-movie", video_store.TEMP_ROOT_NAME)
        self.assertEqual(mkdir.call_args.args[1], "tmp-root")
        parse.assert_called_once_with("web=1", "magnet:?xt=urn:btih:abc", title="")
        submit.assert_called_once_with("web=1", "parse-token", "tmp-task",
                                       title="Example", selected_files=[0, 1])
        saved = result["cloud_destination"]
        self.assertEqual(saved["type"], "quark")
        self.assertEqual(saved["task_id"], "t1")
        self.assertEqual(saved["submit_dir_fid"], "d1")
        self.assertEqual(saved["submit_fid"], "f1")
        self.assertEqual(saved["cid"], "cid-movie")
        self.assertEqual(saved["task_pdir_fid"], "tmp-task")
        self.assertEqual(saved["temp_root_fid"], "tmp-root")
        self.assertEqual(result["progress_text"], "已提交夸克离线下载")

    def test_completed_updates_progress_and_hands_videos_to_engine(self):
        dest = {"type": "quark", "mount_id": "mq", "task_id": "t1", "cid": "dest"}
        task = {"cloud_destination": dest, "title": "Demo"}
        with patch.object(video_store.quark_offline, "task_status",
                          return_value={"status": 1, "progress": 456}):
            self.assertIsNone(video_store.completed(self.cfg, task))
        self.assertEqual(task["progress"], 45)
        self.assertIn("45%", task["progress_text"])

        with patch.object(video_store.quark_offline, "task_status",
                          return_value={"status": 0, "progress": 0}):
            self.assertIsNone(video_store.completed(self.cfg, task))
        self.assertEqual(task["progress_text"], "夸克离线排队中")

        data = {"status": 2, "progress": 1000,
                "offdl_result": {"list": [{"fid": "f1", "file_name": "ep1.mkv"}]}}
        with patch.object(video_store.quark_offline, "task_status", return_value=data), \
             patch.object(video_store.quark_offline, "staged_videos",
                          return_value=[{"fid": "f1", "name": "ep1.mkv",
                                         "size": 10, "path": "R/ep1.mkv"}]) as staged:
            items = video_store.completed(self.cfg, task)
        staged.assert_called_once_with("web=1", dest, data)
        self.assertEqual(items, [{"fid": "f1", "n": "ep1.mkv", "s": 10, "path": "R/ep1.mkv"}])
        self.assertEqual((task["progress"], task["progress_text"]),
                         (99, "夸克离线已完成，等待视频可播放"))

        with patch.object(video_store.quark_offline, "task_status",
                          return_value={"status": 3, "progress": 800}):
            with self.assertRaises(video_store.CloudTaskFailed):
                video_store.completed(self.cfg, task)
        self.assertEqual(task["progress_text"], "夸克离线任务失败")

    def test_has_video_for_quark_target(self):
        work = {"title": "番", "library": "动漫", "year": "2025"}
        target = {"type": "quark", "mount_id": "mq", "cid": "root"}
        self.cfg["video_target"] = target
        tree = {
            "root": [{"fid": "c1", "name": "动漫", "is_dir": True, "size": 0}],
            "c1": [{"fid": "c2", "name": "番 (2025)", "is_dir": True, "size": 0}],
            "c2": [{"fid": "c3", "name": "Season 01", "is_dir": True, "size": 0}],
            "c3": [{"fid": "f2", "name": "番 - S01E02.mkv", "is_dir": False, "size": 9}],
        }
        def fake_list(cookie, fid, page_size=100):
            return {"files": tree.get(str(fid), []), "total": len(tree.get(str(fid), []))}
        with patch.object(video_store.quark_offline, "list_dir", side_effect=fake_list):
            self.assertTrue(video_store.has_video(self.cfg, work, 1, 2))
            self.assertFalse(video_store.has_video(self.cfg, work, 1, 1))

    def test_engine_writes_quark_strm(self):
        work = {"id": "w", "title": "Demo", "path": "动漫/2025年-春季番/Demo",
                "library": "动漫", "seasons": [{"season": 1}]}
        self.cfg["tasks"] = [{
            "cloud_destination": {"type": "quark", "mount_id": "mq", "task_id": "t1", "cid": "d"},
            "title": "Demo", "work": "w", "season": 1, "ep": 1,
        }]
        self.cfg["follow"] = []
        with patch.object(video_store, "completed", return_value=[{"fid": "f1", "n": "ep1.mkv"}]), \
             patch.object(video_store, "ensure_quark_ready", return_value=False), \
             patch.object(engine.library, "get", return_value=work), \
             patch.object(engine, "_write_strm") as write:
            result = engine.run(self.cfg, log=lambda *a: None)
        self.assertEqual(result["done"], 0)
        self.assertEqual(len(self.cfg["tasks"]), 1)
        write.assert_not_called()
        with patch.object(video_store, "completed", return_value=[{"fid": "f1", "n": "ep1.mkv"}]), \
             patch.object(video_store, "ensure_quark_ready", return_value=True), \
             patch("cloud_layout.normalize_cloud", return_value=[
                 {"fid": "f1", "n": "S01E01.mkv", "season": 1, "ep": 1}]), \
             patch.object(engine.library, "get", return_value=work), \
             patch.object(engine, "_write_strm", return_value="/tmp/x.strm") as write, \
             patch("notify.push"):
            result = engine.run(self.cfg, log=lambda *a: None)
        self.assertEqual(result["done"], 1)
        self.assertEqual(write.call_args.args[3], "mq~f1")
        self.assertEqual(write.call_args.args[4], "S01E01.mkv")
        self.assertEqual(write.call_args.args[5], "quark")

    def test_config_masks_quark_cookies(self):
        import main as A
        masked = A.mask({"storage": {"quark": {"cookies": "secret-cookie"}}})
        qk = masked["storage"]["quark"]
        self.assertEqual(qk["cookies"], "***已配置***")
        self.assertTrue(qk.get("has_cookies"))
        self.assertNotIn("secret-cookie", str(masked))


if __name__ == "__main__":
    unittest.main()
