import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import fix_aired_out_of_order as F  # noqa: E402


def _write_catalog(meta: Path, catalog: dict) -> None:
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8"), mtime=0))


def _read_catalog(meta: Path) -> dict:
    return json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))


def _pairs(dates):
    return [(i + 1, d) for i, d in enumerate(dates)]


class HasInversionTest(unittest.TestCase):
    def test_monotonic_no_inversion(self):
        self.assertFalse(F.has_inversion(_pairs(["2025-01-10", "2025-01-17", "2025-01-24"])))

    def test_same_day_multi_episode_ok(self):
        self.assertFalse(F.has_inversion(
            _pairs(["2022-03-14", "2022-03-14", "2022-03-21", "2022-03-21"])))

    def test_backwards_detected(self):
        self.assertTrue(F.has_inversion(
            _pairs(["2025-01-10", "2025-01-17", "2025-01-24", "2024-01-07", "2024-01-14"])))

    def test_single_episode_tail_detected(self):
        self.assertTrue(F.has_inversion(
            _pairs(["2023-10-07", "2023-10-14", "2022-01-03"])))

    def test_empty_and_invalid_ignored(self):
        self.assertFalse(F.has_inversion(_pairs(["2025-01-10", "", "bogus", "2025-01-17"])))

    def test_earlier_value_below_running_max(self):
        self.assertTrue(F.has_inversion(
            _pairs(["2022-06-10", "2022-06-17", "2022-07-13", "2022-07-20", "2022-06-24"])))


class MatchesVerbatimTest(unittest.TestCase):
    def test_identical_source_counts_as_verbatim(self):
        dates = ["2022-04-24", "2022-04-29", "2022-05-06", "2022-07-13", "2022-05-20"]
        self.assertTrue(F.matches_verbatim(dates, _pairs(dates)))

    def test_window_offset_still_verbatim(self):
        src = ["2021-01-01"] + ["2025-01-10", "2025-01-17", ""]
        self.assertTrue(F.matches_verbatim(src, _pairs(["2025-01-10", "2025-01-17"])))

    def test_different_dates_not_verbatim(self):
        self.assertFalse(F.matches_verbatim(
            ["2025-01-11", "2025-01-18"], _pairs(["2025-01-10", "2025-01-17"])))


