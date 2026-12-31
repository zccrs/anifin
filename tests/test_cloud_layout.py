import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_layout
import engine
import videolayout


class MemoryDrive:
    def __init__(self):
        self.data = {"root": []}
        self.counter = 0
        self.fail_rename = False
        self.fail_after_move = False

    def entries(self, parent):
        return [dict(x) for x in self.data[str(parent)]]

    def mkdir(self, parent, name):
        self.counter += 1
        fid = "dir" + str(self.counter)
        self.data[str(parent)].append({"id": fid, "name": name, "dir": True})
        self.data[fid] = []
        return fid

    def move(self, fid, parent):
        for entries in self.data.values():
            for item in list(entries):
                if item["id"] == fid:
                    entries.remove(item)
                    self.data[str(parent)].append(item)
                    if self.fail_after_move:
                        self.fail_after_move = False
                        raise ValueError("move response lost")
                    return
        raise ValueError("missing")

    def rename(self, fid, name):
        if self.fail_rename:
            raise ValueError("rename failed")
        for entries in self.data.values():
            for item in entries:
                if item["id"] == fid:
                    item["name"] = name
                    return
        raise ValueError("missing")


class CloudLayoutTest(unittest.TestCase):
    work = {"title": "测试番", "year": "2026", "tmdb": "123", "library": "动漫"}
    task = {"season": 2, "ep": 3}

    def test_move_rename_and_retry_after_partial_failure(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "video", "name": "release.mkv", "dir": False})
        items = [{"fid": "video", "pc": "pick", "n": "release.mkv"}]
        d.fail_after_move = True
        with self.assertRaises(ValueError):
            cloud_layout.normalize(d, "root", self.work, self.task, items)
        out = cloud_layout.normalize(d, "root", self.work, self.task, items)
        self.assertEqual(out[0]["n"], "测试番 - S02E03.mkv")
        self.assertEqual(out[0]["name"], "测试番 - S02E03.mkv")
        self.assertEqual(out[0]["source_name"], "release.mkv")
        self.assertEqual(out[0]["pc"], "pick")
        self.assertEqual(out[0]["std_path"], "动漫/测试番 (2026) {tmdb-123}/Season 02/测试番 - S02E03.mkv")
        self.assertEqual(cloud_layout.normalize(d, "root", self.work, self.task, items), out)

    def test_existing_different_filename_gets_canonical_rename(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "video", "name": "[G] Show - 03 [1080p].mkv", "dir": False})
        items = [{"fid": "video", "pc": "pick", "n": "[G] Show - 03 [1080p].mkv"}]
        out = cloud_layout.normalize(d, "root", self.work, self.task, items)
        self.assertEqual(out[0]["n"], "测试番 - S02E03 - G - 1080p.mkv")
        self.assertEqual(out[0]["source_name"], "[G] Show - 03 [1080p].mkv")
        self.assertEqual(out[0]["std_path"],
                         "动漫/测试番 (2026) {tmdb-123}/Season 02/测试番 - S02E03 - G - 1080p.mkv")

    def test_new_download_gets_detected_variant_without_collision(self):
        d = MemoryDrive()
        original = "[Doomdos] - 时光代理人 第三季 - 第2话 - [4K BILIBILI COM WEB-DL].mp4"
        d.data["root"].append({"id": "video", "name": original, "dir": False})

        out = cloud_layout.normalize(d, "root", {
            "title": "时光代理人 第三季 Part One", "year": "2026",
            "tmdb": "123542", "library": "动漫",
        }, {"season": 3, "ep": 2}, [{"fid": "video", "n": original}])

        self.assertEqual(out[0]["n"],
                         "时光代理人 第三季 Part One - S03E02 - Doomdos - 2160p.mp4")
        self.assertEqual(out[0]["source_name"], original)

    def test_multiple_versions_get_version_suffix_without_overwriting(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "v1", "name": "[GroupA] 1080p.mkv", "dir": False})
        first = cloud_layout.normalize(d, "root", self.work, self.task,
                                       [{"fid": "v1", "n": "[GroupA] 1080p.mkv"}])
        self.assertEqual(first[0]["n"], "测试番 - S02E03 - GroupA - 1080p.mkv")
        d.data["root"].append({"id": "v2", "name": "[GroupB] 2160p.mkv", "dir": False})
        second = cloud_layout.normalize(d, "root", self.work, self.task,
                                        [{"fid": "v2", "n": "[GroupB] 2160p.mkv"}])
        self.assertNotEqual(second[0]["n"], first[0]["n"])
        self.assertIn("S02E03", second[0]["n"])

    def test_same_variant_with_different_file_gets_v2_name(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "v1", "name": "[GroupA] Test 03 [1080p].mkv", "dir": False})
        first = cloud_layout.normalize(
            d, "root", self.work, self.task,
            [{"fid": "v1", "n": "[GroupA] Test 03 [1080p].mkv", "size": 100}])
        d.data["root"].append({"id": "v2", "name": "[GroupA] Test 03 [1080p].mkv", "dir": False})
        second = cloud_layout.normalize(
            d, "root", self.work, self.task,
            [{"fid": "v2", "n": "[GroupA] Test 03 [1080p].mkv", "size": 101}])
        self.assertEqual(first[0]["n"], "测试番 - S02E03 - GroupA - 1080p.mkv")
        self.assertEqual(second[0]["n"], "测试番 - S02E03 - GroupA - 1080p v2.mkv")

    def test_bilibili_collision_keeps_variant_in_v2_filename(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "anime", "name": "动漫", "dir": True})
        d.data["anime"] = [{"id": "work", "name": "测试番 (2026) {tmdb-123}", "dir": True}]
        d.data["work"] = [{"id": "season", "name": "Season 02", "dir": True}]
        d.data["season"] = [
            {"id": "default", "name": "测试番 - S02E03.mp4", "dir": False},
            {"id": "base", "name": "测试番 - S02E03 - B站.mp4", "dir": False},
            {"id": "bili", "name": "S02E03 - B站.mp4", "dir": False},
        ]
        out = cloud_layout.normalize(
            d, "root", self.work, self.task,
            [{"fid": "bili", "n": "S02E03 - B站.mp4"}])
        self.assertEqual(out[0]["n"], "测试番 - S02E03 - B站 v2.mp4")

    def test_bilibili_measured_quality_tag_is_kept_without_collision(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "bili", "name": "S02E03.mp4", "dir": False})
        task = dict(self.task, bili_variant="B站官方 中字 1080p 8bit AVC")
        out = cloud_layout.normalize(d, "root", self.work, task,
                                     [{"fid": "bili", "n": "S02E03.mp4"}])
        self.assertEqual(out[0]["n"],
                         "测试番 - S02E03 - B站官方 中字 1080p 8bit AVC.mp4")

    def test_same_episode_variant_collision_has_a_hard_cap(self):
        d = MemoryDrive()
        d.data["root"].append({"id": "work", "name": "动漫", "dir": True})
        d.data["work"] = [{"id": "series", "name": "测试番 (2026) {tmdb-123}", "dir": True}]
        d.data["series"] = [{"id": "season", "name": "Season 02", "dir": True}]
        d.data["season"] = [
            {"id": str(i), "name": f"测试番 - S02E03 - same v1{' v' + str(i) if i > 1 else ''}.mkv", "dir": False}
            for i in range(1, 4)
        ]
        d.data["root"].append({"id": "incoming", "name": "Group.mkv", "dir": False})
        with self.assertRaisesRegex(ValueError, "已达上限"):
            cloud_layout.normalize(d, "root", self.work, dict(self.task, bili_variant="same v1"),
                                   [{"fid": "incoming", "n": "Group.mkv"}])

    def test_season_pack_is_planned_before_any_move(self):
        d = MemoryDrive()
        items = [{"fid": "1", "n": "S02E01.mkv"}, {"fid": "2", "n": "unknown.mkv"}]
        with self.assertRaises(ValueError):
            cloud_layout.normalize(d, "root", self.work, self.task, items)
        self.assertEqual(d.counter, 0)
        self.assertEqual(videolayout.episode_plan(self.work, self.task,
                         ["S02E01.mkv", "S02E02.mkv"]), [(2, 1), (2, 2)])

    def test_failed_normalization_never_publishes_strm(self):
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "work": "w", "season": 2, "ep": 3, "title": "release"}
        cfg = {"tasks": [task], "follow": []}
        with patch.object(engine.video_store, "completed", return_value=[{"fid": "1", "n": "x.mkv"}]), \
             patch.object(engine.video_store, "cookies", return_value="cookie"), \
             patch.object(engine.video_store, "ensure_115_ready", return_value=True), \
             patch.object(engine.library, "get", return_value=dict(self.work, id="w", path="动漫/test")), \
             patch.object(cloud_layout, "normalize_cloud", side_effect=ValueError("move failed")), \
             patch.object(engine, "_write_strm") as write:
            result = engine.run(cfg, log=lambda *a: None)
        self.assertEqual(result["done"], 0)
        self.assertEqual(len(cfg["tasks"]), 1)
        self.assertIn("_staged_items", cfg["tasks"][0])
        write.assert_not_called()


