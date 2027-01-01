"""分集季过滤、绝对集号归一化、追番基线与按季身份 helper（单季拆分路径）。"""
import datetime
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import engine
import library


def split_work(eps=3, season_number=2, dates=None):
    episodes = []
    for i in range(1, eps + 1):
        e = {"ep": i}
        if dates is not None:
            e["aired"] = dates[i - 1] if i - 1 < len(dates) else ""
        episodes.append(e)
    return {
        "id": "w2",
        "title": "无职转生 第二季",
        "path": "动漫/2023年-夏季番/无职转生 第二季 (2023)",
        "library": "动漫",
        "series_id": "tmdb:94664",
        "series_title": "无职转生",
        "season_number": season_number,
        "season_label": "第二季",
        "seasons": [{"season": 1, "episodes": episodes}],
    }


def multi_work(s1_eps=2, s2_eps=3, s1_dates=None, s2_dates=None):
    def mk(n, dates):
        out = []
        for i in range(1, n + 1):
            e = {"ep": i}
            if dates is not None:
                e["aired"] = dates[i - 1] if i - 1 < len(dates) else ""
            out.append(e)
        return out
    return {
        "id": "wm",
        "title": "冰之城墙",
        "path": "动漫/2024年-冬季番/冰之城墙 (2024)",
        "library": "动漫",
        "seasons": [
            {"season": 1, "episodes": mk(s1_eps, s1_dates)},
            {"season": 2, "episodes": mk(s2_eps, s2_dates)},
        ],
    }


def item(ep, group="GroupA", pub="", score=800, title=None):
    t = title or f"[{group}] 作品 - {int(ep):02d} 1080p"
    return {"title": t, "ep": ep, "pub": pub, "quality": {"group": group}, "score": score}


class SeasonExpectedEpsTests(unittest.TestCase):
    def test_filters_by_season_and_accepts_real_season_for_split_work(self):
        work = multi_work()
        self.assertEqual(engine._season_expected_eps(work, 1), {1, 2})
        self.assertEqual(engine._season_expected_eps(work, 2), {1, 2, 3})
        split = split_work(3)
        self.assertEqual(engine._season_expected_eps(split, 1), {1, 2, 3})
        # 真实季号 2 映射到结构季号 1，不会返回空集
        self.assertEqual(engine._season_expected_eps(split, 2), {1, 2, 3})

    def test_ongoing_excludes_future_and_undated_when_any_future(self):
        today = datetime.date.today()
        work = split_work(4, dates=[
            (today - datetime.timedelta(days=1)).isoformat(),
            today.isoformat(),
            (today + datetime.timedelta(days=1)).isoformat(),
            "",
        ])
        self.assertEqual(engine._season_expected_eps(work, 1), {1, 2})
        all_past = split_work(4, dates=[
            (today - datetime.timedelta(days=3)).isoformat(),
            (today - datetime.timedelta(days=2)).isoformat(),
            (today - datetime.timedelta(days=1)).isoformat(),
            "",
        ])
        self.assertEqual(engine._season_expected_eps(all_past, 1), {1, 2, 3, 4})

    def test_no_dates_returns_all_episodes(self):
        work = split_work(4)
        self.assertEqual(engine._season_expected_eps(work, 1), {1, 2, 3, 4})
        self.assertEqual(engine._season_expected_eps({}, 1), set())

    def test_invalid_episode_rows_are_ignored(self):
        work = {"seasons": [{"season": 1, "episodes": [
            {"ep": 1}, {"ep": 0}, {"ep": "bad"}, "not-a-dict", {"ep": 2}]}]}
        self.assertEqual(engine._season_expected_eps(work, 1), {1, 2})


