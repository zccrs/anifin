#!/usr/bin/env python3
"""本地自动化验收：追番/点播全流程、选源评分与默认源、重复文件判断。

不依赖懒猫应用安装：HTTP 路由使用本机 ThreadingHTTPServer，网盘/B站/外部
下载器全部使用 fake/fixture 或临时目录；所有配置与元数据写入临时目录。
真实凭证验证见 tests/test_real_credentials.py（默认跳过，需 --real/环境开关）。
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "tests"))

import cloud_layout
import download_manager as DM
import download_sources as DS
import engine
import follow_ops
import jf_libraries
import library
import main as A
import placeholder
import strm_verify
import video_manager
import video_store


def http_json(url, path, body=None, method=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def write_sidecar(meta_root, rel, ep, sources, season=1):
    season_dir = Path(meta_root) / rel / f"Season {season:02d}"
    season_dir.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "work_id": "fixture", "title": "fixture",
               "season": season, "episode": ep, "default_index": 0,
               "sources": sources}
    path = season_dir / f"S{season:02d}E{ep:02d}.sources.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def single_source(ep, group="GroupA", score=500, ih=None, source="mikan",
                  resolution="1080p", season=1, title=None, **extra):
    ih = ih or ("%040x" % (abs(hash((ep, group, score, source))) % (16 ** 40)))
    release = title or f"[{group}] 测试作品 - {ep:02d} [{resolution}]"
    row = {"source": source, "release_title": release, "title": release,
           "magnet": "magnet:?xt=urn:btih:" + ih, "infohash": ih,
           "episode": ep, "season": season, "score": score,
           "quality": {"group": group, "resolution": resolution}}
    row.update(extra)
    return row


def batch_source(group="GroupBatch", score=900, resolution="1080p", ih=None,
                 episode_range=None, source="mikan"):
    ih = ih or ("%040x" % (abs(hash((group, score, episode_range))) % (16 ** 40)))
    release = f"[{group}] 测试作品 整季 [ {resolution} ]"
    return {"source": source, "release_title": release, "title": release,
            "magnet": "magnet:?xt=urn:btih:" + ih, "infohash": ih,
            "score": score, "quality": {"group": group, "resolution": resolution},
            "batch": True, "episode_range": episode_range}


def make_work(wid="abcdef123456", title="测试作品", eps=2,
              path="动漫/2026年-秋季番/测试作品 (2026)", **extra):
    work = {
        "id": wid, "title": title, "name": title, "library": "动漫", "year": "2026",
        "tmdb": "1", "path": path,
        "seasons": [{"season": 1, "episodes": [
            {"ep": i, "name": f"第{i}集"} for i in range(1, eps + 1)]}],
    }
    work.update(extra)
    return work


class _InlineThread:
    """Run background refresh inline so assertions are deterministic."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, **kw):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)

    def join(self):
        pass


class HttpAcceptanceBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg_patch = patch.object(A.C, "CFG_PATH", str(Path(cls.tmp.name) / "config.json"))
        cls.cfg_patch.start()
        cls.ready_before = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.cfg_patch.stop()
        if not cls.ready_before:
            A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def setUp(self):
        A.event_checker.reset()
        Path(A.C.CFG_PATH).unlink(missing_ok=True)
        self.meta = Path(self.tmp.name) / ("meta-" + self._testMethodName)
        self.meta.mkdir(parents=True, exist_ok=True)
        self.work = make_work()
        (self.meta / self.work["path"] / "Season 01").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        A.event_checker.reset()

    def save_cfg(self, **overrides):
        cfg = {
            "meta_dir": str(self.meta),
            "public_base": "http://anifin.test",
            "follow": [], "tasks": [], "history": [],
            "source_prefs": {},
            "engine": {"follow_history_threshold": 30},
            "sources": {"bilibili": {"cookies": ""}},
        }
        cfg.update(overrides)
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        return cfg

    def post(self, path, body):
        return http_json(self.url, path, body)

    def get(self, path):
        return http_json(self.url, path)


