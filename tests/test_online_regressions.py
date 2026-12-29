"""2.1.9 线上回归：幽灵集映射与清理、追番收藏同步、B站试看、规范文件名。"""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import download_history
import download_manager as DM
import engine
import follow_ops
import lazy_drive
import library
import jelly
import main as A
import video_manager
import videolayout as VL


class GhostEpisodeRegressionTests(unittest.TestCase):
    def test_merge_episodes_drops_non_contiguous_ghost_but_keeps_next_episode(self):
        catalog = [{"season": 2, "episodes": [{"ep": i} for i in range(1, 14)] + [{"ep": 27}]}]
        local = [{"season": 2, "episodes": [
            {"ep": 13, "file": "冰之城墙 第二季 - S02E13.strm"},
            {"ep": 27, "file": "冰之城墙 - S02E27.strm"},
        ]}]
        merged = library._merge_episodes(local, catalog)
        self.assertEqual([e["ep"] for e in merged[0]["episodes"]], list(range(1, 14)))
        self.assertEqual(merged[0]["episodes"][12]["file"], "冰之城墙 第二季 - S02E13.strm")

        local_next = [{"season": 2, "episodes": [{"ep": 14, "file": "next.strm"}]}]
        merged2 = library._merge_episodes(local_next, catalog)
        self.assertEqual([e["ep"] for e in merged2[0]["episodes"]], list(range(1, 15)))

    def test_normalize_season_items_maps_series_absolute_release_numbers(self):
        work = {
            "id": "222222222222", "title": "冰之城墙 第二季", "library": "动漫",
            "series_id": "sid", "season_number": 2,
            "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 14)]}],
        }
        items = [
            {"title": "SweetSub - 27", "ep": 27, "season": 2},
            {"title": "SweetSub - 26", "ep": 26, "season": 2},
            {"title": "SweetSub - 28", "ep": 28, "season": 2},
            {"title": "SweetSub - 13", "ep": 13, "season": 2},
        ]
        with patch.object(library, "series_prior_episode_count", return_value=14):
            out = engine._normalize_season_items(items, work, 2)
        self.assertEqual([x["ep"] for x in out], [13, 12, 13])

    def test_ghost_history_cleanup_removes_failed_out_of_range_records(self):
        work = {
            "id": "1741d55b5a9f", "title": "冰之城墙 第二季", "library": "动漫",
            "series_id": "sid", "season_number": 2,
            "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 14)]}],
        }
        idx = download_history.WorkIndex([work])
        cfg = {"history": [
            {"work": work["id"], "season": 2, "ep": 13, "status": "done"},
            {"work": work["id"], "season": 2, "ep": 27, "status": "failed", "error": "未找到片源"},
            {"work": work["id"], "season": 2, "ep": 14, "status": "searching"},
        ]}
        with patch.object(A.C, "patch") as patch_cfg:
            removed = A._cleanup_ghost_history(cfg, idx)
        self.assertEqual(removed, 2)
        saved = patch_cfg.call_args.args[0]["history"]
        self.assertEqual([(h["ep"], h["status"]) for h in saved], [(13, "done")])