class AlignTest(unittest.TestCase):
    def test_align_picks_year_consistent_offset(self):
        # 药屋型：整季前 12 集 2025、后 12 集错写成第一季的 2024；来源是含两段的 72 集大季
        src = (["2023-10-01", "2023-10-08", "2023-10-15",
                "2024-01-07", "2024-01-14", "2024-01-21",
                "2025-01-10", "2025-01-17", "2025-01-24",
                "2025-04-04", "2025-04-11", "2025-04-18"])
        pairs = _pairs(["2025-01-10", "2025-01-17", "2025-01-24",
                        "2024-01-07", "2024-01-14", "2024-01-21"])
        got = F.align(src, pairs, "2025", "2026-12-25")
        self.assertIsNotNone(got)
        self.assertEqual(got["offset"], 6)          # 只剩 2025 那段通过年份守卫
        self.assertEqual(got["matches"], 3)
        self.assertEqual([r[0] for r in got["replacements"]], [4, 5, 6])
        self.assertEqual([r[2] for r in got["replacements"]],
                         ["2025-04-04", "2025-04-11", "2025-04-18"])

    def test_align_single_tail_episode(self):
        src = ["2023-10-07", "2023-10-14", "2023-10-21", "2023-12-23"]
        pairs = _pairs(["2023-10-07", "2023-10-14", "2023-10-21", "2022-01-03"])
        got = F.align(src, pairs, "2023", "2026-12-25")
        self.assertEqual(got["offset"], 0)
        self.assertEqual(got["matches"], 3)
        self.assertEqual(got["replacements"], [(4, "2022-01-03", "2023-12-23")])

    def test_align_rejects_too_few_matches(self):
        src = ["2025-01-10", "2025-01-17", "2025-01-24", "2025-04-04", "2025-04-11", "2025-04-18"]
        pairs = _pairs(["2025-01-10", "2025-01-17", "2001-01-01", "2001-01-02", "2001-01-03", "2001-01-04"])
        self.assertIsNone(F.align(src, pairs, "2025", "2026-12-25"))

    def test_align_rejects_non_monotonic_source_window(self):
        # TMDB 自身一天多集导致的非单调（faithful 数据）：窗口非降序失败 → 不动
        dates = ["2022-04-24", "2022-04-29", "2022-05-06", "2022-07-13", "2022-05-20"]
        self.assertIsNone(F.align(dates, _pairs(dates), "2022", "2026-12-25"))

    def test_align_rejects_future_dates(self):
        src = ["2099-01-01", "2099-01-08", "2099-01-15"]
        pairs = _pairs(["2099-01-01", "2099-01-08", "1999-01-01"])
        self.assertIsNone(F.align(src, pairs, "2026", "2026-12-25"))

    def test_align_rejects_too_many_rewrites(self):
        src = ["2025-01-10", "2025-01-17", "2025-01-24", "2025-01-31", "2025-02-07", "2025-02-14"]
        pairs = _pairs(["2025-01-10", "1999-01-01", "1999-01-02", "1999-01-03", "1999-01-04", "1999-01-05"])
        # min_matches 放宽后仍需满足「改写集数 ≤ 整季一半」
        self.assertIsNone(F.align(src, pairs, "2025", "2026-12-25", min_matches=1))

    def test_align_requires_contiguous_episode_numbers(self):
        dates = ["2025-01-10", "2025-01-17", "2025-01-24"]
        pairs = [(1, "2025-01-10"), (2, "2025-01-17"), (4, "2024-01-01")]
        self.assertIsNone(F.align(dates, pairs, "2025", "2026-12-25"))

    def test_align_needs_work_year(self):
        dates = ["2025-01-10", "2025-01-17", "2025-01-24"]
        self.assertIsNone(F.align(dates, _pairs(dates), "", "2026-12-25"))

    def test_align_returns_none_when_no_rewrite_needed(self):
        dates = ["2025-01-10", "2025-01-17", "2025-01-24"]
        got = F.align(dates, _pairs(dates), "2025", "2026-12-25")
        self.assertEqual(got["replacements"], [])
        self.assertEqual(got["matches"], 3)

    def test_align_year_guard_rejects_older_window_only(self):
        src = (["2023-10-01", "2023-10-08", "2023-10-15",
                "2024-01-07", "2024-01-14", "2024-01-21",
                "2025-01-10", "2025-01-17", "2025-01-24"])
        pairs = _pairs(["2025-01-10", "2025-01-17", "2025-01-24",
                        "2024-01-07", "2024-01-14", "2024-01-21"])
        # offset 0（保留 2024 段、改写前三集）年份落到 2023 → 被年份守卫拒
        self.assertIsNone(F.align(src, pairs, "2025", "2026-12-25", min_matches=3))


