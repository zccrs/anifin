"""追番路由行为：加入/取消、source_pref 真实季号、season_download、history、timeline。"""
import json
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))


def split_work(eps=3):
    return {
        "id": "w2",
        "title": "无职转生 第二季",
        "path": "动漫/2023年-夏季番/无职转生 第二季 (2023)",
        "year": "2023",
        "library": "动漫",
        "tmdb": "94664",
        "series_id": "tmdb:94664",
        "series_title": "无职转生",
        "season_number": 2,
        "season_label": "第二季",
        "seasons": [{"season": 1, "episodes": [
            {"ep": i, "aired": f"2023-07-{i + 2:02d}"} for i in range(1, eps + 1)]}],
    }


def multi_work():
    return {
        "id": "wm",
        "title": "冰之城墙",
        "path": "动漫/2024年-冬季番/冰之城墙 (2024)",
        "library": "动漫",
        "seasons": [
            {"season": 1, "episodes": [{"ep": 1, "aired": "2024-01-06"}]},
            {"season": 2, "episodes": [{"ep": 1, "aired": "2024-04-06"}]},
        ],
    }


class _InlineThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None, **kw):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)

    def join(self):
        pass


class FollowApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as A
        cls.A = A
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patch_cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.patch_cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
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
        cls.patch_cfg.stop()
        if not cls.ready:
            cls.A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def setUp(self):
        self.A.event_checker.reset()
        Path(self.A.C.CFG_PATH).unlink(missing_ok=True)
        self.A.C.load()
        # Follow tests below exercise the workflow after a valid storage target
        # has passed its independent configuration check.
        self.target_ok = patch.object(self.A.follow_ops, "follow_preflight", return_value="")
        self.target_ok.start()

    def tearDown(self):
        self.target_ok.stop()
        self.A.event_checker.wait_idle(2)
        self.A.event_checker.reset()

    def test_follow_entrypoints_reject_missing_video_target_before_mutation(self):
        A = self.A
        error = "请先在设置中选择视频存储目录"
        with patch.object(A.follow_ops, "follow_preflight", return_value=error), \
             patch.object(A.follow_ops, "start_follow") as start:
            for path, body in (
                ("/api/follow/start", {"id": "w2", "name": "作品"}),
                ("/api/follow/season_download", {"id": "w2", "season": 1}),
                ("/api/follow", {"id": "w2", "name": "作品"}),
            ):
                with self.subTest(path=path):
                    result = self.post(path, body)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["error"], error)
                    self.assertEqual(A.C.load().get("follow") or [], [])
            start.assert_not_called()

    def call(self, path, body=None, method=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
            headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def get(self, path):
        return self.call(path)

    def post(self, path, body):
        return self.call(path, body)

    def threads_inline(self, run_follow_sources=False):
        stack = ExitStack()
        stack.enter_context(patch.object(self.A.threading, "Thread", _InlineThread))
        if not run_follow_sources:
            stack.enter_context(patch.object(self.A, "_queue_follow_source_refresh"))
        return stack

    def test_follow_get_and_post_upsert(self):
        r = self.get("/api/follow")
        self.assertTrue(r["ok"])
        self.assertEqual(r["follow"], [])
        self.post("/api/follow", {"id": "w1", "name": "A"})
        self.post("/api/follow", {"id": "w1", "name": "重复"})
        self.post("/api/follow", {"item": {"id": "w2", "name": "B"}})
        r = self.get("/api/follow")
        self.assertEqual([(x["id"], x["name"]) for x in r["follow"]], [("w1", "A"), ("w2", "B")])

    def test_follow_start_new_split_work_uses_structural_season_and_baseline(self):
        A = self.A
        work = split_work()
        A.C.patch({"engine": {"follow_history_threshold": 20}})
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}) as start, \
             patch.object(A.engine, "follow_baseline_ep", return_value=7) as fbl, \
             patch.object(A, "_default_follow_source_group", return_value="GroupA") as dfs, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["mikan", "bilibili"]})
        self.assertTrue(r["ok"])
        rec = r["follow"][0]
        self.assertEqual(rec["id"], "w2")
        self.assertEqual(rec["seasons"], [1])
        self.assertEqual(rec["baseline_ep"], 7)
        self.assertEqual(rec["channels"], ["mikan", "bilibili"])
        self.assertEqual(rec["source_groups"], {"1": "GroupA", "2": "GroupA"})
        self.assertEqual(rec["source_group"], "GroupA")
        fbl.assert_called_once_with(work, threshold=20)
        self.assertEqual(dfs.call_args.args[2], 1)
        saved = A.C.load()
        self.assertEqual(saved["source_prefs"]["w2"]["1"], {"source": "", "group": "GroupA"})
        self.assertEqual(saved["source_prefs"]["w2"]["2"], {"source": "", "group": "GroupA"})
        self.assertEqual(start.call_args.args[1], "w2")

    def test_follow_start_refreshes_bilibili_and_persists_sidecar(self):
        A = self.A
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            work = split_work(eps=1)
            d = meta / work["path"] / "Season 01"
            d.mkdir(parents=True)
            A.C.patch({"meta_dir": str(meta), "sources": {"bilibili": {"cookies": "ck"}}})
            found = {(1, 1): [{
                "source": "bilibili", "release_title": "[B站] 无职转生 第1话",
                "direct": True, "quality": {"group": "B站", "up": "测试UP"},
                "bili_ep": {"bvid": "BVfollowtest", "page": 1, "cid": 321,
                            "ep_id": 0, "author": "测试UP"},
            }]}
            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
                 patch.object(A.engine, "follow_baseline_ep", return_value=0), \
                 patch.object(A, "_default_follow_source_group", return_value="GroupA"), \
                 patch.object(A, "_seed_pending_downloads", return_value=0), \
                 patch.object(A.follow_ops, "schedule_user_library_refresh"), \
                 patch.object(A.follow_ops, "sync_follow_to_jellyfin"), \
                 patch.object(A.event_checker, "follow_changed"), \
                 patch.object(A.vbili, "collect_for_work", return_value=(found, [])) as collect, \
                 patch.object(A.source_refresh, "_search_source", return_value=[]), \
                 self.threads_inline(run_follow_sources=True):
                response = self.post("/api/follow/start", {
                    "id": work["id"], "name": work["title"], "channels": ["bilibili"]})
            self.assertTrue(response["ok"], response)
            collect.assert_called_once()
            sidecar = d / "S01E01.ugc.sources.json"
            self.assertTrue(sidecar.is_file())
            saved = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(saved["sources"][0]["bili_ep"]["cid"], 321)
            self.assertEqual(saved["sources"][0]["quality"]["up"], "测试UP")

    def test_follow_start_seed_uses_sidecar_source_as_queued(self):
        A = self.A
        import download_sources as DS
        work = split_work(eps=2)
        item = {"title": "[GroupA] 无职转生 - 01 [1080p]", "release_title": "[GroupA] 无职转生 - 01 [1080p]",
                "ep": 1, "season": 1, "source": "mikan", "score": 80,
                "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
                "quality": {"group": "GroupA", "resolution": "1080p"}}
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A.engine, "follow_baseline_ep", return_value=0), \
             patch.object(A.engine, "follow_baseline_seasons", return_value={1: 0}), \
             patch.object(A, "_default_follow_source_group", return_value="GroupA"), \
             patch.object(DS, "sources_for_work", return_value=[{"work_id": "w2"}]), \
             patch.object(A.engine, "_items_from_sidecars", return_value=[item]), \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             patch.object(A.engine, "run_and_save",
                          return_value={"ok": True, "queued": 2}), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["mikan"], "group": "GroupA"})
            self.A.event_checker.wait_idle(2)
        self.assertTrue(r["ok"], r)
        hist = {x["ep"]: x for x in (A.C.load().get("history") or [])}
        self.assertEqual(hist[1]["status"], "queued")
        self.assertEqual(hist[1]["stage"], "已找到片源，准备下载")
        self.assertEqual(hist[2]["status"], "searching")

    def test_channels_bilibili_empty_official_reports_metadata_sources(self):
        A = self.A
        import download_sources as DS
        work = {"id": "chbili1", "title": "冰之城墙 第二季",
                "path": "动漫/2026年-秋季番/冰之城墙 第二季 (2026)",
                "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 14)]}],
                "series_id": "sid", "season_number": 2}
        side = [{"source": "bilibili", "season": 2, "episode": ep, "score": 100 + ep,
                 "release_title": "【4K简中】冰之城墙 第二季 第%d话" % ep,
                 "direct": True, "bili_ep": {"bvid": "BV%d" % ep}}
                for ep in range(1, 14)]
        old_cache = dict(A._CHANNEL_CACHE)
        old_sources = A.source_sites.BUILTIN_SOURCES
        A._CHANNEL_CACHE.clear()
        try:
            with patch.object(A.source_sites, "BUILTIN_SOURCES", []), \
                 patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=side), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "_bili_storage_target", return_value=("", None, "")):
                r = self.get("/api/channels?id=chbili1&season=2")
            self.assertTrue(r["ok"], r)
            bc = next(c for c in r["channels"] if c["id"] == "bilibili")
            self.assertEqual(bc["note"], "B站官方番剧未匹配，元数据已有 13 集 UP/4K 来源可选")
            self.assertNotIn("未找到可用剧集", bc["note"])
            self.assertTrue(bc["groups"])
            A._CHANNEL_CACHE.clear()
            with patch.object(A.source_sites, "BUILTIN_SOURCES", []), \
                 patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=[]), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "_bili_storage_target", return_value=("", None, "")):
                r2 = self.get("/api/channels?id=chbili1&season=2&x=2")
            bc2 = next(c for c in r2["channels"] if c["id"] == "bilibili")
            self.assertEqual(bc2["note"], "B站未找到可用剧集")
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old_cache)
            A.source_sites.BUILTIN_SOURCES = old_sources

    def test_channels_bilibili_local_sources_group_by_up_and_use_full_finished_work_target(self):
        A = self.A
        import download_sources as DS
        work = {"id": "baobei", "title": "宝贝赳赳", "year": "2019", "rating": "5.9",
                "path": "动漫/2019年-夏季番/宝贝赳赳 (2019)",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": ep, "aired": "2019-08-16" if ep == 1 else
                     "2019-09-10" if ep == 13 else ""}
                    for ep in range(1, 53)]}]}
        side = [{"source": "bilibili", "season": 1, "episode": ep, "score": 0,
                 "release_title": "宝贝赳赳 第%d话" % ep, "quality": {
                     "group": "B站", "up": "Iris艾莉丝" if ep <= 29 else "默默爱分享"}}
                for ep in range(1, 53)]
        old_cache = dict(A._CHANNEL_CACHE)
        old_sources = A.source_sites.BUILTIN_SOURCES
        A._CHANNEL_CACHE.clear()
        try:
            with patch.object(A.source_sites, "BUILTIN_SOURCES", []), \
                 patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=side), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "_bili_storage_target", return_value=("", None, "")):
                result = self.get("/api/channels?id=baobei&season=1&local=1")
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old_cache)
            A.source_sites.BUILTIN_SOURCES = old_sources
        self.assertTrue(result["ok"], result)
        bili = next(c for c in result["channels"] if c["id"] == "bilibili")
        self.assertEqual((bili["expected_eps"], bili["target_eps"]), (52, 52))
        groups = {g["up"]: g for g in bili["groups"]}
        self.assertEqual(set(groups), {"Iris艾莉丝", "默默爱分享"})
        self.assertEqual(groups["Iris艾莉丝"]["count"], 29)
        self.assertEqual(groups["默默爱分享"]["count"], 23)
        for up, group in groups.items():
            self.assertEqual((group["name"], group["group"], group["source"]),
                             ("B站", "B站", "bilibili"))
            self.assertEqual(group["selection_key"], "bilibili|B站|" + up)
            self.assertEqual((group["expected_eps"], group["target_eps"], group["score"]),
                             (52, 52, 0))
            self.assertFalse(group["complete"])

    def test_channels_keeps_airing_target_when_future_air_dates_are_explicit(self):
        A = self.A
        import download_sources as DS
        today = time.strftime("%Y-%m-%d")
        future = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400 * 30))
        work = {"id": "airing", "title": "正在播出", "seasons": [{"season": 1, "episodes": [
            {"ep": ep, "aired": today if ep <= 13 else future} for ep in range(1, 53)]}]}
        old_cache = dict(A._CHANNEL_CACHE)
        old_sources = A.source_sites.BUILTIN_SOURCES
        A._CHANNEL_CACHE.clear()
        try:
            with patch.object(A.source_sites, "BUILTIN_SOURCES", []), \
                 patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=[]), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "_bili_storage_target", return_value=("", None, "")):
                result = self.get("/api/channels?id=airing&season=1&local=1")
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old_cache)
            A.source_sites.BUILTIN_SOURCES = old_sources
        bili = next(c for c in result["channels"] if c["id"] == "bilibili")
        self.assertEqual((bili["expected_eps"], bili["target_eps"]), (52, 13))

    def test_follow_start_seeds_pending_and_triggers_engine(self):
        A = self.A
        work = split_work(eps=3)
        A.C.patch({"engine": {"follow_history_threshold": 30}})
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A.engine, "follow_baseline_ep", return_value=0), \
             patch.object(A.engine, "follow_baseline_seasons", return_value={1: 0}), \
             patch.object(A, "_default_follow_source_group", return_value="GroupA"), \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             patch.object(A.engine, "run_and_save",
                          return_value={"ok": True, "queued": 3}) as run, \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["dmhy"], "group": "ChosenGroup",
                                                "source": "dmhy", "up": "测试 UP"})
            self.A.event_checker.wait_idle(2)
        self.assertTrue(r["ok"], r)
        rec = r["follow"][0]
        self.assertEqual(rec["source_groups"]["1"], "ChosenGroup")
        self.assertEqual(rec["source_ups"]["1"], "测试 UP")
        self.assertEqual(A.C.load()["source_prefs"]["w2"]["1"],
                         {"source": "dmhy", "group": "ChosenGroup", "up": "测试 UP"})
        hist = A.C.load().get("history") or []
        self.assertEqual(len(hist), 3)
        self.assertEqual(sorted(x["ep"] for x in hist), [1, 2, 3])
        self.assertTrue(all(x["status"] == "searching" and x["source"] == "follow"
                            for x in hist))
        run.assert_called_once()
        self.assertTrue(run.call_args.kwargs.get("force"))
        self.assertEqual(run.call_args.kwargs.get("only_work"), "w2")

    def test_follow_start_seed_respects_baseline_episode(self):
        A = self.A
        work = split_work(eps=4)
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A.engine, "follow_baseline_ep", return_value=3), \
             patch.object(A.engine, "follow_baseline_seasons", return_value={1: 3}), \
             patch.object(A, "_default_follow_source_group", return_value="GroupA"), \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             patch.object(A.engine, "run_and_save",
                          return_value={"ok": True, "queued": 1}), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["dmhy"]})
        self.assertTrue(r["ok"], r)
        hist = A.C.load().get("history") or []
        self.assertEqual([x["ep"] for x in hist], [4])

    def test_follow_start_existing_migrated_record_normalizes_season_and_keeps_pref(self):
        A = self.A
        work = split_work()
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "channels": ["mikan"],
                               "seasons": [2], "baseline_ep": 12,
                               "source_groups": {"2": "GroupB"}, "season_baselines": {"2": 20}}]})
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A, "_default_follow_source_group") as dfs, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["bilibili"]})
        self.assertTrue(r["ok"])
        rec = r["follow"][0]
        self.assertEqual(rec["seasons"], [1])
        self.assertEqual(rec["channels"], ["mikan", "bilibili"])
        self.assertEqual(rec["baseline_ep"], 12)
        self.assertEqual(rec["source_groups"], {"2": "GroupB", "1": "GroupB"})
        self.assertEqual(rec["source_group"], "GroupB")
        dfs.assert_not_called()

    def test_follow_start_include_history_resets_baselines_and_seeds_pending(self):
        A = self.A
        work = split_work()
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "channels": ["mikan"],
                               "seasons": [2], "baseline_ep": 12,
                               "season_baselines": {"2": 20}}]})
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A, "_default_follow_source_group", return_value="GroupA"), \
             patch.object(A, "_seed_pending_downloads", return_value=0) as seed, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["mikan"], "include_history": True})
        self.assertTrue(r["ok"])
        rec = r["follow"][0]
        self.assertEqual(rec["baseline_ep"], 0)
        self.assertEqual(rec["seasons"], [1])
        self.assertEqual(rec["season_baselines"], {"1": 0})
        seed.assert_called_once()
        self.assertEqual(seed.call_args.args[2:], ("w2", [1]))

    def test_follow_start_retained_season_seven_work_uses_key_seven(self):
        A = self.A
        work = {
            "id": "w7", "title": "全职法师", "year": "2026", "library": "动漫",
            "path": "动漫/2026年-春季番/全职法师 (2026)", "tmdb": "70311",
            "series_id": "tmdb:70311", "series_title": "全职法师",
            "season_number": 7, "season_label": "第七季",
            "seasons": [{"season": 7, "episodes": [{"ep": 1, "aired": "2026-05-13"}]}],
        }
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A.engine, "follow_baseline_ep", return_value=0), \
             patch.object(A, "_default_follow_source_group", return_value="Group7") as dfs, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w7", "name": "全职法师",
                                                "channels": ["mikan"]})
        self.assertTrue(r["ok"])
        rec = r["follow"][0]
        self.assertEqual(rec["seasons"], [7])
        self.assertEqual(rec["source_groups"], {"7": "Group7"})
        self.assertEqual(rec["source_group"], "Group7")
        self.assertEqual(dfs.call_args.args[2], 7)
        self.assertEqual(A.C.load()["source_prefs"]["w7"], {"7": {"source": "", "group": "Group7"}})
        with patch.object(A.library, "get", return_value=work):
            r2 = self.post("/api/follow/source_pref", {"id": "w7", "season": 7,
                                                       "source": "dmhy", "group": "Group7B"})
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["season"], 7)
        rec2 = A.C.load()["follow"][0]
        self.assertEqual(rec2["source_groups"], {"7": "Group7B"})
        self.assertEqual(rec2["source_group"], "Group7B")

    def test_follow_source_pref_real_season_updates_effective_key(self):
        A = self.A
        work = split_work()
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "channels": ["mikan"],
                               "seasons": [1], "source_groups": {"1": "Old"},
                               "source_group": "Old"}]})
        with patch.object(A.library, "get", return_value=work):
            r = self.post("/api/follow/source_pref", {"id": "w2", "season": 2,
                                                      "source": "mikan", "group": "New",
                                                      "up": "测试 UP"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["season"], 1)
        saved = A.C.load()
        rec = saved["follow"][0]
        self.assertEqual(rec["source_groups"], {"1": "New", "2": "New"})
        self.assertEqual(rec["source_group"], "New")
        self.assertEqual(rec["source_ups"], {"1": "测试 UP", "2": "测试 UP"})
        self.assertEqual(rec["source_platforms"], {"1": "mikan", "2": "mikan"})
        self.assertEqual(saved["source_prefs"]["w2"]["1"],
                         {"source": "mikan", "group": "New", "up": "测试 UP"})
        self.assertEqual(saved["source_prefs"]["w2"]["2"],
                         {"source": "mikan", "group": "New", "up": "测试 UP"})

    def test_follow_source_pref_migrated_record_and_multi_season(self):
        A = self.A
        work = split_work()
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "seasons": [2],
                               "source_groups": {"2": "Old"}, "source_group": "Old"}]})
        with patch.object(A.library, "get", return_value=work):
            r = self.post("/api/follow/source_pref", {"id": "w2", "season": 2,
                                                      "source": "dmhy", "group": "New"})
        self.assertTrue(r["ok"])
        rec = A.C.load()["follow"][0]
        self.assertEqual(rec["source_groups"], {"2": "New", "1": "New"})
        self.assertEqual(rec["source_group"], "New")

        A.C.patch({"follow": [{"id": "wm", "name": "冰之城墙", "seasons": [1, 2],
                               "source_groups": {"1": "A"}}]})
        with patch.object(A.library, "get", return_value=multi_work()):
            r2 = self.post("/api/follow/source_pref", {"id": "wm", "season": 2,
                                                       "source": "mikan", "group": "B"})
        self.assertTrue(r2["ok"])
        rec2 = A.C.load()["follow"][0]
        self.assertEqual(rec2["source_groups"], {"1": "A", "2": "B"})
        self.assertNotIn("source_group", rec2)
        self.assertEqual(A.C.load()["source_prefs"]["wm"]["2"], {"source": "mikan", "group": "B"})

        r3 = self.post("/api/follow/source_pref", {"id": "w2", "season": 2, "group": ""})
        self.assertFalse(r3["ok"])
        self.assertIn("字幕组", r3["error"])

    def test_follow_source_pref_pending_then_applied_on_start(self):
        A = self.A
        work = split_work()
        with patch.object(A.library, "get", return_value=work):
            r = self.post("/api/follow/source_pref", {"id": "w2", "season": 2,
                                                      "source": "dmhy", "group": "PendingGroup"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["pending_follow"])
        self.assertEqual(A.C.load()["source_prefs"]["w2"]["1"],
                         {"source": "dmhy", "group": "PendingGroup"})
        self.assertEqual(A.C.load()["source_prefs"]["w2"]["2"],
                         {"source": "dmhy", "group": "PendingGroup"})
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A.engine, "follow_baseline_ep", return_value=0), \
             patch.object(A, "_default_follow_source_group") as dfs, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            r2 = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                 "channels": ["mikan"]})
        self.assertTrue(r2["ok"])
        dfs.assert_not_called()
        rec = r2["follow"][0]
        self.assertEqual(rec["source_groups"], {"1": "PendingGroup", "2": "PendingGroup"})
        self.assertEqual(rec["source_group"], "PendingGroup")
        self.assertEqual(A.C.load()["source_prefs"]["w2"]["1"],
                         {"source": "dmhy", "group": "PendingGroup"})

    def test_follow_remove_updates_app_follow_without_jellyfin_favorite_request(self):
        A = self.A
        A.C.patch({"follow": [{"id": "w1", "name": "A"}, {"id": "w2", "name": "B"}]})
        with patch.object(A.follow_ops, "cancel_favorite_transfer") as cancel, \
             patch.object(A.follow_ops, "unfavorite_from_jellyfin") as unfav, \
             patch.object(A.follow_ops, "refresh_user_library", return_value=True), \
             self.threads_inline():
            r = self.post("/api/follow/remove", {"id": "w2"})
        self.assertTrue(r["ok"])
        self.assertEqual([x["id"] for x in r["follow"]], ["w1"])
        cancel.assert_called_once_with("w2")
        unfav.assert_not_called()

        with patch.object(A.follow_ops, "cancel_favorite_transfer"), \
             patch.object(A.follow_ops, "unfavorite_from_jellyfin") as unfav2, \
             patch.object(A.follow_ops, "refresh_user_library", return_value=True), \
             self.threads_inline():
            r2 = self.post("/api/follow/remove", {"id": "w1"})
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["follow"], [])
        unfav2.assert_not_called()

    def test_follow_history_clears_baseline_and_season_baselines(self):
        A = self.A
        work = split_work()
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "seasons": [2],
                               "baseline_ep": 12, "season_baselines": {"2": 20},
                               "last_check": 99}]})
        with patch.object(A.library, "get", return_value=work):
            r = self.post("/api/follow/history", {"id": "w2"})
        self.assertTrue(r["ok"])
        rec = r["follow"][0]
        self.assertEqual(rec["baseline_ep"], 0)
        self.assertEqual(rec["last_check"], 0)
        self.assertEqual(rec["season_baselines"], {"2": 0, "1": 0})
        self.assertEqual(A.library.follow_season_value(rec["season_baselines"], work, 1), 0)

        r2 = self.post("/api/follow/history", {"id": "missing"})
        self.assertFalse(r2["ok"])
        self.assertIn("请先开始追番", r2["error"])

    def test_follow_update_and_channel_add(self):
        A = self.A
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "channels": ["mikan"]}]})
        r = self.post("/api/follow/update", {"id": "w2", "interval_minutes": 30,
                                             "channels": ["bilibili"]})
        self.assertTrue(r["ok"])
        rec = r["follow"][0]
        self.assertEqual(rec["interval_minutes"], 30)
        self.assertEqual(rec["channels"], ["bilibili"])
        r = self.post("/api/follow/update", {"id": "w2", "interval_minutes": 0})
        self.assertTrue(r["ok"])
        self.assertNotIn("interval_minutes", r["follow"][0])
        self.assertFalse(self.post("/api/follow/update", {"id": "missing"})["ok"])

        r = self.post("/api/follow/channel/add", {"id": "w2", "channel": "mikan"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["follow"][0]["channels"], ["bilibili", "mikan"])
        r = self.post("/api/follow/channel/add", {"id": "w2", "channel": "mikan"})
        self.assertEqual(r["follow"][0]["channels"], ["bilibili", "mikan"])
        self.assertFalse(self.post("/api/follow/channel/add", {"id": "w2", "channel": ""})["ok"])
        self.assertFalse(self.post("/api/follow/channel/add", {"id": "missing", "channel": "x"})["ok"])

    def test_follow_season_download_real_season_runs_structural_and_zeroes_baseline(self):
        A = self.A
        work = split_work()
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季", "channels": ["mikan"],
                               "seasons": [2], "season_baselines": {"2": 20}}]})
        calls = []

        def run_engine(**kw):
            calls.append(kw)
            return {"ok": True}

        with patch.object(A.library, "get", return_value=work), \
             patch.object(A, "_seed_pending_downloads", return_value=0) as seed, \
             patch.object(A, "_queue_follow_source_refresh") as refresh, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             patch.object(A.engine, "run_and_save", side_effect=run_engine), \
             self.threads_inline(run_follow_sources=True):
            r = self.post("/api/follow/season_download", {"id": "w2", "season": 2})
            self.A.event_checker.wait_idle(2)
        self.assertTrue(r["ok"])
        self.assertEqual(r["season"], 1)
        saved = A.C.load()
        rec = saved["follow"][0]
        self.assertEqual(rec["seasons"], [1])
        self.assertEqual(rec["season_baselines"], {"2": 0, "1": 0})
        self.assertEqual(seed.call_args.args[2:], ("w2", [1]))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["only_work"], "w2")
        self.assertEqual(calls[0]["only_season"], 1)
        self.assertTrue(calls[0]["force"])
        refresh.assert_called_once_with("w2", work)

    def test_follow_season_download_creates_follow_with_structural_season(self):
        A = self.A
        work = split_work()
        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}), \
             patch.object(A.follow_ops, "ensure_follow_source", return_value="GroupA") as efs, \
             patch.object(A.video_manager, "VideoManager") as vm, \
             patch.object(A, "_seed_pending_downloads", return_value=0) as seed, \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            vm.return_value.run_engine = lambda **kw: None
            r = self.post("/api/follow/season_download", {"id": "w2", "season": 2})
        self.assertTrue(r["ok"])
        self.assertEqual(r["season"], 1)
        rec = A.C.load()["follow"][0]
        self.assertEqual(rec["seasons"], [1])
        self.assertEqual(efs.call_args.kwargs["season"], 1)
        self.assertEqual(seed.call_args.args[2:], ("w2", [1]))

    def test_follow_start_preserves_concurrent_follow_added_during_route(self):
        A = self.A
        work = split_work()

        def start_and_patch(*args, **kwargs):
            # 模拟 start_follow 执行期间另一处写入追番
            A.C.patch({"follow": [{"id": "w9", "name": "并发加入", "channels": ["mikan"]}]})
            return {"ok": True}

        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", side_effect=start_and_patch), \
             patch.object(A.engine, "follow_baseline_ep", return_value=0), \
             patch.object(A, "_default_follow_source_group", return_value="GroupA"), \
             patch.object(A, "_seed_pending_downloads", return_value=0), \
             patch.object(A.follow_ops, "schedule_user_library_refresh"), \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             patch.object(A.event_checker, "follow_changed"), \
             self.threads_inline():
            r = self.post("/api/follow/start", {"id": "w2", "name": "无职转生 第二季",
                                                "channels": ["mikan"]})
        self.assertTrue(r["ok"], r)
        ids = [x["id"] for x in A.C.load()["follow"]]
        self.assertEqual(ids, ["w9", "w2"])

    def test_follow_season_download_preserves_concurrent_follow(self):
        A = self.A
        work = split_work()

        def start_and_patch(*args, **kwargs):
            A.C.patch({"follow": [{"id": "w9", "name": "并发加入", "channels": ["mikan"]}]})
            return {"ok": True}

        with patch.object(A.library, "get", return_value=work), \
             patch.object(A.follow_ops, "start_follow", side_effect=start_and_patch), \
             patch.object(A.follow_ops, "ensure_follow_source", return_value="GroupA"), \
             patch.object(A, "_seed_pending_downloads", return_value=0), \
             patch.object(A, "_queue_follow_source_refresh"), \
             patch.object(A.follow_ops, "schedule_user_library_refresh"), \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None), \
             self.threads_inline():
            r = self.post("/api/follow/season_download", {"id": "w2", "season": 2})
        self.assertTrue(r["ok"], r)
        ids = [x["id"] for x in A.C.load()["follow"]]
        self.assertEqual(ids, ["w9", "w2"])

    def test_follow_season_download_invalid_params(self):
        A = self.A
        self.assertFalse(self.post("/api/follow/season_download", {"id": "", "season": 1})["ok"])
        self.assertFalse(self.post("/api/follow/season_download", {"id": "w2", "season": 0})["ok"])
        with patch.object(A.library, "get", return_value=None), \
             patch.object(A.library, "catalog_entry", return_value=None):
            r = self.post("/api/follow/season_download", {"id": "missing", "season": 1})
        self.assertFalse(r["ok"])
        self.assertIn("找不到作品", r["error"])

    def test_follow_timeline_split_work_fields_quarters_and_weekday_tiebreak(self):
        A = self.A
        work = {
            "id": "w2", "title": "无职转生 第二季",
            "path": "动漫/2023年-夏季番/无职转生 第二季 (2023)", "year": "2023",
            "library": "动漫", "series_id": "tmdb:94664", "season_number": 2,
            "season_label": "第二季",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "aired": "2023-07-03"},   # 周一
                {"ep": 2, "aired": "2023-07-05"},   # 周三（与周一各 1 集 → 取更早的周一）
                {"ep": 3, "aired": "2023-10-02"},   # 下一季度
                {"ep": 4, "aired": ""},
            ]}],
        }
        added = int(time.mktime((2023, 7, 1, 12, 0, 0, 0, 0, -1)))
        A.C.patch({"follow": [{"id": "w2", "name": "无职转生 第二季",
                               "channels": ["mikan"], "added": added}]})
        with patch.object(A.library, "get", return_value=work):
            r = self.get("/api/follow/timeline")
        self.assertTrue(r["ok"])
        self.assertRegex(r["current_quarter"], r"^\d{4}年-(冬季番|春季番|夏季番|秋季番)$")
        self.assertEqual(len(r["entries"]), 1)
        e = r["entries"][0]
        self.assertEqual(e["id"], "w2")
        self.assertEqual(e["added_quarter"], "2023年-夏季番")
        self.assertEqual(e["work"]["series_id"], "tmdb:94664")
        self.assertEqual(e["work"]["season_number"], 2)
        self.assertEqual(e["work"]["season_label"], "第二季")
        self.assertEqual(e["work"]["episodes"], 4)
        self.assertEqual(e["work"]["season_episode_counts"], {"1": 4})
        qs = {q["quarter"]: q for q in e["quarters"]}
        self.assertEqual(set(qs), {"2023年-夏季番"})
        summer = qs["2023年-夏季番"]
        self.assertEqual(summer["weekday"], 0)
        self.assertEqual(summer["air_start"], "2023-07-03")
        self.assertEqual(summer["air_end"], "2023-07-05")
        self.assertEqual(summer["seasons"], [1])

    def test_follow_timeline_uses_directory_quarter_only(self):
        A = self.A
        work = {
            "id": "ice-wall", "title": "冰之城墙 第一季",
            "path": "动漫/2026年-春季番/冰之城墙 第一季",
            "quarters": ["2026年-春季番", "2026年-夏季番"],
            "seasons": [{"season": 1, "episodes": [
                {"ep": 13, "aired": "2026-06-25"},
                {"ep": 14, "aired": "2026-07-02"},
            ]}],
        }
        A.C.patch({"follow": [{"id": "ice-wall", "name": "冰之城墙 第一季"}]})
        with patch.object(A.library, "get", return_value=work):
            result = self.get("/api/follow/timeline")
        self.assertEqual([q["quarter"] for q in result["entries"][0]["quarters"]], ["2026年-春季番"])
        self.assertEqual(result["entries"][0]["quarters"][0]["air_start"], "2026-06-25")
        # Episode-to-season mapping still tracks aired quarters for quarter switching.
        self.assertEqual(A.library.work_quarter_seasons(work), {
            "2026年-春季番": 1, "2026年-夏季番": 1,
        })

    def test_follow_timeline_missing_work_and_empty_id(self):
        A = self.A
        A.C.patch({"follow": [{"id": "", "name": "无 id"},
                              {"id": "ghost", "name": "找不到的作品", "added": 0}]})
        with patch.object(A.library, "get", return_value=None), \
             patch.object(A.library, "catalog_entry", return_value=None):
            r = self.get("/api/follow/timeline")
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["entries"]), 1)
        e = r["entries"][0]
        self.assertEqual(e["id"], "ghost")
        self.assertEqual(e["name"], "找不到的作品")
        self.assertEqual(e["quarters"], [])
        self.assertEqual(e["added_quarter"], "")
        self.assertEqual(e["work"]["episodes"], 0)
        self.assertEqual(e["work"]["season_episode_counts"], {})

    def test_channels_recommends_complete_best_group_not_first_or_highest_single(self):
        A = self.A
        import download_sources as DS
        work = {
            "id": "chrec1", "title": "测试作品", "path": "动漫/2024年-冬季番/测试作品 (2024)",
            "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, 13)]}],
        }
        side = []
        for ep in range(1, 13):
            side.append({"source": "mikan_cn", "season": 1, "episode": ep, "score": 80,
                         "release_title": "[GroupA] 测试作品 - %02d [1080p]" % ep,
                         "quality": {"group": "GroupA", "resolution": "1080p"}})
        side.append({"source": "mikan_cn", "season": 1, "episode": 1, "score": 200,
                     "release_title": "[GroupZ] 测试作品 - 01 [2160p]",
                     "quality": {"group": "GroupZ", "resolution": "2160p"}})
        side.append({"source": "dmhy", "season": 1, "episode": 1, "score": 120,
                     "release_title": "[GroupB] 测试作品 - 01 [1080p]",
                     "quality": {"group": "GroupB", "resolution": "1080p"}})
        for ep in range(1, 13):
            side.append({"source": "mikan", "season": 1, "episode": ep, "score": 90,
                         "release_title": "[GroupC] 测试作品 - %02d [1080p]" % ep,
                         "quality": {"group": "GroupC", "resolution": "1080p"}})
        old_cache = dict(A._CHANNEL_CACHE)
        A._CHANNEL_CACHE.clear()
        try:
            with patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=side), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, None)), \
                 patch.object(A.engine, "search_site", return_value=[]), \
                 patch.object(A.engine, "_bili_storage_target", return_value=("", None, "")):
                r = self.get("/api/channels?id=chrec1")
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old_cache)
        self.assertTrue(r["ok"], r)
        chans = {c["id"]: c for c in r["channels"]}
        self.assertEqual(chans["mikan_cn"]["score"], 200)
        self.assertEqual(chans["dmhy"]["score"], 120)
        self.assertEqual(chans["mikan"]["score"], 90)
        rec = next(c for c in r["channels"] if c.get("recommended"))
        self.assertEqual(rec["id"], "mikan")
        # 组内完整集数优先于单集高分；每组只推荐最佳字幕组
        self.assertEqual(chans["mikan_cn"]["groups"][0]["name"], "GroupA")
        self.assertTrue(chans["mikan_cn"]["groups"][0]["recommended"])
        self.assertFalse(chans["mikan_cn"]["groups"][1]["recommended"])
        self.assertEqual(chans["mikan"]["groups"][0]["name"], "GroupC")
        self.assertTrue(chans["mikan"]["groups"][0]["recommended"])
        self.assertEqual(chans["dmhy"]["groups"][0]["name"], "GroupB")
        self.assertFalse(chans["dmhy"]["recommended"])

    def test_bilibili_channel_logged_in_has_usable_live_group_for_real_work(self):
        A = self.A
        import download_sources as DS
        work = A.library.catalog_entry("2471d88021fb")
        self.assertIsNotNone(work, "real 全职法师 第七季 work missing from catalog")
        A.C.patch({"sources": {"bilibili": {"cookies": "SESSDATA=test; bili_jct=x",
                                            "enabled": True}}})
        eps = {i: {"ep": i, "ep_id": 100 + i, "cid": 200 + i, "bvid": f"BV{i}",
                   "title": str(i), "long_title": "", "duration_ms": 1400000}
               for i in range(1, 13)}
        old_cache = dict(A._CHANNEL_CACHE)
        A._CHANNEL_CACHE.clear()
        try:
            with patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=[]), \
                 patch.object(A.engine, "search_site", return_value=[]), \
                 patch.object(A.engine, "_bili_storage_target",
                              return_value=("primary", {}, "local")), \
                 patch.object(A.vbili, "find_work_episodes",
                              return_value=(eps, {"season_id": 9999, "title": "全职法师 第七季"})):
                r = self.get("/api/channels?id=2471d88021fb")
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old_cache)
        self.assertTrue(r["ok"], r)
        bc = next(c for c in r["channels"] if c["id"] == "bilibili")
        self.assertTrue(bc["available"])
        self.assertTrue(bc["groups"], bc)
        self.assertEqual(bc["groups"][0]["name"], "B站")
        self.assertEqual(bc["groups"][0]["count"], 12)
        self.assertIn("找到 12 集", bc["note"])

    def test_bilibili_login_clears_channel_cache(self):
        A = self.A
        A.C.patch({"sources": {"bilibili": {"cookies": "", "enabled": False}}})
        A._CHANNEL_CACHE["stale-key"] = (time.time(), [{"id": "bilibili", "available": False}])
        try:
            with patch.object(A.vbili, "qr_poll",
                              return_value={"state": 2, "cookies": "SESSDATA=x; bili_jct=y"}):
                r = self.get("/api/bili/qr/status?key=k")
            self.assertTrue(r["ok"])
            self.assertEqual(r["state"], 2)
            self.assertTrue(A.C.load()["sources"]["bilibili"]["cookies"].startswith("SESSDATA="))
            self.assertNotIn("stale-key", A._CHANNEL_CACHE)
        finally:
            A._CHANNEL_CACHE.pop("stale-key", None)

    def test_channels_filters_groups_by_selected_season(self):
        A = self.A
        import download_sources as DS
        work = {
            "id": "chrec2", "title": "测试作品", "path": "动漫/2024年-冬季番/测试作品 (2024)",
            "seasons": [
                {"season": 1, "episodes": [{"ep": i} for i in range(1, 13)]},
                {"season": 2, "episodes": [{"ep": i} for i in range(1, 3)]},
            ],
        }
        side = []
        for ep in range(1, 13):
            side.append({"source": "mikan_cn", "season": 1, "episode": ep, "score": 100,
                         "release_title": "[S1Group] 测试作品 - %02d [1080p]" % ep,
                         "quality": {"group": "S1Group", "resolution": "1080p"}})
        for ep in range(1, 3):
            side.append({"source": "mikan_cn", "season": 2, "episode": ep, "score": 50,
                         "release_title": "[S2Group] 测试作品 - %02d [1080p]" % ep,
                         "quality": {"group": "S2Group", "resolution": "1080p"}})
        old_cache = dict(A._CHANNEL_CACHE)
        A._CHANNEL_CACHE.clear()
        try:
            with patch.object(A.library, "catalog_entry", return_value=work), \
                 patch.object(DS, "sources_for_work", return_value=side), \
                 patch.object(A.vbili, "find_work_episodes", return_value=({}, 0)), \
                 patch.object(A.engine, "search_site", return_value=[]), \
                 patch.object(A.engine, "_bili_storage_target", return_value=("", None, "")):
                r = self.get("/api/channels?id=chrec2&season=2")
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old_cache)
        self.assertTrue(r["ok"], r)
        mikan = next(c for c in r["channels"] if c["id"] == "mikan_cn")
        self.assertEqual([g["name"] for g in mikan["groups"]], ["S2Group"])
        self.assertEqual(mikan["target_eps"], 2)
        self.assertTrue(mikan["groups"][0]["complete"])
        self.assertTrue(mikan["recommended"])

    def test_startup_does_not_reconcile_favorites_or_sync_follow_favorites(self):
        A = self.A
        order = []

        class FakeThread:
            def __init__(self, target=None, kwargs=None, daemon=None, **kw):
                self.target = target
                self.kwargs = kwargs or {}

            def start(self):
                self.target(**self.kwargs)

        with patch.dict(A.os.environ, {"ANIFIN_STANDALONE": "1"}), \
             patch.object(A, "sync_builtin_meta_visible", return_value=True), \
             patch.object(A.os.path, "isfile", return_value=True), \
             patch.object(A.event_checker, "start",
                          side_effect=lambda **kw: order.append("events")), \
             patch.object(A, "jelly_autosetup",
                          side_effect=lambda: order.append("jelly")), \
             patch.object(A.follow_ops, "sync_all_jellyfin_favorites",
                          side_effect=lambda **kw: order.append("favorites") or {"ok": True}) as fav_sync, \
             patch.object(A.follow_ops, "refresh_user_library",
                          side_effect=lambda **kw: order.append("refresh")) as refresh, \
             patch.object(A.threading, "Thread", FakeThread):
            A.initialize_background()
        self.assertEqual(order, ["events", "jelly"])
        fav_sync.assert_not_called()
        refresh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