class FollowFavoriteSyncRegressionTests(unittest.TestCase):
    work = {
        "id": "1741d55b5a9f", "title": "冰之城墙 第二季",
        "path": "动漫/2026年-秋季番/冰之城墙 第二季 (2026)",
        "seasons": [{"season": 2, "episodes": [{"ep": 1}]}],
    }

    def test_favorite_on_jellyfin_reports_failure_when_user_item_missing(self):
        cfg = {"meta_dir": "/tmp/meta", "jellyfin": {"url": "http://127.0.0.1:8096",
                                                     "api_key": "k"}}
        with patch.object(follow_ops.C, "load", return_value=cfg), \
             patch.object(follow_ops.library, "get", return_value=self.work), \
             patch.object(follow_ops, "_jf_target_users",
                          return_value=[{"Id": "u1", "Name": "kt"}]), \
             patch.object(follow_ops, "_find_jf_pair", return_value=(None, None)), \
             patch.object(follow_ops.time, "sleep"), \
             patch.object(follow_ops, "_notify_jf_path") as refresh:
            res = follow_ops.favorite_on_jellyfin(self.work["id"], attempts=3)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed"], [{"id": "u1", "user": "kt"}])
        refresh.assert_called_once()

    def test_favorite_on_jellyfin_cleans_duplicate_favorites(self):
        cfg = {"meta_dir": "/tmp/meta", "jellyfin": {"url": "http://127.0.0.1:8096",
                                                     "api_key": "k"}}
        with patch.object(follow_ops.C, "load", return_value=cfg), \
             patch.object(follow_ops.library, "get", return_value=self.work), \
             patch.object(follow_ops, "_jf_target_users",
                          return_value=[{"Id": "u1", "Name": "kt"}]), \
             patch.object(follow_ops, "_find_jf_pair",
                          return_value=({"Id": "keep"}, None)), \
             patch.object(follow_ops.jelly, "favorite", return_value=True), \
             patch.object(follow_ops, "_cleanup_duplicate_favorites",
                          return_value=[{"item": "qdup"}]) as cleanup:
            res = follow_ops.favorite_on_jellyfin(self.work["id"], attempts=1)
        self.assertTrue(res["ok"])
        self.assertEqual(res["favorited"][0]["item"], "keep")
        self.assertEqual(res["favorited"][0]["unfavorite_duplicates"], 1)
        self.assertEqual(cleanup.call_args.args[5], "keep")

    def test_sync_all_follows_refreshes_and_favorites_each_follow(self):
        cfg = {"follow": [{"id": "w1"}, {"id": "w2"}],
               "jellyfin": {"url": "http://127.0.0.1:8096", "api_key": "k"}}
        with patch.object(follow_ops.C, "load", return_value=cfg), \
             patch.object(follow_ops, "refresh_user_library"), \
             patch.object(follow_ops, "_notify_follow_work", return_value=True) as notify_work, \
             patch.object(follow_ops, "favorite_on_jellyfin", return_value={"ok": True}) as fav:
            res = follow_ops.sync_all_follows_to_jellyfin()
        self.assertTrue(res["ok"])
        self.assertEqual(res["synced"], ["w1", "w2"])
        self.assertEqual([c.args[0] for c in notify_work.call_args_list], ["w1", "w2"])
        self.assertEqual([c.args[0] for c in fav.call_args_list], ["w1", "w2"])

    def test_sync_follow_refreshes_jf_and_queues_retry_on_failure(self):
        cfg = {"meta_dir": "/tmp/meta",
               "jellyfin": {"url": "http://127.0.0.1:8096", "api_key": "k"}}
        saved = []

        def patch_cfg(values):
            saved.append(values)
            return values

        with patch.object(follow_ops.C, "load", side_effect=lambda: dict(cfg)), \
             patch.object(follow_ops.C, "patch", side_effect=patch_cfg), \
             patch.object(follow_ops, "refresh_user_library") as refresh_lib, \
             patch.object(follow_ops, "_notify_follow_work") as notify_work, \
             patch.object(follow_ops, "favorite_on_jellyfin",
                          return_value={"ok": False, "failed": [{"id": "u1", "user": "kt"}]}), \
             patch.object(follow_ops.library, "get", return_value=self.work):
            res = follow_ops.sync_follow_to_jellyfin(self.work["id"])
        self.assertFalse(res["ok"])
        refresh_lib.assert_called_once()
        notify_work.assert_called_once_with(self.work["id"], log=None,
                                            reason="follow", flush=True)
        pending = next(v["jf_follow_pending"] for v in saved if "jf_follow_pending" in v)
        self.assertEqual(pending[0]["user"], "u1")
        self.assertEqual(pending[0]["id"], self.work["id"])

    def test_pending_retry_deduplicates_same_work_and_user(self):
        entry = {"root": "/tmp/meta", "rel": "动漫/a", "title": "a",
                 "id": "w1", "user": "u1", "original": ""}
        with patch.object(follow_ops.C, "load", return_value={"jf_follow_pending": [
                entry, dict(entry, title="duplicate")]}), \
             patch.object(follow_ops, "jf_sync_after_follow", return_value={"ok": False}) as sync, \
             patch.object(follow_ops, "_last_pending_attempt", 0):
            follow_ops.process_pending(force=True)
        sync.assert_called_once()
        self.assertFalse(sync.call_args.kwargs["allow_full_scan"])