class CollectTest(unittest.TestCase):
    def _catalog(self):
        return {"works": [
            {"id": "w1", "title": "测试作品", "year": "2025", "path": "动漫/x/测试作品 (2025)",
             "seasons": [{"season": 2, "episodes": [
                 {"ep": 1, "aired": "2025-01-10"},
                 {"ep": 2, "aired": "2025-01-17"},
                 {"ep": 3, "aired": "2025-01-24"},
                 {"ep": 4, "aired": "2025-01-31"},
                 {"ep": 5, "aired": "2025-02-07"},
                 {"ep": 6, "aired": "2025-02-14"},
                 {"ep": 7, "aired": "2024-01-07"},   # 倒挂 → 对齐后改成 2025-04-04
             ]}], "tmdb": "1"},
            {"id": "w2", "title": "正常作品", "year": "2025", "path": "动漫/x/正常作品 (2025)",
             "seasons": [{"season": 1, "episodes": [
                 {"ep": 1, "aired": "2025-01-10"}, {"ep": 2, "aired": ""}]}], "tmdb": "2"},
            {"id": "w3", "title": "来源本身非单调", "year": "2022", "path": "动漫/x/来源本身非单调 (2022)",
             "seasons": [{"season": 1, "episodes": [
                 {"ep": 1, "aired": "2022-04-24"},
                 {"ep": 2, "aired": "2022-04-29"},
                 {"ep": 3, "aired": "2022-07-13"},
                 {"ep": 4, "aired": "2022-05-20"},
             ]}], "tmdb": "3"},
            {"id": "w4", "title": "无来源", "year": "2026", "path": "动漫/x/无来源 (2026)",
             "seasons": [{"season": 1, "episodes": [
                 {"ep": 1, "aired": "2026-06-09"}, {"ep": 2, "aired": "2025-09-16"}]}], "tmdb": ""},
            {"id": "w5", "title": "歧义作品", "year": "2025", "path": "动漫/x/歧义作品 (2025)",
             "seasons": [{"season": 1, "episodes": [
                 {"ep": 1, "aired": "2025-01-10"},
                 {"ep": 2, "aired": "2025-01-17"},
                 {"ep": 3, "aired": "2025-01-24"},
                 {"ep": 4, "aired": "2025-01-31"},
                 {"ep": 5, "aired": "2025-02-07"},
                 {"ep": 6, "aired": "2025-02-14"},
                 {"ep": 7, "aired": "2024-01-07"},
             ]}], "tmdb": "5"},
        ]}

    def _provider(self, work):
        if work["id"] == "w1":
            return [("tmdb:S1", ["2025-01-10", "2025-01-17", "2025-01-24", "2025-01-31",
                                 "2025-02-07", "2025-02-14", "2025-04-04"])]
        if work["id"] == "w2":
            return [("tmdb:S1", ["2025-01-10", "2025-01-17"])]
        if work["id"] == "w3":
            return [("tmdb:S1", ["2022-04-24", "2022-04-29", "2022-07-13", "2022-05-20"])]
        if work["id"] == "w4":
            return []
        if work["id"] == "w5":
            base = ["2025-01-10", "2025-01-17", "2025-01-24", "2025-01-31", "2025-02-07",
                    "2025-02-14"]
            return [("tmdb:S1", base + ["2025-04-04"]), ("mi:9", base + ["2025-05-01"])]
        return []

    def test_collect_picks_only_inverted_season(self):
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            meta.mkdir()
            _write_catalog(meta, self._catalog())
            res = F.collect(meta, provider=self._provider, today="2026-12-25")
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["works"], 1)
            item = res["items"][0]
            self.assertEqual((item["id"], item["season"], item["episode"]), ("w1", 2, 7))
            self.assertEqual((item["old"], item["new"]), ("2024-01-07", "2025-04-04"))
            self.assertEqual(item["source"], "tmdb:S1")
            self.assertEqual(res["skipped_faithful"], 1)      # w3 来源逐集一致 → 不动
            self.assertEqual(res["skipped_no_source"], 1)     # w4 无来源
            self.assertEqual(res["skipped_ambiguous"], 1)     # w5 两个来源改写值不同

    def test_collect_limit(self):
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            meta.mkdir()
            _write_catalog(meta, self._catalog())
            res = F.collect(meta, provider=self._provider, today="2026-12-25", limit=1)
            self.assertEqual(res["count"], 1)
            self.assertEqual({it["id"] for it in res["items"]}, {"w1"})