class FollowFullFlowTests(HttpAcceptanceBase):
    """追番全流程：API 追番 → 默认源 → 预置下载 → 来源刷新 → 用户库投影 → 取消追番。"""

    def test_follow_start_full_flow_selects_batch_default_source_and_projects(self):
        work = self.work
        side = [
            single_source(1, "GroupA", 500, ih="1" * 40),
            single_source(2, "GroupA", 500, ih="2" * 40),
            batch_source("GroupBatch", 900, ih="9" * 40),
        ]
        write_sidecar(self.meta, work["path"], 1, side)
        write_sidecar(self.meta, work["path"], 2, side[:2])
        self.save_cfg()
        user_root = Path(self.tmp.name) / "user-library"
        manifest = Path(self.tmp.name) / "overlay" / "user-mounts.json"

        with patch.object(A.follow_ops, "follow_preflight", return_value=""), \
             patch.object(A.library, "get", return_value=work), \
             patch.object(A.library, "catalog_entry", return_value=work), \
             patch.object(A, "_queue_follow_source_refresh") as refresh, \
             patch.object(A.follow_ops, "schedule_user_library_refresh") as sched, \
             patch.object(A.event_checker, "follow_changed"), \
             patch.object(jf_libraries, "USER_LIBRARY_ROOT", str(user_root)), \
             patch.object(jf_libraries, "USER_LIB_MANIFEST", str(manifest)), \
             patch.object(jf_libraries, "_build_series_map",
                          return_value={"version": 1, "series": [], "hide": []}), \
             patch.object(jf_libraries, "_build_quarter_series_map",
                          return_value={"version": 1, "series": []}):
            r = self.post("/api/follow/start", {
                "id": work["id"], "name": work["title"], "channels": ["mikan"]})
            self.assertTrue(r["ok"], r)
            rec = r["follow"][0]
            self.assertEqual(rec["id"], work["id"])
            self.assertEqual(rec["seasons"], [1])
            self.assertEqual(rec["source_group"], "GroupBatch")
            self.assertEqual(rec["source_groups"], {"1": "GroupBatch"})
            saved = A.C.load()
            self.assertEqual(saved["source_prefs"][work["id"]]["1"],
                             {"source": "", "group": "GroupBatch"})
            hist = saved.get("history") or []
            self.assertEqual(sorted((h["season"], h["ep"]) for h in hist), [(1, 1), (1, 2)])
            self.assertTrue(all(h["status"] == "queued" and h["source"] == "follow"
                                for h in hist))
            self.assertTrue(all(h["source_group"] == "GroupBatch" for h in hist))
            self.assertEqual(refresh.call_count, 1)
            sched.assert_called_once()

            # 用户库投影：只发布追番路径，manifest 可解析。
            self.assertTrue(follow_ops.refresh_user_library())
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")),
                             [work["path"]])
            self.assertTrue(user_root.is_dir())

            # 取消追番：追番记录与投影清空，不触碰元数据目录。
            with patch.object(A.follow_ops, "cancel_favorite_transfer"):
                r2 = self.post("/api/follow/remove", {"id": work["id"]})
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["follow"], [])
            self.assertEqual(A.C.load()["follow"], [])
            self.assertTrue(follow_ops.refresh_user_library())
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), [])
            self.assertTrue((self.meta / work["path"]).is_dir())

    def test_follow_source_pref_and_quarter_season_mapping(self):
        work = {
            "id": "w2", "title": "无职转生 第二季", "library": "动漫",
            "path": "动漫/2023年-夏季番/无职转生 第二季 (2023)",
            "series_id": "tmdb:94664", "series_title": "无职转生",
            "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1}, {"ep": 2}]}],
        }
        self.work = work
        (self.meta / work["path"] / "Season 01").mkdir(parents=True, exist_ok=True)
        self.save_cfg(follow=[{"id": "w2", "name": work["title"],
                               "channels": ["mikan"], "seasons": [1]}])
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.library, "catalog_entry", return_value=work):
            r = self.post("/api/follow/source_pref", {
                "id": "w2", "season": 2, "source": "dmhy", "group": "GroupB"})
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["season"], 1)
            rec = A.C.load()["follow"][0]
            self.assertEqual(rec["source_groups"], {"1": "GroupB", "2": "GroupB"})
            self.assertEqual(A.C.load()["source_prefs"]["w2"]["1"],
                             {"source": "dmhy", "group": "GroupB"})


