import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import config as C
import mcp
import main as A


MIN_TICKS = 600000000


class WatchHistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = patch.object(C, "CFG_PATH", str(Path(self.tmp.name) / "config.json"))
        self.p.start()
        self.addCleanup(self.p.stop)
        C.load()

    def test_share_switch_defaults_on_and_disabled_denies(self):
        self.assertTrue(C.load()["assistant"]["share_watch_history"])
        C.patch({"assistant": {"share_watch_history": False}})
        r = mcp.t_watch_history({})
        self.assertFalse(r["ok"])
        self.assertFalse(r["shared"])
        self.assertIn("未允许", r["error"])
        self.assertNotIn("items", r)

    def test_watch_history_collects_minutes_preferences_and_cache(self):
        C.patch({"jellyfin": {"url": "http://jf.local", "api_key": "secret-token",
                              "admin_user": "anifin"}})
        work = {"id": "a1b2c3", "title": "测试番", "year": "2024", "library": "动漫",
                "genres": ["奇幻", "冒险"], "has_poster": True,
                "path": "动漫/2024年-春季番/测试番"}
        movie = {"id": "d4e5f6", "title": "测试电影", "year": "2023", "library": "电影",
                 "genres": ["科幻"], "has_poster": True,
                 "path": "电影/2023/测试电影"}
        entries = [("动漫/2024年-春季番/测试番", work), ("电影/2023/测试电影", movie)]
        played = [
            {"Id": "ep1", "Type": "Episode", "SeriesName": "测试番",
             "Path": "/media/anif/meta-view/动漫/2024年-春季番/测试番/Season 01/S01E01.strm",
             "RunTimeTicks": 24 * MIN_TICKS,
             "UserData": {"Played": True, "PlayCount": 1, "PlaybackPositionTicks": 0,
                          "LastPlayedDate": "2025-01-01T00:00:00Z"}},
            {"Id": "ep2", "Type": "Episode", "SeriesName": "测试番",
             "Path": "/media/anif/meta-view/动漫/2024年-春季番/测试番/Season 01/S01E02.strm",
             "RunTimeTicks": 24 * MIN_TICKS,
             "UserData": {"Played": True, "PlayCount": 1, "PlaybackPositionTicks": 0,
                          "LastPlayedDate": "2025-01-02T03:04:05Z"}},
            {"Id": "mov", "Type": "Movie", "Name": "测试电影",
             "Path": "/media/anif/user_meta/电影/2023/测试电影/测试电影.strm",
             "RunTimeTicks": 90 * MIN_TICKS,
             "UserData": {"Played": True, "PlayCount": 1, "PlaybackPositionTicks": 0,
                          "LastPlayedDate": "2025-01-03T00:00:00Z"}},
        ]
        resume = [
            {"Id": "ep3", "Type": "Episode", "SeriesName": "测试番",
             "Path": "/media/anif/meta-view/动漫/2024年-春季番/测试番/Season 01/S01E03.strm",
             "RunTimeTicks": 24 * MIN_TICKS,
             "UserData": {"Played": False, "PlayCount": 0,
                          "PlaybackPositionTicks": 12 * MIN_TICKS,
                          "LastPlayedDate": "2025-01-04T00:00:00Z"}},
        ]

        def fake_req(url, token, method="GET", body=None, timeout=None):
            self.assertEqual(token, "secret-token")
            if url.rstrip("/").endswith("/Users"):
                return 200, [{"Id": "u1", "Name": "anifin",
                              "Policy": {"IsAdministrator": True}}]
            if "/Items/Resume" in url:
                return 200, {"Items": resume}
            if "IsPlayed" in url:
                return 200, {"Items": played}
            return 200, {"Items": []}

        with patch.object(mcp.jelly, "_req", side_effect=fake_req), \
             patch.object(mcp, "_watch_works", return_value=entries):
            r = mcp.t_watch_history({"refresh": True, "limit": 10})
        self.assertTrue(r["ok"])
        self.assertTrue(r["shared"])
        self.assertEqual(r["source"], "jellyfin")
        self.assertEqual(r["total_minutes"], 150.0)
        self.assertEqual(r["watched_episodes"], 3)
        self.assertEqual(r["watched_works"], 2)
        by_title = {x["title"]: x for x in r["items"]}
        anime = by_title["测试番"]
        self.assertEqual(anime["id"], "a1b2c3")
        self.assertEqual(anime["minutes"], 60.0)
        self.assertEqual(anime["played_minutes"], 48.0)
        self.assertEqual(anime["progress_minutes"], 12.0)
        self.assertEqual(anime["watched_episodes"], 2)
        self.assertEqual(anime["in_progress_episodes"], 1)
        self.assertTrue(anime["in_progress"])
        self.assertEqual(anime["last_played"], "2025-01-04T00:00:00Z")
        movie_item = by_title["测试电影"]
        self.assertEqual(movie_item["type"], "movie")
        self.assertEqual(movie_item["minutes"], 90.0)
        self.assertEqual(r["preferences"]["top_genres"][0]["name"], "科幻")
        # 本地缓存 + 结果都不得包含媒体服务 token
        raw_result = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("secret-token", raw_result)
        cached = C.load()["watch_history"]
        self.assertEqual(cached["source"], "jellyfin")
        self.assertEqual(cached["total_minutes"], 150.0)
        self.assertEqual(len(cached["items"]), 2)
        self.assertNotIn("secret-token", json.dumps(cached, ensure_ascii=False))

    def test_watch_history_falls_back_to_local_cache(self):
        C.patch({"jellyfin": {"url": "http://jf.local", "api_key": "secret-token"},
                 "watch_history": {"updated_at": 123, "source": "jellyfin",
                                   "items": [{"id": "cached1", "title": "缓存作品",
                                              "minutes": 30.0, "watched_episodes": 1}],
                                   "total_minutes": 30.0, "watched_episodes": 1,
                                   "preferences": {"top_genres": []}}})
        with patch.object(mcp.jelly, "_req", side_effect=RuntimeError("unreachable")):
            r = mcp.collect_watch_history()
        self.assertTrue(r["ok"])
        self.assertEqual(r["source"], "local")
        self.assertIn("warning", r)
        self.assertEqual(r["items"][0]["title"], "缓存作品")
        self.assertEqual(r["total_minutes"], 30.0)
        self.assertNotIn("secret-token", json.dumps(r, ensure_ascii=False))

    def test_watch_history_without_media_service_is_empty_local(self):
        r = mcp.collect_watch_history()
        self.assertTrue(r["ok"])
        self.assertEqual(r["source"], "local")
        self.assertEqual(r["items"], [])
        self.assertEqual(r["total_minutes"], 0)


class RecommendationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = patch.object(C, "CFG_PATH", str(Path(self.tmp.name) / "config.json"))
        self.p.start()
        self.addCleanup(self.p.stop)
        C.load()
        self.work = {"id": "a1b2c3", "title": "一部旧番", "year": "2020", "rating": "8.8",
                     "library": "动漫", "has_poster": True, "genres": ["奇幻"],
                     "path": "动漫/2020年-冬季番/一部旧番"}

    def test_recommend_requires_reason_and_known_work(self):
        with patch.object(mcp, "_resolve_recommend_work", return_value=self.work):
            r = mcp.t_recommend({"id": "a1b2c3"})
            self.assertFalse(r["ok"])
            self.assertIn("推荐理由", r["error"])
        with patch.object(mcp, "_resolve_recommend_work", return_value=None):
            r = mcp.t_recommend({"id": "missing", "reason": "因为好看"})
            self.assertFalse(r["ok"])
            self.assertIn("找不到", r["error"])
        self.assertEqual(C.load()["assistant_recommendations"], [])

    def test_recommend_upsert_list_and_remove(self):
        with patch.object(mcp, "_resolve_recommend_work", return_value=self.work):
            r = mcp.t_recommend({"id": "a1b2c3", "reason": "你喜欢奇幻题材"})
            self.assertTrue(r["ok"])
            self.assertEqual(r["count"], 1)
            self.assertEqual(r["item"]["source"], "小龙猫")
            r2 = mcp.t_recommend({"title": "一部旧番", "reason": "节奏紧凑，适合假期补番"})
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["count"], 1)
            self.assertEqual(r2["item"]["reason"], "节奏紧凑，适合假期补番")
        items = mcp.t_recommendations()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["work_id"], "a1b2c3")
        removed = mcp.t_recommend_remove({"work_id": "a1b2c3"})
        self.assertTrue(removed["ok"])
        self.assertEqual(removed["removed"], 1)
        self.assertEqual(C.load()["assistant_recommendations"], [])

    def test_recommendations_payload_includes_work_outside_current_quarter(self):
        with patch.object(mcp, "_resolve_recommend_work", return_value=self.work):
            mcp.t_recommend({"id": "a1b2c3", "reason": "冷门佳作，值得补番"})
        with patch.object(A.library, "get", return_value=dict(self.work)), \
             patch.object(A.library, "catalog_entry", return_value=None):
            payload = A._recommendations_payload(C.load())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 1)
        item = payload["items"][0]
        self.assertEqual(item["work_id"], "a1b2c3")
        self.assertEqual(item["reason"], "冷门佳作，值得补番")
        self.assertEqual(item["work"]["id"], "a1b2c3")
        self.assertIn("2020年-冬季番", item["work"]["quarters"])
        self.assertTrue(item["work"]["has_poster"])
        self.assertTrue(item["visible"])

    def test_recommendations_payload_filters_hidden_work(self):
        with patch.object(mcp, "_resolve_recommend_work", return_value=self.work):
            mcp.t_recommend({"id": "a1b2c3", "reason": "冷门佳作，值得补番"})
        C.patch({"filter": {"min_rating": 9}})
        with patch.object(A.library, "get", return_value=dict(self.work)), \
             patch.object(A.library, "catalog_entry", return_value=None):
            payload = A._recommendations_payload(C.load())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 0)
        self.assertEqual(payload["items"], [])

    def test_assistant_tasks_settings_are_masked(self):
        C.patch({"assistant": {"key": "top-secret-key", "share_watch_history": True}})
        r = mcp.t_assistant_tasks({})
        self.assertEqual(r["settings"]["key"], "***已配置***")
        self.assertNotIn("top-secret-key", json.dumps(r, ensure_ascii=False))


