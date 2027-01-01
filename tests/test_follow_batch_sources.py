"""追番选源优先整季合集：质量门槛、整季覆盖、只排一次队；点播仍由既有用例保证单集优先。"""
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
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import download_sources as DS
import engine
import follow_ops as F
import library
import video_manager
import video_store


def make_work(eps=3):
    return {
        "id": "w1",
        "title": "测试作品",
        "path": "动漫/2026年-秋季番/测试作品 (2026)",
        "year": "2026",
        "library": "动漫",
        "tmdb": "1",
        "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, eps + 1)]}],
    }


def single(ep, group="GroupSingle", score=700):
    title = f"[{group}] 测试作品 - {ep:02d} [1080p]"
    return {"season": 1, "episode": ep, "release_title": title, "title": title,
            "quality": {"group": group, "resolution": "1080p"}, "score": score,
            "source": "mikan", "magnet": "magnet:?xt=urn:btih:" + ("%040x" % ep)}


def batch(group="GroupBatch", episode_range=(1, 3), score=900, title=None,
          resolution="1080p"):
    title = title or f"[{group}] 测试作品 合集 [1080p]"
    return {"season": 1, "release_title": title, "title": title,
            "quality": {"group": group, "resolution": resolution}, "score": score,
            "source": "mikan", "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
            "batch": True, "episode_range": list(episode_range) if episode_range else None}


class FollowBatchHelperTests(unittest.TestCase):
    def test_saved_bilibili_up_preference_filters_follow_candidates(self):
        items = [
            {"source": "bilibili", "bili_ep": {"author": "Iris艾莉丝"}, "ep": 1},
            {"source": "bilibili", "quality": {"up": "默默爱分享"}, "ep": 2},
            {"source": "mikan", "quality": {"group": "字幕组"}, "ep": 3},
        ]
        filtered = engine._filter_follow_source_up(items, "bilibili", "默默爱分享")
        self.assertEqual([item["ep"] for item in filtered], [2, 3])
        # A legacy follow with no stored UP keeps the original candidate set.
        self.assertIs(engine._filter_follow_source_up(items, "bilibili", ""), items)

    def test_whole_season_range_and_null_cover_season(self):
        work = make_work(3)
        expected = {1, 2, 3}
        ranged = batch(episode_range=(1, 3))
        whole = batch(episode_range=None)
        partial = batch(episode_range=(1, 2))
        self.assertTrue(engine.batch_covers_whole_season(ranged, work=work, season=1,
                                                         expected_eps=expected))
        self.assertTrue(engine.batch_covers_whole_season(whole, work=work, season=1,
                                                         expected_eps=expected))
        self.assertFalse(engine.batch_covers_whole_season(partial, work=work, season=1,
                                                          expected_eps=expected))

    def test_quality_gate_rejects_low_resolution_or_low_score(self):
        work = make_work(3)
        expected = {1, 2, 3}
        good = batch(score=300, title="[GroupBatch] 整季 [1080p]", resolution="1080p")
        low_res = batch(score=200, title="[GroupBatch] 整季 [720p]", resolution="720p")
        low_score = batch(score=100, title="[GroupBatch] 整季", resolution="")
        self.assertTrue(engine.batch_quality_ok(good))
        self.assertFalse(engine.batch_quality_ok(low_res))
        self.assertFalse(engine.batch_quality_ok(low_score))
        self.assertIsNotNone(engine.pick_follow_batch([good], work=work, season=1,
                                                      expected_eps=expected))
        self.assertIsNone(engine.pick_follow_batch([low_res], work=work, season=1,
                                                   expected_eps=expected))
        self.assertIsNone(engine.pick_follow_batch([low_score], work=work, season=1,
                                                   expected_eps=expected))

    def test_choose_follow_source_group_recommends_batch_group(self):
        work = make_work(3)
        expected = {1, 2, 3}
        items = [single(1), single(2), single(3),
                 batch(group="GroupBatch", episode_range=(1, 3))]
        group, info = engine.choose_follow_source_group(
            items, "", expected_eps=expected, work=work, season=1)
        self.assertEqual(group, "GroupBatch")
        self.assertTrue(info.get("batch"))
        self.assertEqual(info.get("total"), 3)
        with patch.object(DS, "sources_for_work", return_value=items):
            self.assertEqual(F.select_default_source_group({"meta_dir": ""}, work, 1),
                             "GroupBatch")
        # 用户已选字幕组时不跨组推荐其它合集
        group2, _ = engine.choose_follow_source_group(
            items, "GroupSingle", expected_eps=expected, work=work, season=1)
        self.assertEqual(group2, "GroupSingle")