class VodFullFlowTests(HttpAcceptanceBase):
    """点播全流程：sidecar 选源（忽略 B 站直下）→ 预检/下单 → 115 收尾 → strm → 可播 URL。"""

    def setUp(self):
        super().setUp()
        self.work = make_work(eps=1)
        (self.meta / self.work["path"] / "Season 01").mkdir(parents=True, exist_ok=True)
        # B站直下候选分数最高但点播必须忽略；普通来源被选中。
        self.side = [
            {"source": "bilibili", "release_title": "测试作品 第1话",
             "direct": True, "episode": 1, "season": 1, "score": 9999,
             "bili_ep": {"bvid": "BVtest", "cid": 1, "ep": 1},
             "quality": {"group": "B站"}},
            single_source(1, "GroupA", 500, ih="a" * 40, resolution="1080p"),
        ]
        write_sidecar(self.meta, self.work["path"], 1, self.side)

    def _cfg(self):
        return {
            "meta_dir": str(self.meta),
            "public_base": "http://anifin.test",
            "storage": {"115": {"enabled": True, "cookies": "ck"}},
            "mounts": [{"id": "m1", "type": "115", "name": "115网盘",
                        "cookies": "ck", "root": "root"}],
            "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                             "virtual": "/115网盘/视频"},
            "sources": {"bilibili": {"cookies": "bk"}},
            "tasks": [], "history": [], "follow": [], "source_prefs": {},
        }

    def test_api_playback_waits_for_detached_refresh_then_automatically_enqueues(self):
        cfg = self._cfg()
        self.save_cfg(**cfg)
        # Begin with an empty per-episode sidecar, as in the reported failure.
        sidecar = self.meta / self.work["path"] / "Season 01" / "S01E01.sources.json"
        sidecar.unlink(missing_ok=True)
        candidate = single_source(1, "GroupA", 500, ih="f" * 40)
        release = threading.Event()
        queued = threading.Event()
        added = []

        def collect(*_args, **_kwargs):
            release.wait(3)
            return [candidate]

        def fake_add(_cfg, args, log=None):
            added.append(args)
            queued.set()
            return {"ok": True, "task": {"work": self.work["id"],
                                           "season": 1, "ep": 1}}

        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_SOURCE_REFRESH_STATE", {}), \
             patch.object(engine, "collect_sources", side_effect=collect), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False), \
             patch.object(A.event_checker, "download_requested") as requested:
            # Unit tests normally suppress detached refresh startup; start the same production
            # worker explicitly so the HTTP route can be observed while it is running.
            self.assertTrue(DM._refresh_sources_detached(
                cfg, self.work["id"], self.work, 1, 1, fallback=True))
            response = self.post("/api/work/download_episode",
                                 {"id": self.work["id"], "season": 1, "ep": 1})
            self.assertEqual(response, {"ok": True, "refreshing": True,
                                        "message": "已触发来源刷新，正在刷新"})
            requested.assert_not_called()
            release.set()
            self.assertTrue(queued.wait(4), "background refresh did not enqueue the new source")
            self.assertEqual(added[0]["episode"], 1)
            self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "f" * 40))
            self.assertTrue(sidecar.is_file())
            deadline = time.monotonic() + 2
            while DM.source_refresh_state(self.work["id"], 1, 1).get("status") == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(DM.source_refresh_state(self.work["id"], 1, 1)["status"], "queued")

    def test_complete_season_empty_sidecars_waits_then_enqueues_every_episode(self):
        self.work = make_work(eps=3)
        season_dir = self.meta / self.work["path"] / "Season 01"
        season_dir.mkdir(parents=True, exist_ok=True)
        for sidecar in season_dir.glob("*.sources.json"):
            sidecar.unlink()
        cfg = self._cfg()
        self.save_cfg(**cfg)
        candidates = [single_source(ep, "GroupA", 500, ih=(hex(ep)[2:] * 40)[:40])
                      for ep in (1, 2, 3)]
        release = threading.Event()
        all_queued = threading.Event()
        added = []

        def collect(*_args, **_kwargs):
            release.wait(3)
            return candidates

        def fake_add(_cfg, args, log=None):
            added.append(args)
            if len(added) == 3:
                all_queued.set()
            return {"ok": True, "task": {"work": self.work["id"],
                                           "season": 1, "ep": args["episode"]}}

        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_SOURCE_REFRESH_STATE", {}), \
             patch.object(DM, "_SOURCE_REFRESH_WAITERS", {}), \
             patch.object(engine, "collect_sources", side_effect=collect), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False), \
             patch.object(A.event_checker, "download_requested") as requested:
            response = self.post("/api/work/complete_season",
                                 {"id": self.work["id"], "season": 1})
            self.assertEqual(response["total"], 3)
            self.assertTrue(response["ok"])
            self.assertEqual((response["queued"], response["pending"], response["exist"]),
                             (0, 3, 0))
            self.assertEqual(response["errors"], [])
            requested.assert_not_called()
            release.set()
            self.assertTrue(all_queued.wait(4), "refresh did not retry all season episodes")
            self.assertEqual(sorted(arg["episode"] for arg in added), [1, 2, 3])
            self.assertTrue(all((season_dir / f"S01E{ep:02d}.sources.json").is_file()
                                for ep in (1, 2, 3)))
            deadline = time.monotonic() + 2
            while any(DM.source_refresh_state(self.work["id"], 1, ep).get("status") == "running"
                      for ep in (1, 2, 3)) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual([DM.source_refresh_state(self.work["id"], 1, ep)["status"]
                              for ep in (1, 2, 3)], ["queued", "queued", "queued"])

    def test_download_episode_end_to_end_writes_real_strm(self):
        cfg = self._cfg()
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        submitted = []

        class MemoryDrive:
            def __init__(self):
                self.data = {"root": [{"id": "f1", "name": "release.mkv", "dir": False}]}
                self.counter = 0

            def entries(self, parent):
                return [dict(x) for x in self.data.get(str(parent), [])]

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
                            return
                raise ValueError("missing fid")

            def rename(self, fid, name):
                for entries in self.data.values():
                    for item in entries:
                        if item["id"] == fid:
                            item["name"] = name
                            return
                raise ValueError("missing fid")

            def delete(self, fid):
                return True

        def fake_submit(cfg_arg, url, log=None):
            submitted.append(url)
            return {"cloud_destination": {"type": "115", "mount_id": "m1",
                                          "cid": "root", "task_cid": "tc1",
                                          "temp_root_cid": "tr1"},
                    "cloud_hash": "a" * 40}

        drive = MemoryDrive()
        with patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(video_store, "target_error", return_value=""), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries", return_value=[]), \
             patch.object(video_manager.VideoManager, "check_existing_video", return_value=(False, None)), \
             patch.object(DM.BUS, "expand_and_persist", return_value=0), \
             patch.object(engine, "_submit_video_target", side_effect=fake_submit), \
             patch.object(A.event_checker, "download_requested") as requested:
            r = self.post("/api/work/download_episode",
                          {"id": self.work["id"], "season": 1, "ep": 1})
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(submitted), 1)
        self.assertTrue(submitted[0].startswith("magnet:?xt=urn:btih:" + "a" * 40))
        requested.assert_called_once()
        saved = A.C.load()
        self.assertEqual(len(saved["tasks"]), 1)
        task = saved["tasks"][0]
        self.assertEqual(task["hash"], "a" * 40)
        self.assertEqual(task["cloud_destination"]["task_cid"], "tc1")

        # 引擎收尾：fake 115 完成 → 规范命名 → 写真实 .strm → history done。
        cfg2 = A.C.load()
        with patch.object(library, "get", return_value=self.work), \
             patch.object(video_store, "completed",
                          return_value=[{"fid": "f1", "pc": "pc1",
                                         "n": "release.mkv", "s": 123}]), \
             patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store, "ensure_115_ready", return_value=True), \
             patch.object(video_store, "cleanup_cloud_temp"), \
             patch.object(video_store, "rebind_targets"), \
             patch.object(cloud_layout, "CloudLayout", return_value=drive), \
             patch.object(DM, "notify_done"):
            result = engine.run(cfg2, log=lambda *a: None, follow_check=False)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["done"], 1, result)
        self.assertEqual(cfg2["tasks"], [])
        done = cfg2["history"][-1]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["download_type"], "115")
        self.assertEqual(done["name"], "release.mkv")
        self.assertEqual(done["size_bytes"], 123)
        strm_path = Path(done["strm"])
        self.assertTrue(strm_path.is_file(), strm_path)
        url = strm_path.read_text(encoding="utf-8").strip()
        self.assertIn("/v/115/m1~pc1/", url)
        self.assertIn(urllib.parse.quote("测试作品 - S01E01.mkv"), url)
        self.assertIn("http://anifin.test", url)
        # 可播地址解析：真实 strm 可被 VideoManager 反查到；占位不算。
        with patch.object(library, "get", return_value=self.work), \
             patch.object(library, "catalog_entry", return_value=self.work):
            vm = video_manager.VideoManager(cfg2)
            self.assertEqual(vm.find_real_url(self.work, 1, 1), url)
            parsed = vm.parse_strm(url)
            self.assertEqual(parsed["kind"], "real")
            self.assertEqual(parsed["fid"], "m1~pc1")
            self.assertFalse(placeholder.is_placeholder_url(url))

    def test_download_episode_only_bilibili_source_reports_clear_error(self):
        write_sidecar(self.meta, self.work["path"], 1, self.side[:1])
        self.save_cfg(**self._cfg())
        with patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries", return_value=[]), \
             patch.object(DM.BUS, "expand_and_persist", return_value=0), \
             patch.object(A.event_checker, "download_requested") as requested:
            r = self.post("/api/work/download_episode",
                          {"id": self.work["id"], "season": 1, "ep": 1})
        self.assertFalse(r["ok"])
        self.assertIn("未找到", r["error"])
        requested.assert_not_called()
        self.assertEqual(A.C.load()["tasks"], [])

    def test_download_history_retry_replays_bili_record_without_source_lookup(self):
        cfg = self._cfg()
        cfg["history"] = [{
            "work": self.work["id"], "season": 1, "ep": 1, "status": "failed",
            "error": "115 并发上限", "source": "bilibili",
            "title": "测试作品 - S01E01", "original_name": "测试作品 - S01E01",
            "bili": True, "bili_job": "bili-retry-api-1-1",
            "bili_ep": {"bvid": "BVretry", "cid": 101, "page": 1, "ep_id": 0},
            "bili_hash": "bili-retry-api-1-1",
            "bili_kind": "115", "bili_dest": "/tmp/bili-retry-api-1-1.mp4",
            "bili_cid": "dir-1", "bili_mount_id": "m1",
            "bili_dir_parts": ["动漫", "测试作品 (2026)", "Season 01"],
            "bili_filename": "测试作品 - S01E01 - B站官方.mp4",
            "source_url": "https://www.bilibili.com/video/BVretry",
            "rel": self.work["path"], "library": "动漫",
        }]
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        started = []
        with patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda c, task, cookies, log=None: started.append(task)), \
             patch.object(engine, "_bili_storage_target") as storage, \
             patch.object(engine, "add_video_download") as add, \
             patch("video_events.wake"), \
             patch.object(A.event_checker, "download_requested") as requested:
            r = self.post("/api/work/download_episode",
                          {"id": self.work["id"], "season": 1, "ep": 1, "retry": True})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r.get("direct"), r)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["bili_job"], "bili-retry-api-1-1")
        self.assertEqual(started[0]["bili_kind"], "115")
        self.assertEqual(started[0]["bili_ep"]["cid"], 101)
        self.assertEqual(started[0]["bili_filename"], "测试作品 - S01E01 - B站官方.mp4")
        storage.assert_not_called()
        add.assert_not_called()
        requested.assert_called_once()
        saved = A.C.load()
        self.assertEqual(len(saved["tasks"]), 1)
        self.assertEqual(saved["tasks"][0]["bili_job"], "bili-retry-api-1-1")
        self.assertEqual(saved["history"][0]["bili_job"], "bili-retry-api-1-1")

    def test_download_history_retry_resolves_annotated_split_work(self):
        s1 = make_work(wid="old-s1", title="测试作品 第一季",
                       path="动漫/2026年-春季番/测试作品 第一季 (2026)")
        s1.update({"series_id": "sid-1", "season_number": 1, "season_label": "第一季"})
        s2 = make_work(wid="new-s2", title="测试作品 第二季",
                       path="动漫/2026年-秋季番/测试作品 第二季 (2026)",
                       seasons=[{"season": 2, "episodes": [{"ep": 1}]}])
        s2.update({"series_id": "sid-1", "season_number": 2, "season_label": "第二季"})
        cfg = self._cfg()
        cfg["history"] = [{
            "work": "old-s1", "season": 2, "ep": 1, "status": "failed",
            "error": "boom", "source": "bilibili",
            "title": "测试作品 - S02E01", "original_name": "测试作品 - S02E01",
            "bili": True, "bili_job": "bili-split-api",
            "bili_ep": {"bvid": "BVsplitapi", "cid": 9, "page": 1, "ep_id": 0},
            "bili_hash": "bili-split-api", "bili_kind": "115",
            "bili_dest": "/tmp/bili-split-api.mp4", "bili_cid": "cid",
            "bili_mount_id": "m1",
            "bili_dir_parts": ["动漫", "测试作品 第二季 (2026)", "Season 02"],
            "bili_filename": "测试作品 - S02E01 - B站官方.mp4",
            "source_url": "https://www.bilibili.com/video/BVsplitapi",
            "rel": s2["path"], "library": "动漫",
        }]
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        started = []
        with patch.object(A.library, "get", return_value=s2), \
             patch.object(A.library, "catalog_entry", return_value=s2), \
             patch.object(A, "_download_work_index",
                          return_value=DM.download_history.WorkIndex([s1, s2])), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda c, task, cookies, log=None: started.append(task)), \
             patch("video_events.wake"), \
             patch.object(A.event_checker, "download_requested"):
            r = self.post("/api/work/download_episode",
                          {"id": "new-s2", "season": 2, "ep": 1, "retry": True})
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["bili_job"], "bili-split-api")
        self.assertEqual(started[0]["work"], "new-s2")
        self.assertEqual(started[0]["ep"], 1)

    def test_download_history_retry_multiple_failed_items_rebuilds_each(self):
        magnet = "magnet:?xt=urn:btih:" + "c" * 40
        cfg = self._cfg()
        cfg["history"] = [
            {"work": self.work["id"], "season": 1, "ep": 1, "status": "failed",
             "error": "115 并发上限", "source": "bilibili",
             "title": "测试作品 - S01E01", "original_name": "测试作品 - S01E01",
             "bili": True, "bili_job": "bili-group-1-1",
             "bili_ep": {"bvid": "BVgroup1", "cid": 11, "page": 1, "ep_id": 0},
             "bili_hash": "bili-group-1-1", "bili_kind": "115",
             "bili_dest": "/tmp/bili-group-1-1.mp4", "bili_cid": "dir-1",
             "bili_mount_id": "m1",
             "bili_dir_parts": ["动漫", "测试作品 (2026)", "Season 01"],
             "bili_filename": "测试作品 - S01E01 - B站官方.mp4",
             "source_url": "https://www.bilibili.com/video/BVgroup1",
             "rel": self.work["path"], "library": "动漫"},
            {"work": self.work["id"], "season": 1, "ep": 2, "status": "failed",
             "error": "timeout", "source": "mikan", "hash": "c" * 40,
             "source_url": magnet, "title": "Test - 02",
             "source_title": "[G1] Test - 02 [1080p]",
             "rel": self.work["path"], "library": "动漫"},
        ]
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        started = []
        added = []

        def fake_add(cfg_arg, args, log=None):
            added.append(args)
            return {"ok": True, "task": {"work": args["work_id"], "season": 1,
                                         "ep": args["episode"], "hash": "c" * 40}}

        with patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(engine, "_bili_start_job",
                          side_effect=lambda c, task, cookies="", log=None: started.append(task)), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch("video_events.wake"), \
             patch.object(A.event_checker, "download_requested"):
            r1 = self.post("/api/work/download_episode",
                           {"id": self.work["id"], "season": 1, "ep": 1, "retry": True})
            r2 = self.post("/api/work/download_episode",
                           {"id": self.work["id"], "season": 1, "ep": 2, "retry": True})
        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["bili_job"], "bili-group-1-1")
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["url"], magnet)
        saved = A.C.load()
        self.assertEqual(len(saved["tasks"]), 2)
        self.assertEqual({t.get("bili_job") or t.get("hash") for t in saved["tasks"]},
                         {"bili-group-1-1", "c" * 40})

    def test_seed_pending_downloads_clears_stale_bili_fields(self):
        cfg = self._cfg()
        cfg["history"] = [{
            "work": self.work["id"], "season": 1, "ep": 1,
            "status": "failed", "error": "115 并发上限", "source": "bilibili",
            "bili": True, "bili_job": "old-bili",
            "bili_ep": {"bvid": "BVold"}, "bili_kind": "115",
            "source_url": "https://www.bilibili.com/video/BVold",
        }]
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        with patch.object(A.library, "get", return_value=self.work):
            added = A._seed_pending_downloads(A.C.load(), self.work, self.work["id"], [1])
        self.assertGreaterEqual(added, 1)
        row = A.C.load()["history"][0]
        self.assertNotIn("bili_job", row)
        self.assertNotIn("bili_ep", row)
        self.assertIn(row["status"], ("queued", "searching"))

    def test_download_source_season_picks_highest_score_per_group(self):
        self.work["seasons"][0]["episodes"].append({"ep": 2, "name": "第2集"})
        side = [
            single_source(1, "GroupA", 100, ih="1" * 40),
            single_source(1, "GroupA", 700, ih="2" * 40),
            single_source(2, "GroupA", 300, ih="3" * 40),
            single_source(1, "GroupB", 999, ih="4" * 40),
        ]
        write_sidecar(self.meta, self.work["path"], 1, side)
        write_sidecar(self.meta, self.work["path"], 2, [side[2], side[3]])
        cfg = self._cfg()
        cfg["sources"] = {}
        Path(A.C.CFG_PATH).write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        added = []

        def fake_add(cfg_arg, args, log=None):
            added.append(args)
            return {"ok": True, "task": {"ep": args["episode"]}}

        with patch.object(A.library, "get", return_value=self.work), \
             patch.object(A.library, "catalog_entry", return_value=self.work), \
             patch.object(DM.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "add_video_download", side_effect=fake_add), \
             patch.object(DM.BUS, "expand_and_persist", return_value=0), \
             patch.object(DM.C, "update"), \
             patch.object(A.event_checker, "download_requested"):
            r = self.post("/api/work/download_source", {
                "id": self.work["id"], "season": 1, "source": "mikan",
                "group": "GroupA"})
        self.assertTrue(r["ok"], r)
        self.assertEqual([a["episode"] for a in added], [1, 2])
        self.assertTrue(added[0]["url"].startswith("magnet:?xt=urn:btih:" + "2" * 40))
        self.assertTrue(added[1]["url"].startswith("magnet:?xt=urn:btih:" + "3" * 40))
        self.assertTrue(all(a["allow_multi_version"] for a in added))


