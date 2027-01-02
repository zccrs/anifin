import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_manager as DM
import placeholder
import proxy
import video_manager
import video_store


class Fake115Client:
    def __init__(self, tree):
        self.tree = tree
        self.deleted = []
        self.deleted_args = []

    def fs_delete(self, arg):
        fid = str(arg.get("fid") if isinstance(arg, dict) else arg)
        self.deleted.append(fid)
        self.deleted_args.append(arg)
        for entries in self.tree.values():
            for item in list(entries):
                if str(item.get("fid") or item.get("cid") or "") == fid:
                    entries.remove(item)
        return {"state": True}


WORK = {
    "id": "abcdef123456", "title": "Test", "library": "动漫", "year": "2026",
    "tmdb": "1", "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
    "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
}
SERIES_DIR = "Test (2026) {tmdb-1}"


def make_tree(season_one_entries):
    return {
        "root": [{"n": "动漫", "cid": "c_cat"}],
        "c_cat": [{"n": SERIES_DIR, "cid": "c_work"}],
        "c_work": [{"n": "Season 01", "cid": "c_s1"}],
        "c_s1": list(season_one_entries),
    }


class VideoManagerTest(unittest.TestCase):
    def test_source_refresh_records_delegates_to_download_manager(self):
        import download_manager
        records = [(('w1', 1, 2), {'status': 'running'})]
        vm = video_manager.VideoManager({})
        with patch.object(download_manager, 'source_refresh_records', return_value=records):
            self.assertEqual(vm.source_refresh_records(), records)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.target = {"mount_id": "m1", "type": "115", "cid": "root",
                       "virtual": "/115网盘/视频"}

    def _cfg(self, target=None, **extra):
        cfg = {"meta_dir": str(self.root / "meta"), "video_target": target or self.target,
               "mounts": [{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}]}
        cfg.update(extra)
        return cfg

    def _run_with_tree(self, tree, fn, cfg=None):
        client = Fake115Client(tree)
        cfg = cfg or self._cfg()

        def fake_list(cookie, cid):
            return list(tree.get(str(cid), []))

        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir", side_effect=fake_list), \
             patch.object(video_store.v115, "client", return_value=client):
            return fn(cfg, video_manager.VideoManager(cfg)), client

    def test_empty_dir_and_zero_byte_are_cleaned_and_not_existing(self):
        tree = make_tree([
            {"n": "Test - S01E01.mkv", "cid": "d_empty", "fc": 0},
            {"n": "Test - S01E01 - zero.mkv", "fid": "z1", "fc": 1, "s": 0},
            {"n": "Test - S01E02.mkv", "fid": "keep2", "fc": 1, "s": 120},
        ])
        tree["d_empty"] = []
        cfg = self._cfg(meta_dir=str(self.root / "meta"))
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))), \
             patch.object(video_store.v115, "client",
                          return_value=Fake115Client(tree)):
            client = video_store.v115.client("ck")
            vm = video_manager.VideoManager(cfg)
            removed = vm.cleanup_invalid_entries(WORK, 1, 1)
            self.assertEqual(sorted(x["id"] for x in removed), ["d_empty", "z1"])
            self.assertEqual(sorted(client.deleted), ["d_empty", "z1"])
            self.assertFalse(vm.has_video(WORK, 1, 1))
            self.assertFalse(video_store.has_video(cfg, WORK, 1, 1))
            self.assertNotIn((1, 1), vm.existing_video_map(WORK))
            self.assertFalse(DM.check_existing_video(cfg, WORK, 1, 1)[0])
            # 其他集有效视频不误删
            self.assertTrue(vm.has_video(WORK, 1, 2))
            self.assertTrue(any(x.get("n") == "Test - S01E02.mkv"
                                for x in tree["c_s1"]))

    def test_original_release_filenames_are_recognized_as_videos(self):
        tree = make_tree([
            {"n": "[G] Test - 02 [1080p].mkv", "fid": "f2", "fc": 1, "s": 120},
        ])
        cfg = self._cfg()
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(cfg)
            self.assertTrue(vm.has_video(WORK, 1, 2))
            self.assertFalse(vm.has_video(WORK, 1, 1))
            linked = vm.find_existing_video(self.target, WORK, 1, 2)
            self.assertEqual(linked["name"], "[G] Test - 02 [1080p].mkv")

    def test_same_episode_multiple_versions_are_all_valid(self):
        tree = make_tree([
            {"n": "Test - S01E01 - 1080p.mkv", "fid": "f1", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - 2160p.mkv", "fid": "f2", "fc": 1, "s": 200},
            {"n": "Test - S01E01.mkv", "fid": "f0", "fc": 1, "s": 50},
            {"n": "Test - S01E01.mkv", "cid": "dir_ep", "fc": 0},
        ])
        tree["dir_ep"] = [{"n": "junk.mkv", "fid": "j", "fc": 1, "s": 1}]
        cfg = self._cfg()

        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=AssertionError("detail map must not list cloud directories")):
            vm = video_manager.VideoManager(cfg)
            result = vm.existing_video_map(WORK)
        self.assertEqual(result, {})
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            self.assertEqual(len(vm.list_videos(WORK, 1, 1)), 3)
            linked = vm.find_existing_video(self.target, WORK, 1, 1)
            self.assertIsNotNone(linked)
            self.assertIn(linked["fid"], ("f0", "f1", "f2"))
            exists, linked2 = DM.check_existing_video(cfg, WORK, 1, 1)
            self.assertTrue(exists)  # 任意可播放版本都表示本集已存在
            self.assertIn(linked2["fid"], ("f0", "f1", "f2"))

    def test_precheck_skips_for_any_playable_group_and_quality(self):
        tree = make_tree([
            {"n": "Test - S01E01 - GroupA - 1080p.mkv", "fid": "a", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - GroupA - 1080p - 10bit - HDR.mkv",
             "fid": "b", "fc": 1, "s": 110},
        ])
        cfg = self._cfg()
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(cfg)
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupB] Test 01 [1080p]")[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupA] Test 01 [1080p]", 100)[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupA] Test 01 [1080p] [8bit HDR]")[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupA] Test 01 [1080p] [10bit] HDR", 110)[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupA] Test 01 [1080p] [DV]")[0])

    def test_unversioned_precheck_skips_when_episode_has_any_playable_file(self):
        tree = make_tree([
            {"n": "Test - S01E01.mkv", "fid": "same", "fc": 1, "s": 100},
            {"n": "Test - S01E01 - 1080p.mkv", "fid": "other", "fc": 1, "s": 200},
        ])
        cfg = self._cfg()
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(cfg)
            self.assertTrue(vm.check_existing_video(WORK, 1, 1, "", 100)[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1, "", 101)[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1, "", 0)[0])

    def test_legacy_unversioned_file_satisfies_episode_precheck(self):
        tree = make_tree([
            {"n": "Test - S01E01.mkv", "fid": "legacy", "fc": 1, "s": 100},
        ])
        cfg = self._cfg()
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(cfg)
            source = "[GroupA] Test 01 [1080p]"
            exists, linked = vm.check_existing_video(WORK, 1, 1, source, 100)
            self.assertTrue(exists)
            self.assertEqual(linked["fid"], "legacy")
            self.assertTrue(vm.check_existing_video(WORK, 1, 1, source, 101)[0])

    def test_tagged_episode_file_skips_precheck_for_another_source_version(self):
        tree = make_tree([
            {"n": "Test - S01E01 - GroupA - 1080p.mkv", "fid": "tagged", "fc": 1, "s": 100},
        ])
        cfg = self._cfg()
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(cfg)
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupA] Test 01 [1080p]", 100)[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupA] Test 01 [1080p]", 999)[0])
            self.assertTrue(vm.check_existing_video(WORK, 1, 1,
                                                    "[GroupB] Test 01 [1080p]", 100)[0])

    def test_bilibili_1600p_tagged_filename_matches_same_source_version(self):
        tree = make_tree([
            {"n": "Test - S01E01 - B站官方 中字 1600p 8bit AVC.mkv",
             "fid": "bili", "fc": 1, "s": 100},
        ])
        cfg = self._cfg()
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(cfg)
            self.assertTrue(vm.check_existing_video(
                WORK, 1, 1, "[B站官方 中字] Test 01 [1600p 8bit AVC]", 100)[0])

    def test_release_platform_name_is_not_part_of_version_tag(self):
        vm = video_manager.VideoManager(self._cfg())
        self.assertEqual(vm.version_from_title(
            "[Nyaa] [Mikan] [GroupA] Test 01 [1080p 10bit]"),
            "GroupA - 1080p - 10bit")
        self.assertIn("B站官方", vm.version_from_title(
            "[B站官方 中字] Test 01 [1600p 8bit AVC]"))

    def test_bilibili_descriptor_version_uses_up_bvid_and_quality(self):
        descriptor = {"title": "Test S01E01", "size": 0, "direct": True,
                      "quality": {"resolution": "2160p", "up": "Creator"},
                      "bili_ep": {"bvid": "BV1Abcdefghi", "author": "Creator"}}
        version = video_manager.VideoManager(self._cfg()).version_from_title(descriptor)
        self.assertIn("UP Creator", version)
        self.assertIn("BV1Abcdefghi", version)
        self.assertIn("2160p", version)

    def test_movie_existence_ignores_episode_version(self):
        movie = {"title": "Film", "library": "电影", "year": "2024"}
        vm = video_manager.VideoManager(self._cfg())
        with patch.object(vm, "_iter_target_records", return_value=iter([{"name": "Film (2024).mkv"}])):
            self.assertTrue(vm._target_has_video(self.target, movie, 1, 1,
                                                 "[OtherGroup] Film [2160p HDR]"))

    def test_placeholder_and_real_strm_parsing_and_mapping(self):
        meta = self.root / "meta"
        season = meta / WORK["path"] / "Season 01"
        season.mkdir(parents=True)
        strm = season / "Test - S01E01.strm"
        ph_url = "http://example.test/v/placeholder/abcdef123456/S01E01"
        strm.write_text(ph_url, encoding="utf-8")
        cfg = {"meta_dir": str(meta), "public_base": "http://example.test",
               "video_target": self.target, "follow": []}
        vm = video_manager.VideoManager(cfg)

        parsed_ph = vm.parse_strm(strm.read_text(encoding="utf-8"))
        self.assertEqual(parsed_ph["kind"], "placeholder")
        self.assertFalse(parsed_ph["is_real"])
        self.assertTrue(vm.is_placeholder_strm(strm.read_text(encoding="utf-8")))
        self.assertEqual(vm.find_real_url(WORK, 1, 1), "")
        self.assertEqual(placeholder._find_real_url(cfg, WORK, 1, 1), "")
        with patch("meta_layout.USER_LAYER_ROOT", ""), patch("meta_layout.META_ROOT", ""):
            self.assertEqual(vm.existing_video_map(WORK), {})

        with patch("played_guard.clear_local_path"), patch("video_events.notify"):
            dst = vm.write_strm(WORK, "Test", "m1~f1", "Test - S01E01.mkv", "115", 1, 1)
        self.assertEqual(Path(dst), strm)
        real_url = strm.read_text(encoding="utf-8")
        self.assertIn("/v/115/m1~f1/", real_url)
        parsed = vm.parse_strm(real_url, work=WORK, season=1, episode=1)
        self.assertEqual(parsed["kind"], "real")
        self.assertTrue(parsed["is_real"])
        self.assertEqual(parsed["provider"], "115")
        self.assertEqual(parsed["fid"], "m1~f1")
        self.assertEqual(parsed["name"], "Test - S01E01.mkv")
        self.assertEqual(
            parsed["storage_path"],
            "/115网盘/视频/动漫/Test (2026)/Season 01/Test - S01E01.mkv")
        self.assertEqual(vm.find_real_url(WORK, 1, 1), real_url)
        self.assertEqual(placeholder._find_real_url(cfg, WORK, 1, 1), real_url)
        with patch("meta_layout.USER_LAYER_ROOT", ""), patch("meta_layout.META_ROOT", ""):
            result = vm.existing_video_map(WORK)
        self.assertIn((1, 1), result)
        self.assertEqual(result[(1, 1)]["path"],
                         "/115网盘/视频/动漫/Test (2026)/Season 01/Test - S01E01.mkv")
        # proxy 反向解析只命中真实 .strm，不命中占位
        fp, _root = vm.find_strm_for_stream("/v/115/m1~f1/Test%20-%20S01E01.mkv")
        self.assertEqual(Path(fp), strm)
        self.assertEqual(vm.find_strm_for_stream(ph_url), ("", ""))
        # 便捷 wrapper 与 proxy wrapper 都指向同一实现
        self.assertEqual(proxy._find_strm_for_stream(cfg, "/v/115/m1~f1/Test%20-%20S01E01.mkv")[0],
                         str(fp))
        self.assertEqual(proxy._resolve_strm_target(cfg, fp, str(meta))["episode"], 1)
        self.assertEqual(proxy._resolve_strm_target(cfg, fp, str(meta))["season"], 1)

    def test_detail_and_download_precheck_agree_across_validity_cases(self):
        cases = {
            "valid": ([{"n": "Test - S01E01.mkv", "fid": "f1", "fc": 1, "s": 100}], True),
            "zero": ([{"n": "Test - S01E01.mkv", "fid": "f0", "fc": 1, "s": 0}], False),
            "dir": ([{"n": "Test - S01E01.mkv", "cid": "d0", "fc": 0}], False),
            "trailer": ([{"n": "Test - S01E01-trailer.mp4", "fid": "ft", "fc": 1, "s": 100}], False),
        }
        for label, (entries, expected) in cases.items():
            with self.subTest(label=label):
                tree = make_tree(entries)
                tree["d0"] = []
                cfg = self._cfg()
                with patch.object(video_store, "cookies", return_value="ck"), \
                     patch.object(video_store.v115, "list_dir",
                                  side_effect=lambda ck, cid, _t=tree: list(_t.get(str(cid), []))), \
                     patch.object(video_store.v115, "client",
                                  return_value=Fake115Client(tree)):
                    vm = video_manager.VideoManager(cfg)
                    detail = vm.existing_video_map(WORK)
                    exists, _linked = DM.check_existing_video(
                        cfg, WORK, 1, 1, source_size=(100 if expected else 0))
                    self.assertFalse(bool(detail.get((1, 1))), label)
                    self.assertEqual(exists, expected, label)
                    self.assertEqual(vm.has_video(WORK, 1, 1), expected, label)
                    self.assertFalse(bool(video_store.existing_video_map(cfg, WORK)), label)

    def test_quark_validity_rejects_zero_and_directory(self):
        work = {"id": "q1234567890", "title": "番", "library": "动漫", "year": "2025"}
        cfg = {"meta_dir": str(self.root / "meta"), "storage": {"quark": {"cookies": "qk"}},
               "mounts": [{"id": "mq", "type": "quark", "name": "夸克", "cookies": "qk"}],
               "video_target": {"mount_id": "mq", "type": "quark", "cid": "root",
                                "virtual": "/夸克/视频"}}
        tree = {
            "root": [{"fid": "c1", "name": "动漫", "is_dir": True, "size": 0}],
            "c1": [{"fid": "c2", "name": "番 (2025)", "is_dir": True, "size": 0}],
            "c2": [{"fid": "c3", "name": "Season 01", "is_dir": True, "size": 0}],
            "c3": [
                {"fid": "z", "name": "番 - S01E01.mkv", "is_dir": False, "size": 0},
                {"fid": "d", "name": "番 - S01E01.mkv", "is_dir": True, "size": 0},
                {"fid": "ok", "name": "番 - S01E01.mkv", "is_dir": False, "size": 9},
            ],
        }

        def fake_list(cookie, cid, page_size=100):
            return {"files": list(tree.get(str(cid), [])),
                    "total": len(tree.get(str(cid), []))}

        with patch.object(video_store, "quark_cookie", return_value="qk"), \
             patch.object(video_store.quark_offline, "list_dir", side_effect=fake_list):
            vm = video_manager.VideoManager(cfg)
            records = vm.list_videos(work, 1, 1)
            self.assertEqual([r["fid"] for r in records], ["ok"])
            self.assertTrue(vm.has_video(work, 1, 1))
            self.assertFalse(video_manager.is_valid_video_entry(
                "quark", {"fid": "z", "name": "番 - S01E01.mkv", "is_dir": False, "size": 0}))
            self.assertFalse(video_manager.is_valid_video_entry(
                "quark", {"fid": "d", "name": "番 - S01E01.mkv", "is_dir": True, "size": 99}))


    def test_writable_strm_path_maps_fuse_view_to_upper(self):
        upper = self.root / "upper"
        cfg = self._cfg()
        cfg["meta_dir"] = "/data/meta-view"
        vm = video_manager.VideoManager(cfg)
        with patch.object(video_manager.ML, "USER_LAYER_ROOT", str(upper)), \
             patch.object(video_manager.ML, "DEFAULT_USER_ROOT", "/data/meta-view"):
            got = vm.writable_strm_path(
                "/data/meta-view/动漫/Test (2026)/Season 01/Test - S01E01.strm",
                "/data/meta-view")
        self.assertEqual(got, str(upper / "动漫/Test (2026)/Season 01/Test - S01E01.strm"))

    def test_proxy_stream_failure_returns_readable_error_without_persisting_state(self):
        class Handler:
            command = "GET"
            headers = {}

            def __init__(self):
                self.status = None
                self.sent = {}
                self.wfile = io.BytesIO()

            def send_response(self, code):
                self.status = code

            def send_header(self, key, value):
                self.sent[key] = str(value)

            def end_headers(self):
                pass

        cfg = {"meta_dir": str(self.root / "meta"),
               "storage": {"115": {"cookies": "ck"}},
               "history": [{"work": "old", "ep": 1, "status": "failed"}],
               "playback_errors": {"old:1:1": {"error": "keep", "at": 1}}}
        handler = Handler()
        with patch.object(proxy.C, "load", return_value=cfg), \
             patch.object(proxy, "open_stream", side_effect=RuntimeError("取流失败: HTTP 403")), \
             patch.object(proxy, "_serve_missing_stream", return_value=False), \
             patch.object(proxy.C, "patch", side_effect=AssertionError("must not persist failure state")):
            proxy.handle_request(handler, "115/f1/Test%20-%20S01E01.mkv")
        self.assertEqual(handler.status, 502)
        body = json.loads(handler.wfile.getvalue().decode())
        self.assertFalse(body["ok"])
        self.assertIn("获取播放流失败", body["error"])
        self.assertIn("HTTP 403", body["error"])
        # A handled fallback (placeholder/补下载 path) must not persist either.
        handler2 = Handler()
        with patch.object(proxy.C, "load", return_value=cfg), \
             patch.object(proxy, "open_stream", side_effect=RuntimeError("取流失败: HTTP 403")), \
             patch.object(proxy, "_serve_missing_stream", return_value=True), \
             patch.object(proxy.C, "patch", side_effect=AssertionError("must not persist failure state")):
            proxy.handle_request(handler2, "115/f1/Test%20-%20S01E01.mkv")
        self.assertIsNone(handler2.status)


if __name__ == "__main__":
    unittest.main()