class FollowEngineBatchTests(unittest.TestCase):
    def _run_follow(self, side):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = make_work(3)
        cfg = {
            "meta_dir": tmp.name,
            "tasks": [],
            "history": [],
            "follow": [{"id": work["id"], "name": work["title"], "seasons": [1],
                        "channels": [], "last_check": 0}],
            "storage": {"115": {"cookies": "ck"}},
        }
        with patch.object(video_store, "rebind_targets"), \
             patch.object(engine, "cleanup_stale_tmp"), \
             patch.object(engine.TS, "load"), \
             patch.object(engine.TS, "cleanup"), \
             patch.object(engine.video_store, "target_error", return_value=""), \
             patch.object(engine, "_have_by_season", return_value=({1: set()}, work)), \
             patch.object(engine.DS, "sources_for_work", return_value=side), \
             patch.object(engine, "collect_sources", return_value=[]), \
             patch.object(engine, "_cookies_for", return_value="ck"), \
             patch.object(engine, "offline_add", return_value=True), \
             patch.object(engine, "offline_tasks", return_value=[]), \
             patch.object(engine, "notify_push", create=True):
            r = engine.run(cfg, log=lambda *a: None, force=True)
        self.assertTrue(r["ok"], r)
        return cfg

    def test_follow_queues_one_whole_season_batch_instead_of_singles(self):
        side = [single(1), single(2), single(3),
                batch(group="GroupBatch", episode_range=(1, 3))]
        cfg = self._run_follow(side)
        self.assertEqual(len(cfg["tasks"]), 1)
        task = cfg["tasks"][0]
        self.assertTrue(task.get("batch"))
        self.assertEqual(task.get("episode_range"), [1, 3])
        self.assertEqual(task.get("batch_episodes"), [1, 2, 3])
        self.assertEqual(task.get("hash"), "b" * 40)
        self.assertEqual(task.get("work"), "w1")
        self.assertEqual(cfg["follow"][0].get("source_groups"), {"1": "GroupBatch"})

    def test_low_quality_batch_falls_back_to_episode_tasks(self):
        side = [single(1), single(2), single(3),
                batch(group="GroupBatch", episode_range=(1, 3), score=50,
                      title="[GroupBatch] 测试作品 合集 [720p]", resolution="720p")]
        cfg = self._run_follow(side)
        self.assertEqual(len(cfg["tasks"]), 3)
        self.assertTrue(all(not t.get("batch") for t in cfg["tasks"]))
        self.assertEqual(sorted(t.get("ep") for t in cfg["tasks"]), [1, 2, 3])

    def test_partial_range_batch_does_not_preempt_singles(self):
        side = [single(1), single(2), single(3),
                batch(group="GroupBatch", episode_range=(1, 2))]
        cfg = self._run_follow(side)
        self.assertEqual(len(cfg["tasks"]), 3)
        self.assertTrue(all(not t.get("batch") for t in cfg["tasks"]))

    def test_bilibili_channel_can_queue_direct_episode_without_name_error(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = make_work(1)
        cfg = {
            "meta_dir": tmp.name, "tasks": [], "history": [],
            "follow": [{"id": work["id"], "name": work["title"], "seasons": [1],
                        "channels": ["bilibili"], "last_check": 0}],
            "storage": {"115": {"cookies": "ck"}},
            "sources": {"bilibili": {"cookies": "ck"}},
        }
        with patch.object(video_store, "rebind_targets"), \
             patch.object(engine, "cleanup_stale_tmp"), \
             patch.object(engine.TS, "load"), \
             patch.object(engine.TS, "cleanup"), \
             patch.object(engine.video_store, "target_error", return_value=""), \
             patch.object(engine, "_have_by_season", return_value=({1: set()}, work)), \
             patch.object(engine, "follow_baseline_seasons", return_value={1: 0}), \
             patch.object(engine, "_follow_base_ep", return_value=0), \
             patch.object(engine, "_season_expected_eps", return_value=[1]), \
             patch.object(engine.DS, "sources_for_work", return_value=[]), \
             patch.object(engine, "collect_sources", return_value=[]), \
             patch.object(engine, "_cookies_for", return_value="ck"), \
             patch.object(engine.vbili, "find_work_episodes", return_value=({
                 1: {"bvid": "BVtest", "cid": 123, "page": 1, "duration_ms": 60000}
             }, 1)), \
             patch.object(engine, "_bili_storage_target",
                          return_value=("video_target", {"uid": "u", "path": tmp.name}, "local")), \
             patch.object(engine, "_bili_dest_path",
                          return_value=(str(Path(tmp.name) / "episode.mp4"), "episode.mp4")), \
             patch.object(engine, "_bili_start_job") as start_job, \
             patch.object(engine, "notify_push", create=True):
            logs = []
            result = engine.run(cfg, log=logs.append, force=True)
        self.assertTrue(result["ok"], result)
        self.assertTrue(start_job.called, "\n".join(logs))
        self.assertEqual(result["queued"], 1, "\n".join(logs))


class FrontendAndApiSourcesTests(unittest.TestCase):
    def test_episode_sources_keeps_batch_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "Season 01"
            d.mkdir()
            (d / "work - S01E01.sources.json").write_text(
                '{"season":1,"episode":1,"default_index":0,"sources":['
                '{"source":"mikan","release_title":"single","episode":1,"score":500},'
                '{"source":"mikan","release_title":"batch","batch":true,'
                '"episode_range":[1,13],"score":600},'
                '{"source":"dmhy","release_title":"all","batch":true,'
                '"episode_range":null,"score":700}]}',
                encoding="utf-8")
            data = DS.episode_sources(root)
            srcs = data[(1, 1)]["sources"]
            self.assertEqual(srcs[0].get("episode"), 1)
            self.assertNotIn("batch", srcs[0])
            self.assertTrue(srcs[1]["batch"])
            self.assertEqual(srcs[1]["episode_range"], [1, 13])
            self.assertTrue(srcs[2]["batch"])
            self.assertIsNone(srcs[2]["episode_range"])

    def test_work_detail_api_passes_batch_fields(self):
        import main as A
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            rel = "动漫/2026年-秋季番/作品 (2026)"
            d = meta / rel / "Season 01"
            d.mkdir(parents=True)
            (d / "作品 - S01E01.sources.json").write_text(json.dumps({
                "schema": 1, "season": 1, "episode": 1, "default_index": 0,
                "sources": [
                    {"source": "mikan", "release_title": "单集", "episode": 1,
                     "score": 500, "quality": {"group": "G1", "resolution": "1080p"}},
                    {"source": "mikan", "release_title": "合集", "batch": True,
                     "episode_range": [1, 12], "score": 900,
                     "quality": {"group": "G1", "resolution": "1080p"}},
                ],
            }, ensure_ascii=False), encoding="utf-8")
            work = {
                "id": "w1", "title": "作品", "path": rel, "library": "动漫",
                "year": "2026", "tmdb": "", "local": True,
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}],
            }
            server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(A.C, "CFG_PATH", str(Path(td) / "config.json")), \
                     patch.object(A.C, "load", return_value={
                         "meta_dir": str(meta), "follow": [], "tasks": [], "history": [],
                         "sources": {}}), \
                     patch.object(A.library, "get", return_value=work), \
                     patch.object(A.library, "catalog_entry", return_value=None), \
                     patch.object(A.library, "attach_series_fields"), \
                     patch.object(A.library, "attach_season_meta"), \
                     patch.object(A.ML, "META_ROOT", str(Path(td) / "builtin")), \
                     patch.object(A.ML, "BUILTIN_ROOT", str(Path(td) / "builtin")), \
                     patch.object(A.library, "BUILTIN_DIR", str(Path(td) / "builtin")), \
                     patch("platforms.for_work", return_value=[]), \
                     patch.object(A.video_manager.VideoManager, "existing_video_map",
                                  return_value={}), \
                     patch.object(A.library, "_work_root", return_value=str(meta / rel)):
                    with urllib.request.urlopen(
                            f"http://127.0.0.1:{server.server_port}/api/work?id=w1",
                            timeout=5) as resp:
                        payload = json.load(resp)
                    deadline = time.time() + 3
                    while time.time() < deadline:
                        eps0 = payload["work"]["seasons"][0]["episodes"]
                        if len(eps0[0].get("sources", [])) >= 2:
                            break
                        with urllib.request.urlopen(
                                f"http://127.0.0.1:{server.server_port}/api/work?id=w1",
                                timeout=5) as resp:
                            payload = json.load(resp)
                        time.sleep(0.02)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            eps = payload["work"]["seasons"][0]["episodes"]
            srcs = eps[0]["sources"]
            self.assertEqual(srcs[0]["episode"], 1)
            self.assertTrue(srcs[1]["batch"])
            self.assertEqual(srcs[1]["episode_range"], [1, 12])

    def test_app_and_built_bundle_label_batch_sources(self):
        root = Path(__file__).resolve().parents[1]
        src = (root / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
        self.assertIn("整季合集", src)
        self.assertIn("合集 ' + a + '-' + b", src)
        self.assertIn("合集来源", src)
        assets = root / "app" / "static_web"
        html = (assets / "index.html").read_text(encoding="utf-8")
        import re
        refs = re.findall(r'(?:src|href)="(\./assets/[^"]+)"', html)
        blob = "".join((assets / ref[2:]).read_text(encoding="utf-8", errors="ignore")
                       for ref in refs if (assets / ref[2:]).is_file())
        self.assertIn("整季合集", blob)
        self.assertIn("合集 ", blob)


if __name__ == "__main__":
    unittest.main()