class SourceSelectionAcceptanceTests(unittest.TestCase):
    """视频选源：评分、默认源、整季合集推荐、B站直下降权/忽略。"""

    def test_score_weights(self):
        self.assertEqual(engine.score("Show 2160p"), 100)
        self.assertEqual(engine.score("Show 4K"), 100)
        self.assertEqual(engine.score("Show 1080p"), 60)
        self.assertEqual(engine.score("Show 720p"), 10)
        self.assertEqual(engine.score("Show 1080p 10bit HEVC 中字"), 60 + 15 + 8 + 10)
        self.assertEqual(engine.score("Show 1080p BDRip 简繁"), 60 + 20 + 10 + 4)

    def test_choose_series_source_prefers_complete_then_score_and_skips_bilibili(self):
        items = [
            {"title": "[G1] Show - 01 1080p", "ep": 1, "source": "mikan",
             "quality": {"group": "G1"}, "score": 100},
            {"title": "[G1] Show - 02 1080p", "ep": 2, "source": "mikan",
             "quality": {"group": "G1"}, "score": 100},
            {"title": "[G2] Show - 01 2160p", "ep": 1, "source": "mikan",
             "quality": {"group": "G2"}, "score": 900},
            {"title": "B站 Show - 01", "ep": 1, "source": "bilibili",
             "direct": True, "quality": {"group": "B站"}, "score": 99999},
        ]
        group, info = engine.choose_series_source(items, expected_eps=[1, 2])
        self.assertEqual(group, "G1")
        self.assertTrue(info["full"])
        self.assertEqual(info["coverage"], 2)
        # 偏好完整组时，即使另一组平均分更高也尊重偏好。
        group2, _ = engine.choose_series_source(items, "G1", expected_eps=[1, 2])
        self.assertEqual(group2, "G1")
        # 只有 B 站直下时没有可离线默认源。
        only_bili = [it for it in items if it["source"] == "bilibili"]
        group3, info3 = engine.choose_series_source(only_bili, expected_eps=[1])
        self.assertEqual(group3, "")
        self.assertEqual(info3["groups"], 0)

    def test_follow_default_source_prefers_whole_season_batch_with_quality_gate(self):
        work = make_work(eps=3)
        good = batch_source("BatchGood", 900, resolution="1080p", episode_range=None)
        low_res = batch_source("Batch720", 950, resolution="720p", episode_range=None)
        items = [
            single_source(1, "Single", 500),
            single_source(2, "Single", 500),
            single_source(3, "Single", 500),
            good, low_res,
        ]
        group, info = engine.choose_follow_source_group(
            items, "", expected_eps={1, 2, 3}, work=work, season=1)
        self.assertEqual(group, "BatchGood")
        self.assertTrue(info["batch"])
        self.assertEqual(info["coverage"], 3)
        # 指定了字幕组后不跨组推荐其它合集。
        group2, _ = engine.choose_follow_source_group(
            items, "Single", expected_eps={1, 2, 3}, work=work, season=1)
        self.assertEqual(group2, "Single")
        # 低画质合集不满足质量门槛，回退到单集完整组。
        no_good = [it for it in items if it is not good]
        group3, info3 = engine.choose_follow_source_group(
            no_good, "", expected_eps={1, 2, 3}, work=work, season=1)
        self.assertEqual(group3, "Single")
        self.assertFalse(info3.get("batch"))

    def test_default_source_group_from_sidecars_and_single_preferred_over_batch(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            work = make_work(eps=2)
            side = [
                single_source(1, "Single", 600, ih="a" * 40),
                single_source(2, "Single", 600, ih="b" * 40),
                batch_source("Batch", 900, ih="c" * 40, episode_range=None),
            ]
            write_sidecar(meta, work["path"], 1, side)
            write_sidecar(meta, work["path"], 2, side[:2])
            rel = work["path"]
            cfg = {"meta_dir": str(meta)}
            with patch.object(DS, "sources_for_work",
                              return_value=DS.sources_for_work("w", meta_dir=str(meta),
                                                               rel_path=rel)):
                self.assertEqual(follow_ops.select_default_source_group(cfg, work, 1),
                                 "Batch")
            # 点播默认候选优先单集，不因合集高分覆盖单集；缺单集时才回退合集。
            defs = DS.defaults_for_work("w", meta_dir=str(meta), rel_path=rel)
            self.assertEqual(defs[(1, 1)]["source"], "mikan")
            self.assertFalse(defs[(1, 1)].get("batch"))
            only_batch = [batch_source("Batch", 900, ih="c" * 40, episode_range=None)]
            write_sidecar(meta, rel, 1, only_batch)
            defs2 = DS.defaults_for_work("w", meta_dir=str(meta), rel_path=rel)
            self.assertTrue(defs2[(1, 1)].get("batch"))


class DuplicateDetectionAcceptanceTests(unittest.TestCase):
    """重复文件判断：下载预检 size/标签、strm 去重、B站直下 v2 去重。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.work = make_work(eps=2)
        self.target = {"mount_id": "m1", "type": "115", "cid": "root",
                       "virtual": "/115网盘/视频"}
        self.cfg = {
            "meta_dir": str(self.meta), "public_base": "http://anifin.test",
            "video_target": self.target,
            "mounts": [{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}],
            "storage": {"115": {"enabled": True, "cookies": "ck"}},
            "tasks": [], "history": [], "follow": [],
        }

    def _tree(self, entries):
        series = "测试作品 (2026) {tmdb-1}"
        return {
            "root": [{"n": "动漫", "cid": "c_cat"}],
            "c_cat": [{"n": series, "cid": "c_work"}],
            "c_work": [{"n": "Season 01", "cid": "c_s1"}],
            "c_s1": list(entries),
        }

    def _with_115(self, tree):
        def fake_list(cookie, cid):
            return list(tree.get(str(cid), []))
        return patch.multiple(
            video_store, cookies=patch.object(video_store, "cookies", return_value="ck"),
            **{"v115.list_dir": patch.object(video_store.v115, "list_dir",
                                             side_effect=fake_list)}
        )

    def test_precheck_any_playable_episode_version_skips_download(self):
        tree = self._tree([
            {"n": "测试作品 - S01E01 - GroupA - 1080p.mkv", "fid": "f1",
             "fc": 1, "s": 100},
            {"n": "测试作品 - S01E01.mkv", "fid": "f2", "fc": 1, "s": 200},
        ])
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))):
            vm = video_manager.VideoManager(self.cfg)
            # 同字幕组/分辨率/位深：跳过。
            self.assertTrue(vm.check_existing_video(
                self.work, 1, 1, "[GroupA] 测试作品 01 [1080p]")[0])
            # 已有任一可播放版本（包括未带版本名的副本）：都跳过。
            self.assertTrue(vm.check_existing_video(
                self.work, 1, 1, "[GroupB] 测试作品 01 [1080p]")[0])
            self.assertTrue(vm.check_existing_video(
                self.work, 1, 1, "[GroupA] 测试作品 01 [1080p] [10bit HDR]")[0])
            # size 不再改变“本集已有可播放视频”的判定。
            self.assertTrue(vm.check_existing_video(self.work, 1, 1, "", 200)[0])
            self.assertTrue(vm.check_existing_video(self.work, 1, 1, "", 201)[0])
            self.assertTrue(vm.check_existing_video(self.work, 1, 1, "", 0)[0])

    def test_download_precheck_skips_without_creating_new_task(self):
        tree = self._tree([
            {"n": "测试作品 - S01E01 - GroupA - 1080p.mkv", "fid": "f1",
             "fc": 1, "s": 100},
        ])
        cfg = dict(self.cfg)
        with patch.object(video_store, "target_error", return_value=""), \
             patch.object(library, "scan", return_value=[]), \
             patch.object(library, "invalidate"), \
             patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))), \
             patch.object(engine, "_video_targets", return_value=[]), \
             patch.object(engine, "offline_add_url") as offline, \
             patch.object(DM.C, "load", return_value={"history": []}), \
             patch.object(DM.C, "patch"):
            r = DM.add_video_download(cfg, {
                "title": "测试作品", "library": "动漫", "year": "2026",
                "tmdb": "1", "season": 1, "episode": 1,
                "source_title": "[GroupA] 测试作品 01 [1080p]",
                "url": "magnet:?xt=urn:btih:" + "a" * 40,
            }, log=lambda *a: None)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r.get("duplicate"), r)
        offline.assert_not_called()
        self.assertEqual(cfg.get("tasks") or [], [])

    def test_cross_root_duplicate_strm_maps_once_and_versions_kept(self):
        upper = self.root / "upper"
        meta = self.root / "meta"
        work = self.work
        url = "http://anifin.test/v/115/m1~f123/测试作品%20-%20S01E01.mp4"
        for root in (upper, meta):
            d = root / work["path"] / "Season 01"
            d.mkdir(parents=True, exist_ok=True)
            (d / "测试作品 - S01E01.strm").write_text(url, encoding="utf-8")
        # 重复命名 v2 合并去重，不同版本（2160p）保留；占位 strm 不算真实视频。
        d = meta / work["path"] / "Season 01"
        (d / "测试作品 - S01E01 - v2.strm").write_text(
            "http://anifin.test/v/115/m1~f456/测试作品%20-%20S01E01%20-%20v2.mp4",
            encoding="utf-8")
        (d / "测试作品 - S01E01 - 2160p.strm").write_text(
            "http://anifin.test/v/115/m1~f789/测试作品%20-%20S01E01%20-%202160p.mp4",
            encoding="utf-8")
        (d / "测试作品 - S01E02.strm").write_text(
            "http://anifin.test/v/placeholder/abcdef123456/S01E02", encoding="utf-8")
        cfg = {"meta_dir": str(meta), "public_base": "http://anifin.test",
               "video_target": self.target}
        with patch("meta_layout.USER_LAYER_ROOT", str(upper)), \
             patch("meta_layout.META_ROOT", str(meta)), \
             patch.dict(os.environ, {"ANIFIN_STRM_VERIFY_DIR": str(self.root / "verify")}):
            # 后台核验负责收敛重复 strm；详情读路径只读缓存，不再有写副作用。
            strm_verify.refresh(cfg, work)
            result = video_manager.VideoManager(cfg).existing_video_map(work)
        self.assertIn((1, 1), result)
        self.assertEqual(len(result[(1, 1)]["videos"]), 2)
        names = {v["name"] for v in result[(1, 1)]["videos"]}
        self.assertEqual(names, {"测试作品 - S01E01.mp4",
                                 "测试作品 - S01E01 - 2160p.mp4"})
        self.assertFalse((d / "测试作品 - S01E01 - v2.strm").exists())
        self.assertNotIn((1, 2), result)  # 占位不算视频

    def test_bili_direct_v2_collision_is_idempotent(self):
        class MemoryDrive:
            def __init__(self):
                self.data = {
                    "root": [{"id": "anime", "name": "动漫", "dir": True}],
                    "anime": [{"id": "work", "name": "测试作品 (2026) {tmdb-1}",
                               "dir": True}],
                    "work": [{"id": "season", "name": "Season 01", "dir": True}],
                    "season": [
                        {"id": "base", "name": "测试作品 - S01E01.mp4", "dir": False},
                        {"id": "other", "name": "测试作品 - S01E01 - B站.mp4",
                         "dir": False},
                        {"id": "bili", "name": "S01E01 - B站.mp4", "dir": False},
                    ],
                }

            def entries(self, parent):
                return [dict(x) for x in self.data.get(str(parent), [])]

            def mkdir(self, parent, name):
                raise AssertionError("directory should already exist")

            def move(self, fid, parent):
                for entries in self.data.values():
                    for item in list(entries):
                        if item["id"] == fid:
                            entries.remove(item)
                            self.data[str(parent)].append(item)
                            return
                raise ValueError("missing")

            def rename(self, fid, name):
                for entries in self.data.values():
                    for item in entries:
                        if item["id"] == fid:
                            item["name"] = name
                            return
                raise ValueError("missing")

        drive = MemoryDrive()
        task = {"season": 1, "ep": 1}
        out = cloud_layout.normalize(
            drive, "root", {"title": "测试作品", "year": "2026", "tmdb": "1",
                            "library": "动漫"},
            task, [{"fid": "bili", "n": "S01E01 - B站.mp4"}])
        self.assertEqual(out[0]["n"], "测试作品 - S01E01 - B站 v2.mp4")
        # 再整理一次同一 fid：应保持 v2 文件名，不继续叠加 v3/v2。
        again = cloud_layout.normalize(
            drive, "root", {"title": "测试作品", "year": "2026", "tmdb": "1",
                            "library": "动漫"},
            task, [{"fid": "bili", "n": "S01E01 - B站.mp4"}])
        self.assertEqual(again[0]["n"], "测试作品 - S01E01 - B站 v2.mp4")
        self.assertEqual(sorted(x["name"] for x in drive.entries("season")),
                         sorted(["测试作品 - S01E01.mp4",
                                 "测试作品 - S01E01 - B站.mp4",
                                 "测试作品 - S01E01 - B站 v2.mp4"]))

    def test_write_strm_same_version_updates_in_place_other_version_separate(self):
        work = self.work
        cfg = self.cfg
        with patch("meta_layout.USER_LAYER_ROOT", str(self.root / "upper")), \
             patch("meta_layout.META_ROOT", str(self.meta)), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch("video_events.playback_ready"), \
             patch("events.publish"):
            vm = video_manager.VideoManager(cfg)
            p1 = vm.write_strm(work, "测试作品", "m1~f1", "测试作品 - S01E01.mkv",
                               "115", 1, 1)
            p2 = vm.write_strm(work, "测试作品", "m1~f1", "测试作品 - S01E01.mkv",
                               "115", 1, 1)
            p3 = vm.write_strm(work, "测试作品", "m1~f2",
                               "测试作品 - S01E01 - GroupB - 1080p.mkv", "115", 1, 1)
        self.assertEqual(p1, p2)
        self.assertNotEqual(p1, p3)
        self.assertEqual(len(list((self.meta / work["path"] / "Season 01").glob("*.strm"))), 2)
        self.assertEqual(
            Path(p1).read_text(encoding="utf-8"),
            "http://anifin.test/v/115/m1~f1/" +
            urllib.parse.quote("测试作品 - S01E01.mkv"))


if __name__ == "__main__":
    unittest.main()
