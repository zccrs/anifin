import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_manager as DM
import engine
import lazy_drive
import library
import video_manager
import video_store


class DownloadManagerLayeringTest(unittest.TestCase):
    def test_history_queued_does_not_block_new_download(self):
        url = "magnet:?xt=urn:btih:" + "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {
                "meta_dir": str(Path(tmp) / "meta"),
                "tasks": [],
                "history": [{
                    "work": "w", "season": 1, "ep": 1, "status": "queued",
                    "hash": "a" * 40, "source_url": url, "title": "Demo",
                }],
                "storage": {"115": {"cookies": "test-cookie"}},
            }
            with patch.object(video_store, "target_error", return_value=""), \
                 patch.object(library, "scan", return_value=[]), \
                 patch.object(DM.VL, "ensure_work_dir"), \
                 patch.object(engine, "offline_add_url", return_value=True):
                r = DM.add_video_download(cfg, {"title": "Demo", "url": url, "library": "电影", "year": "2024"})
            self.assertTrue(r["ok"], r)
            self.assertFalse(r.get("duplicate"))
            self.assertEqual(len(cfg["tasks"]), 1)
            self.assertEqual(cfg["tasks"][0]["hash"], "a" * 40)

    def test_missing_video_with_stale_real_strm_and_history_falls_back(self):
        wid = "abcdef123456"
        rel = "动漫/2026年-春季番/Test (2026)"
        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "meta"
            season = meta / rel / "Season 01"
            season.mkdir(parents=True)
            strm = season / "Test - S01E01.strm"
            strm.write_text("http://example.test/v/115/m1~missing/Test.mkv", encoding="utf-8")
            work = {"id": wid, "title": "Test", "path": rel, "library": "动漫", "year": "2026",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
            cfg = {"meta_dir": str(meta), "tasks": [],
                   "history": [{"work": wid, "season": 1, "ep": 1, "status": "queued",
                                "title": "Test", "hash": "a" * 40}],
                   "video_target": {"mount_id": "m1", "type": "115", "cid": "1"}}
            src = [{"title": "Test S01E01", "magnet": "magnet:?xt=urn:btih:" + "a" * 40}]
            with patch.object(library, "catalog_entry", return_value=work), \
                 patch.object(DM.DS, "sources_for_work", return_value={}), \
                 patch.object(engine, "_items_from_sidecars", return_value=[{
                     "title": "Test S01E01", "magnet": src[0]["magnet"], "ep": 1,
                     "season": 1, "infohash": "a" * 40}]), \
                 patch.object(DM.video_store, "has_video", return_value=False), \
                 patch.object(video_manager.VideoManager, "has_video", return_value=False), \
                 patch.object(DM.video_store, "find_existing_video", return_value=None), \
                 patch.object(video_manager.VideoManager, "downgrade_invalid_real_strm",
                              autospec=True,
                              wraps=video_manager.VideoManager.downgrade_invalid_real_strm) as downgrade, \
                 patch("placeholder.make_url", return_value="http://example.test/v/placeholder/%s/S01E01" % wid), \
                 patch.object(engine, "add_video_download",
                              return_value={"ok": True, "task": {"work": wid, "ep": 1}}) as add, \
                 patch.object(DM.C, "load", return_value={"tasks": []}), \
                 patch.object(DM.C, "patch"):
                r = DM.enqueue_trial_episode(cfg, wid, 1, 1)
            self.assertTrue(r["ok"], r)
            self.assertFalse(r.get("already"))
            self.assertTrue(downgrade.called)
            self.assertTrue(add.called)
            self.assertTrue(placeholder_url(strm.read_text(encoding="utf-8")))

    def test_empty_directory_is_not_a_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "home"
            empty = root / "u" / "电影" / "Demo (2024)"
            empty.mkdir(parents=True)
            wd = root / "u" / "电影" / "Demo (2024)"
            self.assertTrue(wd.is_dir())
            target = {"uid": "u", "path": "/", "source": "/下载"}
            cfg = {"meta_dir": str(Path(tmp) / "meta"), "tasks": [], "follow": [],
                   "video_target": target}
            with patch.object(lazy_drive, "ROOT", root), \
                 patch.object(lazy_drive, "PRIVATE", Path(tmp) / "private"), \
                 patch.object(video_store, "target_error", return_value=""), \
                 patch.object(library, "scan", return_value=[]), \
                 patch.object(library, "invalidate"), \
                 patch.object(DM.VL, "ensure_work_dir"), \
                 patch.object(engine, "_video_targets", return_value=[("primary", target)]), \
                 patch.object(engine, "_submit_video_target",
                              return_value={"downloader_id": "d" * 32, "destination": target}) as submit:
                self.assertFalse(video_store.has_video(cfg, {"title": "Demo", "library": "电影", "year": "2024"}, 1, 1))
                r = DM.add_video_download(cfg, {
                    "title": "Demo", "url": "https://example.org/demo.mp4",
                    "library": "电影", "year": "2024", "season": 1, "episode": 1,
                })
            self.assertTrue(r["ok"], r)
            self.assertFalse(r.get("duplicate"))
            self.assertTrue(submit.called)
            self.assertEqual(len(cfg["tasks"]), 1)

    def test_engine_delegates_completion_processing_to_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = {"id": "w", "title": "Demo", "year": "2025", "tmdb": "1",
                    "library": "动漫", "path": "动漫/2025/Demo",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
            task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                    "title": "Demo S01E01", "work": "w", "season": 1, "ep": 1,
                    "rel": work["path"]}
            cfg = {"meta_dir": tmp, "tasks": [task], "follow": [], "history": []}
            with patch.object(video_store, "completed",
                              return_value=[{"fid": "1", "pc": "p", "n": "ep.mkv"}]), \
                 patch.object(video_store, "cookies", return_value="cookie"), \
                 patch.object(video_store, "ensure_115_ready", return_value=True), \
                 patch.object(video_store, "cleanup_cloud_temp"), \
                 patch.object(library, "get", return_value=work), \
                 patch("cloud_layout.normalize_cloud",
                       return_value=[{"fid": "1", "pc": "p", "n": "S01E01.mkv",
                                      "season": 1, "ep": 1}]), \
                 patch.object(video_manager.VideoManager, "write_strm", return_value="/tmp/demo.strm") as write, \
                 patch.object(DM, "notify_done") as notify_done, \
                 patch.object(DM, "record_history", wraps=DM.record_history) as record:
                result = engine.run(cfg, log=lambda *a: None)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["done"], 1)
            write.assert_called_once()
            notify_done.assert_called_once()
            record.assert_called()
            self.assertEqual(cfg["history"][-1]["status"], "done")
            self.assertEqual(cfg["tasks"], [])


def placeholder_url(text):
    return "/v/placeholder/" in str(text or "")


if __name__ == "__main__":
    unittest.main()
