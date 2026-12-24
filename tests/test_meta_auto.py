import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import meta_auto


class MetaAutoTests(unittest.TestCase):
    def test_parse_tmdb_season(self):
        page = '''<div class="card" >
        <div data-episode-number="3"></div>
        <div class="episode_title"><h3><a href="/x">新的标题</a></h3></div>
        <div class="overview"><p>新的简介</p></div>
        <span class="date">2026 年 12 月 20 日</span>
        <img src="https://image.tmdb.org/t/p/w227/a.jpg" /></div>'''
        rows = meta_auto.parse_tmdb_season(page, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ep"], 3)
        self.assertEqual(rows[0]["name"], "新的标题")
        self.assertEqual(rows[0]["plot"], "新的简介")
        self.assertEqual(rows[0]["aired"], "2026-12-20")

    def test_sync_work_appends_new_episode_after_split_season(self):
        with tempfile.TemporaryDirectory() as td:
            work = {"id": "wid123456789", "title": "测试番", "year": "2026",
                    "path": "动漫/2026年-秋季番/测试番 (2026)",
                    "seasons": [
                        {"season": 1, "episodes": [{"ep": 1, "name": "A", "aired": "2026-10-01"}]},
                        {"season": 2, "episodes": [{"ep": 1, "name": "B", "aired": "2026-12-01"}]},
                    ]}
            root = Path(td) / work["path"]
            (root / "Season 01").mkdir(parents=True)
            (root / "Season 02").mkdir(parents=True)
            (root / "Season 02" / "测试番 - S02E01.strm").write_text("placeholder", encoding="utf-8")
            src = [
                {"season": 1, "ep": 1, "name": "A", "plot": "p1", "aired": "2026-10-01", "rating": "8", "img": ""},
                {"season": 1, "ep": 2, "name": "B", "plot": "p2", "aired": "2026-12-01", "rating": "8.5", "img": ""},
                {"season": 1, "ep": 3, "name": "C", "plot": "p3", "aired": "2026-12-08", "rating": "9", "img": ""},
            ]
            cfg = {"meta_dir": os.path.join(td, "user"), "auto_meta": {"enabled": True}}
            os.makedirs(cfg["meta_dir"], exist_ok=True)
            with patch.object(meta_auto.ML, "META_ROOT", td), \
                    patch.object(meta_auto.ML, "LOCAL_ROOT", td), \
                    patch.object(meta_auto, "_tmdb_fetch", return_value=src), \
                    patch.object(meta_auto, "_http_bytes", return_value=b""):
                added = meta_auto.sync_work(work, cfg, today="2026-12-10", log=lambda *_: None)
            self.assertEqual(added, 1)
            nfo = root / "Season 02" / "测试番 - S02E02.nfo"
            strm = root / "Season 02" / "测试番 - S02E02.strm"
            self.assertTrue(nfo.is_file())
            self.assertTrue(strm.is_file())
            text = nfo.read_text(encoding="utf-8")
            self.assertIn("new", "new")  # no-op sanity
            self.assertIn("<title>C</title>", text)
            self.assertIn("<aired>2026-12-08</aired>", text)
            self.assertIn("S02E02", strm.read_text(encoding="utf-8"))

    def test_bgm_fetch_prefers_high_confidence_resolver_mapping(self):
        work = {"title": "测试番", "year": "2026", "tmdb": "12345",
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-10-01"}]}]}
        eps = [{"sort": 1, "name": "第一集", "airdate": "2026-10-01"}]
        with patch("meta_refresh.resolve_bangumi_id", return_value=("987", "resolver_ok:sources_agree")) as rid, \
                patch("meta_refresh.match", side_effect=AssertionError("fallback match should not run")), \
                patch("bgm.episodes", return_value=eps) as ep:
            rows = meta_auto._bgm_fetch(work)
        rid.assert_called_once_with("12345")
        ep.assert_called_once_with(987)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "第一集")
        self.assertEqual(rows[0]["aired"], "2026-10-01")

    def test_bgm_fetch_falls_back_to_title_search_on_ambiguous_resolver(self):
        work = {"title": "测试番", "year": "2026", "tmdb": "12345", "seasons": [{"season": 1}]}
        eps = [{"sort": 2, "name": "第二集", "airdate": "2026-10-08"}]
        with patch("meta_refresh.resolve_bangumi_id", return_value=("", "resolver_ambiguous:conflict")), \
                patch("meta_refresh.match", return_value=({"id": 555}, 3)) as match, \
                patch("bgm.episodes", return_value=eps) as ep:
            rows = meta_auto._bgm_fetch(work)
        match.assert_called_once()
        ep.assert_called_once_with(555)
        self.assertEqual([r["ep"] for r in rows], [2])

    def test_bgm_fetch_skips_when_resolver_and_search_have_no_match(self):
        work = {"title": "无匹配", "year": "2026", "tmdb": "12345", "seasons": [{"season": 1}]}
        with patch("meta_refresh.resolve_bangumi_id", return_value=("", "resolver_low_confidence:weak")), \
                patch("meta_refresh.match", return_value=(None, 0)), \
                patch("bgm.episodes", side_effect=AssertionError("episodes should not be fetched")):
            self.assertEqual(meta_auto._bgm_fetch(work), [])

    def test_is_candidate_recent_and_old(self):
        recent = {"seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-12-15"}]}],
                  "path": "动漫/2026年-秋季番/测试 (2026)"}
        old = {"seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2020-01-01"}]}],
               "path": "动漫/2020年-冬季番/旧番 (2020)"}
        self.assertTrue(meta_auto.is_candidate(recent, "2026-12-20"))
        self.assertFalse(meta_auto.is_candidate(old, "2026-12-20"))