class WatchHistoryLiveBugsTest(unittest.TestCase):
    """覆盖实测发现的几个真实问题：user-library 路径、被忽略作品、跨用户缓存、.strm 缺时长。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = patch.object(C, "CFG_PATH", str(Path(self.tmp.name) / "config.json"))
        self.p.start()
        self.addCleanup(self.p.stop)
        C.load()

    def test_rel_path_strips_user_library_prefix(self):
        rel = mcp._watch_rel_path(
            "/media/anif/user-library/动漫/2026年-冬季番/相反的你和我 (2026)/Season 01/a.strm")
        self.assertEqual(rel, "动漫/2026年-冬季番/相反的你和我 (2026)/Season 01/a.strm")
        rel2 = mcp._watch_rel_path(
            "/data/user-library/动漫/2026年-冬季番/相反的你和我 (2026)/Season 01/a.strm")
        self.assertEqual(rel2, "动漫/2026年-冬季番/相反的你和我 (2026)/Season 01/a.strm")

    def test_watch_works_includes_ignored_builtin_work_and_matches(self):
        ignored_work = {"id": "7a0df88b94b8", "title": "罗梅莉亚战记", "year": "2026",
                        "library": "动漫", "has_poster": True,
                        "genres": ["奇幻", "战斗"], "rating": "7.5",
                        "path": "动漫/2026年-秋季番/罗梅莉亚战记 (2026)"}
        user_work = {"id": "2cb784059605", "title": "相反的你和我", "year": "2026",
                     "library": "动漫", "has_poster": True, "genres": ["爱情"],
                     "path": "动漫/2026年-冬季番/相反的你和我 (2026)"}
        with patch.object(mcp.library, "merged", return_value=([user_work], False)), \
             patch.object(mcp.library, "ensure", return_value=([ignored_work], False)):
            entries = mcp._watch_works(C.load())
        items = [
            {"Id": "e1", "Type": "Episode", "SeriesName": "罗梅莉亚战记",
             "Path": "/media/anif/meta-view/动漫/2026年-秋季番/罗梅莉亚战记 (2026)/Season 01/x.strm",
             "RunTimeTicks": 24 * MIN_TICKS,
             "UserData": {"Played": True, "PlayCount": 1, "LastPlayedDate": "2025-01-01T00:00:00Z"}},
            {"Id": "e2", "Type": "Episode", "SeriesName": "相反的你和我",
             "Path": "/media/anif/user-library/动漫/2026年-冬季番/相反的你和我 (2026)/Season 01/y.strm",
             "RunTimeTicks": 24 * MIN_TICKS,
             "UserData": {"Played": True, "PlayCount": 1, "LastPlayedDate": "2025-01-02T00:00:00Z"}},
        ]
        agg = mcp._watch_aggregate(items, entries)
        by_title = {x["title"]: x for x in agg}
        self.assertIn("罗梅莉亚战记", by_title)
        self.assertEqual(by_title["罗梅莉亚战记"]["id"], "7a0df88b94b8")
        self.assertEqual(by_title["罗梅莉亚战记"]["library"], "动漫")
        self.assertEqual(by_title["相反的你和我"]["id"], "2cb784059605")
        self.assertEqual(by_title["相反的你和我"]["library"], "动漫")
        self.assertEqual(by_title["相反的你和我"]["minutes"], 24.0)
        self.assertIn("奇幻", by_title["罗梅莉亚战记"]["genres"])

    def test_watch_history_cache_is_per_requested_user(self):
        C.patch({"jellyfin": {"url": "http://jf.local", "api_key": "k"}})
        kt_item = {"Id": "i1", "Type": "Episode", "SeriesName": "kt 看的番", "Path": "",
                   "RunTimeTicks": 24 * MIN_TICKS,
                   "UserData": {"Played": True, "PlayCount": 2,
                                "LastPlayedDate": "2025-01-01T00:00:00Z"}}
        af_item = {"Id": "i2", "Type": "Episode", "SeriesName": "anifin 看的番", "Path": "",
                   "RunTimeTicks": 24 * MIN_TICKS,
                   "UserData": {"Played": True, "PlayCount": 1,
                                "LastPlayedDate": "2025-01-02T00:00:00Z"}}

        def fake_pick(base, token, cfg_, requested=""):
            return ("uid-kt", "kt") if requested == "kt" else ("uid-af", "anifin")

        def fake_raw(base, token, uid):
            return [kt_item] if uid == "uid-kt" else [af_item]

        with patch.object(mcp, "_pick_watch_user", side_effect=fake_pick), \
             patch.object(mcp, "_watch_works", return_value=[]), \
             patch.object(mcp, "_jf_watch_raw", side_effect=fake_raw):
            r1 = mcp.t_watch_history({"refresh": True, "user_id": "kt"})
            self.assertEqual(r1["user"], "kt")
            self.assertEqual(r1["items"][0]["title"], "kt 看的番")
            # 不带 user_id 的调用不能复用 kt 的缓存
            r2 = mcp.t_watch_history({})
            self.assertEqual(r2["user"], "anifin")
            self.assertEqual(r2["items"][0]["title"], "anifin 看的番")
            # 再次指定 kt 应重新采集而不是沿用 anifin 缓存
            r3 = mcp.t_watch_history({"user_id": "kt"})
            self.assertEqual(r3["user"], "kt")

    def test_watch_runtime_filled_from_playback_info_and_cached(self):
        item = {"Id": "ep-missing-rt", "Type": "Episode", "SeriesName": "测试番",
                "Path": "/media/anif/meta-view/动漫/测试番/Season 01/x.strm",
                "RunTimeTicks": None,
                "UserData": {"Played": True, "PlayCount": 1,
                             "LastPlayedDate": "2025-01-01T00:00:00Z"}}
        calls = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            calls.append(url)
            self.assertIn("/Items/ep-missing-rt/PlaybackInfo", url)
            return 200, {"MediaSources": [{"RunTimeTicks": 24 * MIN_TICKS}]}

        with patch.object(mcp.jelly, "_req", side_effect=fake_req):
            out = mcp._watch_fill_runtime("http://jf.local", "tok", "uid1", [item])
        self.assertEqual(out[0]["RunTimeTicks"], 24 * MIN_TICKS)
        self.assertEqual(len(calls), 1)
        cache_path = Path(mcp._watch_runtime_cache_file())
        self.assertTrue(cache_path.exists())
        self.assertEqual(json.loads(cache_path.read_text(encoding="utf-8"))["ep-missing-rt"]["ticks"],
                         24 * MIN_TICKS)
        # 第二次直接用缓存，不再触发 PlaybackInfo 探测
        item2 = dict(item, RunTimeTicks=None)
        calls.clear()
        with patch.object(mcp.jelly, "_req", side_effect=fake_req):
            out2 = mcp._watch_fill_runtime("http://jf.local", "tok", "uid1", [item2])
        self.assertEqual(out2[0]["RunTimeTicks"], 24 * MIN_TICKS)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
