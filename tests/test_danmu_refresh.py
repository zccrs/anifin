import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import danmu_history
import danmu_refresh

SEASON_ID = "21cc2011b4acc6f84349ad72c0e244c4"
EPISODE_ID = "a455c677a718cba979419072a5dae325"
SERIES_ID = "5719580059e3feb19e7cde17e99a225b"
SERIES_NAME = "【我推的孩子】 第二季"


def _season_item(provider_ids=None):
    return {
        "Id": SEASON_ID,
        "Type": "Season",
        "Name": "第 2 季",
        "IndexNumber": 2,
        "ParentIndexNumber": 2,
        "SeriesId": SERIES_ID,
        "SeriesName": SERIES_NAME,
        "ProductionYear": None,
        "DateCreated": "2026-12-27T11:51:28.1334135Z",
        "Overview": "已有简介",
        "Genres": [],
        "Taglines": [],
        "Studios": [],
        "People": [],
        "Tags": [],
        "ProviderIds": dict(provider_ids or {}),
    }



def _episode_item(provider_ids=None):
    return {
        "Id": EPISODE_ID,
        "Type": "Episode",
        "Name": "Tokyo Blade",
        "IndexNumber": 1,
        "ParentIndexNumber": 2,
        "SeasonId": SEASON_ID,
        "SeriesId": SERIES_ID,
        "SeriesName": SERIES_NAME,
        "ProductionYear": 2024,
        "DateCreated": "2026-12-27T11:51:28.1334135Z",
        "Overview": "单集简介",
        "Path": "/media/anif/meta-view/Season 02/东京 - S02E01.strm",
        "ProviderIds": dict(provider_ids or {}),
    }


def _episodes(count=13):
    return {
        "Items": [
            {"Id": f"{i:032x}", "IndexNumber": i, "ParentIndexNumber": 2,
             "LocationType": "FileSystem"}
            for i in range(1, count + 1)
        ]
    }


class FakeJelly:
    def __init__(self, season, candidates, renren_episodes=None, episode=None,
                 episodes=None, danmu_exists=False, fail_downloads=None,
                 episode_lists=None, search_by_keyword=None):
        self.season = season
        self.candidates = candidates
        self.renren_episodes = renren_episodes or []
        self.episode = episode or _episode_item()
        self.episodes = episodes if episodes is not None else _episodes()
        self.danmu_exists = danmu_exists
        self.fail_downloads = set(fail_downloads or ())
        self.episode_lists = episode_lists or {}
        self.search_by_keyword = search_by_keyword or {}
        self.calls = []
        self.posted = []
        self.posted_ids = []
        self.refreshed_ids = []
        self.downloads = []

    def __call__(self, url, token, method="GET", body=None, timeout=None):
        self.calls.append((method, url, body))
        if method == "POST":
            marker = "/Items/"
            if marker in url:
                self.posted_ids.append(url.rsplit(marker, 1)[-1])
                self.posted.append(body)
                return 204, ""
            return 404, ""
        parsed = urlsplit(url)
        if parsed.path == "/Items":
            query = parse_qs(parsed.query)
            ids = (query.get("Ids") or [""])[0]
            if ids == SEASON_ID:
                return 200, {"Items": [dict(self.season)]}
            if ids == EPISODE_ID:
                return 200, {"Items": [dict(self.episode)]}
            if ids == SERIES_ID:
                return 200, {"Items": [{"Id": SERIES_ID, "Name": SERIES_NAME,
                                        "ProductionYear": 2024}]}
            return 200, {"Items": []}
        if parsed.path == f"/Shows/{SERIES_ID}/Episodes":
            query = parse_qs(parsed.query)
            if (query.get("seasonId") or [""])[0] == SEASON_ID:
                return 200, self.episodes
            return 200, {"Items": []}
        if parsed.path == f"/Shows/{SERIES_ID}/Seasons":
            return 200, {"Items": [{"Id": SEASON_ID, "IndexNumber": 2}]}
        if parsed.path == "/api/danmu/search":
            keyword = (parse_qs(parsed.query).get("keyword") or [""])[0]
            return 200, self.search_by_keyword.get(keyword, self.candidates)
        match = re.fullmatch(r"/api/([a-z0-9]+)/danmu/([^/]+)/episodes/?", parsed.path)
        if match:
            return 200, self.episode_lists.get(
                (match.group(1), match.group(2)), self.renren_episodes)
        match = re.fullmatch(r"/api/([a-z0-9]+)/danmu/([^/]+)/download/?",
                             parsed.path)
        if match:
            site, cid = match.group(1), match.group(2)
            self.downloads.append((site, cid))
            if (site, cid) in self.fail_downloads:
                return 500, "Error processing request."
            return 200, '<?xml version="1.0" encoding="utf-8"?><i><chatid>0</chatid></i>'
        match = re.fullmatch(r"/api/danmu/([0-9a-fA-F-]{32,36})(/refresh)?/?", parsed.path)
        if match:
            if match.group(2):
                self.refreshed_ids.append(match.group(1))
                return 200, {"id": match.group(1), "success": True}
            return 200, ({"url": f"http://jf/api/danmu/{match.group(1)}/raw"}
                         if self.danmu_exists else {})
        return 404, ""