class NfoAiredTest(unittest.TestCase):
    def _nfo(self, d, body="<episodedetails>\n  <title>第七集</title>\n</episodedetails>\n"):
        meta = Path(d) / "meta"
        season = meta / "动漫" / "x" / "测试作品 (2025)" / "Season 02"
        season.mkdir(parents=True)
        nfo = season / "Test - S02E07.nfo"
        nfo.write_text(body, encoding="utf-8")
        return meta, nfo

    def test_insert_when_missing(self):
        with tempfile.TemporaryDirectory() as d:
            meta, nfo = self._nfo(d)
            verdict = F.write_nfo_aired(meta, "动漫/x/测试作品 (2025)", 2, 7, "2025-04-04")
            self.assertEqual(verdict, "updated")
            self.assertIn("<aired>2025-04-04</aired>", nfo.read_text(encoding="utf-8"))

    def test_overwrite_wrong_value(self):
        with tempfile.TemporaryDirectory() as d:
            meta, nfo = self._nfo(
                d, "<episodedetails>\n  <aired>2024-01-07</aired>\n</episodedetails>\n")
            verdict = F.write_nfo_aired(meta, "动漫/x/测试作品 (2025)", 2, 7, "2025-04-04")
            self.assertEqual(verdict, "updated")
            text = nfo.read_text(encoding="utf-8")
            self.assertIn("<aired>2025-04-04</aired>", text)
            self.assertNotIn("2024-01-07", text)

    def test_nochange_when_already_equal(self):
        with tempfile.TemporaryDirectory() as d:
            meta, _nfo = self._nfo(
                d, "<episodedetails>\n  <aired>2025-04-04</aired>\n</episodedetails>\n")
            self.assertEqual(
                F.write_nfo_aired(meta, "动漫/x/测试作品 (2025)", 2, 7, "2025-04-04"),
                "nochange")

    def test_no_nfo_when_missing(self):
        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            meta.mkdir()
            self.assertEqual(
                F.write_nfo_aired(meta, "动漫/x/不存在", 2, 7, "2025-04-04"), "no_nfo")


