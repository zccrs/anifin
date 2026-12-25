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


if __name__ == "__main__":
    unittest.main()
