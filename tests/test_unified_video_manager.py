import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_manager as DM
import engine
import library
import video_manager
import video_store
import videolayout as VL


WORK = {
    "id": "abcdef123456", "title": "Test", "library": "动漫", "year": "2026",
    "tmdb": "1", "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
    "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
}
SERIES_DIR = "Test (2026) {tmdb-1}"


class Fake115Client:
    def __init__(self, tree):
        self.tree = tree
        self.deleted = []

    def fs_delete(self, arg):
        fid = str(arg.get("fid") if isinstance(arg, dict) else arg)
        self.deleted.append(fid)
        for entries in self.tree.values():
            for item in list(entries):
                if str(item.get("fid") or item.get("cid") or "") == fid:
                    entries.remove(item)
        return {"state": True}


def make_tree(season_one_entries):
    return {
        "root": [{"n": "动漫", "cid": "c_cat"}],
        "c_cat": [{"n": SERIES_DIR, "cid": "c_work"}],
        "c_work": [{"n": "Season 01", "cid": "c_s1"}],
        "c_s1": list(season_one_entries),
    }


class UnifiedVideoManagerEntryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = {"mount_id": "m1", "type": "115", "cid": "root",
                       "virtual": "/115网盘/视频"}

    def test_unified_entry_cleans_assets_prechecks_and_queues_download(self):
        tree = make_tree([
            {"n": "Test - S01E01.mkv", "cid": "d_empty", "fc": 0},
            {"n": "Test - S01E01 - zero.mkv", "fid": "z1", "fc": 1, "s": 0},
            {"n": "Test - S01E02.mkv", "fid": "keep2", "fc": 1, "s": 120},
        ])
        tree["d_empty"] = []
        client = Fake115Client(tree)
        cfg = {
            "meta_dir": str(self.root / "meta"), "video_target": self.target,
            "mounts": [{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}],
            "storage": {"115": {"cookies": "ck"}}, "tasks": [], "follow": [], "history": [],
        }
        url = "magnet:?xt=urn:btih:" + "a" * 40
        args = {
            "title": "Test", "url": url, "library": "动漫", "year": "2026",
            "season": 1, "episode": 1, "work_id": WORK["id"], "rel": WORK["path"],
        }
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "invalidate"), \
             patch.object(VL, "ensure_work_dir"), \
             patch.object(engine, "_video_targets", return_value=[("primary", self.target)]), \
             patch.object(engine, "_submit_video_target",
                          return_value={"downloader_id": "d" * 32,
                                        "destination": self.target}) as submit:
            vm = video_manager.VideoManager(cfg)
            # 统一资产查询：空目录与 0 字节先被清理，不算已有视频，其他集不受影响。
            exists, linked = vm.check_existing_video(WORK, 1, 1)
            self.assertFalse(exists)
            self.assertIsNone(linked)
            self.assertEqual(sorted(client.deleted), ["d_empty", "z1"])
            self.assertFalse(vm.has_video(WORK, 1, 1))
            self.assertTrue(vm.has_video(WORK, 1, 2))
            self.assertNotIn((1, 1), vm.existing_video_map(WORK))
            # 统一下载入口：预检后真正提交下载任务。
            r = vm.add_video_download(args, log=lambda *a: None)
            self.assertTrue(r["ok"], r)
            self.assertFalse(r.get("duplicate"))
            self.assertTrue(submit.called)
            self.assertEqual(r["work"], WORK["id"])
            self.assertEqual(len(cfg["tasks"]), 1)
            self.assertEqual(cfg["tasks"][0]["hash"], "a" * 40)

    def test_episode_prechecks_reuse_cloud_directory_listings(self):
        tree = make_tree([
            {"n": "Test - S01E02.mkv", "fid": "keep2", "fc": 1, "s": 120},
        ])
        client = Fake115Client(tree)
        cfg = {
            "meta_dir": str(self.root / "meta"), "video_target": self.target,
            "mounts": [{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}],
            "storage": {"115": {"cookies": "ck"}}, "tasks": [], "follow": [], "history": [],
        }
        calls = []

        def list_dir(ck, cid):
            calls.append(str(cid))
            return list(tree.get(str(cid), []))

        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir", side_effect=list_dir), \
             patch.object(video_store.v115, "client", return_value=client):
            vm = video_manager.VideoManager(cfg)
            self.assertFalse(vm.check_existing_video(WORK, 1, 1)[0])
            exists, linked = vm.check_existing_video(WORK, 1, 2)
            self.assertTrue(exists)  # 本集已有可播放文件，预检跳过下载
            self.assertEqual(linked["fid"], "keep2")
            self.assertFalse(vm.check_existing_video(WORK, 1, 3)[0])
        # 一次作品目录遍历即可服务本季所有集，而不是每集重复请求 115。
        self.assertLessEqual(len(calls), 4, calls)

    def test_engine_run_clears_cloud_list_cache_before_follow_precheck(self):
        """Regression for 3c3a900: engine.run drops cloud listing cache after task completion before follow prechecks."""
        order = []
        cfg = {
            "meta_dir": str(self.root / "meta"),
            "tasks": [],
            "follow": [{"id": WORK["id"], "name": WORK["title"], "seasons": [1]}],
            "video_target": self.target,
        }

        class SpyVM:
            def __init__(self, _cfg, log=None):
                pass

            def process_cloud_tasks(self, *args, **kwargs):
                order.append("process_cloud_tasks")
                return [], []

            def process_direct_tasks(self, *args, **kwargs):
                return []

            def process_local_tasks(self, *args, **kwargs):
                return [], []

            def process_legacy_tasks(self, *args, **kwargs):
                return []

            def clear_cloud_list_cache(self):
                order.append("clear_cloud_list_cache")

        def fake_have_by_season(_meta_dir, _wid):
            order.append("follow_precheck")
            return {}, None

        with patch.object(engine.video_manager, "VideoManager", SpyVM), \
             patch.object(engine.video_store, "target_error", return_value=""), \
             patch.object(engine, "_have_by_season", side_effect=fake_have_by_season), \
             patch.object(engine.C, "patch"):
            engine.run(cfg, log=lambda *a, **k: None, force=True, follow_check=True)

        self.assertIn("clear_cloud_list_cache", order)
        self.assertIn("follow_precheck", order)
        self.assertLess(order.index("process_cloud_tasks"), order.index("clear_cloud_list_cache"))
        self.assertLess(order.index("clear_cloud_list_cache"), order.index("follow_precheck"))

    def test_unified_trial_entry_delegates_to_orchestration_layer(self):
        cfg = {"meta_dir": str(self.root / "meta"), "tasks": [], "follow": []}
        vm = video_manager.VideoManager(cfg)
        logger = lambda *a, **k: None
        with patch.object(DM, "enqueue_trial_episode", return_value={"ok": True}) as enq:
            r = vm.enqueue_trial_episode(WORK["id"], season=1, episode=2,
                                         log=logger, trial=False)
        self.assertTrue(r["ok"])
        enq.assert_called_once_with(cfg, WORK["id"], season=1, episode=2,
                                    log=logger, trial=False)

    def test_compat_check_existing_video_queries_video_manager(self):
        cfg = {"video_target": self.target}
        with patch.object(video_manager.VideoManager, "check_existing_video",
                          return_value=(True, {"fid": "f1"})) as chk:
            self.assertEqual(DM.check_existing_video(cfg, WORK, 1, 2),
                             (True, {"fid": "f1"}))
        chk.assert_called_once_with(WORK, 1, 2)

    def test_call_sites_use_only_video_manager_and_do_not_duplicate_judgement(self):
        app_dir = Path(__file__).resolve().parents[1] / "app"
        for name in ("main.py", "mcp.py", "placeholder.py", "engine.py"):
            src = (app_dir / name).read_text(encoding="utf-8")
            self.assertNotIn("download_manager", src, name)
            self.assertNotIn("video_store.has_video", src, name)
            self.assertNotIn("video_store.find_existing_video", src, name)
            self.assertNotIn("placeholder._find_real_url", src, name)
        dm_src = (app_dir / "download_manager.py").read_text(encoding="utf-8")
        for dup in ("video_store.has_video", "video_store.find_existing_video",
                    "_find_real_url", "_real_video_present"):
            self.assertNotIn(dup, dm_src, dup)


if __name__ == "__main__":
    unittest.main()