class ApplyRestoreTest(unittest.TestCase):
    def _setup(self, d):
        meta = Path(d) / "meta"
        meta.mkdir()
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "year": "2025", "path": "动漫/x/测试作品 (2025)",
            "seasons": [{"season": 2, "episodes": [
                {"ep": 1, "aired": "2025-01-10"},
                {"ep": 2, "aired": "2025-01-17"},
                {"ep": 3, "aired": "2025-01-24"},
                {"ep": 4, "aired": "2025-01-31"},
                {"ep": 5, "aired": "2025-02-07"},
                {"ep": 6, "aired": "2025-02-14"},
                {"ep": 7, "aired": "2024-01-07"},
                {"ep": 8, "aired": ""},
            ]}],
        }]}
        _write_catalog(meta, catalog)
        season_dir = meta / "动漫" / "x" / "测试作品 (2025)" / "Season 02"
        season_dir.mkdir(parents=True)
        (season_dir / "Test - S02E07.nfo").write_text(
            "<episodedetails>\n  <aired>2024-01-07</aired>\n</episodedetails>\n",
            encoding="utf-8")
        return meta, catalog

    def _provider(self, work):
        return [("tmdb:S1", ["2025-01-10", "2025-01-17", "2025-01-24", "2025-01-31",
                             "2025-02-07", "2025-02-14", "2025-04-04", "2025-04-11"])]

    def test_apply_writes_catalog_provenance_and_backup(self):
        with tempfile.TemporaryDirectory() as d:
            meta, _orig = self._setup(d)
            res = F.collect(meta, provider=self._provider, today="2026-12-25")
            self.assertEqual(res["count"], 2)   # ep7 错序改写 + ep8 空值补齐
            info = F.apply(meta, F.load_catalog(meta), res["items"], stamp="20261225-000000")
            self.assertEqual(info["changed"], 2)
            self.assertTrue(Path(info["backup"]).is_dir())
            self.assertTrue((Path(info["backup"]) / "catalog.json.gz").is_file())
            cat = _read_catalog(meta)
            eps = cat["works"][0]["seasons"][0]["episodes"]
            self.assertEqual(eps[6]["aired"], "2025-04-04")
            self.assertEqual(eps[0]["aired"], "2025-01-10")
            self.assertEqual(eps[7]["aired"], "2025-04-11")  # 空值同窗口补齐
            self.assertEqual(info["nfo_updated"], 1)
            nfo_text = (meta / "动漫" / "x" / "测试作品 (2025)" / "Season 02" /
                        "Test - S02E07.nfo").read_text(encoding="utf-8")
            self.assertIn("<aired>2025-04-04</aired>", nfo_text)
            rows = F.load_provenance(meta)
            self.assertEqual(len(rows), 2)
            self.assertEqual((rows[0]["episode"], rows[0]["old"], rows[0]["new"]),
                             (7, "2024-01-07", "2025-04-04"))
            self.assertEqual(rows[0]["source"], "tmdb:S1")

    def test_second_run_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            meta, _orig = self._setup(d)
            res = F.collect(meta, provider=self._provider, today="2026-12-25")
            F.apply(meta, F.load_catalog(meta), res["items"], stamp="t1")
            res2 = F.collect(meta, provider=self._provider, today="2026-12-25")
            self.assertEqual(res2["count"], 0)

    def test_apply_skips_when_value_changed(self):
        with tempfile.TemporaryDirectory() as d:
            meta, _orig = self._setup(d)
            res = F.collect(meta, provider=self._provider, today="2026-12-25")
            cat = F.load_catalog(meta)
            cat["works"][0]["seasons"][0]["episodes"][6]["aired"] = "2020-01-01"
            info = F.apply(meta, cat, res["items"], stamp="t2")
            self.assertEqual(info["changed"], 1)          # 只补上了 ep8（ep7 已被人改过，跳过）
            rows = F.load_provenance(meta)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["episode"], 8)

    def test_restore_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            meta, orig = self._setup(d)
            res = F.collect(meta, provider=self._provider, today="2026-12-25")
            F.apply(meta, F.load_catalog(meta), res["items"], stamp="t3")
            info = F.restore(meta)
            self.assertEqual(info["restored"], 2)
            self.assertEqual(_read_catalog(meta), orig)
            nfo_text = (meta / "动漫" / "x" / "测试作品 (2025)" / "Season 02" /
                        "Test - S02E07.nfo").read_text(encoding="utf-8")
            self.assertIn("<aired>2024-01-07</aired>", nfo_text)

    def test_restore_does_not_overwrite_later_edit(self):
        with tempfile.TemporaryDirectory() as d:
            meta, _orig = self._setup(d)
            res = F.collect(meta, provider=self._provider, today="2026-12-25")
            F.apply(meta, F.load_catalog(meta), res["items"], stamp="t4")
            cat = F.load_catalog(meta)
            cat["works"][0]["seasons"][0]["episodes"][6]["aired"] = "2026-09-09"
            F.save_catalog(meta, cat)
            info = F.restore(meta)
            self.assertEqual(info["restored"], 1)   # ep7 已被别人改成新值 → 不回滚它
            self.assertEqual(_read_catalog(meta)["works"][0]["seasons"][0]["episodes"][6]["aired"],
                             "2026-09-09")


def _month_day(start_year, start_month, n, day=12):
    """生成 n 个「每月同一天」的日期串（测试用）。"""
    out = []
    y, m = start_year, start_month
    for _ in range(n):
        out.append("%04d-%02d-%02d" % (y, m, day))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