class SharedAutomationTests(unittest.TestCase):
    def tearDown(self):
        meta_auto.set_follow_refresher(None)
        meta_auto._consume_external_event()

    def test_automation_bridge_imports_shared_core(self):
        core = meta_auto.automation_module("meta_core")
        local = meta_auto.automation_module("local_refresh")
        self.assertIsNotNone(core)
        self.assertIsNotNone(local)
        self.assertTrue(core.airing_ids.__name__ == "airing_ids")
        self.assertIn("available", meta_auto.automation_status())

    def test_airing_ids_reads_shared_airing_file(self):
        with tempfile.TemporaryDirectory() as td:
            builtin = Path(td) / "builtin"
            builtin.mkdir()
            (builtin / "airing.json").write_text(json.dumps({
                "schema": 1, "works": [{"id": "w1"}, {"id": "w2"}]}), encoding="utf-8")
            with patch.object(meta_auto.ML, "BUILTIN_ROOT", str(builtin)), \
                    patch.object(meta_auto.ML, "META_ROOT", str(Path(td) / "meta")), \
                    patch.dict(os.environ, {"CHASEANIME_AIRING_FILE": "",
                                            "ANIFIN_AIRING_FILE": ""}, clear=False):
                self.assertEqual(meta_auto.airing_ids(), {"w1", "w2"})
                self.assertEqual(len(meta_auto.airing_works()), 2)

    def test_run_once_selects_airing_works_and_calls_extras(self):
        works = [
            {"id": "w1", "title": "一", "path": "动漫/x/一 (2026)",
             "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-12-20"}]}]},
            {"id": "w2", "title": "二", "path": "动漫/x/二 (2026)",
             "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-12-20"}]}]},
        ]
        calls = []
        with tempfile.TemporaryDirectory() as td:
            cfg = {"meta_dir": td, "auto_meta": {"enabled": True},
                   "meta_sync": {"mode": "local"}}
            with patch.object(meta_auto, "airing_ids", return_value={"w1"}), \
                    patch.object(meta_auto.library, "merged", return_value=(works, False)), \
                    patch.object(meta_auto, "sync_work", side_effect=lambda w, *a, **k: calls.append(w["id"]) or 0), \
                    patch.object(meta_auto, "refresh_local_extras",
                                 return_value={"ok": True, "files": 0}) as extras, \
                    patch.object(meta_auto.ML, "request_view_reload"):
                r = meta_auto.run_once(cfg, log=lambda *_: None)
        self.assertTrue(r["ok"])
        self.assertEqual(r["checked"], 1)
        self.assertEqual(calls, ["w1"])
        self.assertEqual(extras.call_args[0][0], [works[0]])

    def test_refresh_local_extras_writes_only_local_layer(self):
        with tempfile.TemporaryDirectory() as td:
            local = Path(td) / "local"
            view = Path(td) / "view"
            local.mkdir(); view.mkdir()
            writes = {"动漫/x/一 (2026)/Season 01/a.sources.json": b"{}"}

            class FakeCore:
                @staticmethod
                def apply_writes(root, data):
                    meta_core_real.apply_writes(root, data)

            import sys as _sys
            auto_dir = str(Path(__file__).resolve().parents[1] / "builtin_meta" / "automation")
            if auto_dir not in _sys.path:
                _sys.path.insert(0, auto_dir)
            import meta_core as meta_core_real

            class FakeLocal:
                @staticmethod
                def refresh_local(write_root, read_root, works, **kw):
                    self.assertEqual(write_root, str(local))
                    self.assertEqual(read_root, str(view))
                    self.assertEqual(works, [{"id": "w1"}])
                    return dict(writes), {"files": 1}

            def fake_module(name):
                return {"local_refresh": FakeLocal, "meta_core": FakeCore}.get(name)

            with patch.object(meta_auto, "automation_module", side_effect=fake_module), \
                    patch.object(meta_auto.ML, "LOCAL_ROOT", str(local)), \
                    patch.object(meta_auto.ML, "META_ROOT", str(view)), \
                    patch.object(meta_auto.ML, "BUILTIN_ROOT", str(view / "b")), \
                    patch.object(meta_auto.library, "invalidate"):
                r = meta_auto.refresh_local_extras([{"id": "w1"}], [{"id": "w1"}],
                                                   {"auto_meta": {}}, log=lambda *_: None)
            self.assertTrue(r["ok"])
            self.assertEqual(r["files"], 1)
            self.assertTrue((local / "动漫/x/一 (2026)/Season 01/a.sources.json").is_file())
            self.assertFalse((view / "动漫").exists())

    def test_trigger_follow_refresh_writes_marker_and_calls_hook(self):
        with tempfile.TemporaryDirectory() as td:
            seen = []
            meta_auto.set_follow_refresher(lambda **kw: seen.append(kw) or {"ok": True})
            with patch.object(meta_auto, "STATE_PATH", os.path.join(td, "auto_meta_state.json")):
                meta_auto.trigger_follow_refresh("video_ready")
            self.assertTrue(os.path.isfile(os.path.join(td, "meta_changed.marker")))
            self.assertEqual(seen[0]["reason"], "video_ready")
            kinds = [e["kind"] for e in meta_auto.recent_events()]
            self.assertIn("follow_refresh", kinds)

    def test_trigger_refresh_wakes_wait_for_event(self):
        meta_auto._consume_external_event()
        self.assertFalse(meta_auto.wait_for_event(0.01))
        meta_auto.trigger_refresh("manual")
        self.assertTrue(meta_auto.wait_for_event(0.5))
        self.assertFalse(meta_auto.wait_for_event(0.01))

    def test_sync_work_emits_episodes_added_event(self):
        with tempfile.TemporaryDirectory() as td:
            work = {"id": "wid123456789", "title": "测试番", "year": "2026",
                    "path": "动漫/2026年-秋季番/测试番 (2026)",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "A",
                                                           "aired": "2026-10-01"}]}]}
            root = Path(td) / work["path"]
            (root / "Season 01").mkdir(parents=True)
            src = [{"season": 1, "ep": 1, "name": "A", "plot": "", "aired": "2026-10-01",
                    "rating": "", "img": ""},
                   {"season": 1, "ep": 2, "name": "B", "plot": "", "aired": "2026-12-08",
                    "rating": "", "img": ""}]
            cfg = {"meta_dir": os.path.join(td, "user"), "auto_meta": {"enabled": True}}
            seen = []
            listener = seen.append
            meta_auto.register_listener(listener)
            try:
                with patch.object(meta_auto.ML, "META_ROOT", td), \
                        patch.object(meta_auto.ML, "LOCAL_ROOT", td), \
                        patch.object(meta_auto, "_tmdb_fetch", return_value=src), \
                        patch.object(meta_auto, "_http_bytes", return_value=b""):
                    added = meta_auto.sync_work(work, cfg, today="2026-12-10",
                                                log=lambda *_: None)
            finally:
                if listener in meta_auto._LISTENERS:
                    meta_auto._LISTENERS.remove(listener)
            self.assertEqual(added, 1)
            self.assertTrue(any(e.get("kind") == "episodes_added" and e.get("added") == 1
                                for e in seen))
            prov = Path(td) / "provenance" / "local_episodes.json"
            self.assertTrue(prov.is_file())
            doc = json.loads(prov.read_text(encoding="utf-8"))
            self.assertEqual(doc["entries"][0]["source"], "tmdb")
            self.assertEqual(doc["license"], "TMDB API Terms of Use")