class SidecarFilterTests(unittest.TestCase):
    def test_filters_by_season_and_parses_fields(self):
        side = [
            {"season": 1, "episode": 1, "release_title": "[GroupA] 作品 - 01 1080p",
             "magnet": "magnet:?xt=urn:btih:" + "a" * 40, "published": "2026-12-01T00:00:00",
             "quality": {"group": "GroupA"}, "score": 900, "size": 123, "source": "mikan"},
            {"season": 2, "episode": 1, "release_title": "[GroupB] 作品 - 01 1080p"},
            {"title": "[GroupA] 作品 - 第3话 720p", "episode": None},
            {"release_title": "[GroupA] 作品 第4话", "episode": None},
            {"season": 1, "release_title": "无集号标题"},
        ]
        items = engine._items_from_sidecars(side, season_filter=1)
        self.assertEqual([x["ep"] for x in items], [1, 3, 4])
        first = items[0]
        self.assertEqual(first["title"], "[GroupA] 作品 - 01 1080p")
        self.assertEqual(first["magnet"], "magnet:?xt=urn:btih:" + "a" * 40)
        self.assertEqual(first["pub"], "2026-12-01T00:00:00")
        self.assertEqual(first["size"], 123)
        self.assertEqual(first["quality"], {"group": "GroupA"})
        self.assertEqual(items[1]["ep"], 3)
        self.assertEqual(items[2]["ep"], 4)

    def test_missing_season_passes_filter_and_unknown_season_skips_episode(self):
        side = [
            {"episode": 2, "release_title": "[GroupA] 作品 - 02"},
            {"season": "bad", "episode": 3, "release_title": "[GroupA] 作品 - 03"},
            {"season": 1, "episode": None, "release_title": "无集号"},
        ]
        items = engine._items_from_sidecars(side, season_filter=1)
        self.assertEqual([(x["ep"], x["season"]) for x in items], [(2, None), (3, "bad")])

    def test_sidecar_keeps_bilibili_direct_fields(self):
        bili_ep = {"ep": 2, "ep_id": 0, "cid": 0, "bvid": "BV1test",
                   "title": "作品 第二话", "long_title": "", "duration_ms": 1400000}
        side = [{
            "season": 1, "episode": 2, "source": "bilibili",
            "release_title": "作品 第二话", "magnet": "", "torrent_url": "",
            "infohash": "", "score": 20000, "direct": True, "remaster": True,
            "page_url": "https://www.bilibili.com/video/BV1test", "bili_ep": bili_ep,
            "quality": {"platform": "bilibili", "resolution": "2160p"},
        }]
        items = engine._items_from_sidecars(side, season_filter=1)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertTrue(it["direct"])
        self.assertTrue(it["remaster"])
        self.assertEqual(it["bili_ep"], bili_ep)
        self.assertEqual(it["page_url"], "https://www.bilibili.com/video/BV1test")
        self.assertEqual(it["source"], "bilibili")


