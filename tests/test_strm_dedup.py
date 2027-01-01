"""strm 存在性核验、幂等生成与历史重复收敛单测。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import library
import strm_verify
import video_manager
import video_store
import videolayout as VL

WORK = {
    "id": "abcdef123456", "title": "Test", "library": "动漫", "year": "2026",
    "tmdb": "1", "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
    "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
}
SERIES_DIR = "Test (2026) {tmdb-1}"


def make_tree(entries):
    return {
        "root": [{"n": "动漫", "cid": "c_cat"}],
        "c_cat": [{"n": SERIES_DIR, "cid": "c_work"}],
        "c_work": [{"n": "Season 01", "cid": "c_s1"}],
        "c_s1": list(entries),
    }


class StrmDedupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.season = self.meta / WORK["path"] / "Season 01"
        self.season.mkdir(parents=True)
        self.cfg = {
            "meta_dir": str(self.meta), "public_base": "http://example.test",
            "follow": [],
            "mounts": [{"id": "m1", "type": "115", "name": "115", "cookies": "ck"}],
            "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                             "virtual": "/115/视频"},
        }
        self.patches = [
            patch("meta_layout.USER_LAYER_ROOT", ""),
            patch("meta_layout.META_ROOT", ""),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        # 核验缓存隔离到临时目录：读路径只读缓存，网络只发生在后台核验。
        env = patch.dict(os.environ, {"ANIFIN_STRM_VERIFY_DIR": str(self.root / "verify")})
        env.start()
        self.addCleanup(env.stop)

    def _tree(self, tree, fn, work=WORK):
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(self.cfg)
            # 核验只在后台跑：先落盘缓存并收敛重复，详情读路径随后只读缓存。
            strm_verify.refresh(self.cfg, work)
            return fn(vm)

    def _strm(self, name, fid, video_name=None):
        video_name = video_name or (Path(name).stem + ".mkv")
        (self.season / name).write_text(
            f"http://example.test/v/115/m1~{fid}/{video_name}", encoding="utf-8")

    def test_detail_omits_missing_strm_and_converges_after_delete(self):
        tree = make_tree([{"n": "Test - S01E01.mkv", "fid": "f1", "fc": 1, "s": 100}])
        # 网盘有视频但没有本地 strm：不得凭空返回云盘记录
        self.assertEqual(self._tree(tree, lambda vm: vm.existing_video_map(WORK)), {})

        self._strm("Test - S01E01.strm", "f1", "Test - S01E01.mkv")
        result = self._tree(tree, lambda vm: vm.existing_video_map(WORK))
        self.assertIn((1, 1), result)
        self.assertEqual(result[(1, 1)]["videos"][0]["name"], "Test - S01E01.mkv")

        # 本地 strm 被删后重新打开详情页即收敛
        (self.season / "Test - S01E01.strm").unlink()
        self.assertEqual(self._tree(tree, lambda vm: vm.existing_video_map(WORK)), {})

    def test_detail_hides_strm_when_target_video_is_deleted(self):
        tree = make_tree([{"n": "Test - S01E02.mkv", "fid": "f2", "fc": 1, "s": 100}])
        self._strm("Test - S01E01.strm", "f1", "Test - S01E01.mkv")
        self._strm("Test - S01E02.strm", "f2", "Test - S01E02.mkv")
        result = self._tree(tree, lambda vm: vm.existing_video_map(WORK))
        self.assertNotIn((1, 1), result)
        self.assertIn((1, 2), result)

    def test_write_strm_idempotent_for_same_episode_source(self):
        def write(fname, fid):
            with patch("videolayout.ensure_work_dir"), \
                 patch.object(library, "invalidate"), \
                 patch("played_guard.clear_local_path"), \
                 patch("video_events.notify"), \
                 patch("video_events.playback_ready"):
                return video_manager.VideoManager(self.cfg).write_strm(
                    WORK, WORK["title"], "m1~" + fid, fname, "115", 1, 1)

        first = Path(write("Test - S01E01 - 1080p.mkv", "f1"))
        self.assertEqual(first.name, "Test - S01E01 - 1080p.strm")
        again = Path(write("Test - S01E01 - 1080p.mkv", "f2"))
        self.assertEqual(again, first)
        self.assertIn("m1~f2", first.read_text(encoding="utf-8"))
        # 重复命名 v2 合并到规范文件，不新增文件
        third = Path(write("Test - S01E01 - 1080p v2.mkv", "f3"))
        self.assertEqual(third, first)
        self.assertIn("m1~f3", first.read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in self.season.iterdir()),
                         ["Test - S01E01 - 1080p.strm"])
        # 真正不同的版本仍独立
        other = Path(write("Test - S01E01 - 2160p.mkv", "f4"))
        self.assertEqual(other.name, "Test - S01E01 - 2160p.strm")
        self.assertEqual(len(list(self.season.glob("*.strm"))), 2)

    def test_cleanup_historical_duplicates_keeps_unique(self):
        self._strm("Test - S01E01 - 1080p.strm", "f1", "Test - S01E01 - 1080p.mkv")
        self._strm("Test - S01E01 - 1080p v2.strm", "f2", "Test - S01E01 - 1080p v2.mkv")
        self._strm("Test - S01E01 - 1080p v3.strm", "f3", "Test - S01E01 - 1080p v3.mkv")
        self._strm("Test - S01E01 - 2160p.strm", "f4", "Test - S01E01 - 2160p.mkv")
        self._strm("Test - S01E02.strm", "f5", "Test - S01E02.mkv")
        tree = make_tree([
            {"n": "Test - S01E01 - 1080p.mkv", "fid": "f1", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - 1080p v2.mkv", "fid": "f2", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - 1080p v3.mkv", "fid": "f3", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - 2160p.mkv", "fid": "f4", "fc": 1, "s": 200},
            {"n": "Test - S01E02.mkv", "fid": "f5", "fc": 1, "s": 90},
        ])
        result = self._tree(tree, lambda vm: vm.existing_video_map(WORK))
        self.assertEqual(len(result[(1, 1)]["videos"]), 2)
        self.assertEqual(len(result[(1, 2)]["videos"]), 1)
        self.assertEqual(sorted(p.name for p in self.season.glob("*.strm")), [
            "Test - S01E01 - 1080p.strm",
            "Test - S01E01 - 2160p.strm",
            "Test - S01E02.strm",
        ])

    def test_cleanup_prefers_existing_target_over_stale_canonical(self):
        self._strm("Test - S01E01 - 1080p.strm", "f1", "Test - S01E01 - 1080p.mkv")
        self._strm("Test - S01E01 - 1080p v2.strm", "f2", "Test - S01E01 - 1080p v2.mkv")
        tree = make_tree([{"n": "Test - S01E01 - 1080p v2.mkv", "fid": "f2",
                           "fc": 1, "s": 100}])
        result = self._tree(tree, lambda vm: vm.existing_video_map(WORK))
        self.assertEqual([p.name for p in self.season.glob("*.strm")],
                         ["Test - S01E01 - 1080p v2.strm"])
        self.assertEqual(result[(1, 1)]["videos"][0]["name"],
                         "Test - S01E01 - 1080p v2.mkv")

    def test_renamed_work_keeps_strm_pointing_to_old_cloud_dir(self):
        # 云端目录还是旧标题（改名前的目录），本地 strm 指向旧目录里的真实视频；
        # 不能被“按当前标题只查新目录”的核验隐藏。
        old_dir = "Test (2026) {tmdb-1}"
        tree = {
            "root": [{"n": "动漫", "cid": "c_cat"}],
            "c_cat": [{"n": old_dir, "cid": "c_old"}],
            "c_old": [{"n": "Season 01", "cid": "c_s1"}],
            "c_s1": [
                {"n": "Test - S01E01.mkv", "fid": "f1", "fc": 1, "s": 100},
                {"n": "Test - S01E02.mkv", "fid": "f2", "fc": 1, "s": 100},
            ],
        }
        self._strm("Test - S01E01.strm", "f1", "Test - S01E01.mkv")
        self._strm("Test - S01E02.strm", "f2", "Test - S01E02.mkv")
        work = dict(WORK, title="Test New Title")
        result = self._tree(tree, lambda vm: vm.existing_video_map(work), work)
        self.assertEqual(sorted(result), [(1, 1), (1, 2)])
        self.assertEqual(result[(1, 1)]["videos"][0]["name"], "Test - S01E01.mkv")

    def test_renamed_work_with_old_and_new_dirs_does_not_duplicate(self):
        new_dir = "Test (2026) {tmdb-1}"
        tree = {
            "root": [{"n": "动漫", "cid": "c_cat"}],
            "c_cat": [{"n": "Test New (2026) {tmdb-1}", "cid": "c_new"},
                      {"n": new_dir, "cid": "c_old"}],
            "c_new": [{"n": "Season 01", "cid": "c_n1"}],
            "c_n1": [{"n": "Test - S01E01.mkv", "fid": "f1", "fc": 1, "s": 100}],
            "c_old": [{"n": "Season 01", "cid": "c_s1"}],
            "c_s1": [{"n": "Test - S01E01.mkv", "fid": "f1", "fc": 1, "s": 100}],
        }
        self._strm("Test - S01E01.strm", "f1", "Test - S01E01.mkv")
        work = dict(WORK, title="Test New")
        result = self._tree(tree, lambda vm: vm.existing_video_map(work), work)
        self.assertEqual(len(result[(1, 1)]["videos"]), 1)

    def test_unverifiable_cloud_layout_keeps_local_strm(self):
        # 分类目录都不存在（或目录结构变了）时无法核验，不能把 strm 全藏掉
        tree = {"root": [{"n": "电影", "cid": "c_movie"}]}
        self._strm("Test - S01E01.strm", "f1", "Test - S01E01.mkv")
        result = self._tree(tree, lambda vm: vm.existing_video_map(WORK))
        self.assertIn((1, 1), result)
        self.assertEqual(result[(1, 1)]["videos"][0]["name"], "Test - S01E01.mkv")

    def test_stale_strm_still_hidden_when_old_dir_still_listed(self):
        # 目录改名/旧目录在，但视频已被删 → 依旧隐藏
        tree = {
            "root": [{"n": "动漫", "cid": "c_cat"}],
            "c_cat": [{"n": "Test New (2026) {tmdb-1}", "cid": "c_old"}],
            "c_old": [{"n": "Season 01", "cid": "c_s1"}],
            "c_s1": [{"n": "Test - S01E02.mkv", "fid": "f2", "fc": 1, "s": 100}],
        }
        self._strm("Test - S01E01.strm", "f1", "Test - S01E01.mkv")
        self._strm("Test - S01E02.strm", "f2", "Test - S01E02.mkv")
        work = dict(WORK, title="Test New")
        result = self._tree(tree, lambda vm: vm.existing_video_map(work), work)
        self.assertNotIn((1, 1), result)
        self.assertIn((1, 2), result)

    def test_sibling_season_dir_with_same_tmdb_is_not_used(self):
        # 同 tmdb 的多季作品：第一季核验时不能拿第二季的云端目录当“已验证”
        work1 = dict(WORK, title="冰之城墙 第一季", tmdb="283428",
                     path="动漫/2026年-春季番/冰之城墙 (2026) {tmdb-283428}")
        tree = {
            "root": [{"n": "动漫", "cid": "c_cat"}],
            "c_cat": [{"n": "冰之城墙 第二季 (2026) {tmdb-283428}", "cid": "c_s2"}],
            "c_s2": [{"n": "Season 02", "cid": "c_s2e"}],
            "c_s2e": [{"n": "冰之城墙 第二季 - S02E01.mkv", "fid": "f1", "fc": 1, "s": 100}],
        }
        verified = self._tree(tree, lambda vm: vm._verified_target_records(work1))
        self.assertEqual(verified, {})
        # 旧目录（无季标签）与同季目录仍可作为候选
        tree["c_cat"] = [{"n": "冰之城墙 (2026) {tmdb-283428}", "cid": "c_old"}]
        tree["c_old"] = [{"n": "Season 01", "cid": "c_s1"}]
        tree["c_s1"] = [{"n": "冰之城墙 - S01E01.mkv", "fid": "f1", "fc": 1, "s": 100}]
        verified = self._tree(tree, lambda vm: vm._verified_target_records(work1))
        self.assertEqual([(r["season"], r["episode"]) for r in verified[("115", "m1")]],
                         [(1, 1)])

    def test_local_playable_video_file_is_exposed(self):
        (self.season / "Test - S01E01.mkv").write_bytes(b"x" * 1234)
        result = video_manager.VideoManager(self.cfg).existing_video_map(WORK)
        self.assertEqual(result[(1, 1)]["videos"][0]["name"], "Test - S01E01.mkv")
        self.assertEqual(result[(1, 1)]["videos"][0]["size"], 1234)

    def test_refresh_cache_matches_local_strm_after_duplicate_cleanup(self):
        # 清理重复 strm 后落盘的指纹必须对应清理后的文件集合，否则详情下次
        # 读取会永远认为缓存过期并重新排队核验。
        self._strm("Test - S01E01 - 1080p.strm", "f1", "Test - S01E01 - 1080p.mkv")
        self._strm("Test - S01E01 - 1080p v2.strm", "f2", "Test - S01E01 - 1080p v2.mkv")
        tree = make_tree([
            {"n": "Test - S01E01 - 1080p.mkv", "fid": "f1", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - 1080p v2.mkv", "fid": "f2", "fc": 1, "s": 100},
        ])
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            strm_verify.refresh(self.cfg, WORK)
        self.assertEqual(len(list(self.season.glob("*.strm"))), 1)
        vm = video_manager.VideoManager(self.cfg)
        _verified, current = strm_verify.lookup(
            self.cfg, WORK, files=vm._collect_strm_files(WORK))
        self.assertTrue(current)


if __name__ == "__main__":
    unittest.main()
