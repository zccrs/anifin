import unittest
from pathlib import Path
import tempfile
import time
from unittest import mock
import os, sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import strm_verify
import video_manager
import video_store as VS
import videolayout as VL


class ExistingVideoPathTests(unittest.TestCase):
    def test_detail_map_does_not_scan_local_storage_directories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = {"title": "冰之城墙", "year": "2026", "library": "动漫"}
            folder = root / "动漫" / VL.series_folder_name(work)
            (folder / "Season 01").mkdir(parents=True)
            f = folder / "Season 01" / "冰之城墙 - S01E03.mkv"
            f.write_bytes(b"x" * 1234)
            cfg = {"video_target": {"path": "/videos", "uid": "u1"}}
            with mock.patch.object(VS.drive, "resolve",
                                   side_effect=AssertionError("detail must not inspect target")) as resolve:
                result = VS.existing_video_map(cfg, work)
            self.assertEqual(result, {})
            resolve.assert_not_called()

    def test_detail_map_does_not_list_115_target_directories(self):
        work = {"title": "冰之城墙", "year": "2026", "library": "动漫", "tmdb": "283428"}
        cfg = {"video_target": {"mount_id": "m1", "type": "115", "cid": "10",
                                "virtual": "/115网盘/视频"}}
        series = VL.series_folder_name(work)
        tree = {
            "10": [{"n": "动漫", "cid": "11"}],
            "11": [{"n": series, "cid": "12"}],
            "12": [{"n": "Season 02", "cid": "13"}],
            "13": [{"n": "冰之城墙 - S02E10.mkv", "fid": "f1", "s": 4567}],
        }
        with mock.patch.object(VS, "cookies", return_value="ck"), \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")) as ls:
            result = VS.existing_video_map(cfg, work)
        self.assertEqual(result, {})
        ls.assert_not_called()

    def test_no_target_returns_empty(self):
        self.assertEqual(VS.existing_video_map({}, {"title": "x"}), {})


