"""视频下载编排（预检/选源/下单/完成收尾/失败重试）单测。"""
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_manager as DM
import download_sources as DS
import engine
import event_checker
import lazy_drive
import library
import placeholder
import video_manager
import video_store
import videolayout as VL

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40
MAGNET_B = "magnet:?xt=urn:btih:" + "b" * 40


def make_work(**extra):
    work = {
        "id": "abcdef123456", "title": "Test", "library": "动漫", "year": "2026",
        "tmdb": "1", "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
        "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
    }
    work.update(extra)
    return work


def item(ep, group="G1", source="mikan", score=100, ih="b" * 40, season=1, **extra):
    data = {
        "title": f"[{group}] Test - {ep:02d}",
        "release_title": f"[{group}] Test - {ep:02d}",
        "magnet": "magnet:?xt=urn:btih:" + ih,
        "infohash": ih,
        "score": score,
        "season": season,
        "episode": ep,
        "source": source,
        "quality": {"group": group},
    }
    data.update(extra)
    return data


class ValidationAndCreationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.cfg = {
            "meta_dir": str(self.meta), "public_base": "http://example.test",
            "tasks": [], "history": [], "follow": [],
            "storage": {"115": {"cookies": "ck"}},
        }

    def _call(self, args, **cfg_extra):
        cfg = dict(self.cfg, **cfg_extra)
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "offline_add_url", return_value=True), \
             patch.object(DM.C, "load", return_value={"history": []}), \
             patch.object(DM.C, "patch"):
            return DM.add_video_download(cfg, args, log=lambda *a: None), cfg

    def test_add_video_download_rejects_invalid_inputs(self):
        cases = [
            ({"title": "", "url": MAGNET}, "需要 title"),
            ({"title": "Test", "url": ""}, "需要 title"),
            ({"title": "Test", "url": "ftp://example.org/a"}, "下载链接无效"),
            ({"title": "Test", "url": "https://"}, "下载链接无效"),
            ({"title": "Test", "url": "https://x/" + "a" * 16390}, "下载链接无效"),
            ({"title": "Test", "url": "https://x/a\nb"}, "下载链接无效"),
            ({"title": ".", "url": MAGNET}, "标题或年份无效"),
            ({"title": "..", "url": MAGNET}, "标题或年份无效"),
            ({"title": "a/b", "url": MAGNET}, "标题或年份无效"),
            ({"title": "a\\b", "url": MAGNET}, "标题或年份无效"),
            ({"title": "Test", "url": MAGNET, "year": "20x4"}, "标题或年份无效"),
            ({"title": "Test", "url": MAGNET, "library": "音乐"}, "library 只支持"),
            ({"title": "Test", "url": MAGNET, "season": 0}, "季数或集数无效"),
            ({"title": "Test", "url": MAGNET, "season": 1000}, "季数或集数无效"),
            ({"title": "Test", "url": MAGNET, "episode": 0}, "季数或集数无效"),
            ({"title": "Test", "url": MAGNET, "episode": 10000}, "季数或集数无效"),
        ]
        for args, needle in cases:
            with self.subTest(args=args):
                r, cfg = self._call(args)
                self.assertFalse(r["ok"], r)
                self.assertIn(needle, r["error"])
                self.assertEqual(cfg["tasks"], [])

    def test_add_video_download_reports_target_problem_before_writes(self):
        cfg = dict(self.cfg)
        with patch.object(video_store, "target_error", return_value="请先选择视频目录"), \
             patch.object(library, "scan") as scan:
            r = DM.add_video_download(cfg, {"title": "Test", "url": MAGNET})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "请先选择视频目录")
        scan.assert_not_called()
        self.assertFalse(self.meta.exists())

    def test_add_video_download_creates_season_separated_dirs_and_nfo(self):
        args = {
            "title": "New <Show>", "url": MAGNET, "library": "动漫", "year": "2026",
            "tmdb": "99", "plot": "A & B", "season": 2, "episode": 3,
        }
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir") as ensure, \
             patch.object(library, "invalidate"), \
             patch.object(engine, "offline_add_url", return_value=True):
            r = DM.add_video_download(self.cfg, args, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        rel = "动漫/2026年-春季番/New <Show> (2026)"
        self.assertEqual(r["rel"], rel)
        self.assertEqual(r["work"], hashlib.sha1(rel.encode()).hexdigest()[:12])
        root = self.meta / rel
        self.assertTrue((root / "Season 02").is_dir())
        self.assertFalse((root / "Season 01").exists())
        nfo = (root / "tvshow.nfo").read_text(encoding="utf-8")
        self.assertIn("New &lt;Show&gt;", nfo)
        self.assertIn("A &amp; B", nfo)
        self.assertIn('uniqueid type="tmdb"', nfo)
        self.assertIn(">99<", nfo)
        ensure.assert_called_once()
        self.assertEqual(ensure.call_args.args[2], 2)
        task = self.cfg["tasks"][0]
        self.assertEqual((task["season"], task["ep"]), (2, 3))
        self.assertEqual(task["library"], "动漫")
        self.assertEqual(task["layout"]["title"], "New <Show>")
        self.assertEqual(task["source_url"], MAGNET)
        self.assertEqual(task["task_state"], "queued")
        self.assertEqual(task["hash"], "a" * 40)

    def test_add_video_download_creates_movie_nfo_without_season_dir(self):
        args = {"title": "Demo", "url": MAGNET, "library": "电影", "year": "2024"}
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir") as ensure, \
             patch.object(library, "invalidate"), \
             patch.object(engine, "offline_add_url", return_value=True):
            r = DM.add_video_download(self.cfg, args, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        root = self.meta / r["rel"]
        self.assertTrue((root / "movie.nfo").is_file())
        self.assertFalse((root / "Season 01").exists())
        self.assertIsNone(ensure.call_args.args[2])

    def test_add_video_download_reuses_scanned_work_and_normalizes_title(self):
        work = make_work(title="Test Show", path="动漫/2026年-春季番/Test Show (2026) {tmdb-1}")
        args = {"title": " test-show ", "url": MAGNET, "library": "动漫", "year": "2026",
                "season": 1, "episode": 2}
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[work]), \
             patch.object(DM.VL, "ensure_work_dir") as ensure, \
             patch.object(library, "invalidate"), \
             patch.object(engine, "offline_add_url", return_value=True):
            r = DM.add_video_download(self.cfg, args, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["work"], work["id"])
        self.assertEqual(r["rel"], work["path"])
        self.assertFalse((self.meta / "动漫/2026年-春季番/test-show (2026)").exists())
        ensure.assert_not_called()

    def test_add_video_download_dedupes_active_tasks_only(self):
        args = {"title": "Demo", "url": MAGNET, "library": "电影", "year": "2024"}
        cfg = dict(self.cfg, tasks=[{"hash": "a" * 40, "source_url": MAGNET, "title": "old"}])
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "_video_targets", return_value=[]), \
             patch.object(engine, "offline_add_url") as offline:
            r = DM.add_video_download(cfg, args, log=lambda *a: None)
        self.assertTrue(r["ok"])
        self.assertTrue(r["duplicate"])
        self.assertEqual(r["task"]["title"], "old")
        offline.assert_not_called()
        # 历史记录不参与拦截（由现有 test_download_manager 覆盖），这里验证 URL 去重。
        cfg2 = dict(self.cfg, tasks=[{"hash": "", "source_url": "https://x/a", "title": "old"}])
        args2 = {"title": "Demo", "url": "https://x/a", "library": "电影", "year": "2024"}
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "_video_targets", return_value=[]), \
             patch.object(engine, "offline_add_url", return_value=True):
            r2 = DM.add_video_download(cfg2, args2, log=lambda *a: None)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["duplicate"])

    def test_add_video_download_batch_task_fields_and_single_queue(self):
        batch_url = "magnet:?xt=urn:btih:" + "b" * 40
        args = {"title": "Test", "url": batch_url, "library": "动漫", "year": "2026",
                "season": 1, "episode": 1, "batch": True,
                "episode_range": None, "batch_episodes": [1, 2]}
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "offline_add_url", return_value=True):
            r1 = DM.add_video_download(self.cfg, args, log=lambda *a: None)
            r2 = DM.add_video_download(
                self.cfg, dict(args, episode=2), log=lambda *a: None)
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r1["task"]["batch"])
        self.assertIsNone(r1["task"]["episode_range"])
        self.assertEqual(r1["task"]["batch_episodes"], [1, 2])
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(len(self.cfg["tasks"]), 1)

    def test_add_video_download_requires_target_or_115_cookie(self):
        cfg = dict(self.cfg, storage={})
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]):
            r = DM.add_video_download(cfg, {"title": "Demo", "url": MAGNET, "library": "电影"})
        self.assertFalse(r["ok"])
        self.assertIn("请配置懒猫网盘视频目录或登录 115", r["error"])
        self.assertEqual(cfg["tasks"], [])

    def test_add_video_download_local_target_records_submission(self):
        target = {"uid": "u", "path": "/videos", "source": "/下载"}
        local = {"downloader_id": "d" * 32, "destination": target, "storage_role": "primary"}
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "_video_targets", return_value=[("primary", target)]), \
             patch.object(engine, "_submit_video_target", return_value=local) as submit:
            r = DM.add_video_download(self.cfg, {"title": "Demo", "url": MAGNET,
                                                 "library": "电影"}, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        submit.assert_called_once()
        task = self.cfg["tasks"][0]
        self.assertEqual(task["downloader_id"], "d" * 32)
        self.assertEqual(task["storage_role"], "primary")
        self.assertEqual(task["task_state"], "queued")

    def test_add_video_download_115_only_submission_and_failure(self):
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "_video_targets", return_value=[]), \
             patch.object(engine, "offline_add_url", return_value=True) as offline:
            r = DM.add_video_download(self.cfg, {"title": "Demo", "url": "https://x/a.mp4",
                                                 "library": "电影"}, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        offline.assert_called_once()
        task = self.cfg["tasks"][0]
        self.assertEqual(task["hash"], "")
        self.assertEqual(task["match_name"], "Demo")
        cfg2 = dict(self.cfg, tasks=[])
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "_video_targets", return_value=[]), \
             patch.object(engine, "offline_add_url", return_value=False):
            r2 = DM.add_video_download(cfg2, {"title": "Demo", "url": MAGNET, "library": "电影"})
        self.assertFalse(r2["ok"])
        self.assertIn("115 离线添加失败", r2["error"])

    def test_add_video_download_allow_multi_version_skips_precheck(self):
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch.object(engine, "_video_targets", return_value=[]), \
             patch.object(engine, "offline_add_url", return_value=True), \
             patch.object(video_manager.VideoManager, "check_existing_video") as check:
            r = DM.add_video_download(
                self.cfg, {"title": "Demo", "url": MAGNET, "library": "电影",
                           "allow_multi_version": True}, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        check.assert_not_called()
        self.assertEqual(len(self.cfg["tasks"]), 1)

    def test_add_video_download_precheck_existing_video_repairs_placeholder_strm(self):
        work = make_work()
        season = self.meta / work["path"] / "Season 01"
        season.mkdir(parents=True)
        strm = season / "Test - S01E01.strm"
        strm.write_text("http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        cfg = dict(self.cfg, video_target={"mount_id": "m1", "type": "115", "cid": "root",
                                           "virtual": "/115网盘/视频"},
                   mounts=[{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}])
        linked = {"name": "Test - S01E01.mkv", "fid": "f1", "pc": "p1", "size": 321,
                  "mount_id": "m1", "provider": "115"}
        patched = []
        history = [
            {"work": work["id"], "season": 1, "ep": 1, "status": "done",
             "preexisting": True, "download_type": "115"},
            {"work": work["id"], "season": 1, "ep": 1, "status": "done",
             "download_type": "bili_115", "bili_job": "bj1", "bili_kind": "115"},
        ]
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[work]), \
             patch.object(library, "invalidate"), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          return_value=(True, linked)), \
             patch.object(DM.VL, "ensure_work_dir"), \
             patch("videolayout.ensure_work_dir"), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch.object(DM.C, "load", return_value={"history": history}), \
             patch.object(DM.C, "patch", side_effect=lambda d: patched.append(d)):
            r = DM.add_video_download(cfg, {"title": "Test", "url": MAGNET, "library": "动漫",
                                            "year": "2026", "season": 1, "episode": 1},
                                      log=lambda *a: None)
        self.assertTrue(r["ok"])
        self.assertTrue(r["duplicate"])
        self.assertEqual(Path(r["strm"]), strm)
        self.assertIn("/v/115/m1~p1/Test%20-%20S01E01.mkv", strm.read_text(encoding="utf-8"))
        self.assertEqual(cfg["tasks"], [])
        self.assertTrue(patched)
        self.assertEqual(len(patched[-1]["history"]), 2)
        existing = patched[-1]["history"][0]
        self.assertTrue(existing["preexisting"])
        self.assertEqual(existing["download_type"], "bili_115")

    def test_add_video_download_precheck_existing_quark_video_repairs_quark_strm(self):
        work = make_work()
        season = self.meta / work["path"] / "Season 01"
        season.mkdir(parents=True)
        strm = season / "Test - S01E01.strm"
        strm.write_text("http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        cfg = dict(self.cfg, video_target={"mount_id": "mq", "type": "quark", "cid": "root",
                                           "virtual": "/夸克/视频"},
                   mounts=[{"id": "mq", "type": "quark", "name": "夸克", "cookies": "qk"}])
        linked = {"name": "Test - S01E01.mkv", "fid": "qf1", "pc": "qp1", "size": 88,
                  "mount_id": "mq", "provider": "quark"}
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[work]), \
             patch.object(library, "invalidate"), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          return_value=(True, linked)), \
             patch("videolayout.ensure_work_dir"), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch.object(DM.C, "load", return_value={"history": []}), \
             patch.object(DM.C, "patch"):
            r = DM.add_video_download(cfg, {"title": "Test", "url": MAGNET, "library": "动漫",
                                            "year": "2026", "season": 1, "episode": 1},
                                      log=lambda *a: None)
        self.assertTrue(r["duplicate"])
        self.assertIn("/v/quark/mq~qp1/", strm.read_text(encoding="utf-8"))

    def test_add_video_download_precheck_error_and_missing_metadata_path(self):
        cfg = dict(self.cfg, video_target={"mount_id": "m1", "type": "115", "cid": "root"})
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          side_effect=ValueError("boom")):
            r = DM.add_video_download(cfg, {"title": "Demo", "url": MAGNET,
                                            "library": "电影", "year": "2024"})
        self.assertFalse(r["ok"])
        self.assertIn("检查视频目录失败：boom", r["error"])
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          return_value=(True, {"fid": "f1", "provider": "115"})), \
             patch.object(DM.C, "load", return_value={"history": []}), \
             patch.object(DM.C, "patch"):
            r2 = DM.add_video_download(cfg, {"title": "Demo", "url": MAGNET,
                                             "library": "电影", "year": "2024"})
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["strm"], "")