class FranchiseCopyTest(unittest.TestCase):
    def _work(self, wid, title, year, dates, tmdb="229443", season=1):
        return {"id": wid, "title": title, "year": year, "tmdb": tmdb,
                "path": "动漫/x/%s (%s)" % (title, year),
                "seasons": [{"season": season,
                             "episodes": [{"ep": i + 1, "aired": d} for i, d in enumerate(dates)]}]}

    def test_franchise_key_prefers_tmdb(self):
        self.assertEqual(F.franchise_key({"title": "x", "tmdb": "123"}), ("tmdb", "123"))
        self.assertEqual(F.franchise_key({"title": "某作 第二季", "tmdb": ""}),
                         ("title", "某作"))

    def test_copy_sibling_detected_when_year_far(self):
        good = _month_day(2026, 1, 12)                     # 2026 第二季
        s1 = self._work("a", "公主大人 第一季", "2024", good)   # 抄了 2026 的日期
        s2 = self._work("b", "公主大人 第二季", "2026", good, season=2)
        got = F.copy_sibling_of(s1, F.season_pairs(s1["seasons"][0]), [s1, s2])
        self.assertIsNotNone(got)
        self.assertEqual(got[0]["id"], "b")

    def test_copy_sibling_ignores_year_within_one(self):
        good = _month_day(2025, 1, 12)
        s1 = self._work("a", "某作 第一季", "2024", good)
        s2 = self._work("b", "某作 第二季", "2025", good)
        self.assertIsNone(F.copy_sibling_of(s1, F.season_pairs(s1["seasons"][0]), [s1, s2]))

    def test_copy_sibling_ignores_different_dates(self):
        s1 = self._work("a", "某作 第一季", "2024", _month_day(2026, 1, 12))
        s2 = self._work("b", "某作 第二季", "2026", _month_day(2026, 1, 12, day=13))
        self.assertIsNone(F.copy_sibling_of(s1, F.season_pairs(s1["seasons"][0]), [s1, s2]))

    def test_copy_sibling_requires_enough_dates(self):
        s1 = self._work("a", "某作 第一季", "2024", ["2026-01-12", "2026-01-19"])
        s2 = self._work("b", "某作 第二季", "2026", ["2026-01-12", "2026-01-19"])
        self.assertIsNone(F.copy_sibling_of(s1, F.season_pairs(s1["seasons"][0]), [s1, s2]))


class SiblingWindowTest(unittest.TestCase):
    def _series(self):
        first = ["2024-01-09", "2024-01-16", "2024-01-23", "2024-01-30", "2024-02-06", "2024-02-13",
                 "2024-02-20", "2024-02-27", "2024-03-05", "2024-03-12", "2024-03-19", "2024-03-26"]
        second = ["2026-01-12", "2026-01-19", "2026-01-26", "2026-02-02", "2026-02-09", "2026-02-16",
                  "2026-02-23", "2026-03-02", "2026-03-09", "2026-03-16", "2026-03-23", "2026-03-30"]
        return first + second

    def test_sibling_anchor_fills_previous_window(self):
        dates = self._series()
        series = [("tmdb:S1", dates)]
        sib_pairs = _pairs(dates[12:])              # 第二季 12 集，与后半逐集一致
        pairs = _pairs(dates[12:])                  # 第一季被抄成同样的日期
        got = F.sibling_window(pairs, sib_pairs, series, series, "2024", "2026", "2026-12-25")
        self.assertIsNotNone(got)
        self.assertEqual(got["offset"], 0)
        self.assertEqual([r[2] for r in got["replacements"]], dates[:12])

    def test_sibling_must_be_fully_consistent(self):
        dates = self._series()
        series = [("tmdb:S1", dates)]
        sib_pairs = _pairs(dates[12:])
        sib_pairs[0] = (1, "2020-01-01")             # 兄弟自己都对不上 → 不可当锚
        pairs = _pairs(dates[12:])
        self.assertIsNone(F.sibling_window(pairs, sib_pairs, series, series, "2024", "2026",
                                           "2026-12-25"))

    def test_sibling_needs_exact_total_length(self):
        dates = self._series()
        series = [("tmdb:S1", dates[:-1])]           # 来源季少一集 → 结构不成立
        sib_pairs = _pairs(dates[12:])
        self.assertIsNone(F.sibling_window(_pairs(dates[12:]), sib_pairs, series, series,
                                           "2024", "2026", "2026-12-25"))

    def test_sibling_window_rejects_future_dates(self):
        dates = self._series()
        dates = [d.replace("2024", "2099") for d in dates[:12]] + dates[12:]
        series = [("tmdb:S1", dates)]
        sib_pairs = _pairs(dates[12:])
        self.assertIsNone(F.sibling_window(_pairs(dates[12:]), sib_pairs, series, series,
                                           "2024", "2026", "2026-12-25"))

    def test_collect_reports_sibling_anchor(self):
        good = _month_day(2026, 1, 12)
        works = [
            {"id": "a", "title": "某作 第一季", "year": "2024", "tmdb": "229443",
             "path": "动漫/x/某作 第一季 (2024)",
             "seasons": [{"season": 1, "episodes": [{"ep": i + 1, "aired": d}
                                                     for i, d in enumerate(good)]}]},
            {"id": "b", "title": "某作 第二季", "year": "2026", "tmdb": "229443",
             "path": "动漫/x/某作 第二季 (2026)",
             "seasons": [{"season": 2, "episodes": [{"ep": i + 1, "aired": d}
                                                     for i, d in enumerate(good)]}]},
        ]
        first_year = ["2024-01-09", "2024-01-16", "2024-01-23", "2024-01-30", "2024-02-06",
                      "2024-02-13", "2024-02-20", "2024-02-27", "2024-03-05", "2024-03-12",
                      "2024-03-19", "2024-03-26"]
        series = [("tmdb:S1", first_year + good)]

        def provider(work):
            return series

        with tempfile.TemporaryDirectory() as d:
            meta = Path(d) / "meta"
            meta.mkdir()
            _write_catalog(meta, {"works": works})
            res = F.collect(meta, provider=provider, today="2026-12-25")
            self.assertEqual(res["count"], 12)
            self.assertEqual({it["id"] for it in res["items"]}, {"a"})
            self.assertEqual({it["anchor"] for it in res["items"]}, {"sibling"})
            self.assertEqual(res["items"][0]["new"], "2024-01-09")


