import unittest
import io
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

    def test_rewritten_and_added_local_strm_invalidate_fresh_cache(self):
        # 生产现场：18:20 核验缓存只有旧 S01E01 记录；之后批量下载把
        # S01E01 改成指向新上传（新 pc/文件名）并新增其余集。缓存仍在 TTL 内，
        # 但本地 strm 集合已变，必须按“不可核验 → 保留本地 strm”处理并重排核验。
        cfg = self._cfg()
        d = self._season()
        ep1 = d / "冰之城墙 - S01E01.strm"
        ep1.write_text("http://anifin.test/v/115/m1~oldpc/冰之城墙 - S01E01.mkv",
                       encoding="utf-8")
        strm_verify.save(cfg, self.WORK, {("115", "m1"): [{
            "season": 1, "episode": 1, "name": "冰之城墙 - S01E01.mkv",
            "size": 100, "path": "/115网盘/视频/动漫/Season 01/冰之城墙 - S01E01.mkv",
            "provider": "115", "fid": "oldfid", "pc": "oldpc", "mount_id": "m1",
        }]})
        ep1.write_text("http://anifin.test/v/115/m1~newpc/冰之城墙 第一季 - S01E01.mkv",
                       encoding="utf-8")
        self._strm("冰之城墙 第一季 - S01E02.strm", "newpc2")
        with mock.patch.object(VS, "cookies",
                               side_effect=AssertionError("detail must not read cloud credentials")) as creds, \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")) as ls, \
             mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        self.assertEqual(sorted(result), [(1, 1), (1, 2)])
        creds.assert_not_called()
        ls.assert_not_called()
        queued.assert_called_once()

    def test_legacy_cache_without_files_signature_keeps_local_and_requeues(self):
        # 旧版缓存没有本地 strm 指纹：不能拿旧快照隐藏本地刚写入的 strm。
        self._strm("冰之城墙 - S01E01.strm", "f1")
        cfg = self._cfg()
        path = Path(strm_verify._cache_path(self.WORK))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"ts": %r, "work": {}, "targets": {"115|m1": [{'
            '"season": 1, "episode": 1, "name": "other.mkv",'
            '"provider": "115", "fid": "other", "pc": "other", "mount_id": "m1"}]}}'
            % time.time(), encoding="utf-8")
        with mock.patch.object(VS, "cookies",
                               side_effect=AssertionError("detail must not read cloud credentials")), \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")), \
             mock.patch.object(strm_verify, "request_refresh", return_value=True) as queued:
            result = video_manager.VideoManager(cfg).existing_video_map(self.WORK)
        self.assertEqual(sorted(result), [(1, 1)])
        queued.assert_called_once()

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


class EpisodeVerificationTests(unittest.TestCase):
    WORK = {"id": "single-episode-work", "title": "冰之城墙", "year": "2026",
            "library": "动漫", "tmdb": "283428"}

    def tearDown(self):
        strm_verify.reset()

    def test_cloud_episode_verification_filters_other_seasons_and_episodes(self):
        cfg = {"video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                                "virtual": "/115网盘/视频"},
               "mounts": [{"id": "m1", "type": "115", "cookies": "ck"}]}
        vm = video_manager.VideoManager(cfg)
        target = cfg["video_target"]
        work = dict(self.WORK)
        with mock.patch.object(vm, "_cloud_work_dirs", return_value=[("title", "workcid")]), \
             mock.patch.object(video_manager.video_store, "cookies", return_value="ck"), \
             mock.patch.object(vm, "_list_115", side_effect=[
                 [{"n": "Season 01", "cid": "s1"}, {"n": "Season 02", "cid": "s2"}],
                 [{"n": "S01E01.mkv", "fid": "f1", "s": 10},
                  {"n": "S01E02.mkv", "fid": "f2", "s": 20}],
             ]):
            result = list(vm._iter_115_records(target, work, season=1, episode=2))
        self.assertEqual([x["episode"] for x in result], [2])
        self.assertEqual([x["name"] for x in result], ["S01E02.mkv"])

    def test_quark_episode_verification_filters_other_seasons_and_episodes(self):
        cfg = {"video_target": {"mount_id": "q1", "type": "quark", "cid": "root",
                                "virtual": "/夸克/视频"},
               "mounts": [{"id": "q1", "type": "quark", "cookies": "ck"}]}
        vm = video_manager.VideoManager(cfg)
        target = cfg["video_target"]
        with mock.patch.object(vm, "_cloud_work_dirs", return_value=[("title", "workcid")]), \
             mock.patch.object(video_manager.video_store, "_require_quark_cookie", return_value="ck"), \
             mock.patch.object(vm, "_list_quark", side_effect=[
                 [{"n": "Season 01", "fid": "s1", "is_dir": True},
                  {"n": "Season 02", "fid": "s2", "is_dir": True}],
                 [{"n": "S01E01.mkv", "fid": "f1", "s": 10, "fc": 1},
                  {"n": "S01E02.mkv", "fid": "f2", "s": 20, "fc": 1}],
             ]) as listed:
            result = list(vm._iter_quark_records(target, dict(self.WORK), season=1, episode=2))
        self.assertEqual([x["episode"] for x in result], [2])
        self.assertEqual([x["name"] for x in result], ["S01E02.mkv"])
        self.assertEqual(listed.call_count, 2)  # never enters Season 02

    def test_local_episode_verification_skips_other_season_and_episode_stats(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "work"
            s1, s2 = folder / "Season 01", folder / "Season 02"
            s1.mkdir(parents=True)
            s2.mkdir()
            f11 = s1 / "冰之城墙 - S01E01.mkv"
            f12 = s1 / "冰之城墙 - S01E02.mkv"
            f22 = s2 / "冰之城墙 - S02E02.mkv"
            for fp in (f11, f12, f22):
                fp.write_bytes(b"video")
            work = dict(self.WORK, path="anime/work")
            target = {"uid": "u1", "path": "/videos", "virtual": "/local/videos"}
            vm = video_manager.VideoManager({})
            real_iterdir = type(folder).iterdir
            real_stat = type(folder).stat
            listed_dirs, stated_files = [], []
            def iterdir(path):
                listed_dirs.append(path)
                return real_iterdir(path)
            def stat(path, *args, **kwargs):
                if path in (f11, f12, f22):
                    stated_files.append(path)
                return real_stat(path, *args, **kwargs)
            with mock.patch.object(video_manager.video_store.drive, "resolve", return_value=folder), \
                 mock.patch.object(type(folder), "iterdir", iterdir), \
                 mock.patch.object(type(folder), "stat", stat):
                result = list(vm._iter_target_records(target, work, season=1, episode=2))
            self.assertEqual([x["name"] for x in result], [f12.name])
            self.assertNotIn(s2, listed_dirs)
            self.assertNotIn(f11, stated_files)
            self.assertNotIn(f22, stated_files)
            self.assertIn(f12, stated_files)

    def test_local_movie_verification_rejects_non_movie_episode_without_scanning(self):
        movie = {"id": "local-movie", "title": "本地电影", "year": "2025", "library": "电影"}
        target = {"uid": "u1", "path": "/videos", "virtual": "/local/videos"}
        vm = video_manager.VideoManager({})
        with mock.patch.object(video_manager.video_store.drive, "resolve",
                               side_effect=AssertionError("movie directory must not be scanned")) as resolve:
            result = list(vm._iter_local_records(target, movie, season=1, episode=2))
        self.assertEqual(result, [])
        resolve.assert_not_called()

    def test_episode_status_flows_from_in_progress_to_success_for_requested_episode(self):
        started = __import__("threading").Event()
        release = __import__("threading").Event()
        seen = []
        def verify(self, work, season=None, episode=None, strict=False):
            seen.append((season, episode))
            started.set()
            release.wait(2)
            return {("115", "m1"): [{"season": season, "episode": episode}]}
        with mock.patch.object(video_manager.VideoManager, "_verified_target_records", verify):
            self.assertTrue(strm_verify.request_episode({}, self.WORK, 2, 7))
            self.assertTrue(started.wait(1))
            state = strm_verify.episode_status(self.WORK, 2, 7)
            self.assertEqual(state["state"], "in_progress")
            self.assertIsNotNone(state.get("updated_at"))
            release.set()
            deadline = time.time() + 1
            while time.time() < deadline:
                state = strm_verify.episode_status(self.WORK, 2, 7)
                if state["state"] != "in_progress":
                    break
                time.sleep(0.01)
        self.assertEqual(state["state"], "success")
        self.assertEqual(seen, [(2, 7)])
        self.assertIsInstance(state["updated_at"], float)

    def _wait_status(self, season, episode, expected):
        deadline = time.time() + 1
        while time.time() < deadline:
            state = strm_verify.episode_status(self.WORK, season, episode)
            if state["state"] != "in_progress":
                break
            time.sleep(0.01)
        self.assertEqual(state["state"], expected)
        self.assertIsInstance(state["updated_at"], float)

    def test_episode_verification_exception_becomes_failed(self):
        def fail(*args, **kwargs):
            raise RuntimeError("cloud failure")
        with mock.patch.object(video_manager.VideoManager, "_verified_target_records", fail):
            self.assertTrue(strm_verify.request_episode({}, self.WORK, 1, 8))
            self._wait_status(1, 8, "failed")

    def test_episode_verification_without_episode_becomes_missing(self):
        with mock.patch.object(video_manager.VideoManager, "_verified_target_records", return_value={}):
            self.assertTrue(strm_verify.request_episode({}, self.WORK, 1, 9))
            self._wait_status(1, 9, "missing")

    def test_clicking_in_progress_episode_again_does_not_start_another_thread(self):
        thread = mock.Mock()
        with mock.patch.object(strm_verify, "_Thread", return_value=thread) as thread_ctor:
            self.assertTrue(strm_verify.request_episode({}, self.WORK, 3, 4))
            self.assertFalse(strm_verify.request_episode({}, self.WORK, 3, 4))
        thread_ctor.assert_called_once()
        thread.start.assert_called_once()
        self.assertEqual(strm_verify.episode_status(self.WORK, 3, 4)["state"], "in_progress")

    def test_episode_thread_start_failure_becomes_failed(self):
        thread = mock.Mock()
        thread.start.side_effect = RuntimeError("thread start failed")
        with mock.patch.object(strm_verify, "_Thread", return_value=thread):
            self.assertFalse(strm_verify.request_episode({}, self.WORK, 3, 5))
        state = strm_verify.episode_status(self.WORK, 3, 5)
        self.assertEqual(state["state"], "failed")
        self.assertIsInstance(state["updated_at"], float)

    def test_work_detail_get_stays_zero_network_and_zero_write(self):
        import main as A
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            work = dict(self.WORK, path="anime/work", seasons=[
                {"season": 1, "episodes": [{"ep": 2, "name": "第二集"}]},
            ])
            season_dir = meta / work["path"] / "Season 01"
            season_dir.mkdir(parents=True)
            (season_dir / "冰之城墙 - S01E02.strm").write_text(
                "http://anifin.test/v/115/m1~f2/video.mkv", encoding="utf-8")
            cfg = {"meta_dir": str(meta), "public_base": "http://anifin.test"}
            handler = object.__new__(A.H)
            handler.path = "/api/work?id=" + work["id"]
            handler.headers = {}
            handler.wfile = io.BytesIO()
            handler.responses = []
            handler.send_response = handler.responses.append
            handler.send_header = lambda *args: None
            handler.end_headers = lambda: None
            with patch.object(A.C, "load", return_value=cfg), \
                 patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None), \
                 patch.object(A.library, "attach_series_fields"), \
                 patch.object(A.library, "attach_season_meta"), \
                 patch.object(A.library, "read_cast", return_value=[]), \
                 patch("platforms.for_work", return_value=[]), \
                 patch("download_sources.episode_sources", return_value={}), \
                 patch("danmaku.files", return_value=set()), \
                 patch("main._work_metadata_root", return_value=str(meta)), \
                 patch.object(strm_verify, "request_refresh", return_value=False), \
                 patch.object(video_manager.video_store, "cookies", side_effect=AssertionError("cookies read")) as cookies, \
                 patch.object(video_manager.video_store.v115, "list_dir", side_effect=AssertionError("cloud listed")) as list_dir, \
                 patch("os.remove", side_effect=AssertionError("file removed")) as remove, \
                 patch("jf_refresh.notify_path", side_effect=AssertionError("JF notified")) as notify:
                A.H.do_GET(handler)
            self.assertEqual(handler.responses, [200])
            cookies.assert_not_called()
            list_dir.assert_not_called()
            remove.assert_not_called()
            notify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