class NormalizeSeasonItemsTests(unittest.TestCase):
    def test_s2_absolute_episodes_become_relative(self):
        work = multi_work(12, 12)
        raw = [item(ep) for ep in (1, 12, 13, 14, 24, 25)]
        out = engine._normalize_season_items(raw, work, 2)
        self.assertEqual([x["ep"] for x in out], [1, 12, 1, 2, 12])
        # 原条目不被修改
        self.assertEqual([x["ep"] for x in raw], [1, 12, 13, 14, 24, 25])
        # 超出一季范围的绝对集号被丢弃
        self.assertEqual([x["ep"] for x in out if x["ep"] == 12], [12, 12])

    def test_split_single_season_maps_real_season_and_drops_overflow(self):
        work = split_work(3)
        raw = [item(1), item(2), item(3), item(4), item(99)]
        out1 = engine._normalize_season_items(raw, work, 1)
        out2 = engine._normalize_season_items(raw, work, 2)
        self.assertEqual([x["ep"] for x in out1], [1, 2, 3])
        self.assertEqual([x["ep"] for x in out2], [1, 2, 3])

    def test_no_episode_metadata_keeps_items_unchanged(self):
        work = {"seasons": [{"season": 1, "episodes": []}]}
        raw = [item(5), item(6)]
        out = engine._normalize_season_items(raw, work, 1)
        self.assertEqual([x["ep"] for x in out], [5, 6])
        self.assertEqual([x["ep"] for x in engine._normalize_season_items(
            [{"title": "无集号"}], work, 1)], [])

    def test_movie_single_episode_normalizes_item_without_episode_number(self):
        # 卡片 c_5w0ci1：电影单集标题不带集号（或带年份）时应归一到第 1 集。
        work = {
            "title": "青春猪头少年不会梦到亲爱好朋友",
            "library": "电影",
            "path": "电影/青春猪头少年不会梦到亲爱好朋友 (2026)",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
        }
        raw = [
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 2026 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱的朋友 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到圣诞服女郎 - 02 [1080p]", "ep": 2},
            {"title": "[组] 青春猪头少年不会梦到怀梦美少女 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 - 02 [1080p]", "ep": 2},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) [PV]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 生日纪念语音"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) [ＰＶ]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) 合集 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) 全集 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) Fin [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 (2026) 全1集 特典 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 直播 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 访谈 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 特别篇 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 混剪 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 切片 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 速看 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 舞台见面会 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第2季 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第二季 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第 1 季 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第 12 季 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第 10 季 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第 12 期 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 第十一季 [1080p]"},
            {"title": "[组] 青春猪头少年不会梦到亲爱好朋友 剧场版2 [1080p]"},
        ]
        out = engine._normalize_season_items(raw, work, 1)
        self.assertEqual([(x["ep"], x["season"]) for x in out],
                         [(1, 1), (1, 1), (1, 1)])
        self.assertNotIn("ep", raw[0])
        # Directly guard the Chinese-numeral / whitespace season branch.
        for marker in ("第二季", "第十一季", "第 1 季", "第 12 季",
                       "第 10 季", "第 12 期"):
            self.assertFalse(library.movie_release_matches(
                work, "[组] 青春猪头少年不会梦到亲爱好朋友 " + marker + " [1080p]"),
                marker)
        # Bounded English tokens must not reject English film titles containing "ost".
        for name, year, title in (
                ("Lost in Translation", "2003", "[Group] Lost in Translation (2003) [1080p]"),
                ("Ghost in the Shell", "1995", "[Group] Ghost in the Shell (1995) [1080p]")):
            english = {"title": name, "library": "电影",
                       "path": f"电影/{name} ({year})",
                       "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
            self.assertTrue(library.movie_release_matches(english, title), title)
            self.assertIsNone(library._MOVIE_NON_FEATURE_RE.search(
                library._movie_feature_title(title)), title)
            self.assertFalse(library.movie_release_matches(english, title + " [OST]"))
            self.assertIsNotNone(library._MOVIE_NON_FEATURE_RE.search(
                library._movie_feature_title(title + " [ＯＳＴ]")))


class FollowBaselineTests(unittest.TestCase):
    def setUp(self):
        self.now = time.mktime((2026, 12, 26, 12, 0, 0, 0, 0, -1))

    def test_short_series_returns_zero(self):
        work = split_work(12, dates=["2026-12-01"] * 12)
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now), 0)
        self.assertEqual(engine.follow_baseline_seasons(work, now=self.now), {1: 0})
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now, threshold=10), 12)
        self.assertEqual(engine.follow_baseline_ep(None, now=self.now), 0)

    def test_ongoing_long_series_uses_max_aired_before_today(self):
        dates = ["2026-12-01"] * 30 + ["2026-12-29", "", "2027-01-05"]
        work = split_work(33, dates=dates)
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now), 30)
        self.assertEqual(engine.follow_baseline_seasons(work, now=self.now), {1: 30})

    def test_ongoing_with_undated_episodes_returns_last_aired(self):
        dates = ["2026-12-01"] * 31 + ["", "2027-01-01"]
        work = split_work(33, dates=dates)
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now), 31)

    def test_long_series_without_dates_uses_last_known_episode(self):
        work = split_work(35)
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now), 35)
        self.assertEqual(engine.follow_baseline_seasons(work, now=self.now), {1: 35})

    def test_all_future_dates_baseline_is_zero(self):
        work = split_work(31, dates=["2027-01-01"] * 31)
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now), 0)
        self.assertEqual(engine.follow_baseline_seasons(work, now=self.now), {1: 0})

    def test_multi_season_baselines_are_per_season(self):
        work = multi_work(
            20, 15,
            s1_dates=["2025-01-01"] * 20,
            s2_dates=["2026-12-01"] * 5 + ["2026-12-29"] * 10,
        )
        self.assertEqual(engine.follow_baseline_seasons(work, now=self.now), {1: 20, 2: 5})
        short = multi_work(10, 10, s1_dates=["2025-01-01"] * 10, s2_dates=["2025-01-01"] * 10)
        self.assertEqual(engine.follow_baseline_seasons(short, now=self.now), {1: 0, 2: 0})
        self.assertEqual(engine.follow_baseline_seasons(work, now=self.now, threshold=10), {1: 20, 2: 5})

    def test_threshold_and_airdate_aliases(self):
        eps = [{"ep": i, "airdate": "2026-12-01"} for i in range(1, 31)]
        work = {"seasons": [{"season": 1, "episodes": eps}]}
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now), 30)
        self.assertEqual(engine.follow_baseline_ep(work, now=self.now, threshold=0), 30)

    def test_follow_base_ep_prefers_season_baselines_and_real_season_keys(self):
        split = split_work(3)
        self.assertEqual(engine._follow_base_ep({}, split, 1, {1: 0}), 0)
        self.assertEqual(engine._follow_base_ep({"baseline_ep": 12}, split, 1, {1: 0}), 12)
        # 迁移后的追番记录按真实季号 2 存 season_baselines
        self.assertEqual(engine._follow_base_ep({"season_baselines": {"2": 20}}, split, 1, {1: 0}), 20)
        # 结构季号 key 优先于真实季号 key
        self.assertEqual(engine._follow_base_ep(
            {"season_baselines": {"1": 0, "2": 20}}, split, 1, {1: 5}), 0)
        self.assertEqual(engine._follow_base_ep(
            {"season_baselines": {"1": "", "2": 20}}, split, 1, {1: 5}), 20)
        self.assertEqual(engine._follow_base_ep({"season_baselines": {"2": "bad"}}, split, 1, {1: 5}), 5)
        self.assertEqual(engine._follow_base_ep({"season_baselines": {"2": "bad"}}, split, 1, None), 0)
        # 多季作品：单季 baseline_ep 不生效，按季 season_baselines / 自动基线
        multi = multi_work()
        self.assertEqual(engine._follow_base_ep({"baseline_ep": 99}, multi, 2, {1: 0, 2: 7}), 7)
        self.assertEqual(engine._follow_base_ep({"season_baselines": {"2": 3}}, multi, 2, {2: 7}), 3)


