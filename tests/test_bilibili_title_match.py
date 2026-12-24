import sys
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
