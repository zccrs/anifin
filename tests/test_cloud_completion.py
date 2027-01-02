import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
import video_store as V
import engine

class CloudCompletionTest(unittest.TestCase):
    def test_pagination_and_failed_status(self):
        c=Mock()
        c.clouddownload_task_list.side_effect=[
            {"tasks":[{"status":0}]*100},
            {"tasks":[{"status":-1,"wp_path_id":"123"}]}]
        with patch.object(V,"cookies",return_value="test"), patch.object(V.v115,"client",return_value=c):
            with self.assertRaises(V.CloudTaskFailed):
                V.completed({},{"cloud_destination":{"mount_id":"m","task_cid":"123"}})
        self.assertEqual(c.clouddownload_task_list.call_args.args[0]["page"],2)

    def test_rejected_submission_cleans_own_folder(self):
        c=Mock()
        c.fs_dir_getid2.return_value={"data":{"file_id":"900"}}
        c.fs_mkdir.return_value={"state":True,"cid":"123"}
        c.clouddownload_task_add_url.return_value={"state":False}
        with patch.object(V,"cookies",return_value="test"), patch.object(V.v115,"client",return_value=c):
            with self.assertRaises(ValueError):V.submit({},{"mount_id":"m","cid":"0"},"https://example.org/a")
        c.fs_delete.assert_called_once_with("123")

    def test_failed_task_is_recorded_and_removed(self):
        cfg={"tasks":[{"cloud_destination":{"mount_id":"m"},"title":"test"}],"follow":[]}
        with patch.object(V,"completed",side_effect=V.CloudTaskFailed("failed")):
            result=engine.run(cfg,log=lambda *a:None)
        self.assertEqual(result["failed"],1)
        self.assertEqual(cfg["tasks"],[])
        self.assertEqual(cfg["history"][0]["status"],"failed")

    def test_completed_status_with_zero_percent_is_not_shown_as_zero(self):
        c = Mock()
        c.clouddownload_task_list.return_value = {"tasks": [
            {"wp_path_id": "123", "status": 2, "percentDone": 0}]}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": "123"},
                "progress": 0}
        with patch.object(V, "cookies", return_value="test"), \
             patch.object(V.v115, "client", return_value=c), \
             patch.object(V, "_list_115_files", return_value=[]):
            self.assertIsNone(V.completed({}, task))
        self.assertEqual(task["progress"], 99)
        self.assertNotIn("下载 0%", task["progress_text"])

    def test_failed_status_and_negative_status_text_are_not_completed(self):
        cases = (
            ({"wp_path_id": "123", "status": -1, "status_text": "无法完成",
              "percentDone": 100}, True),
            ({"wp_path_id": "123", "status": 1, "status_text": "无法完成",
              "percentDone": 0}, False),
        )
        for row, raises in cases:
            with self.subTest(row=row):
                c = Mock()
                c.clouddownload_task_list.return_value = {"tasks": [row]}
                task = {"cloud_destination": {"mount_id": "m", "task_cid": "123"},
                        "progress": 0}
                with patch.object(V, "cookies", return_value="test"), \
                     patch.object(V.v115, "client", return_value=c), \
                     patch.object(V, "_list_115_files", return_value=[]):
                    if raises:
                        with self.assertRaises(V.CloudTaskFailed):
                            V.completed({}, task)
                    else:
                        self.assertIsNone(V.completed({}, task))
                self.assertNotEqual(task.get("progress"), 100)
                self.assertNotIn("100%", task.get("progress_text") or "")
                self.assertNotIn("等待定位视频", task.get("progress_text") or "")

    def test_negative_status_text_with_percent_100_is_not_completed(self):
        for text in ("无法完成", "失败", "未完成"):
            with self.subTest(status_text=text):
                c = Mock()
                c.clouddownload_task_list.return_value = {"tasks": [
                    {"wp_path_id": "123", "status": 1, "percentDone": 100,
                     "status_text": text}]}
                task = {"cloud_destination": {"mount_id": "m",
                                              "task_cid": "123"},
                        "progress": 40}
                with patch.object(V, "cookies", return_value="test"), \
                     patch.object(V.v115, "client", return_value=c), \
                     patch.object(V, "_list_115_files", return_value=[]):
                    self.assertIsNone(V.completed({}, task))
                self.assertEqual(task["progress"], 40)
                self.assertEqual(task["progress_text"], "115 离线下载 40%")
                self.assertNotIn("100%", task["progress_text"])
                self.assertNotIn("等待定位视频", task["progress_text"])

    def test_downloading_status_with_zero_percent_is_not_completed(self):
        c = Mock()
        c.clouddownload_task_list.return_value = {"tasks": [
            {"wp_path_id": "123", "status": 1, "percentDone": 0}]}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": "123"},
                "progress": 0}
        with patch.object(V, "cookies", return_value="test"), \
             patch.object(V.v115, "client", return_value=c), \
             patch.object(V, "_list_115_files", return_value=[]):
            self.assertIsNone(V.completed({}, task))
        self.assertEqual(task["progress"], 0)
        self.assertEqual(task["progress_text"], "115 离线下载 0%")

    def test_completed_updates_progress_before_finish(self):
        c = Mock()
        c.clouddownload_task_list.return_value = {"tasks": [
            {"wp_path_id": "123", "status": 1, "percentDone": 46}]}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": "123"}, "progress": 0}
        with patch.object(V, "cookies", return_value="test"), patch.object(V.v115, "client", return_value=c):
            self.assertIsNone(V.completed({}, task))
        self.assertEqual(task["progress"], 46)
        self.assertIn("46%", task["progress_text"])