class EpisodePlanSeriesSeasonTests(unittest.TestCase):
    work = {
        "title": "无职转生 第三季 ～到了异世界就拿出真本事～",
        "name": "无职转生 第三季 ～到了异世界就拿出真本事～",
        "library": "动漫",
        "year": "2026",
        "season_number": 3,
        "season_label": "第三季",
        "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, 15)]}],
    }
    task = {"season": 1, "ep": 14}
    release = ("[Feibanyama] Mushoku Tensei Jobless Reincarnation S03E14 "
               "[IQIYI WebRip 2160p H265 Veryslow AAC Multi-Subs]")

    def test_series_season_filename_maps_to_single_structural_season(self):
        self.assertEqual(videolayout.episode_plan(self.work, self.task, [self.release]),
                         [(1, 14)])
        layout = videolayout.layout_work(self.work)
        self.assertEqual(layout.get("structural_seasons"), [1])
        self.assertEqual(layout.get("season_number"), 3)
        self.assertEqual(layout.get("season_label"), "第三季")
        self.assertEqual(videolayout.episode_plan(layout, self.task, [self.release]),
                         [(1, 14)])

    def test_series_season_falls_back_to_title_or_label(self):
        title_only = dict(self.work)
        title_only.pop("season_number")
        title_only.pop("season_label")
        self.assertEqual(videolayout.episode_plan(title_only, self.task, [self.release]),
                         [(1, 14)])
        label_only = dict(title_only, title="无职转生", name="无职转生",
                          season_label="第三季")
        self.assertEqual(videolayout.episode_plan(label_only, self.task, [self.release]),
                         [(1, 14)])

    def test_wrong_series_season_is_still_rejected(self):
        for name in ("[组] Show S04E14 [1080p]", "[组] Show S02E14 [1080p]"):
            with self.subTest(name=name), self.assertRaisesRegex(
                    ValueError, "视频季集与下载任务不一致"):
                videolayout.episode_plan(self.work, self.task, [name])

    def test_wrong_episode_is_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "视频季集与下载任务不一致"):
            videolayout.episode_plan(self.work, self.task,
                                     ["[G] Show S03E13 [1080p]"])

    def test_multi_season_work_keeps_strict_season_check(self):
        multi = dict(self.work, seasons=[
            {"season": 1, "episodes": [{"ep": i} for i in range(1, 15)]},
            {"season": 2, "episodes": [{"ep": i} for i in range(1, 14)]},
        ])
        with self.assertRaisesRegex(ValueError, "视频季集与下载任务不一致"):
            videolayout.episode_plan(multi, self.task, [self.release])

    def test_unrelated_season_filename_without_series_marker_is_rejected(self):
        work = dict(self.work, title="普通番", name="普通番",
                    season_number="", season_label="")
        with self.assertRaisesRegex(ValueError, "视频季集与下载任务不一致"):
            videolayout.episode_plan(work, self.task, ["[G] Show S03E14 [1080p]"])


if __name__ == "__main__":
    unittest.main()