class ChooseSeriesSourceTests(unittest.TestCase):
    def test_prefers_complete_group_over_incomplete_preferred(self):
        items = [item(1, "G1"), item(2, "G1"), item(1, "G2")]
        group, info = engine.choose_series_source(items, "G2", expected_eps=[1, 2])
        self.assertEqual(group, "G1")
        self.assertEqual(info["coverage"], 2)
        self.assertEqual(info["total"], 2)
        self.assertTrue(info["full"])

    def test_preferred_full_group_beats_other_full_group(self):
        items = [item(1, "G1", score=900), item(2, "G1", score=900),
                 item(1, "G2", score=500), item(2, "G2", score=500)]
        group, info = engine.choose_series_source(items, "G2", expected_eps=[1, 2])
        self.assertEqual(group, "G2")
        self.assertTrue(info["full"])

    def test_missing_expected_episode_means_not_full(self):
        items = [item(1, "G1"), item(2, "G1"), item(3, "G1"),
                 item(1, "G2", score=900), item(2, "G2", score=900), item(3, "G2", score=900)]
        group, info = engine.choose_series_source(items, "G1", expected_eps=[1, 2, 3, 4])
        self.assertEqual(group, "G2")
        self.assertEqual(info["total"], 4)
        self.assertEqual(info["coverage"], 3)
        self.assertFalse(info["full"])

    def test_empty_items_returns_empty(self):
        group, info = engine.choose_series_source([], "", expected_eps=[1])
        self.assertEqual(group, "")
        self.assertEqual(info["groups"], 0)