class FollowPairPathTests(unittest.TestCase):
    def test_find_jf_pair_matches_flattened_user_library_path(self):
        user_abs = "/data/user-library/动漫/愚者之夜 (2026)"
        items = [
            {"Id": "q", "Path": "/media/anif/quarter-library/动漫/2026年-秋季番/愚者之夜 (2026)",
             "Type": "Series"},
            {"Id": "u", "Path": "/media/anif/user-library/动漫/愚者之夜 (2026)",
             "Type": "Series"},
        ]
        with patch.object(follow_ops.jelly, "find_items", return_value=items):
            user_item, _meta = follow_ops._find_jf_pair(
                "url", "key", "愚者之夜", user_abs,
                "/data/meta-view/动漫/2026年-秋季番/愚者之夜 (2026)", "uid")
        self.assertEqual(user_item["Id"], "u")


class JellyRefreshCoalescingTests(unittest.TestCase):
    def test_refresh_all_coalesces_requests_for_same_server(self):
        with patch.object(jelly, "_req", return_value=(204, None)) as req, \
             patch.dict(jelly._refresh_last, {}, clear=True), \
             patch.object(jelly.time, "monotonic", return_value=10):
            self.assertTrue(jelly.refresh_all("http://jf.test", "k")["ok"])
            result = jelly.refresh_all("http://jf.test/", "k")
        self.assertTrue(result["coalesced"])
        req.assert_called_once()


class DirectTrialRegressionTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.meta = Path(self.td.name)
        self.work = {
            "id": "5ee192601f9d", "title": "三体短篇集：平行之境", "library": "动漫",
            "year": "2026", "path": "动漫/2026年-秋季番/三体短篇集：平行之境 (2026)",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        (self.meta / self.work["path"]).mkdir(parents=True)

    def test_direct_bilibili_source_is_queued_for_trial(self):
        state = {"meta_dir": str(self.meta), "tasks": [], "follow": [],
                 "sources": {"bilibili": {"cookies": ""}}}

        def patch_cfg(values):
            state.update(values)
            return values

        direct = {"title": "三体短篇集：平行之境 第1话 一天",
                  "release_title": "三体短篇集：平行之境 第1话 一天",
                  "ep": 1, "season": 1, "source": "bilibili", "direct": True,
                  "bili_ep": {"bvid": "BVtest", "cid": 1, "ep": 1, "title": "第1话",
                              "duration_ms": 1000}, "score": 500}
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(engine, "_items_from_sidecars", return_value=[direct]), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "_bili_storage_target",
                          return_value=("primary", {"uid": "u", "path": "/videos"}, "local")), \
             patch.object(engine, "_bili_dest_path",
                          return_value=(str(self.meta / "dest.mp4"),
                                        "动漫/三体短篇集：平行之境 - S01E01.mp4")), \
             patch.object(engine, "_bili_start_job") as start_job, \
             patch.object(DM.C, "load", side_effect=lambda: dict(state)), \
             patch.object(DM.C, "patch", side_effect=patch_cfg), \
             patch("video_events.wake"):
            res = DM.enqueue_trial_episode(state, self.work["id"], 1, 1, trial=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["direct"])
        tk = res["task"]
        self.assertTrue(tk["bili"])
        self.assertTrue(tk["trial"])
        self.assertEqual(tk["bili_job"], f"bili-{self.work['id']}-1-1")
        self.assertEqual(tk["bili_ep"]["bvid"], "BVtest")
        start_job.assert_called_once()
        self.assertTrue(any(t.get("bili_job") == tk["bili_job"] for t in state["tasks"]))

    def test_direct_source_without_target_reports_actionable_error(self):
        state = {"meta_dir": str(self.meta), "tasks": [], "follow": [], "sources": {}}
        direct = {"title": "三体 第1话", "ep": 1, "season": 1, "source": "bilibili",
                  "direct": True, "bili_ep": {"bvid": "BVtest"}}
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(engine, "_items_from_sidecars", return_value=[direct]), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "_bili_storage_target", return_value=("", None, "")), \
             patch.object(DM.C, "load", side_effect=lambda: dict(state)):
            res = DM.enqueue_trial_episode(state, self.work["id"], 1, 1, trial=True)
        self.assertFalse(res["ok"])
        self.assertIn("B站源试看", res["error"])