class SeriesBuilderTest(unittest.TestCase):
    def test_tmdb_series_skips_incomplete_season(self):
        detail = {"seasons": [{"season_number": 1}, {"season_number": 2}, {"season_number": 3}]}
        payloads = {
            1: {"episodes": [{"episode_number": 1, "air_date": "2025-01-10"},
                             {"episode_number": 2, "air_date": "2025-01-17"}]},
            2: {"episodes": [{"episode_number": 1, "air_date": "2025-01-10"},
                             {"episode_number": 2, "air_date": None}]},     # 缺日期 → 丢弃
            3: {"episodes": [{"episode_number": 2, "air_date": "2025-01-10"}]},  # 集号不连续 → 丢弃
        }
        out = F.tmdb_series("9", "k", lambda tid, key: detail,
                            lambda tid, no, key: payloads[no])
        self.assertEqual([label for label, _d in out], ["tmdb:S1"])
        self.assertEqual(out[0][1], ["2025-01-10", "2025-01-17"])

    def test_tmdb_series_skips_season_fetch_error(self):
        detail = {"seasons": [{"season_number": 1}, {"season_number": 2}]}

        def fetch_season(tid, no, key):
            if no == 2:
                raise RuntimeError("TMDB HTTP 404")
            return {"episodes": [{"episode_number": 1, "air_date": "2025-01-10"}]}

        out = F.tmdb_series("9", "k", lambda tid, key: detail, fetch_season)
        self.assertEqual([label for label, _d in out], ["tmdb:S1"])

    def test_contiguous_dates(self):
        self.assertIsNone(F._contiguous_dates([(1, "2025-01-10"), (3, "2025-01-24")]))
        self.assertIsNone(F._contiguous_dates([(1, "2025-01-10"), (2, "")]))
        self.assertEqual(F._contiguous_dates([(2, "2025-01-17"), (1, "2025-01-10")]),
                         ["2025-01-10", "2025-01-17"])


if __name__ == "__main__":
    unittest.main()