class DetailReadPathIsLocalOnlyTests(unittest.TestCase):
    """B09：详情读路径零网盘请求、零写副作用，核验只走后台缓存。"""

    WORK = {"id": "212bcb8bcc2f", "title": "冰之城墙", "year": "2026",
            "library": "动漫", "tmdb": "283428",
            "path": "动漫/2026年-春季番/冰之城墙 (2026)"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        for p in (mock.patch("meta_layout.USER_LAYER_ROOT", ""),
                  mock.patch("meta_layout.META_ROOT", "")):
            p.start()
            self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {"ANIFIN_STRM_VERIFY_DIR": str(self.base / "verify")})
        env.start()
        self.addCleanup(env.stop)

    def _cfg(self):
        return {"meta_dir": str(self.base / "meta"), "public_base": "http://anifin.test",
                "mounts": [{"id": "m1", "type": "115", "name": "115", "cookies": "ck"}],
                "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                                 "virtual": "/115网盘/视频"}}

    def _season(self, work=None):
        work = work or self.WORK
        d = self.base / "meta" / work["path"] / "Season 01"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _strm(self, name, fid, work=None):
        d = self._season(work)
        (d / name).write_text(
            "http://anifin.test/v/115/m1~%s/%s.mkv" % (fid, Path(name).stem),
            encoding="utf-8")
        return d / name

    def test_detail_map_never_lists_cloud_directories_and_keeps_local_strm(self):
        self._strm("冰之城墙 - S01E01.strm", "f1")
        self._strm("冰之城墙 - S01E02.strm", "f2")
        cfg = self._cfg()
        with mock.patch.object(VS, "cookies",
                               side_effect=AssertionError("detail must not read cloud credentials")) as creds, \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")) as ls, \
             mock.patch.object(video_manager.VideoManager, "_verified_target_records",
                               side_effect=AssertionError("detail must not run cloud verification")) as verify, \
             mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        # 缓存缺失 = 不可核验 → 保留本地 strm
        self.assertEqual(sorted(result), [(1, 1), (1, 2)])
        creds.assert_not_called()
        ls.assert_not_called()
        verify.assert_not_called()
        queued.assert_called_once()

    def test_detail_map_has_no_write_side_effects(self):
        d = self._season()
        self._strm("冰之城墙 - S01E01 - 1080p.strm", "f1")
        self._strm("冰之城墙 - S01E01 - 1080p v2.strm", "f2")
        cfg = self._cfg()
        with mock.patch.object(video_manager.VideoManager, "cleanup_duplicate_strm",
                               side_effect=AssertionError("detail must not delete .strm")) as cleanup, \
             mock.patch("jf_refresh.notify_path",
                        side_effect=AssertionError("detail must not notify jellyfin")), \
             mock.patch("os.remove", side_effect=AssertionError("detail must not remove files")), \
             mock.patch.object(strm_verify, "request_refresh", return_value=True):
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        cleanup.assert_not_called()
        self.assertEqual(len(result[(1, 1)]["videos"]), 2)
        self.assertEqual(sorted(p.name for p in d.glob("*.strm")), [
            "冰之城墙 - S01E01 - 1080p v2.strm",
            "冰之城墙 - S01E01 - 1080p.strm",
        ])

    def test_detail_map_hides_deleted_strm_from_background_cache_only(self):
        self._strm("冰之城墙 - S01E01.strm", "f1")
        self._strm("冰之城墙 - S01E02.strm", "f2")
        cfg = self._cfg()
        strm_verify.save(cfg, self.WORK, {("115", "m1"): [{
            "season": 1, "episode": 2, "name": "冰之城墙 - S01E02.mkv",
            "size": 100, "path": "/115网盘/视频/动漫/Season 01/冰之城墙 - S01E02.mkv",
            "provider": "115", "fid": "f2", "pc": "", "mount_id": "m1",
        }]})
        with mock.patch.object(VS, "cookies",
                               side_effect=AssertionError("detail must not read cloud credentials")) as creds, \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")) as ls, \
             mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        self.assertEqual(sorted(result), [(1, 2)])
        creds.assert_not_called()
        ls.assert_not_called()
        queued.assert_not_called()   # 缓存命中：不再排队核验

    def test_detail_map_does_not_requeue_when_cache_says_unverifiable(self):
        # 后台已核验但“云端找不到该作品目录”（快照为空）时，详情页不能每次
        # 都重新排队打网盘。
        self._strm("冰之城墙 - S01E01.strm", "f1")
        cfg = self._cfg()
        strm_verify.save(cfg, self.WORK, {})
        with mock.patch.object(VS, "cookies",
                               side_effect=AssertionError("detail must not read cloud credentials")), \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")), \
             mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        self.assertEqual(sorted(result), [(1, 1)])
        queued.assert_not_called()

    def test_detail_map_requeues_stale_cache_without_cloud_call(self):
        self._strm("冰之城墙 - S01E01.strm", "f1")
        cfg = self._cfg()
        strm_verify.save(cfg, self.WORK, {}, now=0.0)
        with mock.patch.object(VS, "cookies",
                               side_effect=AssertionError("detail must not read cloud credentials")), \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")), \
             mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        self.assertEqual(sorted(result), [(1, 1)])
        queued.assert_called_once()

    def test_corrupt_cache_keeps_local_videos_and_requeues(self):
        # 坏缓存（ts 非数字）只能当过期：详情仍要返回本地 strm 与本地视频。
        self._strm("冰之城墙 - S01E01.strm", "f1")
        (self._season() / "冰之城墙 - S01E02.mkv").write_bytes(b"x" * 16)
        cfg = self._cfg()
        path = Path(strm_verify._cache_path(self.WORK))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"ts": "not-a-number", "work": {}, "targets": {}}',
                        encoding="utf-8")
        with mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        self.assertEqual(sorted(result), [(1, 1), (1, 2)])
        queued.assert_called_once()

    def test_non_finite_cache_timestamps_are_stale(self):
        self._strm("冰之城墙 - S01E01.strm", "f1")
        cfg = self._cfg()
        path = Path(strm_verify._cache_path(self.WORK))
        path.parent.mkdir(parents=True, exist_ok=True)
        for ts in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(ts=ts):
                path.write_text(
                    '{"ts": %s, "work": {}, "targets": {}}' % ts,
                    encoding="utf-8",
                )
                self.assertEqual(strm_verify.lookup(cfg, self.WORK), ({}, False))
                with mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
                    result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
                self.assertEqual(sorted(result), [(1, 1)])
                queued.assert_called_once()

    def test_sweep_only_requeues_stale_entries(self):
        cfg = self._cfg()
        fresh = dict(self.WORK, id="w-fresh")
        stale = dict(self.WORK, id="w-stale")
        strm_verify.save(cfg, fresh, {})
        strm_verify.save(cfg, stale, {}, now=time.time() - 10 * strm_verify.ttl_seconds())
        self.addCleanup(strm_verify.reset)
        strm_verify.reset()
        self.assertEqual(strm_verify.sweep(cfg), 1)
        # 同一作品已在队列中，不会重复入队
        self.assertEqual(strm_verify.sweep(cfg), 0)

    def test_detail_map_cost_does_not_depend_on_having_videos(self):
        elapsed = {}
        for label, count in (("videos", 30), ("empty", 0)):
            with self.subTest(label=label):
                work = dict(self.WORK, id="w-" + label,
                            path="动漫/2026年-春季番/冰之城墙-%s (2026)" % label)
                for i in range(1, count + 1):
                    self._strm("冰之城墙 - S01E%02d.strm" % i, "f%d" % i, work)
                cfg = self._cfg()
                with mock.patch.object(VS, "cookies",
                                       side_effect=AssertionError("detail must not read cloud credentials")) as creds, \
                     mock.patch.object(VS.v115, "list_dir",
                                       side_effect=AssertionError("detail must not list cloud directories")) as ls, \
                     mock.patch.object(strm_verify, "request_refresh", return_value=True):
                    t0 = time.perf_counter()
                    result = video_manager.VideoManager(cfg).existing_video_map(work)
                    elapsed[label] = time.perf_counter() - t0
                creds.assert_not_called()
                ls.assert_not_called()
                self.assertEqual(bool(result), bool(count))
                self.assertLess(elapsed[label], 0.2, "%s 详情读路径耗时 %.3fs" % (label, elapsed[label]))
        self.assertLess(elapsed["videos"], 10 * max(elapsed["empty"], 0.001) + 0.05)


if __name__ == "__main__":
    unittest.main()