class FollowSeasonHelperTests(unittest.TestCase):
    def test_resolve_season_maps_real_to_structural_for_split_work(self):
        work = split_work()
        self.assertEqual(library.structural_season_numbers(work), [1])
        self.assertEqual(library.resolve_season_number(work, 2), 1)
        self.assertEqual(library.resolve_season_number(work, 1), 1)
        self.assertEqual(library.resolve_season_number(work, None), 1)
        self.assertEqual(library.resolve_season_number(multi_work(), 2), 2)
        self.assertEqual(library.resolve_season_number({}, 2), 2)
        self.assertEqual(library.resolve_season_number(None, None), 1)

    def test_follow_season_keys_and_value_compat(self):
        work = split_work()
        self.assertEqual(library.follow_season_key(work, 1), "2")
        self.assertEqual(library.follow_season_keys(work, 1), ["1", "2"])
        self.assertEqual(library.follow_season_keys(work, 2), ["1", "2"])
        self.assertEqual(library.follow_season_value({"2": "GroupB"}, work, 1), "GroupB")
        self.assertEqual(library.follow_season_value({"1": "New", "2": "Old"}, work, 1), "New")
        self.assertEqual(library.follow_season_value({"1": "", "2": "Old"}, work, 1), "Old")
        self.assertEqual(library.follow_season_value({"1": 0}, work, 1), 0)
        self.assertIsNone(library.follow_season_value({}, work, 1))

        multi = multi_work()
        self.assertEqual(library.follow_season_key(multi, 2), "2")
        self.assertEqual(library.follow_season_keys(multi, 2), ["2"])
        self.assertEqual(library.follow_season_value({"2": 20}, multi, 2), 20)
        plain = {"seasons": [{"season": 1, "episodes": []}]}
        self.assertEqual(library.follow_season_key(plain, 1), "1")
        self.assertEqual(library.follow_season_keys(plain, 1), ["1"])

    def test_follow_helpers_without_work(self):
        self.assertEqual(library.follow_season_keys(None, 2), ["2"])
        self.assertEqual(library.follow_season_value({"2": 20}, None, 2), 20)
        self.assertIsNone(library.follow_season_value(None, None, 2))

    def test_single_season_work_with_retained_season_seven(self):
        # builtin_meta 真实单季 fixture：全职法师 (2026) 结构季号保留为 7
        work = {
            "id": "2471d88021fb", "title": "全职法师",
            "path": "动漫/2026年-春季番/全职法师 (2026)",
            "series_id": "tmdb:70311", "season_number": 7, "season_label": "第七季",
            "seasons": [{"season": 7, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        self.assertEqual(library.structural_season_numbers(work), [7])
        self.assertEqual(library.resolve_season_number(work, 7), 7)
        self.assertEqual(library.resolve_season_number(work, 2), 7)
        self.assertEqual(library.follow_season_key(work, 7), "7")
        self.assertEqual(library.follow_season_keys(work, 7), ["7"])
        self.assertEqual(library.follow_season_value({"7": "G"}, work, 7), "G")
        self.assertEqual(engine._season_expected_eps(work, 7), {1, 2})
        self.assertEqual(engine._normalize_season_items([item(1), item(3)], work, 7)[0]["ep"], 1)
        self.assertEqual(len(engine._normalize_season_items([item(1), item(3)], work, 7)), 1)
        self.assertEqual(engine.follow_baseline_seasons(work, threshold=30), {7: 0})
        self.assertEqual(engine._follow_base_ep({"season_baselines": {"7": 4}}, work, 7), 4)


class BatchSourceTests(unittest.TestCase):
    def test_parse_ep_rejects_batch_but_batch_path_recognizes_it(self):
        title = "[组] Show [01-12 合集][1080p]"
        self.assertIsNone(engine.parse_ep(title))
        self.assertTrue(engine.is_batch_title(title))
        self.assertEqual(engine.parse_batch_range(title), (1, 12))
        self.assertTrue(engine.is_batch_title("[组] Show 全集 [1080p]"))
        self.assertIsNone(engine.parse_batch_range("[组] Show 全集 [1080p]"))

    def test_sidecars_expose_batch_separately_and_dedupe(self):
        side = [
            {"season": 1, "episode": 1, "release_title": "[G] Show - 01",
             "magnet": "magnet:?xt=urn:btih:" + "1" * 40},
            {"season": 1, "release_title": "[G] Show [01-12 合集]",
             "batch": True, "episode_range": [1, 12],
             "magnet": "magnet:?xt=urn:btih:" + "b" * 40},
            {"season": 1, "release_title": "[G] Show [01-12 合集]",
             "batch": True, "episode_range": [1, 12],
             "magnet": "magnet:?xt=urn:btih:" + "b" * 40},
        ]
        items = engine._items_from_sidecars(side, season_filter=1)
        self.assertEqual(len(items), 2)
        single = [x for x in items if not engine.is_batch_item(x)][0]
        batch = [x for x in items if engine.is_batch_item(x)][0]
        self.assertEqual(single["ep"], 1)
        self.assertEqual(batch["batch"], True)
        self.assertEqual(batch["episode_range"], [1, 12])
        self.assertNotIn("ep", batch)

    def test_batch_episode_range_and_null_whole_season(self):
        work = multi_work(3, 2)
        batch = {"batch": True, "episode_range": [1, 2]}
        self.assertEqual(engine.batch_episodes_for(batch, work, 1), [1, 2])
        self.assertTrue(engine.item_covers_episode(batch, 2, work, 1))
        self.assertFalse(engine.item_covers_episode(batch, 3, work, 1))
        whole = {"batch": True, "episode_range": None}
        self.assertEqual(engine.batch_episodes_for(whole, work, 2), [1, 2])
        self.assertTrue(engine.item_covers_episode(whole, 2, work, 2))
        self.assertFalse(engine.item_covers_episode(whole, 3, work, 2))
        picked = engine.pick_batch_item(
            [{"batch": True, "episode_range": [1, 3], "score": 10},
             {"batch": True, "episode_range": None, "score": 20}],
            episode=4, work=work, season=1)
        self.assertIsNone(picked)

    def test_pick_batch_item_prefers_covering_highest_score(self):
        work = multi_work(3, 2)
        low = {"batch": True, "episode_range": [1, 2], "score": 10,
               "title": "[G1] Show [01-02]"}
        high = {"batch": True, "episode_range": None, "score": 20,
                "title": "[G2] Show 全集"}
        picked = engine.pick_batch_item([low, high], episode=1, work=work, season=1)
        self.assertEqual(picked["title"], "[G2] Show 全集")
        self.assertEqual(picked["score"], 20)


if __name__ == "__main__":
    unittest.main()
