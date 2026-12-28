import sys
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import danmu_refresh

SEASON_ID = "21cc2011b4acc6f84349ad72c0e244c4"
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


def _episodes(count=13):
    return {
        "Items": [
            {"Id": f"{i:032x}", "IndexNumber": i, "ParentIndexNumber": 2,
             "LocationType": "FileSystem"}
            for i in range(1, count + 1)
        ]
    }


class FakeJelly:
    def __init__(self, season, candidates, renren_episodes=None):
        self.season = season
        self.candidates = candidates
        self.renren_episodes = renren_episodes or []
        self.calls = []
        self.posted = []

    def __call__(self, url, token, method="GET", body=None, timeout=None):
        self.calls.append((method, url, body))
        if method == "POST":
            if url.endswith("/Items/" + SEASON_ID):
                self.posted.append(body)
                return 204, ""
            return 404, ""
        parsed = urlsplit(url)
        if parsed.path == "/Items":
            query = parse_qs(parsed.query)
            ids = (query.get("Ids") or [""])[0]
            if ids == SEASON_ID:
                return 200, {"Items": [dict(self.season)]}
            if ids == SERIES_ID:
                return 200, {"Items": [{"Id": SERIES_ID, "Name": SERIES_NAME,
                                        "ProductionYear": 2024}]}
            return 200, {"Items": []}
        if parsed.path == f"/Shows/{SERIES_ID}/Episodes":
            query = parse_qs(parsed.query)
            if (query.get("seasonId") or [""])[0] == SEASON_ID:
                return 200, _episodes()
            return 200, {"Items": []}
        if parsed.path == "/api/danmu/search":
            return 200, self.candidates
        if parsed.path == "/api/renren/danmu/49302/episodes":
            return 200, self.renren_episodes
        return 404, ""


class DanmuRefreshTest(unittest.TestCase):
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

    def test_refresh_season_rejects_wrong_episode_count(self):
        fake = FakeJelly(_season_item(), [
            {"id": "51062", "site_id": "renren", "name": "【我推的孩子】 第二季",
             "year": "2024", "episode_size": 8, "site": "人人视频"},
        ], renren_episodes=[{"id": str(i)} for i in range(1, 9)])
        result = danmu_refresh.refresh_season(
            SEASON_ID, "http://jf", "token", user_id="uid", req=fake)
        self.assertFalse(result["ok"])
        self.assertEqual(fake.posted, [])


if __name__ == "__main__":
    unittest.main()