class UserLibraryManifestConcurrencyTests(unittest.TestCase):
    def test_parallel_prepare_user_library_has_no_temp_race(self):
        import jf_libraries
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_root = root / "user-library"
            lib_root.mkdir()
            manifest = root / "overlay" / "user-mounts.json"
            errors = []
            paths = [["动漫/2026年-秋季番/作品A (2026)"],
                     ["动漫/2026年-秋季番/作品B (2026)"]]

            def worker(paths_arg):
                try:
                    jf_libraries._prepare_user_library(paths_arg)
                except Exception as exc:              # noqa: BLE001
                    errors.append(exc)

            with patch.object(jf_libraries, "USER_LIBRARY_ROOT", str(lib_root)), \
                 patch.object(jf_libraries, "USER_LIB_MANIFEST", str(manifest)):
                threads = [threading.Thread(target=worker, args=(paths[i % 2],))
                           for i in range(12)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertEqual(errors, [])
            self.assertIsInstance(json.loads(manifest.read_text(encoding="utf-8")), list)
            self.assertEqual(list(manifest.parent.glob("user-mounts.json.tmp.*")), [])


class CanonicalFilenameRegressionTests(unittest.TestCase):
    def test_local_destination_uses_canonical_title_sxxexx_name(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "u" / "videos").mkdir(parents=True)
            (root / "u" / "下载").mkdir(parents=True)
            work = {"title": "冰之城墙 第二季", "year": "2026", "library": "动漫"}
            task = {"layout": work, "season": 2, "ep": 13}
            with patch.object(lazy_drive, "ROOT", root):
                dst = lazy_drive.destination_file(
                    {"uid": "u", "path": "/videos", "source": "/下载"},
                    "[SweetSub&LoliHouse] 冰之城墙 / Koori no Jouheki - 27 [WebRip 1080p].mkv",
                    task)
            self.assertTrue(str(dst).endswith(
                "Season 02/冰之城墙 第二季 - S02E13.mkv"), str(dst))

    def test_canonical_video_name_produces_matching_strm_name(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            work = {"id": "abcdef123456", "title": "冰之城墙 第二季",
                    "library": "动漫", "path": "动漫/冰之城墙 第二季 (2026)",
                    "seasons": [{"season": 2, "episodes": [{"ep": 13}]}]}
            cfg = {"meta_dir": str(meta), "public_base": "http://example.test",
                   "follow": []}
            with patch.object(engine.VL, "ensure_work_dir"), \
                 patch.object(library, "invalidate"), \
                 patch("played_guard.clear_local_path"):
                dst = video_manager.VideoManager(cfg).write_strm(
                    work, work["title"], "m1~f1", "冰之城墙 第二季 - S02E13.mkv",
                    "115", 2, 13)
            self.assertTrue(dst.endswith("Season 02/冰之城墙 第二季 - S02E13.strm"), dst)
            self.assertIn("%E5%86%B0%E4%B9%8B%E5%9F%8E%E5%A2%99%20%E7%AC%AC%E4%BA%8C%E5%AD%A3%20-%20S02E13.mkv",
                          Path(dst).read_text(encoding="utf-8"))

    def test_cloud_completion_history_keeps_original_release_name(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            work = {"id": "w1", "title": "冰之城墙 第二季", "library": "动漫",
                    "path": "动漫/冰之城墙 第二季 (2026)"}
            task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                    "title": "release", "work": "w1", "season": 2, "ep": 13,
                    "rel": work["path"]}
            items = [{"fid": "1", "pc": "p", "n": "冰之城墙 第二季 - S02E13.mkv",
                      "source_name": "[SweetSub&LoliHouse] 冰之城墙 - 27.mkv",
                      "season": 2, "ep": 13, "s": 42}]
            records = []
            cfg = {"meta_dir": str(meta)}
            result = {"done": 0, "failed": 0}
            with patch.object(DM.video_store, "completed", return_value=[{"fid": "1"}]), \
                 patch.object(DM.video_store, "cookies", return_value="ck"), \
                 patch.object(DM.video_store, "ensure_115_ready", return_value=True), \
                 patch.object(DM.video_store, "cleanup_cloud_temp"), \
                 patch.object(library, "get", return_value=work), \
                 patch.object(video_manager.VideoManager, "normalize_cloud",
                              return_value=items), \
                 patch.object(engine, "_write_strm",
                              return_value="/tmp/s2e13.strm") as write_strm, \
                 patch.object(DM, "notify_done"):
                DM.process_cloud_tasks(cfg, [task], str(meta), result,
                                       records.append, log=lambda *a: None)
            self.assertEqual(records[-1]["name"],
                             "[SweetSub&LoliHouse] 冰之城墙 - 27.mkv")
            self.assertEqual(write_strm.call_args.args[4],
                             "冰之城墙 第二季 - S02E13.mkv")


if __name__ == "__main__":
    unittest.main()