class DetachedSourceRefreshTest(unittest.TestCase):
    def setUp(self):
        with DM._SOURCE_REFRESH_LOCK:
            DM._SOURCE_REFRESH_STATE.clear()

    def tearDown(self):
        with DM._SOURCE_REFRESH_LOCK:
            DM._SOURCE_REFRESH_STATE.clear()

    def test_empty_sidecar_refresh_persists_then_automatically_enqueues_download(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = make_work()
        (Path(tmp.name) / work["path"] / "Season 01").mkdir(parents=True)
        cfg = {"meta_dir": tmp.name, "follow": [], "tasks": [], "history": []}
        candidate = {"title": "[G1] Test - S01E01", "season": 1, "episode": 1,
                     "source": "mikan", "score": 100, "infohash": "e" * 40,
                     "magnet": "magnet:?xt=urn:btih:" + "e" * 40}
        queued = threading.Event()
        release_refresh = threading.Event()
        added = []

        def collect(*_args, **_kwargs):
            release_refresh.wait(2)
            return [candidate]

        def fake_add(_cfg, args, log=None):
            added.append(args)
            queued.set()
            return {"ok": True, "task": {"work": work["id"], "season": 1, "ep": 1}}

        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_SOURCE_REFRESH_STATE", {}), \
             patch.object(DM, "_engine", return_value=engine), \
             patch.object(engine, "collect_sources", side_effect=collect), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(library, "catalog_entry", return_value=work), \
             patch.object(library, "get", return_value=work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False), \
             patch.object(DM.C, "load", return_value=cfg), \
             patch.object(DM.C, "patch"), \
             patch.object(event_checker, "download_requested"):
            self.assertTrue(DM._refresh_sources_detached(
                cfg, work["id"], work, 1, 1, fallback=True))
            immediate = DM.enqueue_trial_episode(cfg, work["id"], 1, 1)
            self.assertTrue(immediate["ok"], immediate)
            self.assertTrue(immediate.get("refreshing"))
            release_refresh.set()
            self.assertTrue(queued.wait(3), "refresh did not automatically enqueue fresh source")
            sidecar = Path(tmp.name) / work["path"] / "Season 01" / "S01E01.sources.json"
            self.assertTrue(sidecar.is_file())
            self.assertEqual(len(json.loads(sidecar.read_text(encoding="utf-8"))["sources"]), 1)
            self.assertEqual(added[0]["episode"], 1)
            self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "e" * 40))
            deadline = time.monotonic() + 2
            while DM.source_refresh_state(work["id"], 1, 1).get("status") == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(DM.source_refresh_state(work["id"], 1, 1)["status"], "queued")

    def test_empty_sidecar_returns_refreshing_state_instead_of_missing_source(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = make_work()
        meta = Path(tmp.name)
        (meta / work["path"] / "Season 01").mkdir(parents=True)
        cfg = {"meta_dir": tmp.name, "tasks": [], "history": [], "follow": []}
        key = (work["id"], 1, 1)
        DM._SOURCE_REFRESH_STATE[key] = {"status": "running", "current": "正在搜索可用来源"}
        self.addCleanup(DM._SOURCE_REFRESH_STATE.pop, key, None)
        with patch.object(library, "catalog_entry", return_value=work), \
             patch.object(library, "get", return_value=work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(DM.C, "load", return_value={"tasks": []}):
            result = DM.enqueue_trial_episode(cfg, work["id"], 1, 1)
        self.assertTrue(result["ok"])
        self.assertTrue(result["refreshing"])
        self.assertIn("来源刷新", result["message"])

    def test_detached_source_search_timeout_becomes_terminal_failure(self):
        work = make_work()
        cfg = {"meta_dir": tempfile.gettempdir(), "follow": [], "tasks": [], "history": []}
        release = threading.Event()
        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_SOURCE_REFRESH_WAITERS", {}), \
             patch.object(DM, "_SOURCE_REFRESH_STATE", {}), \
             patch.object(DM, "SOURCE_REFRESH_SEARCH_TIMEOUT", 0.02), \
             patch.object(DM, "_engine", return_value=engine), \
             patch.object(engine, "collect_sources", side_effect=lambda *_a, **_k: release.wait(1) or []):
            self.assertTrue(DM._refresh_sources_detached(
                cfg, work["id"], work, 1, 1, fallback=True))
            deadline = time.monotonic() + 2
            state = DM.source_refresh_state(work["id"], 1, 1)
            while state.get("status") == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
                state = DM.source_refresh_state(work["id"], 1, 1)
            self.assertEqual(state.get("status"), "failed")
            self.assertIn("超时", state.get("error", ""))
            release.set()

    def test_source_refresh_state_closes_orphaned_and_expires_terminal_rows(self):
        key = ("orphan", 1, 2)
        old_running = time.time() - DM.SOURCE_REFRESH_SEARCH_TIMEOUT - 31
        old_failed = time.time() - DM.SOURCE_REFRESH_STATE_RETENTION - 1
        DM._SOURCE_REFRESH_STATE[key] = {"status": "running", "updated": old_running}
        terminal = ("old", 1, 1)
        DM._SOURCE_REFRESH_STATE[terminal] = {"status": "failed", "updated": old_failed}
        rows = dict(DM.source_refresh_records())
        self.assertEqual(rows[key]["status"], "failed")
        self.assertIn("超时", rows[key]["error"])
        self.assertNotIn(terminal, rows)
        # Refresh state is process-local; a restart starts with an empty registry.
        with DM._SOURCE_REFRESH_LOCK:
            DM._SOURCE_REFRESH_STATE.clear()
        self.assertEqual(DM.source_refresh_records(), [])

    def test_placeholder_reports_refresh_progress_and_terminal_failure(self):
        work = make_work()
        cfg = {"meta_dir": tempfile.gettempdir(), "tasks": [], "follow": []}
        with patch.object(library, "catalog_entry", return_value=work), \
             patch.object(library, "get", return_value=work), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(video_manager.VideoManager, "source_refresh_state", return_value={
                 "status": "running", "done": 2, "total": 5,
                 "current": "正在搜索可用来源"}):
            info = placeholder.status_for(cfg, work["id"], 1, 1)
        self.assertIn("已触发来源刷新，正在刷新（2/5）", info["text"])
        with patch.object(library, "catalog_entry", return_value=work), \
             patch.object(library, "get", return_value=work), \
             patch.object(placeholder, "_find_real_url", return_value=""), \
             patch.object(video_manager.VideoManager, "source_refresh_state", return_value={
                 "status": "failed", "error": "来源刷新完成，未找到可下载的这一集片源"}):
            info = placeholder.status_for(cfg, work["id"], 1, 1)
        self.assertIn("来源刷新完成，但未能开始下载", info["text"])
        self.assertNotIn("未找到这一集的片源", info["text"])

    def test_persist_live_sources_merges_dedupes_and_sets_default_group(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = make_work()
        rel = work["path"]
        d = Path(tmp.name) / rel / "Season 01"
        d.mkdir(parents=True)
        ih1, ih2, ih3, ih4 = "1" * 40, "2" * 40, "3" * 40, "4" * 40
        legacy = {"season": 1, "episode": 1, "default_index": 0, "sources": [
            {"title": "[G2] Test - 01", "size": 123,
             "torrent": f"https://mikanime.tv/Download/20240101/{ih2}.torrent",
             "season": 1, "episode": 1},
            {"title": "[G2] Test - 01", "size": 123,
             "torrent": f"https://mikanani.me/Download/20240101/{ih2}.torrent",
             "season": 1, "episode": 1},
        ]}
        ep2_legacy = {"season": 1, "episode": 2, "default_index": 0, "sources": [
            {"title": "[G2] Test - 02", "score": 50,
             "torrent": f"https://mikanime.tv/Download/20240102/{ih4}.torrent",
             "season": 1, "episode": 2},
            {"title": "[G1] Test - 02", "score": 200,
             "torrent": f"https://mikanime.tv/Download/20240102/{ih3}.torrent",
             "season": 1, "episode": 2},
        ]}
        (d / "S01E01.sources.json").write_text(
            json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        (d / "S01E02.sources.json").write_text(
            json.dumps(ep2_legacy, ensure_ascii=False), encoding="utf-8")
        live = [
            {"title": "[G1] Test - 01", "score": 200,
             "torrent": f"https://mikanime.tv/Download/20240101/{ih1}.torrent",
             "season": 1, "episode": 1},
            {"title": "[G1] Test - 01", "score": 200,
             "torrent": f"https://mikanani.me/Download/20240101/{ih1}.torrent",
             "season": 1, "episode": 1},
            {"title": "[G2] Test - 01", "score": 50,
             "torrent": f"https://mikanime.tv/Download/20240101/{ih2}.torrent",
             "season": 1, "episode": 1, "infohash": ih2},
        ]
        DM._persist_live_sources(work, tmp.name, rel, 1, live)
        ep1 = json.loads((d / "S01E01.sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ep1["sources"]), 2)
        g2 = next(s for s in ep1["sources"]
                  if "[G2]" in (s.get("title") or s.get("release_title") or ""))
        self.assertEqual(g2.get("size"), 123)
        self.assertEqual(g2.get("infohash"), ih2)
        g1_idx = next(i for i, s in enumerate(ep1["sources"])
                      if "[G1]" in (s.get("title") or s.get("release_title") or ""))
        self.assertEqual(ep1["default_index"], g1_idx)
        self.assertEqual(ep1["default_index"], 1)
        ep2 = json.loads((d / "S01E02.sources.json").read_text(encoding="utf-8"))
        self.assertEqual(len(ep2["sources"]), 2)
        # Untouched episode must also be realigned to the season default group.
        self.assertEqual(ep2["default_index"], 1)
        self.assertEqual(engine._item_group(ep2["sources"][ep2["default_index"]]), "G1")

    def test_refresh_persists_title_parsed_episode_with_fallback(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ready = threading.Event()
        work = make_work()
        candidate = {"title": "[G1] Test - 01 [1080p]", "magnet": "magnet:?xt=urn:btih:" + "d" * 40,
                     "infohash": "d" * 40, "season": 1, "source": "mikan"}

        class FakeEngine:
            @staticmethod
            def collect_sources(*args, **kwargs):
                time.sleep(0.03)
                return [candidate]

            @staticmethod
            def _normalize_season_items(items, _work, _season):
                return items

        def fallback(*args, **kwargs):
            ready.set()
            return {"ok": True}

        cfg = {"meta_dir": tmp.name, "follow": []}
        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_engine", return_value=FakeEngine), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM, "enqueue_trial_episode", side_effect=fallback) as retry:
            self.assertTrue(DM._refresh_sources_detached(
                cfg, work["id"], work, 1, 1, fallback=True))
            self.assertTrue(ready.wait(2), "detached refresh did not finish")
            sidecar = Path(tmp.name) / work["path"] / "Season 01" / "S01E01.sources.json"
            self.assertTrue(sidecar.is_file())
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(saved["episode"], 1)
            self.assertEqual(saved["sources"][0]["infohash"], "d" * 40)
            retry.assert_called_once()

    def test_refresh_is_detached_persists_and_retries_with_fresh_sidecar(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ready = threading.Event()
        work = make_work()
        candidate = item(1, ih="c" * 40)

        class FakeEngine:
            @staticmethod
            def collect_sources(*args, **kwargs):
                time.sleep(0.03)
                return [candidate]

            @staticmethod
            def _normalize_season_items(items, _work, _season):
                return items

        def fallback(*args, **kwargs):
            ready.set()
            return {"ok": True}

        cfg = {"meta_dir": tmp.name, "follow": []}
        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_engine", return_value=FakeEngine), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM, "enqueue_trial_episode", side_effect=fallback) as retry:
            self.assertTrue(DM._refresh_sources_detached(
                cfg, work["id"], work, 1, 1, fallback=True))
            self.assertTrue(ready.wait(2), "detached refresh did not finish")
            sidecar = Path(tmp.name) / work["path"] / "Season 01" / "S01E01.sources.json"
            self.assertTrue(sidecar.is_file())
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(saved["sources"][0]["infohash"], "c" * 40)
            retry.assert_called_once()

    def test_refresh_runs_when_monotonic_clock_below_ttl(self):
        """Fresh VM/container boot (monotonic < TTL) must not block first detached refresh."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        done = threading.Event()
        work = make_work()

        class FakeEngine:
            @staticmethod
            def collect_sources(*args, **kwargs):
                done.set()
                return []

            @staticmethod
            def _normalize_season_items(items, _work, _season):
                return items

        cfg = {"meta_dir": tmp.name, "follow": []}
        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM.time, "monotonic", return_value=5.0), \
             patch.object(DM, "_engine", return_value=FakeEngine):
            self.assertTrue(DM._refresh_sources_detached(
                cfg, work["id"], work, 1, 1, fallback=False))
            self.assertTrue(done.wait(2), "detached refresh did not run when monotonic < TTL")
            key = DM._source_refresh_key(work["id"], 1)
            for _ in range(200):
                with DM._SOURCE_REFRESH_LOCK:
                    if key not in DM._SOURCE_REFRESH_ACTIVE:
                        break
                time.sleep(0.01)
            # Immediate second call within TTL is still throttled by cooldown.
            self.assertFalse(DM._refresh_sources_detached(
                cfg, work["id"], work, 1, 1, fallback=False))


class SourceSeasonAndTrialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.work = make_work(seasons=[
            {"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]},
            {"season": 2, "episodes": [{"ep": 1}, {"ep": 2}]},
        ])
        (self.meta / self.work["path"] / "Season 01").mkdir(parents=True)
        (self.meta / self.work["path"] / "Season 02").mkdir(parents=True)
        self.cfg = {"meta_dir": str(self.meta), "tasks": [], "history": [], "follow": []}

    def test_download_action_refreshes_bilibili_sources(self):
        cfg = dict(self.cfg, sources={"bilibili": {"cookies": "ck"}},
                   follow=[{"id": self.work["id"], "channels": ["bilibili"]}])
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False) as expand, \
             patch.object(engine, "collect_sources", return_value=[]) as collect:
            result = DM.download_source_season(
                cfg, self.work["id"], season=1, source="bilibili", group="B站")
        self.assertFalse(result["ok"])
        expand.assert_called_once()
        collect.assert_called_once()

    def test_playback_action_expands_bilibili_sources_before_selection(self):
        cfg = dict(self.cfg, sources={"bilibili": {"cookies": "ck"}})
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False) as expand, \
             patch.object(DM.C, "load", return_value={"tasks": []}):
            result = DM.enqueue_trial_episode(
                cfg, self.work["id"], season=1, episode=1, _refresh=False)
        self.assertFalse(result["ok"])
        expand.assert_called_once()

    def test_download_source_season_filters_source_group_and_best_score(self):
        side = [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            item(1, group="G1", source="mikan", score=500, ih="2" * 40),
            item(2, group="G1", source="mikan", score=200, ih="3" * 40),
            item(2, group="G2", source="mikan", score=900, ih="4" * 40),
            item(1, group="G1", source="dmhy", score=999, ih="5" * 40),
        ]
        added = []
        def fake_add(cfg, args, log=None):
            added.append(args)
            return {"ok": True, "task": {"ep": args["episode"]}}
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(DM.C, "update") as upd:
            r = DM.download_source_season(self.cfg, self.work["id"], season=1,
                                          source="mikan", group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["added"], 2)
        self.assertEqual(r["episodes"], [1, 2])
        self.assertEqual(r["errors"], [])
        self.assertEqual([a["episode"] for a in added], [1, 2])
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "2" * 40))
        self.assertTrue(added[1]["url"].startswith("magnet:?xt=urn:btih:" + "3" * 40))
        for a in added:
            self.assertEqual(a["season"], 1)
            self.assertEqual(a["work_id"], self.work["id"])
            self.assertEqual(a["rel"], self.work["path"])
            self.assertTrue(a["allow_multi_version"])
        upd.assert_called_once()

    def test_download_source_season_falls_back_to_runtime_collect(self):
        side = []
        collected = [
            {"title": "[G1] Test - S01E01", "ep": 1, "season": 1, "source": "mikan",
             "magnet": "magnet:?xt=urn:btih:" + "c" * 40, "score": 10,
             "quality": {"group": "G1"}},
        ]
        added = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "collect_sources", return_value=collected) as collect, \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or {"ok": True}), \
             patch.object(DM.C, "update"):
            r = DM.download_source_season(self.cfg, self.work["id"], season=1,
                                          group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        collect.assert_called_once()
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "c" * 40))

    def test_download_source_season_does_not_queue_direct_bili_episodes(self):
        side = [{"source": "bilibili", "episode": ep, "season": 1,
                 "release_title": f"[4K] 第{ep}集", "direct": True,
                 "quality": {"group": "B站"},
                 "bili_ep": {"bvid": "BVmultipart", "page": ep,
                             "cid": 9000 + ep, "ep_id": 0}}
                for ep in (1, 2)]
        queued = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(DM, "enqueue_trial_episode",
                          side_effect=lambda cfg, wid, **kw:
                          queued.append(kw["episode"]) or {"ok": True}), \
             patch.object(DM.C, "update"):
            result = DM.download_source_season(self.cfg, self.work["id"], season=1,
                                               source="bilibili", group="B站",
                                               log=lambda *a: None)
        self.assertFalse(result["ok"])
        self.assertEqual(queued, [])

    def test_download_source_season_sidecar_season_is_preserved(self):
        # sidecar 只在顶层写 season/episode，源条目自身没有；不能把第二季混进第一季。
        rel = self.work["path"]
        for sn, score, ih in ((1, 900, "d" * 40), (2, 100, "e" * 40)):
            folder = self.meta / rel / f"Season {sn:02d}"
            folder.mkdir(parents=True, exist_ok=True)
            obj = {
                "schema": 1, "work_id": self.work["id"], "season": sn, "episode": 1,
                "default_index": 0,
                "sources": [{"source": "mikan", "release_title": f"[G1] Test - S{sn:02d}E01",
                             "magnet": "magnet:?xt=urn:btih:" + ih, "score": score}],
            }
            (folder / f"Test - S{sn:02d}E01.sources.json").write_text(
                json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        added = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or {"ok": True}), \
             patch.object(DM.C, "update"):
            r = DM.download_source_season(self.cfg, self.work["id"], season=2,
                                          group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["season"], 2)
        self.assertEqual(added[0]["episode"], 1)
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "e" * 40))

    def test_download_source_season_maps_absolute_episode_numbers(self):
        side = [item(3, season=2, group="G1", source="mikan", score=50, ih="f" * 40)]
        added = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or {"ok": True}), \
             patch.object(DM.C, "update"):
            r = DM.download_source_season(self.cfg, self.work["id"], season=2,
                                          group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(added[0]["episode"], 1)

    def test_download_source_season_error_branches(self):
        with patch.object(library, "get", return_value=self.work):
            r = DM.download_source_season(self.cfg, self.work["id"], season="x")
            self.assertFalse(r["ok"])
            self.assertIn("无效的季号", r["error"])
        with patch.object(library, "get", return_value=None), \
             patch.object(library, "catalog_entry", return_value=None):
            r = DM.download_source_season(self.cfg, "missing", season=1)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"], "找不到作品")
        with patch.object(library, "get", return_value=dict(self.work, path="")):
            r = DM.download_source_season(self.cfg, self.work["id"], season=1)
            self.assertFalse(r["ok"])
            self.assertIn("作品缺少元数据路径", r["error"])
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(engine, "collect_sources", return_value=[]):
            r = DM.download_source_season(self.cfg, self.work["id"], season=1)
            self.assertFalse(r["ok"])
            self.assertIn("该来源没有可用片源", r["error"])
        side = [item(1, group="G1", source="mikan", score=1, ih="1" * 40)]
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "add_video_download",
                          return_value={"ok": False, "error": "bad"}):
            r = DM.download_source_season(self.cfg, self.work["id"], season=1,
                                          group="G1", log=lambda *a: None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["errors"], ["E1:bad"])
        self.assertEqual(r["error"], "未能加入任何集")

    def test_download_source_season_ensures_meta_reference_when_dir_missing(self):
        work = make_work(path="动漫/缺失目录/Test (2026)")
        side = [item(1, group="G1", source="mikan", score=1, ih="1" * 40)]
        with patch.object(library, "get", return_value=work), \
             patch.object(library, "catalog_entry", return_value=None), \
             patch("follow_ops.ensure_meta_reference",
                   return_value={"ok": False, "error": "引用失败"}) as ensure, \
             patch.object(DM.DS, "sources_for_work", return_value=side):
            r = DM.download_source_season(self.cfg, work["id"], season=1,
                                          group="G1", log=lambda *a: None)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "引用失败")
        ensure.assert_called_once()

    def test_download_source_season_keeps_single_priority_over_whole_batch(self):
        side = [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            item(2, group="G1", source="mikan", score=100, ih="2" * 40),
            {"title": "[G1] Test 整季合集", "release_title": "[G1] Test 整季合集",
             "magnet": "magnet:?xt=urn:btih:" + "b" * 40, "infohash": "b" * 40,
             "score": 900, "season": 1, "source": "mikan", "batch": True,
             "episode_range": None, "quality": {"group": "G1"}},
        ]
        added = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or {"ok": True}), \
             patch.object(DM.C, "update"):
            r = DM.download_source_season(self.cfg, self.work["id"], season=1,
                                          group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual([a["episode"] for a in added], [1, 2])
        self.assertTrue(all(not a.get("batch") for a in added))
        self.assertEqual(r["batch_tasks"], 0)

    def test_download_source_season_falls_back_to_batch_once(self):
        self.work["seasons"] = [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}, {"ep": 3}]}]
        side = [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            {"title": "[G1] Test [01-03 合集]", "release_title": "[G1] Test [01-03 合集]",
             "magnet": "magnet:?xt=urn:btih:" + "b" * 40, "infohash": "b" * 40,
             "score": 500, "season": 1, "source": "mikan", "batch": True,
             "episode_range": [1, 3], "quality": {"group": "G1"}},
        ]
        added = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or {"ok": True}), \
             patch.object(DM.C, "update"):
            r = DM.download_source_season(self.cfg, self.work["id"], season=1,
                                          group="G1", log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["batch_tasks"], 1)
        self.assertEqual(len(added), 2)
        singles = [a for a in added if not a.get("batch")]
        batches = [a for a in added if a.get("batch")]
        self.assertEqual([a["episode"] for a in singles], [1])
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]["episode"], 2)
        self.assertEqual(batches[0]["episode_range"], [1, 3])
        self.assertEqual(batches[0]["batch_episodes"], [1, 2, 3])
        self.assertTrue(batches[0]["url"].startswith("magnet:?xt=urn:btih:" + "b" * 40))
        self.assertEqual(r["episodes"], [1, 2, 3])

    def test_enqueue_trial_episode_prefers_single_episode_over_batch(self):
        side = [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            {"title": "[G1] Test 合集", "release_title": "[G1] Test 合集",
             "magnet": "magnet:?xt=urn:btih:" + "f" * 40, "infohash": "f" * 40,
             "score": 900, "season": 1, "source": "mikan", "batch": True,
             "episode_range": None, "quality": {"group": "G1"}},
        ]
        added = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": {"work": self.work["id"], "ep": 1}}), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM.C, "patch"), \
             patch("video_events.wake"):
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1,
                                         log=lambda *a: None, trial=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(added), 1)
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "1" * 40))
        self.assertFalse(added[0].get("batch"))

    def test_enqueue_trial_episode_resolves_torrent_without_infohash_in_default_group(self):
        side = [{"title": "[G1] Test - 01 [1080p]", "release_title": "[G1] Test - 01 [1080p]",
                 "torrent_url": "https://example.test/episode.torrent", "episode": 1,
                 "season": 1, "source": "mikan", "score": 100,
                 "quality": {"group": "G1"}}]
        added = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "_resolve_infohash", return_value="2" * 40) as resolve, \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": {"work": self.work["id"], "ep": 1}}), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM.C, "patch"), \
             patch("video_events.wake"):
            result = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1,
                                              log=lambda *a: None, _refresh=False)
        self.assertTrue(result["ok"], result)
        resolve.assert_called_once()
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "2" * 40))

    def test_enqueue_trial_episode_ignores_bilibili_direct_source(self):
        side = [{"source": "bilibili", "episode": 2, "season": 1,
                 "release_title": "[4K] 第2集 P2", "direct": True,
                 "quality": {"group": "B站"},
                 "bili_ep": {"bvid": "BVmultipart", "page": 2,
                             "cid": 9002, "ep_id": 0}}]
        started = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "_bili_storage_target",
                          return_value=("video_target", {"uid": "u", "path": "videos"}, "local")), \
             patch.object(engine, "_bili_dest_path",
                          return_value=(str(self.root / "ep2.mp4"), "videos/ep2.mp4")), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda cfg, task, cookies, log=None: started.append(task)), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM.C, "patch"), \
             patch("video_events.wake"):
            result = DM.enqueue_trial_episode(self.cfg, self.work["id"], season=1, episode=2,
                                              log=lambda *a: None, trial=False, _refresh=False)
        self.assertFalse(result["ok"])
        self.assertIn("未找到", result["error"])
        self.assertEqual(started, [])

    def test_enqueue_trial_episode_falls_back_to_covering_batch(self):
        self.work["seasons"] = [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}]
        side = [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            {"title": "[G1] Test [01-02 合集]", "release_title": "[G1] Test [01-02 合集]",
             "magnet": "magnet:?xt=urn:btih:" + "b" * 40, "infohash": "b" * 40,
             "score": 500, "season": 1, "source": "mikan", "batch": True,
             "episode_range": [1, 2], "quality": {"group": "G1"}},
        ]
        added = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": {"work": self.work["id"], "ep": 2}}), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM.C, "patch"), \
             patch("video_events.wake"):
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 2,
                                         log=lambda *a: None, trial=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(added), 1)
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "b" * 40))
        self.assertTrue(added[0]["batch"])
        self.assertEqual(added[0]["episode_range"], [1, 2])
        self.assertEqual(added[0]["batch_episodes"], [1, 2])

    def _trial_side(self):
        return [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            item(1, group="G2", source="mikan", score=900, ih="2" * 40),
            item(2, group="G1", source="mikan", score=300, ih="3" * 40),
        ]

    def test_enqueue_trial_episode_queues_best_episode_and_saves_task(self):
        task = {"work": self.work["id"], "season": 1, "ep": 1, "hash": "3" * 40}
        added = []
        patched = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=self._trial_side()), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": task}), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM.C, "patch", side_effect=lambda d: patched.append(d)), \
             patch("video_events.wake") as wake:
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1,
                                         log=lambda *a: None, trial=True)
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(added), 1)
        args = added[0]
        self.assertTrue(args["url"].startswith("magnet:?xt=urn:btih:" + "1" * 40))
        self.assertEqual(args["season"], 1)
        self.assertEqual(args["episode"], 1)
        self.assertTrue(args["trial"])
        self.assertEqual(args["work_id"], self.work["id"])
        self.assertEqual(patched[-1]["tasks"], [task])
        wake.assert_called_once()

    def test_enqueue_trial_episode_falls_back_to_other_group_and_skips_duplicate_task(self):
        side = [
            item(1, group="G1", source="mikan", score=100, ih="1" * 40),
            item(2, group="G1", source="mikan", score=100, ih="2" * 40),
            item(1, group="G2", source="mikan", score=50, ih="3" * 40),
        ]
        task = {"work": self.work["id"], "season": 1, "ep": 1, "hash": "3" * 40}
        added = []
        patched = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": task}), \
             patch.object(DM.C, "load", return_value={"tasks": [task]}), \
             patch.object(DM.C, "patch", side_effect=lambda d: patched.append(d)), \
             patch("video_events.wake"):
            # select_source 选 G1（覆盖 2 集），但请求第 1 集在 G1 也存在；为了验证回退，
            # 让 G1 只有第 2 集，这里改为手工构造。
            side = [
                item(2, group="G1", source="mikan", score=100, ih="2" * 40),
                item(1, group="G2", source="mikan", score=50, ih="3" * 40),
            ]
            with patch.object(DM.DS, "sources_for_work", return_value=side):
                r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1,
                                             log=lambda *a: None, trial=False)
        self.assertTrue(r["ok"], r)
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "3" * 40))
        self.assertFalse(added[0]["trial"])
        # 已有相同任务不重复追加
        self.assertEqual(patched[-1]["tasks"], [task])

    def test_enqueue_trial_episode_returns_already_for_existing_real_video(self):
        source_title = "[G2] Test - 01 [1080p]"
        source = item(1, group="G2", score=500, ih="8" * 40,
                      title=source_title, release_title=source_title)
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[source]), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value="http://x/real"), \
             patch.object(video_manager.VideoManager, "has_video", return_value=True) as has_video, \
             patch.object(engine, "add_video_download") as add:
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1)
        self.assertTrue(r["ok"])
        self.assertTrue(r["already"])
        has_video.assert_called_once_with(self.work, 1, 1)
        add.assert_not_called()

    def test_enqueue_trial_episode_skips_existing_episode_with_other_version(self):
        source_title = "[G2] Test - 01 [1080p]"
        source = item(1, group="G2", score=500, ih="8" * 40,
                      title=source_title, release_title=source_title)
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[source]), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value="http://x/real"), \
             patch.object(video_manager.VideoManager, "has_video", return_value=True) as has_video, \
             patch.object(video_manager.VideoManager, "find_existing_video",
                          return_value={"name": "Test - S01E01 - Group v20.mkv"}), \
             patch.object(engine, "add_video_download") as add:
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["already"])
        has_video.assert_called_once_with(self.work, 1, 1)
        add.assert_not_called()

    def test_enqueue_trial_episode_precheck_duplicate_returns_already(self):
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=self._trial_side()), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "add_video_download",
                          return_value={"ok": True, "duplicate": True,
                                        "message": "目标目录已有视频，已跳过下载",
                                        "strm": "/tmp/a.strm"}):
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1)
        self.assertTrue(r["ok"])
        self.assertTrue(r["already"])
        self.assertEqual(r["strm"], "/tmp/a.strm")

    def test_enqueue_trial_episode_invalid_inputs_and_no_source(self):
        with patch.object(library, "catalog_entry", return_value=self.work):
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], "x", 1)
            self.assertFalse(r["ok"])
            self.assertIn("无效的集号", r["error"])
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], -1, 1)
            self.assertFalse(r["ok"])
        with patch.object(library, "catalog_entry", return_value=None), \
             patch.object(library, "get", return_value=None):
            r = DM.enqueue_trial_episode(self.cfg, "missing", 1, 1)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"], "找不到作品")
        with patch.object(library, "catalog_entry", return_value=dict(self.work, path="")), \
             patch.object(library, "get", return_value=dict(self.work, path="")), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""):
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1)
            self.assertFalse(r["ok"])
            self.assertIn("作品缺少元数据路径", r["error"])
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=[]), \
             patch.object(engine, "collect_sources", return_value=[]), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""):
            r = DM.enqueue_trial_episode(self.cfg, self.work["id"], 1, 1)
            self.assertFalse(r["ok"])
            self.assertIn("未找到这一集的片源", r["error"])

    def test_enqueue_trial_episode_movie(self):
        movie = {"id": "mov123456789", "title": "Movie", "library": "电影",
                 "year": "2024", "tmdb": "9", "path": "电影/Movie (2024)", "seasons": []}
        folder = self.meta / movie["path"]
        folder.mkdir(parents=True)
        side = [item(1, season=1, group="G1", source="mikan", score=10, ih="7" * 40)]
        added = []
        with patch.object(library, "catalog_entry", return_value=movie), \
             patch.object(library, "get", return_value=movie), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": {"work": movie["id"], "ep": 1}}), \
             patch.object(DM.C, "load", return_value={"tasks": []}), \
             patch.object(DM.C, "patch"), \
             patch("video_events.wake"):
            r = DM.enqueue_trial_episode(self.cfg, movie["id"], 1, 1, trial=False)
        self.assertTrue(r["ok"], r)
        self.assertEqual(added[0]["library"], "电影")
        self.assertFalse(added[0]["trial"])


class DownloadHistoryRetryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.work = make_work(seasons=[{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}])
        (self.meta / self.work["path"] / "Season 01").mkdir(parents=True)
        self.cfg = {
            "meta_dir": str(self.meta), "tasks": [], "history": [], "follow": [],
            "sources": {"bilibili": {"cookies": "ck"}},
        }

    def test_retry_bili_history_rebuilds_exact_task_and_starts(self):
        record = {
            "work": self.work["id"], "season": 1, "ep": 2, "status": "failed",
            "error": "115 并发上限", "source": "bilibili",
            "title": "BeiBei - S01E02", "original_name": "BeiBei - S01E02",
            "bili": True, "bili_job": "bili-fixed-job",
            "bili_ep": {"bvid": "BV1test", "cid": 9002, "page": 2, "ep_id": 0},
            "bili_hash": "bili-fixed-job",
            "bili_kind": "115", "bili_dest": "/tmp/bili-fixed-job.mp4",
            "bili_cid": "dir-season-1", "bili_mount_id": "m1",
            "bili_dir_parts": ["动漫", "BeiBei (2026)", "Season 01"],
            "bili_filename": "BeiBei - S01E02 - B站官方.mp4",
            "bili_remaster": False,
            "source_url": "https://www.bilibili.com/video/BV1test",
            "rel": self.work["path"], "library": "动漫",
        }
        self.cfg["history"] = [record]
        state = {"tasks": [], "history": [record]}
        started = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.C, "load", side_effect=lambda: {"tasks": list(state["tasks"])}), \
             patch.object(DM.C, "update", side_effect=lambda fn: fn(state)), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda cfg, task, cookies, log=None: started.append(task)), \
             patch.object(engine, "_bili_storage_target") as storage, \
             patch.object(engine, "add_video_download") as add, \
             patch("video_events.wake") as wake:
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 2,
                                              log=lambda *a: None)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result.get("direct"))
        self.assertEqual(len(started), 1)
        tk = started[0]
        self.assertEqual(tk["bili_job"], "bili-fixed-job")
        self.assertEqual(tk["bili_ep"]["bvid"], "BV1test")
        self.assertEqual(tk["bili_ep"]["cid"], 9002)
        self.assertEqual(tk["bili_kind"], "115")
        self.assertEqual(tk["bili_cid"], "dir-season-1")
        self.assertEqual(tk["bili_mount_id"], "m1")
        self.assertEqual(tk["bili_dir_parts"], ["动漫", "BeiBei (2026)", "Season 01"])
        self.assertEqual(tk["bili_filename"], "BeiBei - S01E02 - B站官方.mp4")
        self.assertEqual(tk["bili_dest"], "/tmp/bili-fixed-job.mp4")
        self.assertEqual(tk["source_url"], "https://www.bilibili.com/video/BV1test")
        self.assertEqual(state["tasks"][0]["bili_job"], "bili-fixed-job")
        storage.assert_not_called()
        add.assert_not_called()
        wake.assert_called_once()

    def test_retry_bili_history_without_cookie_reports_error_and_no_queued_record(self):
        record = {
            "work": self.work["id"], "season": 1, "ep": 2, "status": "failed",
            "error": "115 并发上限", "source": "bilibili",
            "title": "BeiBei - S01E02", "original_name": "BeiBei - S01E02",
            "bili": True, "bili_job": "bili-no-cookie",
            "bili_ep": {"bvid": "BV1nocookie", "cid": 9002, "page": 2, "ep_id": 0},
            "bili_hash": "bili-no-cookie",
            "bili_kind": "115", "bili_dest": "/tmp/bili-no-cookie.mp4",
            "bili_cid": "dir-season-1", "bili_mount_id": "m1",
            "bili_dir_parts": ["动漫", "BeiBei (2026)", "Season 01"],
            "bili_filename": "BeiBei - S01E02 - B站官方.mp4",
            "source_url": "https://www.bilibili.com/video/BV1nocookie",
            "rel": self.work["path"], "library": "动漫",
        }
        self.cfg["history"] = [record]
        self.cfg["sources"] = {"bilibili": {"cookies": ""}}
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.C, "update") as update, \
             patch.object(engine, "_bili_start_job") as start, \
             patch.object(engine, "add_video_download") as add:
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 2,
                                              log=lambda *a: None)
        self.assertFalse(result["ok"], result)
        self.assertIn("B站", result["error"])
        self.assertIn("登录", result["error"])
        update.assert_not_called()
        start.assert_not_called()
        add.assert_not_called()

    def test_retry_old_bili_only_record_without_source_uses_bili_fallback(self):
        record = {"work": self.work["id"], "season": 1, "ep": 1,
                  "status": "failed", "error": "boom", "title": "BeiBei - 1"}
        self.cfg["history"] = [record]
        self.cfg["follow"] = [{"id": self.work["id"], "channels": ["bilibili"]}]
        side = [{"source": "bilibili", "release_title": "BeiBei 第1话",
                 "title": "BeiBei 第1话", "direct": True, "episode": 1, "season": 1,
                 "score": 0, "quality": {"group": "B站"},
                 "bili_ep": {"bvid": "BVfallback", "cid": 11, "page": 1, "ep_id": 0}}]
        state = {"tasks": [], "history": [record]}
        started = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False), \
             patch.object(engine, "_bili_storage_target",
                          return_value=("video_target", {"uid": "u", "path": "videos"}, "local")), \
             patch.object(engine, "_bili_dest_path",
                          return_value=(str(self.root / "ep1.mp4"), "videos/ep1.mp4")), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda cfg, task, cookies, log=None: started.append(task)), \
             patch.object(DM.C, "load", side_effect=lambda: {"tasks": list(state["tasks"])}), \
             patch.object(DM.C, "update", side_effect=lambda fn: fn(state)), \
             patch.object(engine, "add_video_download") as add, \
             patch.object(engine, "collect_sources") as collect, \
             patch("video_events.wake"):
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 1,
                                              log=lambda *a: None, _refresh=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(started[0]["bili_ep"]["bvid"], "BVfallback")
        self.assertEqual(started[0]["bili_kind"], "local")
        self.assertEqual(started[0]["bili_job"], f"bili-{self.work['id']}-1-1")
        add.assert_not_called()
        collect.assert_not_called()

    def test_retry_torrent_history_uses_original_url_and_title(self):
        magnet = "magnet:?xt=urn:btih:" + "a" * 40
        record = {
            "work": self.work["id"], "season": 1, "ep": 1, "status": "failed",
            "error": "timeout", "source": "mikan", "hash": "a" * 40,
            "source_url": magnet, "title": "Test - 01",
            "source_title": "[G1] Test - 01 [1080p]",
        }
        self.cfg["history"] = [record]
        state = {"tasks": [], "history": [record]}
        added = []

        def fake_add(cfg, args, log=None):
            added.append(args)
            task = {"work": args["work_id"], "season": args["season"],
                    "ep": args["episode"], "hash": "a" * 40,
                    "source_url": args["url"]}
            return {"ok": True, "task": task}

        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(engine, "_bili_start_job") as start_job, \
             patch.object(DM, "enqueue_trial_episode") as trial_enqueue, \
             patch.object(DM.C, "load", side_effect=lambda: {"tasks": list(state["tasks"])}), \
             patch.object(DM.C, "update", side_effect=lambda fn: fn(state)), \
             patch("video_events.wake") as wake:
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 1,
                                              log=lambda *a: None, _refresh=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(added), 1)
        args = added[0]
        self.assertEqual(args["url"], magnet)
        self.assertEqual(args["source_title"], "[G1] Test - 01 [1080p]")
        self.assertEqual(args["title"], self.work["title"])
        self.assertEqual(args["work_id"], self.work["id"])
        self.assertEqual((args["season"], args["episode"]), (1, 1))
        self.assertFalse(args["trial"])
        self.assertEqual(state["tasks"][0]["source_url"], magnet)
        start_job.assert_not_called()
        trial_enqueue.assert_not_called()
        wake.assert_called_once()

    def test_retry_torrent_history_without_link_rebuilds_magnet_from_hash(self):
        record = {
            "work": self.work["id"], "season": 1, "ep": 1, "status": "failed",
            "error": "boom", "source": "mikan", "hash": "b" * 40,
            "title": "[G1] Test - 01", "source_title": "[G1] Test - 01",
        }
        self.cfg["history"] = [record]
        state = {"tasks": [], "history": [record]}
        added = []

        def fake_add(cfg, args, log=None):
            added.append(args)
            return {"ok": True, "task": {"work": args["work_id"], "season": 1,
                                         "ep": 1, "hash": "b" * 40}}

        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(engine, "_bili_start_job") as start_job, \
             patch.object(DM, "enqueue_trial_episode") as trial_enqueue, \
             patch.object(DM.C, "load", side_effect=lambda: {"tasks": list(state["tasks"])}), \
             patch.object(DM.C, "update", side_effect=lambda fn: fn(state)), \
             patch("video_events.wake"):
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 1,
                                              log=lambda *a: None, _refresh=False)
        self.assertTrue(result["ok"], result)
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "b" * 40))
        self.assertEqual(added[0]["source_title"], "[G1] Test - 01")
        start_job.assert_not_called()
        trial_enqueue.assert_not_called()

    def test_retry_resolves_split_work_history_record(self):
        s1 = make_work(id="old-s1", title="Test 第一季",
                       path="动漫/2026年-春季番/Test 第一季 (2026)",
                       series_id="sid-1", season_number=1, season_label="第一季")
        s2 = make_work(id="new-s2", title="Test 第二季",
                       path="动漫/2026年-秋季番/Test 第二季 (2026)",
                       series_id="sid-1", season_number=2, season_label="第二季",
                       seasons=[{"season": 2, "episodes": [{"ep": 1}]}])
        record = {
            "work": "old-s1", "season": 2, "ep": 1, "status": "failed",
            "error": "boom", "source": "bilibili",
            "title": "Test 第二季 - S02E01", "original_name": "Test 第二季 - S02E01",
            "bili": True, "bili_job": "bili-split",
            "bili_ep": {"bvid": "BVsplit", "cid": 77, "page": 1, "ep_id": 0},
            "bili_hash": "bili-split", "bili_kind": "115",
            "bili_dest": "/tmp/bili-split.mp4", "bili_cid": "cid-s2",
            "bili_mount_id": "m1",
            "bili_dir_parts": ["动漫", "Test 第二季 (2026)", "Season 02"],
            "bili_filename": "Test - S02E01 - B站官方.mp4",
            "source_url": "https://www.bilibili.com/video/BVsplit",
            "rel": s2["path"], "library": "动漫",
        }
        self.cfg["history"] = [record]
        state = {"tasks": []}
        started = []
        with patch.object(library, "catalog_entry", return_value=s2), \
             patch.object(library, "get", return_value=s2), \
             patch.object(library, "merged", return_value=([s1, s2], False)), \
             patch.object(DM.C, "load", side_effect=lambda: {"tasks": list(state["tasks"])}), \
             patch.object(DM.C, "update", side_effect=lambda fn: fn(state)), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda cfg, task, cookies, log=None: started.append(task)), \
             patch.object(engine, "_bili_storage_target") as storage, \
             patch("video_events.wake"):
            result = DM.retry_failed_download(self.cfg, "new-s2", 2, 1,
                                              log=lambda *a: None)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["bili_job"], "bili-split")
        self.assertEqual(started[0]["bili_ep"]["bvid"], "BVsplit")
        self.assertEqual(started[0]["work"], "new-s2")
        self.assertEqual(started[0]["rel"], s2["path"])
        storage.assert_not_called()

    def test_record_history_clears_stale_attempt_fields_before_retry(self):
        hist = []
        with patch.object(DM.time, "time", return_value=100):
            DM.record_history(hist, {
                "work": self.work["id"], "season": 1, "ep": 1,
                "status": "failed", "error": "bili", "source": "bilibili",
                "bili": True, "bili_job": "old-bili",
                "bili_ep": {"bvid": "BVold"}, "bili_kind": "115",
                "bili_cid": "c", "bili_mount_id": "m",
                "bili_dir_parts": ["a"], "bili_filename": "f.mp4",
                "source_url": "https://www.bilibili.com/video/BVold",
                "batch": True, "episode_range": [1, 2], "batch_episodes": [1, 2],
            })
            DM.record_history(hist, {
                "work": self.work["id"], "season": 1, "ep": 1,
                "status": "failed", "error": "torrent", "hash": "a" * 40,
            })
        rec = hist[0]
        self.assertNotIn("bili_job", rec)
        self.assertNotIn("bili_ep", rec)
        self.assertNotIn("source", rec)
        self.assertNotIn("source_url", rec)
        self.assertNotIn("batch", rec)
        self.cfg["history"] = hist
        state = {"tasks": []}
        added = []
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(engine, "add_video_download",
                          side_effect=lambda cfg, args, log=None: added.append(args) or
                          {"ok": True, "task": {"work": args["work_id"], "season": 1,
                                                "ep": 1, "hash": "a" * 40}}), \
             patch.object(engine, "_bili_start_job") as start_job, \
             patch.object(DM.C, "load", side_effect=lambda: {"tasks": list(state["tasks"])}), \
             patch.object(DM.C, "update", side_effect=lambda fn: fn(state)), \
             patch("video_events.wake"):
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 1,
                                              log=lambda *a: None, _refresh=False)
        self.assertTrue(result["ok"], result)
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "a" * 40))
        self.assertNotIn("batch", added[0])
        start_job.assert_not_called()

        with patch.object(DM.time, "time", return_value=200):
            DM.record_history(hist, {
                "work": self.work["id"], "season": 1, "ep": 1,
                "status": "failed", "error": "bili2",
                "bili": True, "bili_job": "new-bili",
                "bili_ep": {"bvid": "BVnew"},
            })
        self.assertEqual(hist[0]["bili_job"], "new-bili")
        self.assertNotIn("hash", hist[0])
        self.assertNotIn("source_url", hist[0])

        # 新一次排队应清掉上一尝试的 B站字段，但保留本次排队参数；
        # 同一尝试随后无参数的失败（如无可用 115 账号）不得清掉刚记录的参数。
        with patch.object(DM.time, "time", return_value=300):
            DM.record_history(hist, {
                "work": self.work["id"], "season": 1, "ep": 1,
                "status": "queued", "source": "mikan",
                "source_url": MAGNET, "title": "[G1] Test [01-02]",
                "batch": True, "episode_range": [1, 2],
                "batch_episodes": [1, 2],
            })
        self.assertNotIn("bili_job", hist[0])
        self.assertNotIn("bili_ep", hist[0])
        self.assertEqual(hist[0]["source_url"], MAGNET)
        self.assertTrue(hist[0]["batch"])
        with patch.object(DM.time, "time", return_value=301):
            DM.record_history(hist, {
                "work": self.work["id"], "season": 1, "ep": 1,
                "status": "failed", "error": "没有可用的 115 账号",
            })
        self.assertEqual(hist[0]["source_url"], MAGNET)
        self.assertTrue(hist[0]["batch"])
        self.assertEqual(hist[0]["episode_range"], [1, 2])

    def test_record_history_strm_fail_alias_clears_opposite_attempt_fields(self):
        hist = [{
            "work": self.work["id"], "season": 1, "ep": 1, "status": "failed",
            "bili": True, "bili_job": "old-bili",
            "bili_ep": {"bvid": "BVold"}, "hash": "old-hash",
            "batch": True, "episode_range": [1, 2], "batch_episodes": [1, 2],
        }]
        with patch.object(DM.time, "time", return_value=400):
            DM.record_history(hist, {
                "work": self.work["id"], "season": 1, "ep": 1,
                "status": "strm_fail", "hash": "b" * 40, "download_type": "115",
            })
        self.assertNotIn("bili_job", hist[0])
        self.assertNotIn("bili_ep", hist[0])
        self.assertNotIn("batch", hist[0])
        self.assertEqual(hist[0]["hash"], "b" * 40)

    def test_record_bili_hint_classifies_legacy_mixed_records_by_attempt_order(self):
        bili_then_generic = {
            "work": "w", "season": 1, "ep": 1, "status": "failed",
            "bili": True, "bili_job": "j", "bili_ep": {"bvid": "BV1"},
            "source": "bilibili", "hash": "a" * 40,
            "source_url": "https://www.bilibili.com/video/BV1",
        }
        generic_then_bili = {
            "work": "w", "season": 1, "ep": 1, "status": "failed",
            "hash": "a" * 40,
            "source_url": "https://www.bilibili.com/video/BV1",
            "bili": True, "bili_job": "j", "bili_ep": {"bvid": "BV1"},
        }
        self.assertFalse(DM._record_bili_hint(bili_then_generic))
        self.assertTrue(DM._record_bili_hint(generic_then_bili))

    def test_retry_old_generic_record_without_params_falls_back_to_source_lookup(self):
        record = {"work": self.work["id"], "season": 1, "ep": 1,
                  "status": "failed", "error": "boom"}
        self.cfg["history"] = [record]
        with patch.object(library, "catalog_entry", return_value=self.work), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(DM, "enqueue_trial_episode",
                          return_value={"ok": True, "task": {"ep": 1}}) as trial_enqueue:
            result = DM.retry_failed_download(self.cfg, self.work["id"], 1, 1,
                                              log=lambda *a: None, _refresh=False)
        self.assertTrue(result["ok"], result)
        trial_enqueue.assert_called_once()
        call = trial_enqueue.call_args
        self.assertEqual(call.args[0:3], (self.cfg, self.work["id"], 1))
        self.assertEqual(call.args[3], 1)
        self.assertFalse(call.kwargs["trial"])
        self.assertFalse(call.kwargs["_refresh"])


class HistoryAndNotifyTest(unittest.TestCase):
    def test_record_history_merges_episode_in_place(self):
        hist = [{"work": "w", "season": 1, "ep": 1, "status": "queued",
                 "title": "release", "added": 10}]
        with patch.object(DM.time, "time", return_value=100):
            DM.record_history(hist, {"work": "w", "season": 1, "ep": 1, "status": "done",
                                     "name": "a.mkv", "strm": "/x.strm", "size_bytes": 5})
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "done")
        self.assertEqual(hist[0]["task_state"], "done")
        self.assertEqual(hist[0]["added"], 10)
        self.assertEqual(hist[0]["name"], "a.mkv")
        with patch.object(DM.time, "time", return_value=200):
            DM.record_history(hist, {"work": "w", "season": 1, "ep": 1,
                                     "status": "failed", "error": "boom"})
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["status"], "failed")
        self.assertEqual(hist[0]["error"], "boom")
        self.assertEqual(hist[0]["task_state"], "failed")

    def test_record_history_skips_same_unkeyed_repeat_within_ttl(self):
        hist = []
        with patch.object(DM.time, "time", return_value=1000):
            DM.record_history(hist, {"status": "failed", "error": "boom"})
            DM.record_history(hist, {"status": "failed", "error": "boom"})
        self.assertEqual(len(hist), 1)
        with patch.object(DM.time, "time", return_value=2000):
            DM.record_history(hist, {"status": "failed", "error": "boom"})
        self.assertEqual(len(hist), 1)
        with patch.object(DM.time, "time", return_value=3000):
            DM.record_history(hist, {"status": "failed", "error": "boom"})
        self.assertEqual(len(hist), 2)

    def test_record_history_caps_length(self):
        hist = [{"work": f"w{i}", "season": 1, "ep": 1, "status": "done"}
                for i in range(305)]
        with patch.object(DM.time, "time", return_value=100):
            DM.record_history(hist, {"work": "new", "season": 1, "ep": 1,
                                     "status": "done"})
        self.assertEqual(len(hist), 300)

    def test_failure_error_merges_primary_and_fallback(self):
        self.assertEqual(DM._failure_error({"primary_error": "p", "fallback_error": "f"}, "e"),
                         "e（主用失败：p；备用目录失败：f）")
        self.assertEqual(DM._failure_error({"primary_error": "p"}, "p"), "p")
        self.assertEqual(DM._failure_error({}, "e"), "e")

    def test_done_notify_title_and_notify_done(self):
        self.assertEqual(DM.done_notify_title({"title": "Demo", "library": "电影"}, {"ep": 1}),
                         "《Demo》下载完成")
        self.assertEqual(DM.done_notify_title({"title": "Demo", "library": "电影"},
                                              {"trial": True}), "《Demo》下载完成（单集点播）")
        self.assertEqual(DM.done_notify_title({"title": "番", "library": "动漫"},
                                              {"season": "x", "ep": 2}),
                         "《番》第1季 第2集 下载完成")
        with patch.object(DM.notify, "push") as push:
            title = DM.notify_done({"id": "w", "title": "番"}, {"season": 2, "ep": 3,
                                                              "title": "rel"})
        self.assertEqual(title, "《番》第2季 第3集 下载完成")
        push.assert_called_once()
        self.assertEqual(push.call_args.args[0], title)
        self.assertEqual(push.call_args.kwargs["kind"], "download")
        self.assertEqual(push.call_args.kwargs["extra"], {"work": "w", "season": 2, "ep": 3})

    def test_task_dedupe_match_and_select_source_delegate(self):
        cfg = {"tasks": [{"hash": "h", "source_url": "u"}], "history": []}
        self.assertIsNotNone(DM.task_dedupe_match(cfg, "h", "", "w", 1, 1))
        self.assertIsNotNone(DM.task_dedupe_match(cfg, "", "u", "w", 1, 1))
        self.assertIsNone(DM.task_dedupe_match(cfg, "x", "y", "w", 1, 1))
        with patch.object(engine, "choose_series_source", return_value=("G", {})) as choose:
            self.assertEqual(DM.select_source([], "pref", expected_eps={1}), ("G", {}))
        choose.assert_called_once_with([], "pref", expected_eps={1})


class CompletionProcessingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.meta = Path(self.tmp.name) / "meta"
        self.work = make_work()

    def test_process_cloud_tasks_completes_and_cleans(self):
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "title": "Demo S01E01", "work": self.work["id"], "season": 1, "ep": 1,
                "rel": self.work["path"], "error": "old"}
        cfg = {"meta_dir": str(self.meta)}
        result = {"done": 0, "failed": 0}
        records = []
        with patch.object(video_store, "completed",
                          return_value=[{"fid": "1", "pc": "p", "n": "ep.mkv", "s": 42}]), \
             patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store, "ensure_115_ready", return_value=True) as ready, \
             patch.object(video_store, "cleanup_cloud_temp") as cleanup, \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "normalize_cloud",
                          return_value=[{"fid": "1", "pc": "p", "n": "[G] Demo - 01 [1080p].mkv",
                                         "season": 1, "ep": 1, "s": 42}]), \
             patch.object(engine, "_write_strm",
                          return_value="/tmp/a.strm") as write, \
             patch.object(DM, "notify_done") as notify:
            pending, requeued = DM.process_cloud_tasks(cfg, [task], str(self.meta),
                                                       result, records.append,
                                                       log=lambda *a: None)
        self.assertEqual((pending, requeued), ([], []))
        self.assertEqual(result["done"], 1)
        self.assertNotIn("error", task)
        ready.assert_called_once_with(task, "ck", ["p"])
        cleanup.assert_called_once_with(cfg, task, force=True)
        write.assert_called_once()
        self.assertEqual(write.call_args.args[3], "m~p")
        self.assertEqual(records[-1]["status"], "done")
        self.assertEqual(records[-1]["strm"], "/tmp/a.strm")
        self.assertEqual(records[-1]["size_bytes"], 42)
        self.assertEqual(records[-1]["name"], "[G] Demo - 01 [1080p].mkv")
        self.assertEqual(records[-1]["download_type"], "115")
        notify.assert_called_once()

    def test_process_cloud_tasks_quark_provider(self):
        task = {"cloud_destination": {"type": "quark", "mount_id": "mq", "cid": "root"},
                "title": "Demo", "work": self.work["id"], "season": 1, "ep": 1,
                "rel": self.work["path"]}
        cfg = {"meta_dir": str(self.meta)}
        result = {"done": 0, "failed": 0}
        records = []
        with patch.object(video_store, "completed",
                          return_value=[{"fid": "1", "n": "ep.mkv", "s": 5}]), \
             patch.object(video_store, "ensure_quark_ready", return_value=True) as ready, \
             patch.object(video_store, "cleanup_cloud_temp"), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "normalize_cloud",
                          return_value=[{"fid": "1", "n": "S01E01.mkv", "season": 1,
                                         "ep": 1, "s": 5}]), \
             patch.object(engine, "_write_strm",
                          return_value="/tmp/q.strm") as write, \
             patch.object(DM, "notify_done"):
            pending, _ = DM.process_cloud_tasks(cfg, [task], str(self.meta),
                                                result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        ready.assert_called_once_with(task, cfg, "mq", ["1"])
        self.assertEqual(write.call_args.args[5], "quark")
        self.assertEqual(records[-1]["download_type"], "quark")

    def test_process_cloud_tasks_not_ready_keeps_pending(self):
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "work": self.work["id"], "season": 1, "ep": 1}
        cfg = {"meta_dir": str(self.meta)}
        result = {"done": 0, "failed": 0}
        with patch.object(video_store, "completed", return_value=[{"fid": "1", "pc": "p"}]), \
             patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store, "ensure_115_ready", return_value=False), \
             patch.object(library, "get", return_value=self.work):
            pending, _ = DM.process_cloud_tasks(cfg, [task], str(self.meta), result,
                                                lambda e: None, log=lambda *a: None)
        self.assertEqual(pending, [task])
        self.assertEqual(result["done"], 0)

    def test_process_cloud_tasks_normalize_failure_retries_from_staged(self):
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "title": "Demo", "work": self.work["id"], "season": 1, "ep": 1,
                "rel": self.work["path"]}
        cfg = {"meta_dir": str(self.meta)}
        result = {"done": 0, "failed": 0}
        records = []
        items = [{"fid": "1", "pc": "p", "n": "ep.mkv", "s": 3}]
        def completed(_cfg, t):
            return t.get("_staged_items") or items
        with patch.object(video_store, "completed", side_effect=completed), \
             patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(video_store, "cleanup_cloud_temp"), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "normalize_cloud",
                          side_effect=[ValueError("move failed"),
                                       [{"fid": "1", "pc": "p", "n": "S01E01.mkv",
                                         "season": 1, "ep": 1, "s": 3}]]), \
             patch.object(video_manager.VideoManager, "write_strm",
                          return_value="/tmp/a.strm"), \
             patch.object(DM, "notify_done"):
            pending, _ = DM.process_cloud_tasks(cfg, [task], str(self.meta), result,
                                                records.append, log=lambda *a: None)
            self.assertEqual(pending, [task])
            self.assertIn("_staged_items", task)
            self.assertIn("视频整理失败", task["progress_text"])
            self.assertEqual(result["done"], 0)
            pending2, _ = DM.process_cloud_tasks(cfg, [task], str(self.meta), result,
                                                 records.append, log=lambda *a: None)
        self.assertEqual(pending2, [])
        self.assertEqual(result["done"], 1)
        self.assertNotIn("_staged_items", task)

    def test_process_cloud_tasks_failure_falls_back_cloud_local_or_failed(self):
        cfg = {"meta_dir": str(self.meta)}
        result = {"done": 0, "failed": 0}
        records = []
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "title": "Demo", "work": self.work["id"], "season": 1, "ep": 1,
                "source_url": MAGNET}
        with patch.object(video_store, "completed",
                          side_effect=video_store.CloudTaskFailed("primary boom")), \
             patch.object(video_store, "cleanup_cloud_temp") as cleanup, \
             patch.object(engine, "_submit_video_fallback", return_value="cloud") as fb:
            pending, requeued = DM.process_cloud_tasks(cfg, [task], str(self.meta),
                                                       result, records.append,
                                                       log=lambda *a: None)
        self.assertEqual(pending, [task])
        self.assertEqual(requeued, [])
        self.assertEqual(task["primary_error"], "primary boom")
        cleanup.assert_called_once_with(cfg, task, force=True)
        fb.assert_called_once()

        task2 = dict(task)
        task2.pop("primary_error", None)
        with patch.object(video_store, "completed",
                          side_effect=video_store.CloudTaskFailed("primary boom")), \
             patch.object(engine, "_submit_video_fallback", return_value="local"):
            pending, requeued = DM.process_cloud_tasks(cfg, [task2], str(self.meta),
                                                       result, records.append,
                                                       log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(requeued, [task2])

        task3 = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                 "title": "Demo", "work": self.work["id"], "season": 1, "ep": 1}
        def fail_fallback(_cfg, t, log=None, primary_error=""):
            t["fallback_error"] = "backup boom"
            return ""
        with patch.object(video_store, "completed",
                          side_effect=video_store.CloudTaskFailed("primary boom")), \
             patch.object(engine, "_submit_video_fallback", side_effect=fail_fallback):
            pending, requeued = DM.process_cloud_tasks(cfg, [task3], str(self.meta),
                                                       result, records.append,
                                                       log=lambda *a: None)
        self.assertEqual((pending, requeued), ([], []))
        self.assertEqual(result["failed"], 1)
        self.assertEqual(records[-1]["status"], "failed")
        self.assertEqual(records[-1]["error"], "primary boom（备用目录失败：backup boom）")

    def test_process_cloud_tasks_missing_items_or_work_stays_pending(self):
        cfg = {"meta_dir": str(self.meta)}
        result = {"done": 0, "failed": 0}
        task = {"cloud_destination": {"type": "115", "mount_id": "m", "cid": "root"},
                "work": self.work["id"], "season": 1, "ep": 1, "rel": self.work["path"]}
        with patch.object(video_store, "completed", return_value=None), \
             patch.object(library, "get", return_value=self.work):
            pending, _ = DM.process_cloud_tasks(cfg, [task], str(self.meta), result,
                                                lambda e: None, log=lambda *a: None)
        self.assertEqual(pending, [task])
        with patch.object(video_store, "completed", return_value=[{"fid": "1", "pc": "p"}]), \
             patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(library, "get", return_value=None), \
             patch.object(library, "_scan_work", return_value=None):
            pending, _ = DM.process_cloud_tasks(cfg, [task], str(self.meta), result,
                                                lambda e: None, log=lambda *a: None)
        self.assertEqual(pending, [task])

    def test_process_local_tasks_complete_writes_strm_and_finishes(self):
        task = {"downloader_id": "d" * 32, "work": self.work["id"], "season": 2, "ep": 1,
                "title": "Demo", "rel": self.work["path"], "library": "动漫",
                "destination": {"uid": "u", "path": "/videos", "source": "/下载"},
                "size": 77}
        local = [task]
        result = {"done": 0, "failed": 0}
        records = []
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed",
                          return_value=[("Demo - S02E01.mkv", "k" * 48)]), \
             patch.object(lazy_drive, "finish_transfer") as finish, \
             patch.object(engine, "_write_strm",
                          return_value="/tmp/s2.strm") as write, \
             patch.object(DM, "notify_done") as notify:
            remaining, cloud = DM.process_local_tasks({}, local, str(self.meta), result,
                                                      records.append, log=lambda *a: None)
        self.assertEqual((remaining, cloud), ([], []))
        self.assertEqual(result["done"], 1)
        finish.assert_called_once_with(task)
        write.assert_called_once()
        self.assertEqual(write.call_args.args[5], "local")
        self.assertEqual(write.call_args.args[6:], (2, 1))
        self.assertEqual(records[-1]["download_type"], "local")
        self.assertEqual(records[-1]["size_bytes"], 77)
        self.assertEqual(records[-1]["name"], "Demo - S02E01.mkv")
        notify.assert_called_once()

    def test_process_local_tasks_error_fallback_cloud_and_failed(self):
        base = {"downloader_id": "d" * 32, "work": self.work["id"], "season": 1, "ep": 1,
                "title": "Demo", "rel": self.work["path"], "library": "动漫",
                "destination": {"uid": "u", "path": "/videos", "source": "/下载"},
                "status": "error", "error": "primary boom"}
        cfg = {}
        result = {"done": 0, "failed": 0}
        records = []
        task = dict(base)
        local = [task]
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed", return_value=[]), \
             patch.object(engine, "_submit_video_fallback", return_value="cloud"):
            remaining, cloud = DM.process_local_tasks(cfg, local, str(self.meta), result,
                                                      records.append, log=lambda *a: None)
        self.assertEqual(remaining, [])
        self.assertEqual(cloud, [task])

        task2 = dict(base)
        local2 = [task2]
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed", return_value=[]), \
             patch.object(engine, "_submit_video_fallback", return_value="local"):
            remaining, cloud = DM.process_local_tasks(cfg, local2, str(self.meta), result,
                                                      records.append, log=lambda *a: None)
        self.assertEqual(remaining, [task2])
        self.assertEqual(cloud, [])

        task3 = dict(base)
        local3 = [task3]
        def fail_fallback(_cfg, t, log=None, primary_error=""):
            t["fallback_error"] = "backup boom"
            return ""
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed", return_value=[]), \
             patch.object(engine, "_submit_video_fallback", side_effect=fail_fallback):
            remaining, cloud = DM.process_local_tasks(cfg, local3, str(self.meta), result,
                                                      records.append, log=lambda *a: None)
        self.assertEqual((remaining, cloud), ([], []))
        self.assertEqual(result["failed"], 1)
        self.assertIn("备用目录失败：backup boom", records[-1]["error"])

    def test_process_local_tasks_normalization_failure_retries_and_resets_flag(self):
        task = {"downloader_id": "d" * 32, "work": self.work["id"], "season": 1, "ep": 1,
                "title": "Demo", "rel": self.work["path"], "library": "动漫",
                "destination": {"uid": "u", "path": "/videos", "source": "/下载"}}
        cfg = {}
        result = {"done": 0, "failed": 0}
        local = [task]
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed",
                          return_value=[("Demo - S01E01.mkv", "k" * 48)]), \
             patch.object(DM.VL, "episode_plan", side_effect=ValueError("plan failed")), \
             patch.object(engine, "_submit_video_fallback") as fb:
            remaining, cloud = DM.process_local_tasks(cfg, local, str(self.meta), result,
                                                      lambda e: None, log=lambda *a: None)
        self.assertEqual(remaining, [task])
        self.assertIn("plan failed", task["error"])
        fb.assert_not_called()
        # 上一轮残留 _normalizing 时，下载器错误仍应触发备用目录回退。
        task2 = dict(task, _normalizing=True)
        local2 = [task2]
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed", side_effect=RuntimeError("downloader down")), \
             patch.object(engine, "_submit_video_fallback", return_value="cloud") as fb2:
            remaining, cloud = DM.process_local_tasks(cfg, local2, str(self.meta), result,
                                                      lambda e: None, log=lambda *a: None)
        self.assertEqual(remaining, [])
        self.assertEqual(cloud, [task2])
        fb2.assert_called_once()

    def test_process_local_tasks_no_video_waits(self):
        task = {"downloader_id": "d" * 32, "work": self.work["id"], "season": 1, "ep": 1,
                "title": "Demo", "rel": self.work["path"], "library": "动漫",
                "destination": {"uid": "u", "path": "/videos", "source": "/下载"}}
        result = {"done": 0, "failed": 0}
        with patch.object(library, "get", return_value=self.work), \
             patch.object(lazy_drive, "completed", return_value=[]):
            remaining, cloud = DM.process_local_tasks({}, [task], str(self.meta), result,
                                                      lambda e: None, log=lambda *a: None)
        self.assertEqual(remaining, [task])
        self.assertEqual(cloud, [])
        self.assertEqual(result["done"], 0)

    def test_process_direct_tasks_running_restart_and_failure(self):
        cfg = {"sources": {"bilibili": {"cookies": "bk"}}}
        result = {"done": 0, "failed": 0}
        records = []
        tk = {"bili": True, "bili_job": "j1", "bili_kind": "local",
              "bili_ep": {"bvid": "BV1"}, "bili_dest": "/tmp/dest.mp4",
              "title": "Demo", "work": self.work["id"]}
        with patch.object(DM.vbili, "job_state", return_value={"state": "running", "progress": 42}):
            pending = DM.process_direct_tasks(cfg, [tk], str(self.meta), result,
                                              records.append, log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertEqual(tk["progress"], 42)
        self.assertIn("B站直下 42%", tk["progress_text"])

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "a.mp4"
            dest.write_bytes(b"x")
            tk2 = dict(tk, bili_job="j2", bili_kind="115", bili_dest=str(dest))
            with patch.object(DM.vbili, "job_state", return_value={"state": "not_found"}), \
                 patch.object(engine, "_bili_start_job") as start:
                pending = DM.process_direct_tasks(cfg, [tk2], str(self.meta), result,
                                                  records.append, log=lambda *a: None)
            self.assertEqual(pending, [tk2])
            self.assertFalse(dest.exists())
            start.assert_called_once()

        tk3 = dict(tk, bili_job="j3", bili_ep=None, bili_dest="")
        with patch.object(DM.vbili, "job_state", return_value={"state": "not_found"}):
            pending = DM.process_direct_tasks(cfg, [tk3], str(self.meta), result,
                                              records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["failed"], 1)
        self.assertEqual(records[-1]["status"], "failed")
        self.assertIn("B站直下任务丢失", records[-1]["error"])

    def test_process_direct_tasks_local_done_writes_strm_and_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "下载" / "Demo.mp4"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"video")
            tk = {"bili": True, "bili_job": "j1", "bili_kind": "local",
                  "bili_uid": "u", "bili_dest": str(dest),
                  "bili_dest_rel": "下载/Demo.mp4", "title": "Demo",
                  "work": self.work["id"], "season": 1, "ep": 1, "rel": self.work["path"]}
            result = {"done": 0, "failed": 0}
            records = []
            with patch.object(DM.vbili, "job_state", return_value={"state": "done", "size": 5}), \
                 patch.object(library, "get", return_value=self.work), \
                 patch.object(lazy_drive, "resolve", return_value=dest), \
                 patch.object(lazy_drive, "save_private") as save, \
                 patch.object(engine, "_write_strm",
                              return_value="/tmp/local.strm") as write, \
                 patch.object(DM, "notify_done") as notify:
                pending = DM.process_direct_tasks({}, [tk], str(self.meta), result,
                                                  records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["done"], 1)
        save.assert_called_once()
        key = save.call_args.args[0]
        self.assertRegex(key, r"^[0-9a-f]{48}$")
        self.assertEqual(save.call_args.args[1], ["u", "下载/Demo.mp4"])
        self.assertEqual(write.call_args.args[3], key)
        self.assertEqual(write.call_args.args[5], "local")
        self.assertEqual(records[-1]["download_type"], "bili_local")
        self.assertEqual(records[-1]["size_bytes"], 5)
        notify.assert_called_once()

    def test_process_direct_tasks_115_done_requires_ready_and_checks_identity(self):
        tk = {"bili": True, "bili_job": "j1", "bili_kind": "115",
              "bili_mount_id": "m", "bili_cid": "root", "bili_fid": "f1",
              "bili_filename": "Demo.mp4", "bili_dest": "/tmp/demo.mp4",
              "title": "Demo", "work": self.work["id"], "season": 1, "ep": 1,
              "rel": self.work["path"]}
        result = {"done": 0, "failed": 0}
        records = []
        adapter = type("A", (), {"cookie": "ck"})()
        with patch.object(DM.vbili, "job_state", return_value={"state": "done", "fid": "f1"}), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cloud_adapter", return_value=adapter), \
             patch.object(video_manager.VideoManager, "normalize",
                          return_value=[{"fid": "f1", "n": "Demo - S01E01.mp4",
                                         "season": 1, "ep": 1}]), \
             patch.object(video_store, "ensure_115_ready", return_value=False), \
             patch.object(engine, "_write_strm") as write:
            pending = DM.process_direct_tasks({}, [dict(tk)], str(self.meta), result,
                                              records.append, log=lambda *a: None)
        self.assertEqual(pending, [dict(tk)])
        write.assert_not_called()
        with patch.object(DM.vbili, "job_state", return_value={"state": "done", "fid": "f1"}), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cloud_adapter", return_value=adapter), \
             patch.object(video_manager.VideoManager, "normalize",
                          return_value=[{"fid": "f1", "n": "Demo - S01E01.mp4",
                                         "season": 1, "ep": 1}]), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(engine, "_write_strm",
                          return_value="/tmp/bili.strm") as write, \
             patch.object(DM, "notify_done"):
            pending = DM.process_direct_tasks({}, [dict(tk)], str(self.meta), result,
                                              records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(write.call_args.args[3], "m~f1")
        self.assertEqual(write.call_args.args[5], "115")
        self.assertEqual(records[-1]["download_type"], "bili_115")

    def test_process_direct_tasks_done_failure_keeps_pending(self):
        tk = {"bili": True, "bili_job": "j1", "bili_kind": "local",
              "bili_uid": "u", "bili_dest": "/missing.mp4",
              "bili_dest_rel": "下载/missing.mp4", "title": "Demo",
              "work": self.work["id"]}
        result = {"done": 0, "failed": 0}
        with patch.object(DM.vbili, "job_state", return_value={"state": "done"}), \
             patch.object(library, "get", return_value=self.work):
            pending = DM.process_direct_tasks({}, [tk], str(self.meta), result,
                                              lambda e: None, log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertIn("B站视频尚未保存完成", tk["error"])

    def test_process_legacy_tasks_completion_and_verification_task(self):
        tk = {"hash": "a" * 40, "title": "Demo", "work": self.work["id"],
              "season": 1, "ep": 1, "rel": self.work["path"]}
        cfg = {"assistant": {"post_verify": True}, "assistant_tasks": []}
        result = {"done": 0, "failed": 0}
        records = []
        adapter = type("A", (), {"cookie": "", "client": None})()
        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 100,
                                         "status": "2", "file_id": "10"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "locate_downloaded",
                          return_value={"fid": "f1", "pc": "p1", "name": "ep.mkv", "size": 9}), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cloud_adapter", return_value=adapter), \
             patch.object(video_manager.VideoManager, "normalize",
                          return_value=[{"fid": "f1", "pc": "p1", "n": "S01E01.mkv"}]), \
             patch.object(engine, "_write_strm", return_value="/tmp/legacy.strm") as write, \
             patch.object(DM, "notify_done") as notify, \
             patch("v115.client", return_value=object()):
            pending = DM.process_legacy_tasks(cfg, [tk], "ck", str(self.meta),
                                              result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["done"], 1)
        write.assert_called_once()
        self.assertEqual(write.call_args.args[3], "p1")
        self.assertEqual(write.call_args.args[4], "S01E01.mkv")
        self.assertEqual(records[-1]["status"], "done")
        self.assertEqual(records[-1]["size_bytes"], 9)
        self.assertEqual(records[-1]["download_type"], "115")
        self.assertEqual(len(cfg["assistant_tasks"]), 1)
        self.assertEqual(cfg["assistant_tasks"][0]["type"], "verify_download")
        notify.assert_called_once()

    def test_process_legacy_tasks_wait_failed_and_timeout(self):
        result = {"done": 0, "failed": 0}
        records = []
        tk = {"hash": "a" * 40, "title": "Demo", "work": self.work["id"],
              "season": 1, "ep": 1, "rel": self.work["path"]}
        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 45,
                                         "status": "1"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"):
            pending = DM.process_legacy_tasks({}, [tk], "ck", str(self.meta),
                                              result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertEqual(tk["progress"], 45)
        self.assertIn("45%", tk["progress_text"])

        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 100,
                                         "status": "2", "file_id": "10"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "locate_downloaded", return_value=None), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          return_value=(False, None)), \
             patch.object(DM.time, "time", return_value=1000):
            pending = DM.process_legacy_tasks({}, [dict(tk)], "ck", str(self.meta),
                                              result, records.append, log=lambda *a: None)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["progress"], 99)
        waiting = dict(pending[0])
        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 100,
                                         "status": "2", "file_id": "10"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "locate_downloaded", return_value=None), \
             patch.object(library, "get", return_value=self.work), \
             patch.object(video_manager.VideoManager, "check_existing_video",
                          return_value=(False, None)), \
             patch.object(DM.time, "time", return_value=3000):
            pending = DM.process_legacy_tasks({}, [waiting], "ck", str(self.meta),
                                              result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["failed"], 1)
        self.assertIn("30 分钟内未在下载目录找到匹配视频", records[-1]["error"])

        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "status": "-1",
                                         "status_text": "链接失效"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"):
            pending = DM.process_legacy_tasks({}, [dict(tk)], "ck", str(self.meta),
                                              result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(records[-1]["status"], "failed")
        self.assertIn("链接失效", records[-1]["error"])

    def test_process_legacy_tasks_negative_status_text_percent_100_is_incomplete(self):
        for text in ("无法完成", "失败", "未完成"):
            with self.subTest(status_text=text):
                tk = {"hash": "a" * 40, "title": "Demo",
                      "work": self.work["id"], "season": 1, "ep": 1,
                      "rel": self.work["path"], "progress": 40}
                result = {"done": 0, "failed": 0}
                records = []
                with patch.object(engine, "offline_tasks",
                                  return_value=[{"info_hash": "a" * 40,
                                                 "percentDone": 100,
                                                 "status": "1",
                                                 "status_text": text}]), \
                     patch.object(engine, "offline_dir_cid",
                                  return_value="root"), \
                     patch.object(engine, "locate_downloaded") as locate, \
                     patch.object(video_store, "ensure_115_ready") as ready:
                    pending = DM.process_legacy_tasks(
                        {}, [tk], "ck", str(self.meta), result,
                        records.append, log=lambda *a: None)
                self.assertEqual(pending, [tk])
                self.assertEqual(tk["progress"], 40)
                self.assertEqual(tk["progress_text"], "115 离线下载 40%")
                locate.assert_not_called()
                ready.assert_not_called()
                self.assertNotIn("100%", tk["progress_text"])

    def test_process_legacy_tasks_negative_status_text_is_not_completed(self):
        tk = {"hash": "a" * 40, "title": "Demo", "work": self.work["id"],
              "season": 1, "ep": 1, "rel": self.work["path"]}
        result = {"done": 0, "failed": 0}
        records = []
        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 0,
                                         "status": "1",
                                         "status_text": "无法完成"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"):
            pending = DM.process_legacy_tasks({}, [tk], "ck", str(self.meta),
                                              result, records.append,
                                              log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertEqual(tk["progress"], 0)
        self.assertEqual(tk["progress_text"], "115 离线下载 0%")

    def test_offline_row_completed_negative_text_beats_percent_100(self):
        for text in ("无法完成", "失败", "未完成", "取消", "中断"):
            with self.subTest(status_text=text):
                self.assertFalse(DM._offline_row_completed(
                    {"status": "1", "percentDone": 100,
                     "status_text": text}))
                self.assertFalse(DM._offline_row_completed(
                    {"status": "2", "percentDone": 100,
                     "status_text": text}))
        self.assertTrue(DM._offline_row_completed(
            {"status": "2", "percentDone": 0}))
        self.assertTrue(DM._offline_row_completed(
            {"status": "1", "percentDone": 100,
             "status_text": "已完成"}))

    def test_process_legacy_tasks_completed_status_with_zero_percent_reports_100(self):
        tk = {"hash": "a" * 40, "title": "Demo", "work": self.work["id"],
              "season": 1, "ep": 1, "rel": self.work["path"]}
        result = {"done": 0, "failed": 0}
        records = []
        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 0,
                                         "status": "2", "file_id": "10"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "locate_downloaded",
                          return_value={"fid": "f1", "pc": "p1",
                                        "name": "ep.mkv", "size": 9}), \
             patch.object(video_store, "ensure_115_ready", return_value=False):
            pending = DM.process_legacy_tasks({}, [tk], "ck", str(self.meta),
                                              result, records.append,
                                              log=lambda *a: None)
        self.assertEqual(pending, [tk])
        self.assertEqual(tk["progress"], 100)
        self.assertEqual(tk["progress_text"], "115 离线下载 100%")
        self.assertNotIn("下载 0%", tk["progress_text"])

    def test_process_legacy_tasks_ready_failure_marks_failed(self):
        result = {"done": 0, "failed": 0}
        records = []
        tk = {"hash": "a" * 40, "title": "Demo", "work": self.work["id"],
              "season": 1, "ep": 1, "rel": self.work["path"]}
        with patch.object(engine, "offline_tasks",
                          return_value=[{"info_hash": "a" * 40, "percentDone": 100,
                                         "status": "2", "file_id": "10"}]), \
             patch.object(engine, "offline_dir_cid", return_value="root"), \
             patch.object(engine, "locate_downloaded",
                          return_value={"fid": "f1", "pc": "p1", "name": "ep.mkv", "size": 9}), \
             patch.object(video_store, "ensure_115_ready",
                          side_effect=video_store.CloudTaskFailed("视频无法读取")):
            pending = DM.process_legacy_tasks({}, [tk], "ck", str(self.meta),
                                              result, records.append, log=lambda *a: None)
        self.assertEqual(pending, [])
        self.assertEqual(result["failed"], 1)
        self.assertEqual(records[-1]["status"], "failed")
        self.assertIn("视频无法读取", records[-1]["error"])


if __name__ == "__main__":
    unittest.main()
