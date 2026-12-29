import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
import vbili


class BilibiliSeasonMatchTests(unittest.TestCase):
    def test_fuzzy_matches_subtitle_order_and_season_number(self):
        calls = []
        rows = [
            {"season_id": 1001, "title": "无职转生 第三季"},
            {"season_id": 1002, "title": "无职转生～到了异世界就拿出真本事～ 第二季"},
        ]

        def fake_search(cookies, keyword):
            calls.append(keyword)
            return rows if "无职转生" in keyword else []

        orig = vbili.search_bangumi
        vbili.search_bangumi = fake_search
        try:
            got = vbili.match_season("cookies", ["无职转生 第二季 ～到了异世界就拿出真本事～"])
            self.assertEqual(got["season_id"], 1002)
            self.assertTrue(calls)
        finally:
            vbili.search_bangumi = orig

    def test_episode_match_returns_none_when_only_other_season(self):
        rows = [{"season_id": 1001, "title": "无职转生 第三季"}]

        def fake_search(cookies, keyword):
            return rows

        orig = vbili.search_bangumi
        vbili.search_bangumi = fake_search
        try:
            self.assertIsNone(vbili.match_season("cookies", ["无职转生 第二季"]))
        finally:
            vbili.search_bangumi = orig

    def test_query_aliases_derives_base_title(self):
        qs = vbili._query_aliases({"title": "无职转生 第二季 ～到了异世界就拿出真本事～"})
        self.assertIn("无职转生 第二季 ～到了异世界就拿出真本事～", qs)
        self.assertIn("无职转生 第二季", qs)
        self.assertIn("无职转生", qs)

    def test_second_season_work_never_matches_bilibili_season_one(self):
        with patch.object(vbili, "search_bangumi",
                          return_value=[{"season_id": 1, "title": "作品"}]):
            with patch.object(vbili, "season_episodes",
                              side_effect=AssertionError("must not fetch season one")):
                eps, season = vbili.find_work_episodes(
                    "cookies", {"title": "作品 第二季"}, log=lambda *_: None)
        self.assertEqual(eps, {})
        self.assertIsNone(season)

    def test_search_uses_search_page_referer(self):
        seen = {}

        class Resp:
            def read(self):
                return b'{"code":0,"data":{"result":[]}}'

        def fake_open(req, timeout=0):
            seen.update({k.lower(): v for k, v in req.header_items()})
            return Resp()

        with patch.object(vbili.urllib.request, "urlopen", fake_open):
            vbili._get_json(vbili.SEARCH + "?x=1", "ck")
        self.assertEqual(seen.get("referer"), "https://search.bilibili.com/")

    def test_anonymous_search_uses_buvid_and_retries_voucher(self):
        calls = []
        search_count = [0]

        def fake_get(url, cookies=None, timeout=20):
            calls.append((url, cookies))
            if url == vbili.SPI:
                return {"code": 0, "data": {"b_3": "b3value", "b_4": "b4value"}}
            if vbili.SEARCH in url:
                search_count[0] += 1
                if search_count[0] == 1:
                    return {"code": 0, "data": {"v_voucher": "voucher"}}
                return {"code": 0, "data": {"result": [
                    {"season_id": 7, "title": "<em>作品</em>"}]}}
            raise AssertionError(url)

        old = dict(vbili._BUVID)
        vbili._BUVID.update(at=0, cookies="")
        try:
            with patch.object(vbili, "_wbi_key", return_value="k"), \
                    patch.object(vbili, "_get_json", side_effect=fake_get), \
                    patch.object(vbili.time, "sleep", lambda *_: None):
                rows = vbili.search_bangumi("", "作品")
        finally:
            vbili._BUVID.update(old)
        self.assertEqual(rows[0]["season_id"], 7)
        search_calls = [c for c in calls if vbili.SEARCH in c[0]]
        self.assertGreaterEqual(len(search_calls), 2)
        self.assertTrue(all("buvid3=b3value" in str(c[1]) for c in search_calls))


if __name__ == "__main__":
    unittest.main()
