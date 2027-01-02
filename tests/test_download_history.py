import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import danmu_history
import download_history as dh
import engine


class HistoryTests(unittest.TestCase):
    def test_existing_bili_provenance_is_matched_per_episode(self):
        target = {"work": "w", "season": 1, "ep": 44, "download_type": "115"}
        history = [
            {"work": "w", "season": 1, "ep": 43, "bili_job": "other", "bili_kind": "115"},
            {"work": "w", "season": 1, "ep": 44, "bili_job": "job", "bili_kind": "115"},
        ]
        self.assertEqual(dh.existing_bili_download_type(history, target), "bili_115")
        self.assertEqual(dh.existing_bili_download_type(history[:1], target), "")
        latest_generic = [history[-1],
                          {"work": "w", "season": 1, "ep": 44, "hash": "new-torrent",
                           "download_type": "115"}]
        self.assertEqual(dh.existing_bili_download_type(latest_generic, target), "")
        self.assertEqual(dh.existing_bili_download_type([
            {"work": "w", "season": 1, "ep": 44, "download_type": "bili_local"}], target),
            "bili_local")
        stale_bili = {"work": "w", "season": 1, "ep": 44, "bili_job": "old",
                      "bili_kind": "115", "hash": "torrent-attempt"}
        self.assertEqual(dh.bili_download_type(stale_bili), "")

    def test_unidentified_records_and_new_downloads_are_preserved(self):
        history = [{"status": "done", "title": "a"}, {"status": "done", "title": "b"},
                   {"status": "done", "work": "w", "ep": 1, "hash": "old"}]
        tasks = [{"title": "other"}, {"work": "w", "ep": 1, "hash": "new"},
                 {"work": "w", "ep": 1, "hash": "old"}]
        records, remaining = dh.completed_view(history, tasks)
        self.assertEqual(records, history)
        self.assertEqual(remaining, tasks[:2])

    def test_legacy_episode_and_invalid_sizes(self):
        records, tasks = dh.completed_view([{"status": "done", "work": "w", "ep": 1}],
                                          [{"work": "w", "season": 1, "ep": 1}])
        self.assertFalse(tasks)
        for v in (None, "unknown", -5, float("inf")):
            self.assertEqual(engine._byte_count(v), 0)
        self.assertEqual(engine._byte_count("42"), 42)

    def test_torrent_pack_keeps_each_episode(self):
        history = [{"status": "done", "work": "w", "ep": n, "hash": "pack"} for n in (1, 2)]
        tasks = [{"work": "w", "ep": n, "hash": "pack"} for n in (1, 3)]
        records, remaining = dh.completed_view(history, tasks)
        self.assertEqual(len(records), 2)
        self.assertEqual(remaining, tasks[1:])

    def test_stale_queued_falls_back_to_previous_done(self):
        history = [
            {"status": "queued", "work": "w", "season": 1, "ep": 1, "at": 20},
            {"status": "done", "work": "w", "season": 1, "ep": 1, "name": "a.mkv", "at": 10},
        ]
        records, _ = dh.completed_view(history, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "done")

    def test_merge_record_keeps_recorded_filename_after_done(self):
        cur = {"work": "w", "season": 1, "ep": 1, "status": "done",
               "name": "[G] Release - 01 [1080p].mkv", "at": 10}
        dh.merge_record(cur, {"status": "failed", "error": "late"}, 20)
        self.assertEqual(cur["name"], "[G] Release - 01 [1080p].mkv")
        dh.merge_record(cur, {"status": "searching"}, 30)
        self.assertEqual(cur["name"], "[G] Release - 01 [1080p].mkv")

    def test_engine_running_keeps_seeded_active_row(self):
        history = [{"status": "searching", "work": "w", "season": 1, "ep": 2,
                    "title": "t", "at": 20}]
        records, _ = dh.completed_view(history, [], keep_active=True)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "searching")

    def test_stale_queued_without_final_state_is_marked_interrupted(self):
        history = [{"status": "queued", "work": "w", "season": 1, "ep": 2, "title": "t", "at": 20}]
        records, _ = dh.completed_view(history, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")
        self.assertIn("中断", records[0]["error"])


class HistoryStateTests(unittest.TestCase):
    def test_latest_state_replaces_duplicate_episode_entries(self):
        history = [
            {"status": "failed", "work": "w", "season": 1, "ep": 1, "error": "late", "at": 20},
            {"status": "done", "work": "w", "season": 1, "ep": 1, "name": "a.mkv", "at": 10},
        ]
        records, _tasks = dh.completed_view(history, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["status"], "failed")

    def test_merge_record_keeps_added_and_clears_error(self):
        cur = {"work": "w", "season": 1, "ep": 2, "status": "failed",
               "error": "bad", "title": "第一集", "added": 1, "at": 2}
        dh.merge_record(cur, {"status": "done", "name": "video.mkv",
                              "size_bytes": 42, "title": "release"}, 10)
        self.assertEqual(cur["status"], "done")
        self.assertEqual(cur["added"], 1)
        self.assertEqual(cur["name"], "video.mkv")
        self.assertEqual(cur["size_bytes"], 42)
        self.assertNotIn("error", cur)


def _split_works():
    return [
        {"id": "s1", "title": "测试作品 第一季", "path": "动漫/2026年-春季番/测试作品 (2026)",
         "library": "动漫", "series_id": "sid-1", "season_number": 1,
         "season_label": "第一季", "series_title": "测试作品",
         "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]},
        {"id": "s2", "title": "测试作品 第二季", "path": "动漫/2026年-秋季番/测试作品 第二季 (2026)",
         "library": "动漫", "series_id": "sid-1", "season_number": 2,
         "season_label": "第二季", "series_title": "测试作品",
         "seasons": [{"season": 2, "episodes": [{"ep": 1}]}]},
        {"id": "movie1", "title": "测试电影", "path": "电影/测试电影 (2026)",
         "library": "电影", "seasons": [{"season": 1, "episodes": []}]},
    ]


class WorkIdentityTests(unittest.TestCase):
    def test_resolve_maps_old_work_id_to_split_sibling_by_season(self):
        index = dh.WorkIndex(_split_works())
        # 旧 id 保留了第一季，但记录是第二季 → 映射到第二季单季作品
        rec = {"work": "s1", "work_name": "测试作品", "season": 2, "ep": 1}
        out = dh.annotate_record(rec, index)
        self.assertEqual(out["work"], "s2")
        self.assertEqual(out["work_name"], "测试作品 第二季")
        self.assertEqual(out["series_id"], "sid-1")
        self.assertEqual(out["season_number"], 2)
        self.assertEqual(out["series_title"], "测试作品")
        self.assertEqual(out["group_key"], "series:sid-1:S2")
        # 不改调用方原记录
        self.assertEqual(rec, {"work": "s1", "work_name": "测试作品", "season": 2, "ep": 1})

    def test_resolve_missing_work_id_by_work_name_and_season(self):
        index = dh.WorkIndex(_split_works())
        out = dh.annotate_record({"work": "dead-id", "work_name": "测试作品",
                                  "season": 2, "ep": 3, "status": "failed"}, index)
        self.assertEqual(out["work"], "s2")
        self.assertEqual(out["group_key"], "series:sid-1:S2")

    def test_group_key_falls_back_to_work_and_movie_season_zero(self):
        index = dh.WorkIndex(_split_works())
        self.assertEqual(dh.group_key({"work": "w1", "season": 1}), "work:w1:S1")
        self.assertEqual(dh.group_key({"work": "movie1", "season": 1}, index.by_id["movie1"]),
                         "work:movie1:S0")
        self.assertEqual(dh.group_key({"series_id": "sid-1", "season": 2}),
                         "series:sid-1:S2")

    def test_group_history_archives_by_series_and_season_newest_first(self):
        index = dh.WorkIndex(_split_works())
        history = [
            {"work": "s1", "season": 1, "ep": 2, "status": "done", "at": 10},
            {"work": "s1", "season": 2, "ep": 1, "status": "done", "at": 30},
            {"work": "s1", "season": 2, "ep": 2, "status": "done", "at": 20},
        ]
        groups = dh.group_history(history, index)
        self.assertEqual([g["key"] for g in groups], ["series:sid-1:S2", "series:sid-1:S1"])
        self.assertEqual([x["work"] for x in groups[0]["items"]], ["s2", "s2"])
        self.assertEqual(groups[0]["latest_item"]["ep"], 1)


class DownloadHistoryApiTests(unittest.TestCase):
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
        Path(self.A.C.CFG_PATH).unlink(missing_ok=True)
        self.A.C.load()

    def call(self, path):
        with urllib.request.urlopen(self.url + path, timeout=10) as resp:
            return json.load(resp)

    def post(self, path, body):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.url + path, data=data,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)

    def test_downloads_api_annotates_legacy_history_and_tasks(self):
        A = self.A
        A.C.patch({
            "history": [
                {"work": "s1", "work_name": "测试作品", "season": 2, "ep": 1,
                 "status": "done", "at": 20},
                {"work": "s1", "work_name": "测试作品", "season": 1, "ep": 1,
                 "status": "done", "at": 10},
            ],
            "tasks": [
                {"work": "s1", "season": 2, "ep": 2, "hash": "h1", "title": "release"},
            ],
        })
        with patch.object(A, "_download_work_index",
                          return_value=dh.WorkIndex(_split_works())):
            payload = self.call("/api/downloads")
        self.assertTrue(payload["ok"])
        rows = {(h["work"], h["season"], h["ep"]): h for h in payload["history"]}
        self.assertIn(("s2", 2, 1), rows)
        self.assertEqual(rows[("s2", 2, 1)]["series_id"], "sid-1")
        self.assertEqual(rows[("s2", 2, 1)]["group_key"], "series:sid-1:S2")
        self.assertIn(("s1", 1, 1), rows)
        task = payload["tasks"][0]
        self.assertEqual(task["work"], "s2")
        self.assertEqual(task["series_id"], "sid-1")
        self.assertEqual(task["season_number"], 2)
        self.assertEqual(task["group_key"], "series:sid-1:S2")

    def test_downloads_api_shows_playback_source_refresh_and_terminal_failure(self):
        A = self.A
        with patch.object(A, "_download_work_index", return_value=dh.WorkIndex([])), \
             patch("download_manager.source_refresh_records", return_value=[
                 (("w-refresh", 1, 4), {"status": "running", "work_name": "无片源作品",
                                         "updated": 123, "done": 0, "total": 0})]):
            payload = self.call("/api/downloads")
        row = next(h for h in payload["history"] if h.get("work") == "w-refresh")
        self.assertEqual(row["status"], "searching")
        self.assertEqual(row["state"], "正在获取视频来源")
        self.assertEqual((row["season"], row["ep"]), (1, 4))

        with patch.object(A, "_download_work_index", return_value=dh.WorkIndex([])), \
             patch("download_manager.source_refresh_records", return_value=[
                 (("w-refresh", 1, 4), {"status": "failed", "work_name": "无片源作品",
                                         "updated": 124, "error": "没有找到可下载来源"})]):
            payload = self.call("/api/downloads")
        row = next(h for h in payload["history"] if h.get("work") == "w-refresh")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "没有找到可下载来源")

    def test_downloads_api_hands_off_refresh_row_to_real_task_and_restart_clears_it(self):
        A = self.A
        task = {"work": "w-refresh", "season": 1, "ep": 4, "hash": "refresh-hash",
                "status": "queued", "title": "真实下载任务"}
        A.C.patch({"history": [], "tasks": [task]})
        for state in ({"status": "running"}, {"status": "queued"}):
            with patch.object(A, "_download_work_index", return_value=dh.WorkIndex([])), \
                 patch("download_manager.source_refresh_records", return_value=[
                     (("w-refresh", 1, 4), {**state, "work_name": "无片源作品", "updated": 125})]):
                payload = self.call("/api/downloads")
            self.assertFalse(any(h.get("work") == "w-refresh" for h in payload["history"]))
            self.assertTrue(any(t.get("work") == "w-refresh" and t.get("ep") == 4
                                for t in payload["tasks"]))

        # Refresh state is not persisted: after a process restart the registry
        # is empty, so no synthetic searching row can be resurrected.
        A.C.patch({"history": [], "tasks": []})
        with patch.object(A, "_download_work_index", return_value=dh.WorkIndex([])), \
             patch("download_manager.source_refresh_records", return_value=[]):
            payload = self.call("/api/downloads")
        self.assertFalse(any(h.get("work") == "w-refresh" for h in payload["history"]))

    def test_downloads_api_real_refresh_enqueues_task_without_refresh_row_duplicates(self):
        A = self.A
        import download_manager as DM
        import library
        import video_manager
        import video_store
        wid = "w-refresh"
        work = {"id": wid, "title": "无片源作品", "library": "动漫", "year": "2026",
                "tmdb": "1", "path": "动漫/2026年-秋季番/无片源作品 (2026)",
                "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 4}]}]}
        meta = Path(self.tmp.name) / "meta-refresh-api"
        (meta / work["path"] / "Season 01").mkdir(parents=True, exist_ok=True)
        existing_task = {"work": wid, "season": 1, "ep": 1, "hash": "d" * 40,
                         "status": "queued", "task_state": "queued",
                         "title": "已有下载任务"}
        A.C.patch({"meta_dir": str(meta), "tasks": [existing_task],
                   "history": [], "follow": [],
                   "public_base": "http://anifin.test",
                   "sources": {"bilibili": {"cookies": ""}},
                   "storage": {"115": {"cookies": "ck"}}})

        def candidate(ep, digest):
            ih = digest * 40
            title = f"[GroupA] 无片源作品 - {ep:02d} [1080p]"
            return {"title": title, "release_title": title, "source": "mikan",
                    "season": 1, "episode": ep, "score": 500, "infohash": ih,
                    "magnet": "magnet:?xt=urn:btih:" + ih,
                    "quality": {"group": "GroupA", "resolution": "1080p"}}

        release = threading.Event()
        finished = threading.Event()
        added = []

        def collect(*_args, **_kwargs):
            release.wait(5)
            return [candidate(4, "e"), candidate(1, "a")]

        def offline_add(*_args, **_kwargs):
            added.append(True)
            return True

        with patch.dict(DM._SOURCE_REFRESH_COOLDOWN, {}, clear=True), \
             patch.object(DM, "_SOURCE_REFRESH_ACTIVE", set()), \
             patch.object(DM, "_SOURCE_REFRESH_STATE", {}), \
             patch.object(DM, "_SOURCE_REFRESH_WAITERS", {}), \
             patch.object(DM, "_engine", return_value=engine), \
             patch.object(engine, "collect_sources", side_effect=collect), \
             patch.object(engine, "offline_add_url", side_effect=offline_add), \
             patch.object(library, "get", return_value=work), \
             patch.object(library, "catalog_entry", return_value=work), \
             patch.object(video_manager.VideoManager, "cleanup_invalid_entries"), \
             patch.object(video_manager.VideoManager, "find_real_url", return_value=""), \
             patch.object(DM.BUS, "expand_and_persist", return_value=False), \
             patch.object(video_store, "target_error", return_value=""), \
             patch.object(A.event_checker, "download_requested",
                          side_effect=lambda *a, **k: finished.set()), \
             patch.object(A, "_download_work_index", return_value=dh.WorkIndex([])):
            try:
                # Unit tests normally suppress detached refresh startup; run the
                # production playback route without that guard so the real refresh
                # state and auto-enqueue path feed /api/downloads.
                with patch.dict(sys.modules):
                    sys.modules.pop("unittest", None)
                    r4 = self.post("/api/work/download_episode",
                                   {"id": wid, "season": 1, "ep": 4})
                    r1 = self.post("/api/work/download_episode",
                                   {"id": wid, "season": 1, "ep": 1})
                self.assertEqual(r4, {"ok": True, "refreshing": True,
                                      "message": "已触发来源刷新，正在刷新"})
                self.assertEqual(r1, {"ok": True, "refreshing": True,
                                      "message": "已触发来源刷新，正在刷新"})

                running = self.call("/api/downloads")
                self.assertTrue(running["ok"])
                ep4_rows = [h for h in running["history"]
                            if h.get("work") == wid and int(h.get("ep") or 0) == 4]
                self.assertEqual(len(ep4_rows), 1, running["history"])
                row = ep4_rows[0]
                self.assertEqual((row.get("season"), row.get("status"),
                                  row.get("state"), row.get("source_refresh")),
                                 (1, "searching", "正在获取视频来源", True))
                # Refresh for ep1 is running too, but a real queued task already
                # covers it: /api/downloads must show the task, not a refresh row.
                self.assertEqual([h for h in running["history"]
                                  if h.get("work") == wid and int(h.get("ep") or 0) == 1],
                                 [])
                ep1_tasks = [t for t in running["tasks"]
                             if t.get("work") == wid and int(t.get("ep") or 0) == 1]
                self.assertEqual(len(ep1_tasks), 1)
                self.assertEqual(ep1_tasks[0].get("hash"), "d" * 40)
                self.assertEqual([t for t in running["tasks"]
                                  if t.get("work") == wid and int(t.get("ep") or 0) == 4],
                                 [])

                release.set()
                self.assertTrue(finished.wait(5), "refresh did not finish enqueueing")
                deadline = time.time() + 3
                while time.time() < deadline:
                    states = [DM.source_refresh_state(wid, 1, ep).get("status")
                              for ep in (1, 4)]
                    if states == ["queued", "queued"]:
                        break
                    time.sleep(0.01)
                self.assertEqual(
                    [DM.source_refresh_state(wid, 1, ep).get("status")
                     for ep in (1, 4)], ["queued", "queued"])

                done = self.call("/api/downloads")
                self.assertTrue(done["ok"])
                self.assertEqual(done["history"], [])
                tasks = [t for t in done["tasks"] if t.get("work") == wid]
                self.assertEqual(len(tasks), 2)
                by_ep = {int(t["ep"]): t for t in tasks}
                self.assertEqual(by_ep[1].get("hash"), "d" * 40)
                self.assertEqual(by_ep[4].get("hash"), "e" * 40)
                self.assertIn("e" * 40, str(by_ep[4].get("source_url") or ""))
                self.assertEqual(len(added), 1)
                saved = [t for t in (A.C.load().get("tasks") or [])
                         if t.get("work") == wid]
                self.assertEqual(len(saved), 2)
            finally:
                release.set()

    def test_downloads_api_heals_failed_history_for_existing_video(self):
        A = self.A
        work = {"id": "w1", "title": "Existing Show", "library": "动漫",
                "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}, {"ep": 3}]}]}
        A.C.patch({"history": [
            {"work": "w1", "work_name": "Existing Show", "season": 1, "ep": 1,
             "status": "failed", "task_state": "failed", "added": 100,
             "at": 200, "error": "夸克 离线完成后 30 分钟仍无法读取视频",
             "status_text": "下载失败"},
            {"work": "w1", "work_name": "Existing Show", "season": 1, "ep": 2,
             "status": "failed", "task_state": "failed", "added": 101,
             "at": 201, "error": "另一失败", "status_text": "下载失败"},
            {"work": "w1", "work_name": "Existing Show", "season": 1, "ep": 3,
             "status": "done", "task_state": "done", "added": 99,
             "at": 202, "error": "旧失败文本", "status_text": "下载失败"},
        ], "tasks": []})
        with patch.object(A, "_download_work_index", return_value=dh.WorkIndex([work])), \
             patch.object(A.video_manager.VideoManager, "has_video",
                          side_effect=[True, False]):
            payload = self.call("/api/downloads")
        rows = {(h["work"], h["ep"]): h for h in payload["history"]}
        healed = rows[("w1", 1)]
        self.assertEqual(healed["status"], "done")
        self.assertEqual(healed["task_state"], "done")
        self.assertTrue(healed["preexisting"])
        self.assertEqual(healed["added"], 100)
        self.assertNotIn("error", healed)
        self.assertNotIn("status_text", healed)
        self.assertEqual(rows[("w1", 2)]["status"], "failed")
        stale_done = rows[("w1", 3)]
        self.assertNotIn("error", stale_done)
        self.assertNotIn("status_text", stale_done)
        saved = A.C.load()["history"]
        self.assertEqual(saved[0]["status"], "done")

    def test_downloads_api_caches_work_index_until_library_or_config_changes(self):
        A = self.A
        A.C.patch({"history": [], "tasks": [], "ignored_builtin": []})
        calls = []

        def fake_merged(meta_dir, force=False):
            calls.append(meta_dir)
            return _split_works(), False

        with patch.dict(A._DOWNLOAD_WORK_INDEX, {"key": None, "data": None}), \
             patch.object(A.library, "merged", side_effect=fake_merged):
            p1 = self.call("/api/downloads")
            p2 = self.call("/api/downloads")
            self.assertTrue(p1["ok"])
            self.assertTrue(p2["ok"])
            self.assertEqual(len(calls), 1)
            A.library.invalidate()
            p3 = self.call("/api/downloads")
            self.assertTrue(p3["ok"])
            self.assertEqual(len(calls), 2)
            A.C.patch({"ignored_builtin": ["ignored-1"]})
            p4 = self.call("/api/downloads")
            self.assertTrue(p4["ok"])
            self.assertEqual(len(calls), 3)

    def test_downloads_api_exposes_danmu_history_separately_and_sse_pushes_it(self):
        import socket
        A = self.A
        danmu_path = self.tmp.name + "/danmu_history.json"
        with patch.object(A.danmu_history, "PATH", danmu_path):
            danmu_history.reset_state()
            A.C.patch({"history": [
                {"work": "w1", "season": 1, "ep": 1, "status": "done", "at": 10},
            ], "tasks": []})
            danmu_history.record("saved", item_id="a" * 32,
                                 series="葬送的芙莉莲", season=1, episode=1,
                                 site_id="danmuapi", comment_id="64057")
            payload = self.call("/api/downloads")
            self.assertEqual(len(payload["history"]), 1)
            self.assertEqual(payload["history"][0]["status"], "done")
            self.assertEqual(len(payload["danmu_history"]), 1)
            row = payload["danmu_history"][0]
            self.assertEqual(row["status"], "saved")
            self.assertEqual(row["provider"], "danmuapi:64057")
            self.assertEqual(row["series"], "葬送的芙莉莲")

            sock = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=8)
            try:
                sock.sendall(b"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                buf = b""
                while b": connected" not in buf:
                    buf += sock.recv(4096)
                danmu_history.record("failed", item_id="b" * 32,
                                     series="葬送的芙莉莲", season=1, episode=2,
                                     site_id="bilibili", comment_id="779775",
                                     error="HTTP 500")
                deadline = time.time() + 6
                seen = b""
                while b"event: danmu-download" not in seen and time.time() < deadline:
                    seen += sock.recv(4096)
                self.assertIn(b"event: danmu-download", seen)
                self.assertIn(b'"comment_id":"779775"', seen)
                self.assertIn(b"HTTP 500", seen)
            finally:
                sock.close()
            danmu_history.reset_state()

    def test_downloads_api_merges_same_danmu_task_and_sse_pushes_updates(self):
        import socket
        A = self.A
        danmu_path = self.tmp.name + "/danmu_history.json"
        with patch.object(A.danmu_history, "PATH", danmu_path):
            danmu_history.reset_state()
            A.C.patch({"history": [], "tasks": []})
            first = danmu_history.record("triggered", item_id="c" * 32,
                                         series="葬送的芙莉莲", season=1, episode=1)
            payload = self.call("/api/downloads")
            self.assertEqual(len(payload["danmu_history"]), 1)
            self.assertEqual(payload["danmu_history"][0]["status"], "triggered")
            self.assertEqual(payload["danmu_history"][0]["id"], first["id"])

            saved = danmu_history.record("saved", item_id="c" * 32,
                                         series="葬送的芙莉莲", season=1, episode=1,
                                         site_id="danmuapi", comment_id="64057")
            self.assertEqual(saved["id"], first["id"])
            payload = self.call("/api/downloads")
            self.assertEqual(len(payload["danmu_history"]), 1)
            self.assertEqual(payload["danmu_history"][0]["id"], first["id"])
            self.assertEqual(payload["danmu_history"][0]["status"], "saved")
            self.assertEqual(payload["danmu_history"][0]["provider"], "danmuapi:64057")

            sock = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=8)
            try:
                sock.sendall(b"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                buf = b""
                while b": connected" not in buf:
                    buf += sock.recv(4096)
                failed = danmu_history.record("failed", item_id="c" * 32,
                                              series="葬送的芙莉莲", season=1, episode=1,
                                              error="HTTP 500")
                self.assertEqual(failed["id"], first["id"])
                deadline = time.time() + 6
                seen = b""
                while b"event: danmu-download" not in seen and time.time() < deadline:
                    seen += sock.recv(4096)
                self.assertIn(b"event: danmu-download", seen)
                self.assertIn(('"id":"' + first["id"] + '"').encode(), seen)
                self.assertIn(b'"status":"failed"', seen)
            finally:
                sock.close()
            payload = self.call("/api/downloads")
            self.assertEqual(len(payload["danmu_history"]), 1)
            self.assertEqual(payload["danmu_history"][0]["id"], first["id"])
            self.assertEqual(payload["danmu_history"][0]["status"], "failed")
            self.assertEqual(payload["danmu_history"][0]["error"], "HTTP 500")
            danmu_history.reset_state()

    def test_library_api_primes_download_work_index(self):
        A = self.A
        A.C.patch({"history": [], "tasks": [], "ignored_builtin": []})
        calls = []

        def fake_merged(meta_dir, force=False):
            calls.append(meta_dir)
            return [dict(w, year=2026, episodes=1) for w in _split_works()], False

        with patch.dict(A._DOWNLOAD_WORK_INDEX, {"key": None, "data": None}), \
             patch.object(A.library, "merged", side_effect=fake_merged):
            lib = self.call("/api/library")
            self.assertTrue(lib["ok"])
            self.assertEqual(len(calls), 1)
            payload = self.call("/api/downloads")
            self.assertTrue(payload["ok"])
            self.assertEqual(len(calls), 1)


class FrontendHistoryGroupingTests(unittest.TestCase):
    def test_frontend_groups_history_by_series_season_and_bundle_is_built(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("h.group_key", src)
        self.assertIn("ownerKey", src)
        self.assertIn("按作品/系列分组", src)
        self.assertIn("h.season_number", src)
        assets = root / "app" / "static_web"
        html = (assets / "index.html").read_text(encoding="utf-8")
        import re
        refs = re.findall(r'(?:src|href)="(\./assets/[^"]+)"', html)
        blob = "".join((assets / ref[2:]).read_text(encoding="utf-8", errors="ignore")
                       for ref in refs if (assets / ref[2:]).is_file())
        self.assertIn("按作品/系列分组", blob)
        self.assertIn("group_key", blob)
        self.assertIn("仅显示最近", blob)
