import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine


def item(title, ep, group, pub=""):
    return {"title": title, "ep": ep, "pub": pub,
            "quality": {"group": group}, "score": 800}


class FollowSourceStickinessTests(unittest.TestCase):
    def test_pub_timestamp_formats(self):
        iso = engine._pub_timestamp("2026-12-10T21:10:54.863")
        rfc = engine._pub_timestamp("Thu, 10 Dec 2026 21:10:54 +0800")
        self.assertGreater(iso, 0)
        self.assertGreater(rfc, 0)
        self.assertLess(abs(iso - rfc), 2)
        self.assertEqual(engine._pub_timestamp(""), 0.0)

    def test_match_group_name_case_and_space(self):
        items = [item("[喵萌奶茶屋&LoliHouse] 某番 - 01", 1, "喵萌奶茶屋&LoliHouse")]
        self.assertEqual(engine._match_group_name(items, "喵萌奶茶屋&LoliHouse"),
                         "喵萌奶茶屋&LoliHouse")
        self.assertEqual(engine._match_group_name(items, "missing"), "missing")

    def test_detect_lag_only_after_seven_days(self):
        now = 1_800_000_000
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 8 * 86400))
        recent = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 6 * 86400))
        items = [
            item("[慢组] 某番 - 01", 1, "慢组", old),
            item("[快组] 某番 - 01", 1, "快组", old),
            item("[慢组] 某番 - 02", 2, "慢组", old),
            item("[快组] 某番 - 03", 3, "快组", recent),
        ]
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1, 2, 3], have=[1], base_ep=0,
            threshold_days=7, now_ts=now)
        # ep1 已有；ep2 慢组有；ep3 快组仅 6 天 → 不通知
        self.assertEqual(lags, [])

        items.append(item("[快组] 某番 - 04", 4, "快组", old))
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1, 2, 3, 4], have=[1], base_ep=1,
            threshold_days=7, now_ts=now)
        self.assertEqual([x["ep"] for x in lags], [4])
        self.assertEqual(lags[0]["fastest_group"], "快组")
        self.assertGreaterEqual(lags[0]["lag_days"], 7)

    def test_detect_lag_skips_chosen_present_and_base(self):
        now = 1_800_000_000
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 10 * 86400))
        items = [
            item("[慢组] 某番 - 01", 1, "慢组", old),
            item("[快组] 某番 - 01", 1, "快组", old),
        ]
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1], have=[], base_ep=1,
            threshold_days=7, now_ts=now)
        self.assertEqual(lags, [])
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1], have=[], base_ep=0,
            threshold_days=7, now_ts=now)
        self.assertEqual(lags, [])

    def test_lag_after_s2_absolute_episode_normalization_reports_relative_ep(self):
        work = {
            "id": "wm", "title": "冰之城墙",
            "seasons": [
                {"season": 1, "episodes": [{"ep": i} for i in range(1, 13)]},
                {"season": 2, "episodes": [{"ep": i} for i in range(1, 13)]},
            ],
        }
        now = 1_800_000_000
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 9 * 86400))
        recent = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 6 * 86400))
        raw = [
            item("[慢组] 某番 - 13", 13, "慢组", old),
            item("[快组] 某番 - 14", 14, "快组", old),
            item("[快组] 某番 - 15", 15, "快组", recent),
        ]
        items = engine._normalize_season_items(raw, work, 2)
        self.assertEqual([x["ep"] for x in items], [1, 2, 3])
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=engine._season_expected_eps(work, 2),
            have=[], base_ep=0, threshold_days=7, now_ts=now)
        self.assertEqual([x["ep"] for x in lags], [2])
        self.assertEqual(lags[0]["chosen_group"], "慢组")
        self.assertEqual(lags[0]["fastest_group"], "快组")

    def test_lag_threshold_boundary_rfc_pub_and_fastest_group(self):
        now = 1_800_000_000
        exactly7 = time.strftime("%a, %d %b %Y %H:%M:%S +0000",
                                 time.gmtime(now - 7 * 86400))
        old8 = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 8 * 86400))
        old9 = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 9 * 86400))
        items = [
            item("[慢组] 某番 - 01", 1, "慢组", old8),
            item("[快组] 某番 - 02", 2, "快组", exactly7),
            item("[快组] 某番 - 03", 3, "快组", old9),
            item("[中组] 某番 - 03", 3, "中组", old8),
        ]
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1, 2, 3], have=[], base_ep=0,
            threshold_days=7, now_ts=now)
        self.assertEqual([x["ep"] for x in lags], [2, 3])
        self.assertEqual(lags[0]["fastest_group"], "快组")
        self.assertAlmostEqual(lags[0]["lag_days"], 7.0, places=1)
        self.assertEqual(lags[1]["fastest_group"], "快组")
        self.assertAlmostEqual(lags[1]["lag_days"], 9.0, places=1)

    def test_lag_ignores_unknown_pub_and_chosen_group_matching_case_space(self):
        now = 1_800_000_000
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 8 * 86400))
        items = [
            item("[慢  组] 某番 - 01", 1, "慢  组", old),
            item("[慢组] 某番 - 01", 1, "慢组", old),
            item("[快组] 某番 - 02", 2, "快组", ""),
            item("[快组] 某番 - 03", 3, "快组", "not-a-date"),
        ]
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1, 2, 3], have=[], base_ep=0,
            threshold_days=7, now_ts=now)
        # ep1 慢组（空白差异归一）已有；ep2/3 快组没有可用发布时间
        self.assertEqual(lags, [])

    def test_lag_custom_threshold_and_have_base_filters(self):
        now = 1_800_000_000
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 4 * 86400))
        items = [
            item("[慢组] 某番 - 01", 1, "慢组", old),
            item("[快组] 某番 - 02", 2, "快组", old),
            item("[快组] 某番 - 03", 3, "快组", old),
        ]
        lags = engine.detect_follow_source_lag(
            items, "慢组", expected_eps=[1, 2, 3], have=["2"], base_ep=1,
            threshold_days=3, now_ts=now)
        self.assertEqual([x["ep"] for x in lags], [3])


if __name__ == "__main__":
    unittest.main()
