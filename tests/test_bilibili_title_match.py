import datetime as dt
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

    def test_nfo_season_queries_prefer_correct_season_and_reject_spinoff(self):
        work = {
            "id": "全职法师", "title": "全职法师",
            "season_number": 7, "season_label": "第七季",
            "seasons": [{"season": 7, "episodes": [
                {"ep": i, "aired": (dt.date(2026, 5, 13) + dt.timedelta(days=7 * (i - 1))).isoformat()}
                for i in range(1, 13)]}],
        }
        self.assertIn("全职法师 第七季", vbili._query_aliases(work))
        self.assertIn("全职法师 第7季", vbili._query_aliases(work))

        def fake_search(cookies, keyword):
            if "全职法师" not in keyword:
                return []
            return [
                {"season_id": 5864, "title": "全职法师Q版小剧场", "index_show": "全12话"},
                {"season_id": 9999, "title": "全职法师 第七季", "index_show": "全12话"},
            ]

        def fake_eps(cookies, sid):
            base = dt.datetime(2026, 5, 13, tzinfo=dt.timezone.utc)
            return [{"ep": i, "ep_id": i, "cid": i, "bvid": f"BV{i}",
                     "title": str(i), "long_title": "", "duration_ms": 1400000,
                     "pub_time": int((base + dt.timedelta(days=7 * (i - 1))).timestamp())}
                    for i in range(1, 13)]

        with patch.object(vbili, "search_bangumi", side_effect=fake_search), \
                patch.object(vbili, "season_episodes", side_effect=fake_eps) as se:
            eps, season = vbili.find_work_episodes("cookies", work, log=lambda *_: None)
        self.assertEqual(season["season_id"], 9999)
        self.assertEqual(len(eps), 12)
        self.assertEqual(se.call_count, 1)

    def test_season_episodes_skips_preview_sections_and_duplicates(self):
        payload = {"code": 0, "result": {"episodes": [
            {"ep_id": 11, "cid": 21, "bvid": "BV1", "title": "1",
             "long_title": "正片1", "duration": 1400000, "pub_time": 1,
             "section_type": 0, "badge": ""},
            {"ep_id": 12, "cid": 22, "bvid": "BV2", "title": "2",
             "long_title": "正片2", "duration": 1400000, "pub_time": 2,
             "section_type": 0, "badge": "会员"},
            {"ep_id": 92, "cid": 92, "bvid": "BVP2", "title": "2",
             "long_title": "预告2", "duration": 30000, "pub_time": 3,
             "section_type": 1, "badge": "预告"},
        ]}}
        with patch.object(vbili, "_get_json", return_value=payload):
            eps = vbili.season_episodes("", 1)
        self.assertEqual([e["ep"] for e in eps], [1, 2])
        self.assertEqual([e["ep_id"] for e in eps], [11, 12])
        self.assertEqual(eps[1]["duration_ms"], 1400000)

    def test_season_episodes_uses_long_title_number_and_skips_zero_item(self):
        payload = {"code": 0, "result": {"episodes": [
            {"ep_id": 10, "cid": 20, "bvid": "BV0", "title": "0",
             "long_title": "无职转生 第二季 无分P说明", "section_type": 0},
            *[{"ep_id": 100 + i, "cid": 200 + i, "bvid": f"BV{i}",
               "title": f"正片{i}", "long_title": f"第{i}话 正片", "duration": 1400000,
               "section_type": 0} for i in range(1, 11)],
        ]}}
        with patch.object(vbili, "_get_json", return_value=payload):
            eps = vbili.season_episodes("", 1)
        self.assertEqual([e["ep"] for e in eps], list(range(1, 11)))
        self.assertNotIn(0, [e["ep"] for e in eps])

    def test_season_split_parts_map_to_same_episode_and_collect_deduplicates(self):
        payload = {"code": 0, "result": {"episodes": [
            *[{"ep_id": i, "cid": i + 100, "bvid": f"BV{i}",
               "title": label, "long_title": "", "duration": 1400000,
               "pub_time": 1790000000 + i, "section_type": 0}
              for i, label in enumerate(
                  ["1上", "1下", *[str(n) for n in range(2, 11)], "11上", "11下"], 1)],
        ]}}
        with patch.object(vbili, "_get_json", return_value=payload):
            eps = vbili.season_episodes("", 1)
        self.assertEqual(len(eps), 13)
        self.assertEqual([e["ep"] for e in eps], [1, 1, *range(2, 11), 11, 11])

        work = {"title": "测试作品", "seasons": [{"season": 1,
                "episodes": [{"ep": i} for i in range(1, 12)]}]}
        with patch.object(vbili, "_query_aliases", return_value=["测试作品"]), \
                patch.object(vbili, "_season_candidates",
                              return_value=[({"season_id": 1, "title": "测试作品"}, False, 1, 0)]), \
                patch.object(vbili, "search_videos", return_value=[]), \
                patch.object(vbili, "season_episodes", return_value=eps):
            # The dict returned by official collection is keyed by (season, ep),
            # so the two split parts contribute one candidate for each episode.
            got, _errors = vbili.collect_for_work(work, cookies="")
        self.assertEqual(sorted(ep for _sn, ep in got), list(range(1, 12)))

    def test_multipart_aggregate_upload_expands_each_episode_and_filters_notes(self):
        work = {"title": "世界最强的魔女，就此开始", "seasons": [{"season": 1,
                "episodes": [{"ep": i} for i in range(1, 13)]}]}
        upload = {"bvid": "BVmulti", "title": "世界最强的魔女，就此开始 全12话",
                  "duration": 1400, "author": "UP", "play": 10}
        pages = [{"page": i, "cid": 100 + i, "duration": 1400,
                  "part": f"第{i}话"} for i in range(1, 13)]
        pages.append({"page": 13, "cid": 113, "duration": 15, "part": "周更说明，谢谢观看"})
        with patch.object(vbili, "_query_aliases", return_value=[work["title"]]), \
                patch.object(vbili, "_season_candidates", return_value=[]), \
                patch.object(vbili, "search_videos", return_value=[upload]), \
                patch.object(vbili, "_ugc_pages", return_value=pages), \
                patch.object(vbili, "_title_base_matches", return_value=True):
            got, _errors = vbili.collect_for_work(work, cookies="")
        self.assertEqual(sorted(ep for _sn, ep in got), list(range(1, 13)))

    def test_single_page_aggregate_upload_and_ost_titles_are_rejected(self):
        work = {"title": "测试作品", "seasons": [{"season": 1,
                "episodes": [{"ep": i} for i in range(1, 3)]}]}
        aggregate = {"bvid": "BVone", "title": "测试作品 全12话", "duration": 1400}
        ost = {"bvid": "BVost", "title": "测试作品 OST 原声集", "duration": 1400}
        with patch.object(vbili, "_query_aliases", return_value=["测试作品"]), \
                patch.object(vbili, "_season_candidates", return_value=[]), \
                patch.object(vbili, "search_videos", return_value=[aggregate, ost]), \
                patch.object(vbili, "_ugc_pages", return_value=[
                    {"page": 1, "cid": 101, "duration": 1400, "part": "第1话"}]), \
                patch.object(vbili, "_title_base_matches", return_value=True) as base_match:
            got, _errors = vbili.collect_for_work(work, cookies="")
        self.assertEqual(got, {})
        self.assertEqual(base_match.call_count, 1)  # OST rejected before page fetch.

    def test_find_work_episodes_returns_all_regular_episodes_without_zero_item(self):
        work = {"title": "测试番 第二季", "season_number": 2,
                "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 11)]}]}
        payload = {"code": 0, "result": {"episodes": [
            {"ep_id": 90, "cid": 190, "bvid": "BV0", "title": "0",
             "long_title": "合集说明", "section_type": 0},
            *[{"ep_id": 100 + i, "cid": 200 + i, "bvid": f"BV{i}",
               "title": "正片", "long_title": f"第{i}话", "duration": 1400000,
               "pub_time": 1790000000, "section_type": 0} for i in range(1, 11)],
        ]}}
        with patch.object(vbili, "search_bangumi",
                          return_value=[{"season_id": 777, "title": "测试番 第二季"}]), \
                patch.object(vbili, "_get_json", return_value=payload):
            eps, season = vbili.find_work_episodes("", work, log=lambda *_: None)
        self.assertEqual(season["season_id"], 777)
        self.assertEqual(sorted(eps), list(range(1, 11)))

    def test_validate_episodes_ignores_zero_and_rejects_zero_only(self):
        expected = {i: "2020-01-01" for i in range(1, 11)}
        dated = [{"ep": i, "pub_time": 1800000000} for i in range(1, 11)]
        with_zero = [{"ep": 0, "pub_time": 1800000000}, *dated]
        self.assertIsNotNone(vbili._validate_bili_episodes(with_zero, expected))
        self.assertIsNone(vbili._validate_bili_episodes(with_zero[:1], expected))

    def test_part_split_work_slices_bilibili_season_episodes(self):
        work = {"title": "非人哉 第三季 第二部分", "season_number": 3,
                "season_label": "第三季",
                "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 13)]}]}

        def fake_eps(cookies, sid):
            return [{"ep": i, "ep_id": 1000 + i, "cid": 2000 + i, "bvid": f"BV{i}",
                     "title": str(i), "long_title": "", "duration_ms": 1400000,
                     "pub_time": 1790000000 + i} for i in range(1, 25)]

        with patch.object(vbili, "search_bangumi",
                          return_value=[{"season_id": 101854, "title": "非人哉 第三季"}]), \
                patch.object(vbili, "season_episodes", side_effect=fake_eps):
            eps, season = vbili.find_work_episodes("", work, log=lambda *_: None)
        self.assertEqual(season["season_id"], 101854)
        self.assertEqual(list(eps), list(range(1, 13)))
        self.assertEqual(eps[1]["source_ep"], 13)
        self.assertEqual(eps[1]["ep_id"], 1013)

    def test_spinoff_only_result_is_rejected(self):
        work = {"title": "全职法师", "season_number": 7, "season_label": "第七季",
                "seasons": [{"season": 7, "episodes": [{"ep": i} for i in range(1, 13)]}]}
        with patch.object(vbili, "search_bangumi",
                          return_value=[{"season_id": 5864, "title": "全职法师Q版小剧场"}]), \
                patch.object(vbili, "season_episodes",
                             side_effect=AssertionError("spinoff must not be fetched")), \
                patch.object(vbili, "search_videos", return_value=[]):
            eps, season = vbili.find_work_episodes("cookies", work, log=lambda *_: None)
        self.assertEqual(eps, {})
        self.assertIsNone(season)

    def test_seasonless_title_requires_matching_dates(self):
        work = {
            "title": "一人之下", "season_number": 6, "season_label": "第六季",
            "seasons": [{"season": 6, "episodes": [
                {"ep": i, "aired": (dt.date(2026, 1, 2) + dt.timedelta(days=7 * (i - 1))).isoformat()}
                for i in range(1, 27)]}],
        }

        def old_eps(cookies, sid):
            base = dt.datetime(2016, 7, 8, tzinfo=dt.timezone.utc)
            return [{"ep": i, "ep_id": i, "cid": i, "bvid": f"OLD{i}",
                     "title": str(i), "long_title": "", "duration_ms": 1400000,
                     "pub_time": int((base + dt.timedelta(days=7 * (i - 1))).timestamp())}
                    for i in range(1, 27)]

        def new_eps(cookies, sid):
            base = dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc)
            return [{"ep": i, "ep_id": i, "cid": i, "bvid": f"NEW{i}",
                     "title": str(i), "long_title": "", "duration_ms": 1400000,
                     "pub_time": int((base + dt.timedelta(days=7 * (i - 1))).timestamp())}
                    for i in range(1, 27)]

        rows = [{"season_id": 5050, "title": "一人之下"},
                {"season_id": 6060, "title": "一人之下"}]
        with patch.object(vbili, "search_bangumi", return_value=rows), \
                patch.object(vbili, "season_episodes",
                             side_effect=lambda c, sid: old_eps(c, sid) if sid == 5050 else new_eps(c, sid)):
            eps, season = vbili.find_work_episodes("cookies", work, log=lambda *_: None)
        self.assertEqual(season["season_id"], 6060)
        self.assertEqual(len(eps), 26)

    def test_validate_episodes_allows_late_publish_and_rejects_early(self):
        expected = {
            i: (dt.date(2022, 4, 1) + dt.timedelta(days=7 * (i - 1))).isoformat()
            for i in range(1, 4)
        }

        def eps_at(start):
            base = dt.datetime.combine(start, dt.time(12), tzinfo=dt.timezone.utc)
            return [{"ep": i, "pub_time": int((base + dt.timedelta(days=7 * (i - 1))).timestamp())}
                    for i in range(1, 4)]

        # 2~3 years late is still a valid Bilibili source (e.g. 4K remaster).
        self.assertIsNotNone(vbili._validate_bili_episodes(
            eps_at(dt.date(2024, 12, 1)), expected))
        self.assertIsNotNone(vbili._validate_bili_episodes(
            eps_at(dt.date(2025, 10, 1)), expected))
        # Small timezone/early-leak tolerance is accepted, older season is not.
        self.assertIsNotNone(vbili._validate_bili_episodes(
            eps_at(dt.date(2022, 3, 27)), expected))
        self.assertIsNone(vbili._validate_bili_episodes(
            eps_at(dt.date(2021, 12, 1)), expected))

    def test_validate_episodes_count_difference_limit_unchanged(self):
        expected = {
            i: (dt.date(2022, 4, 1) + dt.timedelta(days=7 * (i - 1))).isoformat()
            for i in range(1, 11)
        }
        base = dt.datetime(2025, 1, 1, 12, tzinfo=dt.timezone.utc)
        same_count = [{"ep": i, "pub_time": int(base.timestamp())} for i in range(1, 11)]
        too_many = [{"ep": i, "pub_time": int(base.timestamp())} for i in range(1, 14)]
        self.assertIsNotNone(vbili._validate_bili_episodes(same_count, expected))
        self.assertIsNone(vbili._validate_bili_episodes(too_many, expected))

    def test_find_work_episodes_keeps_late_published_official_season(self):
        work = {
            "title": "测试旧番 第二季", "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 2, "episodes": [
                {"ep": 1, "aired": "2022-04-01"},
                {"ep": 2, "aired": "2022-04-08"},
            ]}],
        }
        base = dt.datetime(2024, 10, 1, 12, tzinfo=dt.timezone.utc)

        def fake_eps(cookies, sid):
            return [{"ep": i, "ep_id": 700 + i, "cid": 800 + i, "bvid": f"BV{i}",
                     "title": str(i), "long_title": "", "duration_ms": 1400000,
                     "pub_time": int((base + dt.timedelta(days=7 * (i - 1))).timestamp())}
                    for i in (1, 2)]

        with patch.object(vbili, "search_bangumi",
                          return_value=[{"season_id": 777, "title": "测试旧番 第二季"}]), \
                patch.object(vbili, "season_episodes", side_effect=fake_eps):
            eps, season = vbili.find_work_episodes("cookies", work, log=lambda *_: None)
        self.assertEqual(season["season_id"], 777)
        self.assertEqual(len(eps), 2)

    def test_collect_for_work_keeps_late_official_and_up_remaster_candidates(self):
        work = {
            "title": "测试旧番 第二季", "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 2, "episodes": [
                {"ep": 1, "aired": "2022-04-01"},
                {"ep": 2, "aired": "2022-04-08"},
            ]}],
        }
        base = dt.datetime(2024, 10, 1, 12, tzinfo=dt.timezone.utc)

        def fake_eps(cookies, sid):
            return [{"ep": i, "ep_id": 700 + i, "cid": 800 + i, "bvid": f"BV{i}",
                     "title": str(i), "long_title": "", "duration_ms": 1400000,
                     "pub_time": int((base + dt.timedelta(days=7 * (i - 1))).timestamp())}
                    for i in (1, 2)]

        def fake_videos(cookies, keyword, page=1):
            if page != 1:
                return []
            return [{"bvid": "BVup", "title": "测试旧番 第二季 4K修复 第2话",
                     "duration": 1400, "author": "UP", "play": 100},
                    {"bvid": "BVtalk", "title": "测试旧番 第二季 第2话 配音后谈",
                     "duration": 1400, "author": "UP", "play": 999}]

        with patch.object(vbili, "search_bangumi",
                          return_value=[{"season_id": 777, "title": "测试旧番 第二季"}]), \
                patch.object(vbili, "season_episodes", side_effect=fake_eps), \
                patch.object(vbili, "search_videos", side_effect=fake_videos), \
                patch.object(vbili, "_ugc_pages", return_value=[
                    {"page": 1, "cid": 900, "part": "", "duration": 1400}]):
            found, errors = vbili.collect_for_work(
                work, wanted={(2, 1), (2, 2)}, cookies="", quality_fn=lambda t: (0, {}))
        self.assertEqual(errors, [])
        self.assertEqual(set(found), {(2, 1), (2, 2)})
        ep1 = found[(2, 1)]
        self.assertTrue(any(c["bili_ep"].get("season_id") == 777 for c in ep1))
        titles2 = [c["release_title"] for c in found[(2, 2)]]
        self.assertIn("测试旧番 第二季 4K修复 第2话", titles2)
        self.assertNotIn("测试旧番 第二季 第2话 配音后谈", titles2)
        self.assertTrue(any(c.get("remaster") for c in found[(2, 2)]))

    def test_ugc_multipage_expands_pages_and_find_uses_them_without_pgc(self):
        work = {
            "title": "测试动画 第二季", "season_number": 2,
            "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 11)]}],
        }
        pages = [{"page": i, "cid": 1000 + i, "part": f"P{i}", "duration": 150}
                 for i in range(1, 11)]
        video = {"bvid": "BV1WF4m1T7jd", "title": "测试动画 第二季 第1集 4K",
                 "duration": 1500, "author": "UP", "play": 99}

        def fake_videos(cookies, keyword, page=1):
            return [video] if page == 1 else []

        with patch.object(vbili, "search_bangumi", return_value=[]), \
                patch.object(vbili, "search_videos", side_effect=fake_videos), \
                patch.object(vbili, "_ugc_pages", return_value=pages):
            found, errors = vbili.collect_for_work(work)
            eps, season = vbili.find_work_episodes("", work)
        self.assertEqual(errors, [])
        self.assertEqual(set(found), {(2, i) for i in range(1, 11)})
        self.assertEqual(set(eps), set(range(1, 11)))
        self.assertTrue(season["ugc"])
        for i in range(1, 11):
            candidate = next(c for c in found[(2, i)] if c["bili_ep"]["bvid"] == video["bvid"])
            self.assertEqual(candidate["bili_ep"]["page"], i)
            self.assertEqual(candidate["bili_ep"]["cid"], 1000 + i)

    def test_ugc_zero_episode_and_nonpositive_part_are_filtered(self):
        work = {"title": "测试动画", "seasons": [{"season": 1,
                "episodes": [{"ep": i} for i in range(1, 4)]}]}
        pages = [{"page": i, "cid": 2000 + i, "part": title, "duration": 150}
                 for i, title in enumerate(("第0集 说明", "第1集", "第2集"), 1)]
        video = {"bvid": "BVzero", "title": "测试动画 第0集 合集说明",
                 "duration": 450, "author": "UP", "play": 9}
        with patch.object(vbili, "search_bangumi", return_value=[]), \
                patch.object(vbili, "search_videos", return_value=[video]), \
                patch.object(vbili, "_ugc_pages", return_value=pages):
            found, _ = vbili.collect_for_work(work)
        self.assertEqual(found, {})

    def test_playurl_resolves_requested_ugc_page_cid(self):
        pages = [{"page": 1, "cid": 101, "part": "P1", "duration": 120},
                 {"page": 2, "cid": 202, "part": "P2", "duration": 130}]
        calls = []

        def fake_json(url, cookies=None):
            calls.append(url)
            return {"code": 0, "data": {}}

        with patch.object(vbili, "_ugc_pages", return_value=pages), \
                patch.object(vbili, "_get_json", side_effect=fake_json):
            with self.assertRaisesRegex(RuntimeError, "未返回可播放流"):
                vbili.playurl("", bvid="BVtest", page=2)
        self.assertIn("cid=202", calls[0])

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

    def test_movie_work_accepts_movie_ugc_and_rejects_clips_or_other_works(self):
        # 卡片 c_5w0ci1：电影单集 UGC 旧逻辑无集号/剧场版词/片名小差异全被拒。
        work = {
            "title": "青春猪头少年不会梦到亲爱好朋友",
            "library": "电影",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
        }
        pages = [{"page": 1, "cid": 123, "part": "", "duration": 5777}]

        def fake_videos(*args, **kwargs):
            page = kwargs.get("page", 1)
            if page != 1:
                return []
            return [
                {"bvid": "BVvariant", "author": "UP", "play": 100, "duration": 5777,
                 "title": "《青春猪头少年不会梦到亲爱的朋友》终章，我们的青春终将完结"},
            ]

        with patch.object(vbili, "search_bangumi", return_value=[]), \
                patch.object(vbili, "search_videos", side_effect=fake_videos), \
                patch.object(vbili, "_ugc_pages", return_value=pages):
            got, errors = vbili.collect_for_work(work, cookies="")
        self.assertEqual(errors, [])
        self.assertEqual(list(got), [(1, 1)])
        self.assertEqual([c["bili_ep"]["bvid"] for c in got[(1, 1)]], ["BVvariant"])

        videos = [
            {"bvid": "BVtheatrical", "author": "UP", "play": 100, "duration": 6000,
             "title": "青春猪头少年不会梦到亲爱好朋友 剧场版 1080P"},
            {"bvid": "BVlive", "author": "UP", "play": 9, "duration": 3026,
             "title": "【AI中字】《青春猪头少年不会梦到亲爱好朋友》～樱岛麻衣生日纪念语音直播～"},
            {"bvid": "BVclip", "author": "UP", "play": 9, "duration": 4511,
             "title": "青春猪头少年不会梦到亲爱好朋友后60分钟#春猪"},
            {"bvid": "BVother", "author": "UP", "play": 9, "duration": 1400,
             "title": "【青春猪头少年不会梦到圣诞服女郎】全13集"},
            {"bvid": "BVmulti", "author": "UP", "play": 9999, "duration": 6000,
             "title": "青春猪头少年不会梦到亲爱好朋友 1080P"},
            {"bvid": "BVwrongpart", "author": "UP", "play": 9998, "duration": 2760,
             "title": "青春猪头少年不会梦到亲爱好朋友 1080P"},
            {"bvid": "BVtrailerpart", "author": "UP", "play": 9997, "duration": 6000,
             "title": "青春猪头少年不会梦到亲爱好朋友 1080P"},
        ]

        def fake_mixed(*args, **kwargs):
            return videos if kwargs.get("page", 1) == 1 else []

        def pages_for(cookies, bvid, **kwargs):
            # Must match _ugc_pages(cookies, bvid): real bvid is the 2nd arg.
            if bvid == "BVmulti":
                return [{"page": 1, "cid": 1, "part": "上", "duration": 3000},
                        {"page": 2, "cid": 2, "part": "下", "duration": 3000}]
            if bvid == "BVwrongpart":
                return [{"page": 1, "cid": 3, "part": "圣诞服女郎_x264", "duration": 2760}]
            if bvid == "BVtrailerpart":
                return [{"page": 1, "cid": 4, "part": "预告片", "duration": 6000}]
            return pages

        with patch.object(vbili, "search_bangumi", return_value=[]), \
                patch.object(vbili, "search_videos", side_effect=fake_mixed), \
                patch.object(vbili, "_ugc_pages", side_effect=pages_for):
            got2, errors2 = vbili.collect_for_work(work, cookies="")
        self.assertEqual(errors2, [])
        bvs = [c["bili_ep"]["bvid"] for c in got2.get((1, 1), [])]
        self.assertIn("BVtheatrical", bvs)
        for rejected in ("BVlive", "BVclip", "BVother", "BVmulti",
                         "BVwrongpart", "BVtrailerpart"):
            self.assertNotIn(rejected, bvs)
        release = {"bvid": "BVrelease", "author": "UP", "play": 10, "duration": 6000,
                   "title": "青春猪头少年不会梦到亲爱好朋友 2026年上映 1080P"}
        with patch.object(vbili, "search_bangumi", return_value=[]), \
                patch.object(vbili, "search_videos",
                             side_effect=lambda *a, **k: [release] if k.get("page", 1) == 1 else []), \
                patch.object(vbili, "_ugc_pages", return_value=pages):
            got4, _errors4 = vbili.collect_for_work(work, cookies="")
        self.assertEqual([c["bili_ep"]["bvid"] for c in got4.get((1, 1), [])],
                         ["BVrelease"])

        tv = {"title": "青春猪头少年不会梦到亲爱好朋友", "library": "动漫",
              "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
        with patch.object(vbili, "search_bangumi", return_value=[]), \
                patch.object(vbili, "search_videos",
                             side_effect=lambda *a, **k: videos[:1] if k.get("page", 1) == 1 else []), \
                patch.object(vbili, "_ugc_pages", return_value=pages):
            got3, _errors3 = vbili.collect_for_work(tv, cookies="")
        self.assertEqual(got3, {})


if __name__ == "__main__":
    unittest.main()