class AiringPremiereNotifyTests(unittest.TestCase):
    def _work(self, wid="w_prem", title="新番测试", aired="2026-12-24", sn=1):
        return {"id": wid, "title": title, "year": "2026",
                "path": f"动漫/2026年-冬季番/{title} (2026)",
                "seasons": [{"season": sn, "episodes": [
                    {"ep": 1, "name": "第一话", "aired": aired},
                    {"ep": 2, "name": "第二话", "aired": "2026-12-31"}]}]}

    def test_first_premiere_notifies_and_persists_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "auto_meta_state.json")
            cfg = {"auto_meta": {"enabled": True, "airing_notify": True}}
            with patch.object(meta_auto, "STATE_PATH", state), \
                    patch("notify.push") as push:
                got = meta_auto.notify_airing_premieres(
                    [self._work()], cfg, today="2026-12-24", log=lambda *_: None)
                self.assertEqual(len(got), 1)
                self.assertEqual(push.call_count, 1)
                title, body = push.call_args[0][0], push.call_args[0][1]
                self.assertIn("新番开播", title)
                self.assertIn("2026-12-24", body)
                self.assertEqual(push.call_args[1]["kind"], "airing_premiere")
                doc = json.loads(Path(state).read_text(encoding="utf-8"))
                self.assertIn("w_prem:1:1", doc["airing_notified"])
                # 第二次（同一天/隔天）不重复通知
                again = meta_auto.notify_airing_premieres(
                    [self._work()], cfg, today="2026-12-25", log=lambda *_: None)
                self.assertEqual(again, [])
                self.assertEqual(push.call_count, 1)

    def test_toggle_off_skips_notification_and_state(self):
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "auto_meta_state.json")
            cfg = {"auto_meta": {"enabled": True, "airing_notify": False}}
            with patch.object(meta_auto, "STATE_PATH", state), \
                    patch("notify.push") as push:
                got = meta_auto.notify_airing_premieres(
                    [self._work()], cfg, today="2026-12-24", log=lambda *_: None)
            self.assertEqual(got, [])
            push.assert_not_called()
            self.assertFalse(os.path.exists(state))

    def test_default_switch_is_on(self):
        self.assertTrue(meta_auto.airing_notify_enabled({}))
        self.assertTrue(meta_auto.airing_notify_enabled({"auto_meta": {"enabled": True}}))
        self.assertFalse(meta_auto.airing_notify_enabled(
            {"auto_meta": {"airing_notify": False}}))

    def test_non_premiere_episode_and_stale_premiere_do_not_notify(self):
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "auto_meta_state.json")
            cfg = {"auto_meta": {"enabled": True}}
            mid_series = {"id": "w_mid", "title": "连载中", "year": "2026", "path": "x",
                          "seasons": [{"season": 1, "episodes": [
                              {"ep": 1, "name": "第一话", "aired": "2026-10-01"},
                              {"ep": 12, "name": "第十二话", "aired": "2026-12-24"}]}]}
            old_premiere = self._work(wid="w_old", aired="2026-11-01")
            with patch.object(meta_auto, "STATE_PATH", state), \
                    patch("notify.push") as push:
                got = meta_auto.notify_airing_premieres(
                    [mid_series, old_premiere], cfg, today="2026-12-24", log=lambda *_: None)
            self.assertEqual(got, [])
            push.assert_not_called()

    def test_new_season_premiere_notifies_separately(self):
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "auto_meta_state.json")
            cfg = {"auto_meta": {"enabled": True}}
            work = {"id": "w_s2", "title": "续作", "year": "2026", "path": "x",
                    "seasons": [
                        {"season": 1, "episodes": [{"ep": 1, "aired": "2026-04-01"}]},
                        {"season": 2, "episodes": [{"ep": 1, "aired": "2026-12-24"}]},
                    ]}
            with patch.object(meta_auto, "STATE_PATH", state), \
                    patch("notify.push") as push:
                got = meta_auto.notify_airing_premieres(
                    [work], cfg, today="2026-12-24", log=lambda *_: None)
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]["season"], 2)
            push.assert_called_once()

    def test_run_once_notifies_premiere(self):
        works = [self._work(wid="w1"), self._work(wid="w2", title="另一部")]
        with tempfile.TemporaryDirectory() as td:
            state = os.path.join(td, "auto_meta_state.json")
            cfg = {"meta_dir": td, "auto_meta": {"enabled": True},
                   "meta_sync": {"mode": "local"}}
            today = "2026-12-24"
            with patch.object(meta_auto, "STATE_PATH", state), \
                    patch.object(meta_auto, "airing_ids", return_value={"w1"}), \
                    patch.object(meta_auto.library, "merged", return_value=(works, False)), \
                    patch.object(meta_auto, "sync_work", return_value=0), \
                    patch.object(meta_auto, "refresh_local_extras",
                                 return_value={"ok": True, "files": 0}), \
                    patch.object(meta_auto.ML, "request_view_reload"), \
                    patch.object(meta_auto.time, "strftime", return_value=today), \
                    patch("notify.push") as push:
                r = meta_auto.run_once(cfg, log=lambda *_: None)
            self.assertTrue(r["ok"])
            self.assertEqual(len(r["airing_notified"]), 1)
            push.assert_called_once()


if __name__ == "__main__":
    unittest.main()