class DanmuRefreshTest(unittest.TestCase):
    def setUp(self):
        danmu_refresh._PLAYBACK_RECENT.clear()
        danmu_refresh._PLAYBACK_ACTIVE.clear()
        danmu_refresh._ITEM_META_CACHE.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        upper = patch.object(danmu_refresh, "_writable_meta_root",
                             return_value=self._tmp.name)
        upper.start()
        self.addCleanup(upper.stop)
        hist = patch.object(danmu_history, "PATH",
                            os.path.join(self._tmp.name, "danmu_history.json"))
        hist.start()
        self.addCleanup(hist.stop)
        danmu_history.reset_state()

    def test_refresh_item_id_parses_supported_paths(self):
        self.assertEqual(
            danmu_refresh.refresh_item_id(f"/jellyfin/api/danmu/{SEASON_ID}/refresh", "GET"),
            SEASON_ID,
        )
        self.assertEqual(
            danmu_refresh.refresh_item_id(f"/jellyfin/plugin/danmu/{SEASON_ID}/refresh?x=1", "GET"),
            SEASON_ID,
        )
        self.assertEqual(
            danmu_refresh.refresh_item_id(f"/jellyfin/api/danmu/refresh?id={SEASON_ID}", "GET"),
            SEASON_ID,
        )
        self.assertEqual(
            danmu_refresh.refresh_item_id(f"/api/danmu/{SEASON_ID}/refresh", "GET"),
            SEASON_ID,
        )
        self.assertEqual(danmu_refresh.refresh_item_id(f"/jellyfin/api/danmu/{SEASON_ID}/refresh", "POST"), "")
        self.assertEqual(danmu_refresh.refresh_item_id(f"/jellyfin/api/danmu/{SEASON_ID}/raw", "GET"), "")
        self.assertEqual(danmu_refresh.refresh_item_id("/jellyfin/api/danmu/short/refresh", "GET"), "")

    def test_candidate_title_cleanup_and_ranking(self):
        self.assertEqual(
            danmu_refresh.clean_candidate_title("【我推的孩子】 第二季(2024)【动画】from renren"),
            SERIES_NAME,
        )
        self.assertEqual(
            danmu_refresh.clean_candidate_title("【我推的孩子】 第二季"),
            SERIES_NAME,
        )
        candidates = [
            {"id": "49302", "site_id": "danmuapi", "name": "【我推的孩子】 第二季(2024)【动画】from renren",
             "year": "2024", "episode_size": 13, "site": "弹幕API"},
            {"id": "999", "site_id": "renren", "name": "我孩子的恋爱 第二季",
             "year": "2024", "episode_size": 13, "site": "人人视频"},
            {"id": "100", "site_id": "danmuapi", "name": "【我推的孩子】 第二季(2023)【动画】from renren",
             "year": "2023", "episode_size": 13, "site": "弹幕API"},
            {"id": "200", "site_id": "unknownsite", "name": "【我推的孩子】 第二季",
             "year": "2024", "episode_size": 13, "site": "未知"},
        ]
        ranked = danmu_refresh.rank_candidates(candidates, SERIES_NAME, 2024)
        self.assertEqual([c["id"] for c in ranked], ["49302"])

    def test_candidate_title_matches_chinese_punctuation_and_resolves_episode(self):
        series = "你好，我是受心上人所托来做恋爱药的魔女。"
        candidates = [
            {"id": "60411", "site_id": "danmuapi",
             "name": "你好、我是受心上人所托来做恋爱药的魔女。(2026)【动画】from renren",
             "year": "2026", "episode_size": 12, "site": "弹幕API"},
            {"id": "60411", "site_id": "renren",
             "name": "你好、我是受心上人所托来做恋爱药的魔女。",
             "year": "2026", "episode_size": 0, "site": "人人视频"},
        ]
        ranked = danmu_refresh.rank_candidates(candidates, series, 2026)
        self.assertEqual([c["site_id"] for c in ranked], ["danmuapi", "renren"])

        season = _season_item()
        season["SeriesName"] = series
        season["ProductionYear"] = 2026
        episode = _episode_item()
        episode["SeriesName"] = series
        source_episodes = [
            {"id": str(13664 + i), "commentId": str(13664 + i), "number": i}
            for i in range(1, 13)
        ]
        fake = FakeJelly(season, candidates, renren_episodes=source_episodes,
                         episode=episode,
                         episodes=_episodes(12))
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provider"], "danmuapi:13665")
        self.assertEqual(fake.posted_ids, [EPISODE_ID])
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"], "danmuapi:13665")

    def test_refresh_season_writes_danmuapi_provider_and_preserves_fields(self):
        fake = FakeJelly(_season_item({"Tmdb": "244377", "DanmuID": "renren:51062"}), [
            {"id": "49302", "site_id": "danmuapi",
             "name": "【我推的孩子】 第二季(2024)【动画】from renren",
             "year": "2024", "episode_size": 13, "site": "弹幕API"},
            {"id": "999", "site_id": "renren", "name": "我孩子的恋爱 第二季",
             "year": "2024", "episode_size": 13, "site": "人人视频"},
        ])
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provider"], "danmuapi:49302")
        self.assertEqual(result["episodes"], 13)
        self.assertEqual(len(fake.posted), 1)
        body = fake.posted[0]
        self.assertEqual(body["ProviderIds"]["DanmuID"], "danmuapi:49302")
        self.assertEqual(body["ProviderIds"]["Tmdb"], "244377")
        self.assertEqual(body["Name"], "第 2 季")
        self.assertEqual(body["IndexNumber"], 2)
        self.assertEqual(body["Overview"], "已有简介")
        self.assertEqual(body["DateCreated"], "2026-12-27T11:51:28.1334135Z")
        search_calls = [u for m, u, _ in fake.calls if m == "GET" and "/api/danmu/search" in u]
        self.assertEqual(len(search_calls), 1)
        self.assertEqual(
            parse_qs(urlsplit(search_calls[0]).query)["keyword"], [SERIES_NAME])
        full_calls = [u for m, u, _ in fake.calls
                      if m == "GET" and "/Items?" in u and "IndexNumber" in u]
        self.assertEqual(len(full_calls), 1)

    def test_refresh_season_checks_episode_count_when_search_size_unknown(self):
        fake = FakeJelly(_season_item({"DanmuID": "renren:51062"}), [
            {"id": "49302", "site_id": "renren", "name": "【我推的孩子】 第二季",
             "year": "2024", "episode_size": 0, "site": "人人视频"},
        ], renren_episodes=[{"id": str(i)} for i in range(1, 14)])
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provider"], "renren:49302")
        self.assertEqual(len(fake.posted), 1)
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"], "renren:49302")

    def test_refresh_season_skips_non_season_and_unknown_source(self):
        non_season = FakeJelly({"Id": SEASON_ID, "Type": "Episode"}, [])
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid",
            item={"Id": SEASON_ID, "Type": "Episode"}, req=non_season)
        self.assertFalse(result["ok"])
        self.assertEqual(non_season.posted, [])

        no_match = FakeJelly(_season_item(), [
            {"id": "49302", "site_id": "renren", "name": "不相干作品",
             "year": "2024", "episode_size": 13, "site": "人人视频"},
        ])
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid", req=no_match)
        self.assertFalse(result["ok"])
        self.assertEqual(no_match.posted, [])

    def test_refresh_season_counts_episodes_without_parent_index_number(self):
        episodes = {
            "Items": [
                {"Id": f"{i:032x}", "IndexNumber": i, "LocationType": "FileSystem"}
                for i in range(1, 14)
            ]
        }
        fake = FakeJelly(_season_item(), [
            {"id": "49302", "site_id": "danmuapi",
             "name": "【我推的孩子】 第二季", "year": "2024",
             "episode_size": 13, "site": "弹幕API"},
        ], episodes=episodes)
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["episodes"], 13)

    def test_refresh_season_rejects_wrong_episode_count(self):
        fake = FakeJelly(_season_item(), [
            {"id": "51062", "site_id": "renren", "name": "【我推的孩子】 第二季",
             "year": "2024", "episode_size": 8, "site": "人人视频"},
        ], renren_episodes=[{"id": str(i)} for i in range(1, 9)])
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertFalse(result["ok"])
        self.assertEqual(fake.posted, [])

    def test_episode_refresh_matches_only_that_episode_when_season_unmatched(self):
        episode_items = [
            {"id": str(13000 + i), "commentId": str(13000 + i), "number": i}
            for i in range(1, 14)
        ]
        fake = FakeJelly(_season_item(), [
            {"id": "49302", "site_id": "danmuapi",
             "name": "【我推的孩子】 第二季(2024)【动画】from renren",
             "year": "2024", "episode_size": 13, "site": "弹幕API"},
        ], renren_episodes=episode_items,
            episode=_episode_item({"Tmdb": "244377"}))
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provider"], "danmuapi:13001")
        self.assertEqual(result["episode"], 1)
        self.assertEqual(fake.posted_ids, [EPISODE_ID])
        self.assertEqual(len(fake.posted), 1)
        body = fake.posted[0]
        self.assertEqual(body["ProviderIds"]["DanmuID"], "danmuapi:13001")
        self.assertEqual(body["ProviderIds"]["Tmdb"], "244377")
        self.assertEqual(body["Name"], "Tokyo Blade")
        self.assertEqual(body["IndexNumber"], 1)
        self.assertEqual(body["Overview"], "单集简介")
        search_calls = [u for m, u, _ in fake.calls
                        if m == "GET" and "/api/danmu/search" in u]
        self.assertEqual(len(search_calls), 1)

    def test_episode_refresh_resolves_season_without_season_id_field(self):
        episodes = [
            {"id": str(13000 + i), "commentId": str(13000 + i), "number": i}
            for i in range(1, 14)
        ]
        fake = FakeJelly(_season_item(), [
            {"id": "49302", "site_id": "danmuapi",
             "name": "【我推的孩子】 第二季(2024)【动画】from renren",
             "year": "2024", "episode_size": 13, "site": "弹幕API"},
        ], renren_episodes=episodes,
            episode=dict(_episode_item(), SeasonId=""))
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["provider"], "danmuapi:13001")
        self.assertEqual(fake.posted_ids, [EPISODE_ID])

    def test_episode_refresh_forwards_when_episode_or_season_is_matched(self):
        episodes = [
            {"id": str(13000 + i), "commentId": str(13000 + i), "number": i}
            for i in range(1, 14)
        ]
        season_matched = FakeJelly(
            _season_item({"DanmuID": "danmuapi:49302"}), [],
            renren_episodes=episodes)
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=season_matched)
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("forward"))
        self.assertEqual(season_matched.posted, [])

        episode_matched = FakeJelly(
            _season_item(), [], renren_episodes=episodes,
            episode=_episode_item({"DanmuID": "danmuapi:13001"}))
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=episode_matched)
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("forward"))
        self.assertEqual(episode_matched.posted, [])

    def test_episode_refresh_requires_episode_number_and_source_entry(self):
        candidates = [{
            "id": "49302", "site_id": "danmuapi",
            "name": "【我推的孩子】 第二季", "year": "2024",
            "episode_size": 13, "site": "弹幕API",
        }]
        bad_index = FakeJelly(
            _season_item(), candidates,
            renren_episodes=[{"id": "1", "number": 1}],
            episode=dict(_episode_item(), IndexNumber=0))
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=bad_index)
        self.assertFalse(result["ok"])
        self.assertEqual(bad_index.posted, [])

        missing_entry = FakeJelly(
            _season_item(), candidates,
            renren_episodes=[{"id": "1", "number": 2}])
        result = danmu_refresh.refresh_episode(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=missing_entry)
        self.assertFalse(result["ok"])
        self.assertEqual(missing_entry.posted, [])

    def test_intercept_routes_unmatched_episode_refresh_to_episode_match(self):
        import io
        import threading
        from unittest.mock import patch

        class Handler:
            def __init__(self, path):
                self.path = path
                self.command = "GET"
                self.status = None
                self.headers_sent = []
                self.wfile = io.BytesIO()

            def send_response(self, status):
                self.status = status

            def send_header(self, key, value):
                self.headers_sent.append((key, value))

            def end_headers(self):
                pass

        episode = _episode_item()
        season = _season_item()
        done = threading.Event()
        called = {"ids": []}

        def fake_fetch(req, base, token, user_id, item_id, fields=""):
            called["ids"].append(item_id)
            return episode if item_id == EPISODE_ID else season

        def fake_episode(item_id, base, token, user_id="", item=None, season=None, req=None):
            called["episode"] = item_id
            done.set()
            return {"ok": True, "provider": "danmuapi:13001", "episode": 1, "episodes": 13}

        handler = Handler(f"/jellyfin/api/danmu/{EPISODE_ID}/refresh")
        with patch.object(danmu_refresh.config, "load",
                          return_value={"jellyfin": {"url": "http://jf", "api_key": "token"}}), \
             patch.object(danmu_refresh, "_fetch_item", side_effect=fake_fetch), \
             patch.object(danmu_refresh, "refresh_episode", side_effect=fake_episode), \
             patch.object(danmu_refresh, "_trigger_plugin_refresh", return_value=True), \
             patch("builtins.print"):
            self.assertTrue(danmu_refresh.intercept(handler, "jf", 8096))
            self.assertTrue(done.wait(1))
        self.assertEqual(handler.status, 200)
        self.assertIn(b'"type":"Episode"', handler.wfile.getvalue())
        self.assertEqual(called["ids"], [EPISODE_ID, SEASON_ID])
        self.assertEqual(called["episode"], EPISODE_ID)

    def test_intercept_forwards_matched_episode_refresh_to_plugin(self):
        import io
        from unittest.mock import patch

        class Handler:
            def __init__(self, path):
                self.path = path
                self.command = "GET"
                self.wfile = io.BytesIO()

        handler = Handler(f"/jellyfin/api/danmu/{EPISODE_ID}/refresh")
        matched = _episode_item({"DanmuID": "danmuapi:13001"})
        with patch.object(danmu_refresh.config, "load",
                          return_value={"jellyfin": {"url": "http://jf", "api_key": "token"}}), \
             patch.object(danmu_refresh, "_fetch_item", return_value=matched):
            self.assertFalse(danmu_refresh.intercept(handler, "jf", 8096))


    def test_info_item_id_parses_paths(self):
        self.assertEqual(
            danmu_refresh.info_item_id(f"/jellyfin/api/danmu/{EPISODE_ID}", "GET"),
            EPISODE_ID,
        )
        self.assertEqual(
            danmu_refresh.info_item_id(f"/plugin/danmu/{EPISODE_ID}/?x=1", "GET"),
            EPISODE_ID,
        )
        self.assertEqual(danmu_refresh.info_item_id(f"/jellyfin/api/danmu/{EPISODE_ID}/raw", "GET"), "")
        self.assertEqual(danmu_refresh.info_item_id(f"/jellyfin/api/danmu/{EPISODE_ID}/refresh", "GET"), "")
        self.assertEqual(danmu_refresh.info_item_id(f"/jellyfin/api/danmu/{EPISODE_ID}", "POST"), "")

    def test_rewrite_info_payload_uses_public_proxy_path(self):
        cfg = {"public_base": "https://anifin.example"}
        headers = {"Host": "anifin.example", "X-Forwarded-Proto": "https"}
        payload = {"url": f"http://127.0.0.1:8096/api/danmu/{EPISODE_ID}/raw"}
        out = danmu_refresh.rewrite_info_payload(
            payload, EPISODE_ID, f"/jellyfin/api/danmu/{EPISODE_ID}", headers, cfg)
        self.assertEqual(
            out["url"], f"https://anifin.example/jellyfin/api/danmu/{EPISODE_ID}/raw")
        self.assertEqual(payload["url"], f"http://127.0.0.1:8096/api/danmu/{EPISODE_ID}/raw")
        empty = {"url": ""}
        self.assertEqual(
            danmu_refresh.rewrite_info_payload(
                empty, EPISODE_ID, f"/jellyfin/api/danmu/{EPISODE_ID}", headers, cfg),
            empty,
        )

    def test_intercept_serializes_concurrent_refresh_work(self):
        import io
        import threading
        import time
        from unittest.mock import patch

        class Handler:
            def __init__(self):
                self.path = f"/jellyfin/api/danmu/{SEASON_ID}/refresh"
                self.command = "GET"
                self.status = None
                self.wfile = io.BytesIO()

            def send_response(self, status):
                self.status = status

            def send_header(self, key, value):
                pass

            def end_headers(self):
                pass

        calls = []
        lock = threading.Lock()
        active = [0]
        max_active = [0]
        first_entered = threading.Event()
        release_first = threading.Event()
        done = threading.Event()

        def fake_season(item_id, base, token, user_id="", item=None, req=None):
            with lock:
                calls.append(item_id)
                active[0] += 1
                max_active[0] = max(max_active[0], active[0])
            if len(calls) == 1:
                first_entered.set()
                release_first.wait(2)
            with lock:
                active[0] -= 1
                if len(calls) >= 2:
                    done.set()
            return {"ok": True, "provider": "danmuapi:49302", "episodes": 13}

        season = _season_item()
        with patch.object(danmu_refresh.config, "load",
                          return_value={"jellyfin": {"url": "http://jf", "api_key": "token"}}), \
             patch.object(danmu_refresh, "_fetch_item", return_value=season), \
             patch.object(danmu_refresh, "refresh_season", side_effect=fake_season), \
             patch.object(danmu_refresh, "_season_episode_ids", return_value=[]), \
             patch("builtins.print"):
            self.assertTrue(danmu_refresh.intercept(Handler(), "jf", 8096))
            self.assertTrue(first_entered.wait(1))
            self.assertTrue(danmu_refresh.intercept(Handler(), "jf", 8096))
            time.sleep(0.15)
            self.assertEqual(len(calls), 1)
            self.assertEqual(max_active[0], 1)
            release_first.set()
            self.assertTrue(done.wait(2))
        self.assertEqual(len(calls), 2)
        self.assertEqual(max_active[0], 1)

    def test_intercept_routes_info_request_to_proxy_rewrite(self):
        import io
        from unittest.mock import patch

        class Handler:
            def __init__(self, path):
                self.path = path
                self.command = "GET"
                self.headers = {}
                self.wfile = io.BytesIO()

        handler = Handler(f"/jellyfin/api/danmu/{EPISODE_ID}")
        calls = []
        with patch.object(danmu_refresh, "_proxy_info",
                          side_effect=lambda h, host, port, item_id:
                              calls.append((host, port, item_id)) or True):
            self.assertTrue(danmu_refresh.intercept(handler, "jf", 8096))
        self.assertEqual(calls, [("jf", 8096, EPISODE_ID)])

    def test_playback_skips_when_danmu_exists(self):
        fake = FakeJelly(_season_item(), [], danmu_exists=True)
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(result.get("reason"), "exists")
        self.assertEqual(fake.refreshed_ids, [])
        self.assertEqual(fake.posted_ids, [])

    def test_playback_uses_existing_episode_provider(self):
        fake = FakeJelly(
            _season_item(), [],
            episode=_episode_item({"DanmuID": "danmuapi:13001"}))
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertEqual(fake.downloads, [("danmuapi", "13001")])
        self.assertEqual(fake.refreshed_ids, [])
        self.assertEqual(fake.posted_ids, [])
        xml = Path(self._tmp.name) / "Season 02" / "东京 - S02E01.xml"
        self.assertTrue(xml.is_file())

    def test_playback_uses_season_provider_comment_id(self):
        fake = FakeJelly(
            _season_item({"DanmuID": "danmuapi:49302"}), [],
            renren_episodes=[
                {"id": "49309", "commentId": "777", "number": 1},
            ])
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertEqual(fake.downloads, [("danmuapi", "777")])
        self.assertEqual(fake.refreshed_ids, [])
        self.assertEqual(fake.posted_ids, [EPISODE_ID])
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"],
                         "danmuapi:49309")

    def test_playback_matches_unmatched_episode_then_saves_xml(self):
        fake = FakeJelly(_season_item(), [
            {"id": "49302", "site_id": "danmuapi",
             "name": "【我推的孩子】 第二季(2024)【动画】from renren",
             "year": "2024", "episode_size": 13, "site": "弹幕API"},
        ], renren_episodes=[
            {"id": str(13000 + i), "commentId": str(13000 + i), "number": i}
            for i in range(1, 14)
        ])
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertEqual(fake.posted_ids, [EPISODE_ID])
        self.assertEqual(fake.downloads, [("danmuapi", "13001")])
        self.assertEqual(fake.refreshed_ids, [])
        search_calls = [u for m, u, _ in fake.calls
                        if m == "GET" and "/api/danmu/search" in u]
        self.assertEqual(len(search_calls), 1)

    def test_playback_falls_back_to_plugin_when_download_fails(self):
        fake = FakeJelly(
            _season_item(), [],
            episode=_episode_item({"DanmuID": "danmuapi:13001"}))
        with patch.object(danmu_refresh, "_download_danmu_xml",
                          return_value=b""), \
             patch.object(danmu_refresh, "_match_season_source",
                          return_value={"ok": False, "error": "no matching source"}):
            result = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("queued"), result)
        self.assertEqual(fake.refreshed_ids, [EPISODE_ID])

    def test_playback_throttles_repeated_playbacks(self):
        fake = FakeJelly(
            _season_item(), [],
            episode=_episode_item({"DanmuID": "danmuapi:13001"}))
        first = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        second = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=110)
        self.assertTrue(first.get("saved"), first)
        self.assertTrue(second.get("skipped"), second)
        self.assertEqual(second.get("reason"), "throttled")
        self.assertEqual(len(fake.downloads), 1)
        third = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake,
            now=100 + danmu_refresh.PLAYBACK_COOLDOWN_SECONDS + 1)
        self.assertTrue(third.get("saved"), third)
        self.assertEqual(len(fake.downloads), 2)

    def test_playback_skips_non_episode_items(self):
        movie = dict(_episode_item(), Type="Movie")
        fake = FakeJelly(_season_item(), [], episode=movie)
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(result.get("reason"), "not an episode")
        self.assertEqual(fake.refreshed_ids, [])

    def test_playback_exists_skip_records_meta_and_dedupes_repeat(self):
        fake = FakeJelly(_season_item(), [], danmu_exists=True)
        first = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(first.get("skipped"))
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["status"], "skipped")
        self.assertEqual(row["reason"], "exists")
        self.assertEqual(row["series"], SERIES_NAME)
        self.assertEqual(row["season"], 2)
        self.assertEqual(row["episode"], 1)
        self.assertEqual(row["episode_name"], "Tokyo Blade")
        seq = danmu_history.latest_seq()
        events = len(danmu_history.events_after(0))

        second = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=110)
        self.assertTrue(second.get("skipped"))
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], row["id"])
        self.assertEqual(danmu_history.latest_seq(), seq)
        self.assertEqual(len(danmu_history.events_after(0)), events)
        item_queries = [
            u for m, u, _ in fake.calls
            if m == "GET" and "/Items?" in u and "Ids=" + EPISODE_ID in u
        ]
        self.assertEqual(len(item_queries), 1)

    def test_playback_failure_does_not_occupy_cooldown(self):
        fake = FakeJelly(
            _season_item(), [],
            episode=_episode_item({"DanmuID": "danmuapi:13001"}))
        with patch.object(danmu_refresh, "_download_danmu_xml",
                          return_value=b""), \
             patch.object(danmu_refresh, "_match_season_source",
                          return_value={"ok": False, "error": "no matching source"}), \
             patch.object(danmu_refresh, "_trigger_plugin_refresh",
                          return_value=False) as trigger:
            first = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
            second = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=110)
        self.assertFalse(first.get("ok"))
        self.assertFalse(second.get("ok"))
        self.assertNotEqual(second.get("reason"), "throttled")
        self.assertEqual(trigger.call_count, 2)
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("no matching source", rows[0]["error"])

    def test_playback_queued_record_survives_repeated_trigger(self):
        fake = FakeJelly(_season_item(), [])
        with patch.object(danmu_refresh, "_download_danmu_xml",
                          return_value=b""), \
             patch.object(danmu_refresh, "_match_season_source",
                          return_value={"ok": False, "error": "no matching source"}), \
             patch.object(danmu_refresh, "_trigger_plugin_refresh",
                          return_value=True):
            first = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
            self.assertTrue(first.get("queued"), first)
            row = danmu_history.records()[0]
            self.assertEqual(row["status"], "queued")
            seq = danmu_history.latest_seq()
            second = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=110)
        self.assertTrue(second.get("skipped"))
        self.assertEqual(second.get("reason"), "throttled")
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "queued")
        self.assertEqual(rows[0]["id"], row["id"])
        self.assertEqual(danmu_history.latest_seq(), seq)
        self.assertNotIn("300 秒内已检查", rows[0]["message"])

    def test_playback_exists_skip_keeps_saved_record(self):
        fake = FakeJelly(
            _season_item(), [],
            episode=_episode_item({"DanmuID": "danmuapi:13001"}))
        first = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(first.get("saved"), first)
        row = danmu_history.records()[0]
        seq = danmu_history.latest_seq()
        fake.danmu_exists = True
        second = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=110)
        self.assertEqual(second.get("reason"), "exists")
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], row["id"])
        self.assertEqual(rows[0]["status"], "saved")
        self.assertEqual(rows[0]["provider"], "danmuapi:13001")
        self.assertEqual(danmu_history.latest_seq(), seq)


    def test_episode_comment_ids_prefer_cid_for_download(self):
        season = _season_item({"DanmuID": "bilibili:46089"})
        fake = FakeJelly(
            season, [],
            episode_lists={
                ("bilibili", "46089"): [
                    {"id": "779775", "cid": "1339446971", "number": 1},
                ],
            })
        info = danmu_refresh._episode_comment_info(
            fake, "http://jf", "token", "uid", _episode_item(), season)
        self.assertTrue(info["ok"], info)
        self.assertEqual(info["ep_id"], "779775")
        self.assertEqual(info["comment_id"], "1339446971")

    def test_playback_recovers_when_stored_bilibili_aid_fails(self):
        season = _season_item({"DanmuID": "bilibili:46089"})
        season["SeriesName"] = "葬送的芙莉莲 第一季"
        season["ProductionYear"] = 2023
        episode = _episode_item({"DanmuID": "bilibili:779775"})
        episode["SeriesName"] = "葬送的芙莉莲 第一季"
        episode["ProductionYear"] = 2023
        episode["Name"] = "冒险的结束"
        candidates = [
            {"id": "ss46089", "site_id": "danmuapi",
             "name": "葬送的芙莉莲(2023)【日番】from bilibili",
             "year": "2023", "episode_size": 13, "site": "弹幕API"},
            {"id": "46089", "site_id": "bilibili",
             "name": "葬送的芙莉莲", "year": "2023",
             "episode_size": 13, "site": "哔哩哔哩"},
        ]
        fake = FakeJelly(
            season, candidates, episode=episode,
            fail_downloads={("bilibili", "779775"), ("bilibili", "1339446971")},
            episode_lists={
                ("danmuapi", "ss46089"): [
                    {"id": "64057", "cid": "64057", "number": 1},
                ],
                ("bilibili", "46089"): [
                    {"id": "779775", "cid": "1339446971", "number": 1},
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertTrue(result.get("fallback"))
        self.assertEqual(result["site_id"], "danmuapi")
        self.assertEqual(result["comment_id"], "64057")
        self.assertEqual(fake.downloads[:2],
                         [("bilibili", "779775"), ("danmuapi", "64057")])
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"],
                         "danmuapi:64057")
        self.assertTrue((Path(self._tmp.name) / "Season 02" / "东京 - S02E01.xml").is_file())
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "saved")
        self.assertEqual(rows[0]["series"], "葬送的芙莉莲 第一季")
        self.assertEqual(rows[0]["episode"], 1)
        self.assertEqual(rows[0]["provider"], "danmuapi:64057")
        self.assertEqual([r["status"] for r in danmu_history.events_after(0)],
                         ["triggered", "saved"])

    def test_playback_records_skipped_and_failed_outcomes(self):
        fake = FakeJelly(_season_item(), [], danmu_exists=True)
        danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "skipped")
        self.assertEqual(rows[0]["reason"], "exists")

        danmu_history.reset_state()
        fake = FakeJelly(_season_item(), [])
        with patch.object(danmu_refresh, "_download_danmu_xml",
                          return_value=b""), \
             patch.object(danmu_refresh, "_match_season_source",
                          return_value={"ok": False, "error": "no matching source"}), \
             patch.object(danmu_refresh, "_trigger_plugin_refresh",
                          return_value=False):
            result = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("ok"))
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("no matching source", rows[0]["error"])
        self.assertEqual(rows[0]["item_id"], EPISODE_ID)

        danmu_history.reset_state()
        fake = FakeJelly(_season_item(), [])
        with patch.object(danmu_refresh, "_download_danmu_xml",
                          return_value=b""), \
             patch.object(danmu_refresh, "_match_season_source",
                          return_value={"ok": False, "error": "no matching source"}), \
             patch.object(danmu_refresh, "_trigger_plugin_refresh",
                          return_value=True):
            result = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=500)
        self.assertTrue(result.get("queued"))
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "queued")
        self.assertIn("no matching source", rows[0]["error"])


    def _frieren_season(self, provider_ids=None, series_name="葬送的芙莉莲 第一季"):
        season = _season_item(provider_ids)
        season["SeriesName"] = series_name
        season["ProductionYear"] = 2023
        return season

    def _frieren_episode(self, provider_ids=None, series_name="葬送的芙莉莲 第一季"):
        episode = _episode_item(provider_ids)
        episode["SeriesName"] = series_name
        episode["ProductionYear"] = 2023
        episode["Name"] = "冒险的结束"
        return episode

    def test_refresh_episode_uses_bilibili_cid_as_provider_and_download_id(self):
        candidates = [
            {"id": "46089", "site_id": "bilibili", "name": "葬送的芙莉莲",
             "year": "2023", "episode_size": 13, "site": "哔哩哔哩"},
        ]
        episode_lists = {
            ("bilibili", "46089"): [
                {"id": "779775", "cid": "1339446971", "number": 1},
            ],
        }
        fake = FakeJelly(
            self._frieren_season(series_name="葬送的芙莉莲"), candidates,
            episode=self._frieren_episode(series_name="葬送的芙莉莲"),
            fail_downloads={("bilibili", "779775")},
            episode_lists=episode_lists)
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertEqual(result["comment_id"], "1339446971")
        self.assertEqual(fake.downloads, [("bilibili", "1339446971")])
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"],
                         "bilibili:1339446971")
        rows = danmu_history.records()
        self.assertEqual(rows[0]["status"], "saved")
        self.assertEqual(rows[0]["provider"], "bilibili:1339446971")
        self.assertEqual(rows[0]["error"], "")

    def test_fallback_retries_same_site_cid_when_provider_is_aid(self):
        candidates = [
            {"id": "46089", "site_id": "bilibili", "name": "葬送的芙莉莲",
             "year": "2023", "episode_size": 13, "site": "哔哩哔哩"},
        ]
        fake = FakeJelly(
            self._frieren_season(), candidates,
            episode=self._frieren_episode({"DanmuID": "bilibili:779775"}),
            fail_downloads={("bilibili", "779775")},
            episode_lists={
                ("bilibili", "46089"): [
                    {"id": "779775", "cid": "1339446971", "number": 1},
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertTrue(result.get("fallback"))
        self.assertEqual(result["site_id"], "bilibili")
        self.assertEqual(result["comment_id"], "1339446971")
        self.assertEqual(fake.downloads,
                         [("bilibili", "779775"), ("bilibili", "1339446971")])
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"],
                         "bilibili:1339446971")

    def test_season_provider_path_writes_cid_as_provider(self):
        fake = FakeJelly(
            self._frieren_season({"DanmuID": "bilibili:46089"}), [],
            fail_downloads={("bilibili", "779775")},
            episode_lists={
                ("bilibili", "46089"): [
                    {"id": "779775", "cid": "1339446971", "number": 1},
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertEqual(result["comment_id"], "1339446971")
        self.assertEqual(fake.posted[0]["ProviderIds"]["DanmuID"],
                         "bilibili:1339446971")

    def test_matched_download_failure_records_http_error(self):
        candidates = [
            {"id": "46089", "site_id": "bilibili", "name": "葬送的芙莉莲",
             "year": "2023", "episode_size": 13, "site": "哔哩哔哩"},
        ]
        fake = FakeJelly(
            self._frieren_season(series_name="葬送的芙莉莲"), candidates,
            fail_downloads={("bilibili", "779775"), ("bilibili", "1339446971")},
            episode_lists={
                ("bilibili", "46089"): [
                    {"id": "779775", "cid": "1339446971", "number": 1},
                ],
            })
        with patch.object(danmu_refresh, "_trigger_plugin_refresh",
                          return_value=False):
            result = danmu_refresh.ensure_playback_danmu(
                EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("ok"))
        rows = danmu_history.records()
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("bilibili:1339446971", rows[0]["error"])
        self.assertIn("HTTP 500", rows[0]["error"])


    def _kusuriya_season(self, series_name="药屋少女的呢喃 第一季", year=2023):
        season = _season_item()
        season["SeriesName"] = series_name
        season["ProductionYear"] = year
        return season

    def _kusuriya_episode(self, series_name="药屋少女的呢喃 第一季", year=2023):
        episode = _episode_item()
        episode["SeriesName"] = series_name
        episode["ProductionYear"] = year
        episode["Name"] = "药屋少女的呢喃"
        return episode

    def test_rank_candidates_prefers_exact_title_before_stripped_season(self):
        results = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2023)【动画】from renren",
             "year": "2023", "episode_size": 24},
            {"id": "exact1", "site_id": "danmuapi",
             "name": "药屋少女的呢喃 第一季(2023)【动画】from renren",
             "year": "2023", "episode_size": 24},
            {"id": "wrong-year", "site_id": "danmuapi",
             "name": "药屋少女的呢喃 第一季(2024)【动画】from renren",
             "year": "2024", "episode_size": 24},
        ]
        ranked = danmu_refresh.rank_candidates(
            results, "药屋少女的呢喃 第一季", 2023)
        self.assertEqual([c["id"] for c in ranked], ["exact1"])
        ranked = danmu_refresh.rank_candidates(
            results, "药屋少女的呢喃", 2023)
        self.assertEqual([c["id"] for c in ranked], ["45973"])

    def test_first_match_strips_season_suffix_and_saves_danmu(self):
        candidates = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2023)【动画】from renren",
             "year": "2023", "episode_size": 24, "site": "弹幕API"},
        ]
        fake = FakeJelly(
            self._kusuriya_season(), candidates,
            episode=self._kusuriya_episode(), episodes=_episodes(24),
            search_by_keyword={"药屋少女的呢喃 第一季": [],
                               "药屋少女的呢喃": candidates},
            episode_lists={
                ("danmuapi", "45973"): [
                    {"id": str(65088 + i), "commentId": str(65088 + i),
                     "number": i + 1}
                    for i in range(24)
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertTrue(result.get("saved"), result)
        self.assertEqual(result["site_id"], "danmuapi")
        self.assertEqual(result["comment_id"], "65088")
        self.assertEqual(fake.downloads, [("danmuapi", "65088")])
        self.assertEqual(fake.refreshed_ids, [])
        rows = danmu_history.records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "saved")
        self.assertEqual(rows[0]["series"], "药屋少女的呢喃 第一季")
        self.assertEqual(rows[0]["provider"], "danmuapi:65088")
        self.assertEqual(rows[0]["error"], "")

    def test_first_match_rejects_wrong_season_year_and_episode_count(self):
        # 同名不同季：第一季候选不得被第二季误命中
        wrong_season = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃 第一季(2023)【动画】from renren",
             "year": "2023", "episode_size": 24},
        ]
        fake = FakeJelly(
            self._kusuriya_season("药屋少女的呢喃 第二季"), wrong_season,
            episode=self._kusuriya_episode("药屋少女的呢喃 第二季"),
            episodes=_episodes(24),
            search_by_keyword={"药屋少女的呢喃 第二季": wrong_season,
                               "药屋少女的呢喃": wrong_season})
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("saved"), result)
        self.assertTrue(result.get("queued"), result)
        self.assertIn("no matching source", danmu_history.records()[0]["error"])
        self.assertEqual(fake.downloads, [])

        danmu_history.reset_state()
        danmu_refresh._PLAYBACK_RECENT.clear()
        # 集数不同：24 集剧集不得命中 12 集候选
        wrong_count = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2023)【动画】from renren",
             "year": "2023", "episode_size": 12},
        ]
        fake = FakeJelly(
            self._kusuriya_season(), wrong_count,
            episode=self._kusuriya_episode(), episodes=_episodes(24),
            search_by_keyword={"药屋少女的呢喃 第一季": wrong_count,
                               "药屋少女的呢喃": wrong_count},
            episode_lists={
                ("danmuapi", "45973"): [
                    {"id": str(65088 + i), "number": i + 1}
                    for i in range(12)
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("saved"), result)
        self.assertEqual(fake.downloads, [])

        danmu_history.reset_state()
        danmu_refresh._PLAYBACK_RECENT.clear()
        # 年份不同：2023 剧集不得命中 2024 候选
        wrong_year = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2024)【动画】from renren",
             "year": "2024", "episode_size": 24},
        ]
        fake = FakeJelly(
            self._kusuriya_season(), wrong_year,
            episode=self._kusuriya_episode(), episodes=_episodes(24),
            search_by_keyword={"药屋少女的呢喃 第一季": wrong_year,
                               "药屋少女的呢喃": wrong_year},
            episode_lists={
                ("danmuapi", "45973"): [
                    {"id": str(65088 + i), "commentId": str(65088 + i),
                     "number": i + 1}
                    for i in range(24)
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("saved"), result)
        self.assertEqual(fake.downloads, [])
        self.assertIn("no matching source", danmu_history.records()[0]["error"])

        danmu_history.reset_state()
        danmu_refresh._PLAYBACK_RECENT.clear()
        # 同名不同季 + 无季号上游候选：第二季不得命中第一季的无季号源
        unlabeled = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2023)【动画】from renren",
             "year": "2023", "episode_size": 24},
        ]
        fake = FakeJelly(
            self._kusuriya_season("药屋少女的呢喃 第二季"), unlabeled,
            episode=self._kusuriya_episode("药屋少女的呢喃 第二季"),
            episodes=_episodes(24),
            search_by_keyword={"药屋少女的呢喃 第二季": unlabeled,
                               "药屋少女的呢喃": unlabeled},
            episode_lists={
                ("danmuapi", "45973"): [
                    {"id": str(65088 + i), "commentId": str(65088 + i),
                     "number": i + 1}
                    for i in range(24)
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("saved"), result)
        self.assertEqual(fake.downloads, [])
        self.assertIn("no matching source", danmu_history.records()[0]["error"])

    def test_rank_candidates_requires_year_when_target_year_known(self):
        results = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2023)【动画】from renren",
             "year": "", "episode_size": 24},
        ]
        self.assertEqual(
            danmu_refresh.rank_candidates(results, "药屋少女的呢喃 第一季", 2023), [])


    def test_fallback_rejects_unlabeled_candidate_for_later_season(self):
        unlabeled = [
            {"id": "45973", "site_id": "danmuapi",
             "name": "药屋少女的呢喃(2023)【动画】from renren",
             "year": "2023", "episode_size": 24},
        ]
        episode = self._kusuriya_episode("药屋少女的呢喃 第二季")
        episode["ProviderIds"] = {"DanmuID": "bilibili:999"}
        fake = FakeJelly(
            self._kusuriya_season("药屋少女的呢喃 第二季"), unlabeled,
            episode=episode,
            episodes=_episodes(24),
            fail_downloads={("bilibili", "999")},
            search_by_keyword={"药屋少女的呢喃 第二季": unlabeled,
                               "药屋少女的呢喃": unlabeled},
            episode_lists={
                ("danmuapi", "45973"): [
                    {"id": str(65088 + i), "commentId": str(65088 + i),
                     "number": i + 1}
                    for i in range(24)
                ],
            })
        result = danmu_refresh.ensure_playback_danmu(
            EPISODE_ID, "http://jf", "token", user_id="uid", req=fake, now=100)
        self.assertFalse(result.get("saved"), result)
        self.assertEqual(fake.downloads, [("bilibili", "999")])
        self.assertIn("no matching source", danmu_history.records()[0]["error"])

    def test_season_number_parsing_and_fallback_keywords(self):
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 第一季"), 1)
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 第二季"), 2)
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 第十一季"), 11)
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 第十二季"), 12)
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 第二十季"), 20)
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 第二十一季"), 21)
        self.assertEqual(danmu_refresh._season_number_from_suffix("某作品 Season 2"), 2)
        self.assertIsNone(danmu_refresh._season_number_from_suffix("某作品"))
        self.assertEqual(
            danmu_refresh._fallback_series_names(
                {"SeriesName": "药屋少女的呢喃 第一季"}, {}),
            ["药屋少女的呢喃 第一季", "药屋少女的呢喃"])
        self.assertEqual(
            danmu_refresh._fallback_series_names(
                {"SeriesName": "药屋少女的呢喃 第二季"}, {}),
            ["药屋少女的呢喃 第二季"])


if __name__ == "__main__":
    unittest.main()
