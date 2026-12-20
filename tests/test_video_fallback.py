import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import lazy_drive
import video_store


class VideoFallbackTest(unittest.TestCase):
    def test_submit_falls_back_when_primary_fails(self):
        cfg = {
            "video_target": {"mount_id": "m1", "cid": "1"},
            "video_fallback_target": {"uid": "u", "path": "/", "source": "/下载"},
        }
        with patch.object(video_store, "submit", side_effect=ValueError("primary down")), \
             patch.object(engine.lazy_drive, "submit", return_value={"downloader_id": "d" * 32}) as backup:
            local = engine._submit_video_target(cfg, "https://example.org/a.mkv", log=lambda *a: None)
        self.assertEqual(local["downloader_id"], "d" * 32)
        self.assertEqual(local["storage_role"], "fallback")
        backup.assert_called_once_with(cfg["video_fallback_target"], "https://example.org/a.mkv")

    def test_failed_cloud_task_retries_on_backup_target(self):
        cfg = {
            "video_target": {"mount_id": "m1", "cid": "1"},
            "video_fallback_target": {"mount_id": "m2", "cid": "2"},
            "tasks": [{
                "cloud_destination": {"mount_id": "m1", "task_cid": "123"},
                "cloud_hash": "old",
                "hash": "a" * 40,
                "title": "Demo",
                "storage_role": "primary",
                "source_url": "magnet:?xt=urn:btih:" + "a" * 40,
            }],
            "follow": [],
        }
        with patch.object(video_store, "completed", side_effect=video_store.CloudTaskFailed("failed")), \
             patch.object(video_store, "submit", return_value={
                 "cloud_destination": {"mount_id": "m2", "cid": "2", "task_cid": "456"},
                 "cloud_hash": "new"}) as submit:
            result = engine.run(cfg, log=lambda *a: None)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(len(cfg["tasks"]), 1)
        self.assertEqual(cfg["tasks"][0]["cloud_destination"]["mount_id"], "m2")
        self.assertTrue(cfg["tasks"][0]["using_fallback"])
        self.assertEqual(submit.call_args.args[1], cfg["video_fallback_target"])

    def test_has_video_checks_backup_when_primary_unreachable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = {"title": "作品", "library": "电影", "year": "2024"}
            folder = root / "u" / "电影" / "作品 (2024)"
            folder.mkdir(parents=True)
            (folder / "作品 (2024).mkv").write_bytes(b"x")
            cfg = {
                "video_target": {"uid": "u", "path": "/missing"},
                "video_fallback_target": {"uid": "u", "path": "/"},
            }
            with patch.object(lazy_drive, "ROOT", root):
                self.assertTrue(video_store.has_video(cfg, work))


if __name__ == "__main__":
    unittest.main()
