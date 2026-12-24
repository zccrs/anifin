import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_titles_bangumi as B  # noqa: E402

REL = "动漫/2026年-春季番/测试作品 (2026)"
NFO_BODY = "<episodedetails>\n  <title>第1集</title>\n</episodedetails>\n"


def raw(ep, name="", name_cn="", airdate="", sort=None):
    return {"ep": ep, "sort": sort if sort is not None else ep,
            "name": name, "name_cn": name_cn, "airdate": airdate}


class TitleRulesTest(unittest.TestCase):
    def test_placeholder_detection(self):
        for bad in ("", "  ", "第 1 集", "第1集", "第2话", "第 3 話",
                    "Episode 12", "EP.7", "第一集", "第十二话"):
            self.assertTrue(B.is_placeholder_title(bad), bad)
        for ok in ("宗门大战", "你！无灵根！", "Rummy"):
            self.assertFalse(B.is_placeholder_title(ok), ok)

    def test_acceptable_title_chinese_only(self):
        for ok in ("突然的转生", "就差点被扫地出门！", "地狱开局"):
            self.assertTrue(B.acceptable_title(ok), ok)
        for bad in ("", "第 1 集", "突然の転生", "オオクニヌシとスクナビコナ",
                    "어떻게 개가 사람이 돼?!", "MOON Sandwich",
                    "x" * (B.MAX_TITLE_LEN + 1)):
            self.assertFalse(B.acceptable_title(bad), bad)

    def test_pick_title_prefers_name_cn_then_name(self):
        self.assertEqual(B.pick_title("突然的转生", "突然の転生"), "突然的转生")
        self.assertEqual(B.pick_title("", "宗门大战"), "宗门大战")
        self.assertEqual(B.pick_title("第 1 集", "宗门大战"), "宗门大战")
        self.assertEqual(B.pick_title("", "第 1 集"), "")
        self.assertEqual(B.pick_title("", "サイゴの犯罪"), "")

    def test_collapse_whitespace(self):
        self.assertEqual(B.acceptable_title("地狱\n开局  "), True)
        self.assertEqual(B.pick_title("", "地狱\n  开局"), "地狱 开局")


class EpisodeTitleMapTest(unittest.TestCase):
    def test_parse_and_conflict(self):
        m, conflict = B.episode_title_map([
            raw(1, "第 1 集", "突然的转生", "2026-04-01"),
            raw(1, "重复", "重复集"),
            raw("x", "非法", "非法集号"),
        ])
        self.assertTrue(conflict)
        self.assertEqual(set(m), {1})
        self.assertEqual(m[1]["title"], "突然的转生")
        self.assertEqual(m[1]["air"], "2026-04-01")

    def test_sort_fallback_and_japanese_only_leaves_empty_title(self):
        m, conflict = B.episode_title_map([
            {"sort": 2, "name": "プロポーズ", "name_cn": "", "airdate": "2026-04-08"},
        ])
        self.assertFalse(conflict)
        self.assertEqual(m[2]["title"], "")
        self.assertEqual(m[2]["air"], "2026-04-08")


class BuildPlanTest(unittest.TestCase):
    def _catalog(self, episodes):
        return {"works": [{
            "id": "w1", "title": "测试作品", "path": REL,
            "seasons": [{"season": 1, "episodes": episodes}],
        }]}

    def _state(self):
        return {"subjects": {"9001": {"work_id": "w1"}}}

    def test_fills_only_placeholder_names_by_episode(self):
        cat = self._catalog([
            {"ep": 1, "name": "第 1 集", "aired": "2026-04-01"},
            {"ep": 2, "name": "第 2 集", "aired": "2026-04-08"},
            {"ep": 3, "name": "已有真实标题", "aired": "2026-04-15"},
        ])
        bgm = [raw(1, "突然の転生", "突然的转生", "2026-04-01"),
               raw(2, "プロポーズ", "求婚仪式", "2026-04-08"),
               raw(3, "上書き", "不要覆盖", "2026-04-15")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm, delay=0)
        self.assertEqual([(p["episode"], p["value"], p["subject"]) for p in plan],
                         [(1, "突然的转生", "9001"), (2, "求婚仪式", "9001")])
        self.assertEqual(skipped["align"], 0)

    def test_missing_source_episode_counted(self):
        cat = self._catalog([
            {"ep": 1, "name": "第 1 集", "aired": "2026-04-01"},
            {"ep": 2, "name": "第 2 集", "aired": "2026-04-08"},
        ])
        bgm = [raw(1, "プロポーズ", "", "2026-04-01"),
               raw(2, "", "", "2026-04-08")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm, delay=0)
        self.assertEqual(plan, [])
        self.assertEqual(skipped["no_source"], 2)

    def test_duplicate_bgm_episode_numbers_skip_work(self):
        cat = self._catalog([{"ep": 1, "name": "第 1 集", "aired": "2026-04-01"}])
        bgm = [raw(1, "", "甲", "2026-04-01"), raw(1, "", "乙", "2026-04-01")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm, delay=0)
        self.assertEqual(plan, [])
        self.assertEqual(skipped["align"], 1)

    def test_catalog_superset_of_bangumi_skips_work(self):
        cat = self._catalog([
            {"ep": 1, "name": "第 1 集", "aired": "2026-04-01"},
            {"ep": 2, "name": "第 2 集", "aired": "2026-04-08"},
        ])
        bgm = [raw(1, "", "只有一集", "2026-04-01")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm, delay=0)
        self.assertEqual(plan, [])
        self.assertEqual(skipped["align"], 2)  # 按候选集数计

    def test_subset_requires_full_aired_anchor(self):
        cat = self._catalog([
            {"ep": 1, "name": "第 1 集", "aired": "2026-04-01"},
            {"ep": 2, "name": "第 2 集", "aired": "2026-04-08"},
        ])
        good = [raw(1, "", "甲", "2026-04-01"), raw(2, "", "乙", "2026-04-08"),
                raw(3, "", "丙", "2026-04-15")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: good)
        self.assertEqual([p["value"] for p in plan], ["甲", "乙"])
        bad = [raw(1, "", "甲", "2026-04-01"), raw(2, "", "乙", "2026-04-09"),
               raw(3, "", "丙", "2026-04-15")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bad, delay=0)
        self.assertEqual(plan, [])
        self.assertEqual(skipped["align"], 2)  # 按候选集数计

    def test_work_with_two_subjects_is_ambiguous(self):
        cat = self._catalog([{"ep": 1, "name": "第 1 集", "aired": "2026-04-01"}])
        state = {"subjects": {"9001": {"work_id": "w1"}, "9002": {"work_id": "w1"}}}
        plan, skipped = B.build_plan(cat, state, lambda sid: [raw(1, "", "甲", "2026-04-01")], delay=0)
        self.assertEqual(plan, [])
        self.assertEqual(skipped["ambiguous_subject"], 1)

    def test_work_bound_to_two_subjects_share_one_id_dedup(self):
        cat = self._catalog([{"ep": 1, "name": "第 1 集", "aired": "2026-04-01"}])
        state = {"subjects": {"9001": {"work_id": "w1"}, "9001b": {}}}
        plan, _ = B.build_plan(cat, state, lambda sid: [raw(1, "", "甲", "2026-04-01")], delay=0)
        self.assertEqual([p["value"] for p in plan], ["甲"])


class ApplyTest(unittest.TestCase):
    def _build(self, episodes, nfo_body=NFO_BODY, nfo_ep=1):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        work = meta / REL
        sdir = work / "Season 01"
        sdir.mkdir(parents=True)
        (sdir / ("Test - S01E%02d.nfo" % nfo_ep)).write_text(nfo_body, encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": REL,
            "seasons": [{"season": 1, "episodes": episodes}],
        }]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    @staticmethod
    def _plan(ep, value):
        return {"work_id": "w1", "title": "测试作品", "path": REL, "season": 1,
                "episode": ep, "field": "name", "subject": "9001", "value": value,
                "source": "bangumi"}

    def test_apply_updates_catalog_and_nfo_only_for_placeholders(self):
        meta, catalog = self._build([
            {"ep": 1, "name": "第 1 集"},
            {"ep": 2, "name": "已有标题"},
        ])
        plan = [self._plan(1, "突然的转生"), self._plan(2, "不要覆盖")]
        written, nfo_written, rows = B.apply_plan(meta, catalog, plan)
        self.assertEqual((written, nfo_written), (1, 1))
        self.assertEqual(rows[0]["name"], "突然的转生")
        saved = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual([e["name"] for e in eps], ["突然的转生", "已有标题"])
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>突然的转生</title>", nfo)
        self.assertNotIn("第1集", nfo)
        # 复跑幂等
        written2, _, rows2 = B.apply_plan(meta, saved, plan)
        self.assertEqual((written2, rows2), (0, []))

    def test_apply_keeps_real_nfo_title(self):
        meta, catalog = self._build(
            [{"ep": 1, "name": "第 1 集"}],
            nfo_body="<episodedetails>\n  <title>已有真实名</title>\n</episodedetails>\n")
        written, nfo_written, _ = B.apply_plan(meta, catalog, [self._plan(1, "新标题")])
        self.assertEqual((written, nfo_written), (1, 0))
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("已有真实名", nfo)

    def test_apply_inserts_title_when_nfo_missing_tag(self):
        meta, catalog = self._build(
            [{"ep": 1, "name": "第 1 集"}],
            nfo_body="<episodedetails>\n  <plot>简介</plot>\n</episodedetails>\n")
        written, nfo_written, _ = B.apply_plan(meta, catalog, [self._plan(1, "突然的转生")])
        self.assertEqual((written, nfo_written), (1, 1))
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>突然的转生</title>", nfo)

    def test_apply_skips_invalid_title_and_missing_nfo(self):
        meta, catalog = self._build([{"ep": 1, "name": "第 1 集"}, {"ep": 2, "name": "第 2 集"}])
        written, nfo_written, _ = B.apply_plan(
            meta, catalog, [self._plan(1, "第一集"), self._plan(2, "宗门大战")])
        self.assertEqual((written, nfo_written), (1, 0))
        saved = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["name"], "第 1 集")
        self.assertEqual(eps[1]["name"], "宗门大战")

    def test_apply_title_to_nfo_escapes_and_ignores_existing(self):
        out = B.apply_title_to_nfo("<episodedetails>\n  <title/>\n</episodedetails>\n", "甲&B")
        self.assertIn("<title>甲&amp;B</title>", out)
        self.assertIsNone(B.apply_title_to_nfo(
            "<episodedetails>\n  <title>已有</title>\n</episodedetails>\n", "新"))
        self.assertIsNone(B.apply_title_to_nfo("<episodedetails>\n</episodedetails>\n", ""))

    def test_merge_provenance_dedupes(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "p.json"
        rows = [{"path": REL, "work_id": "w1", "title": "测试作品", "subject": 9001,
                 "season": 1, "episode": 1, "old": "第 1 集", "name": "突然的转生"}]
        self.assertEqual(B.merge_provenance(path, rows), 1)
        self.assertEqual(B.merge_provenance(path, rows), 0)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["source"], "bangumi")


class CacheTest(unittest.TestCase):
    def test_build_plan_uses_cache_without_fetching(self):
        cat = {"works": [{"id": "w1", "title": "测试作品", "path": REL,
                          "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第 1 集"}]}]}]}
        state = {"subjects": {"9001": {"work_id": "w1"}}}
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        B.write_cached(Path(d.name), "9001", [raw(1, "突然の転生", "突然的转生", "2026-04-01")])

        def boom(sid):
            raise AssertionError("不应发起请求")

        plan, _ = B.build_plan(cat, state, boom, delay=0, cache_dir=d.name)
        self.assertEqual([p["value"] for p in plan], ["突然的转生"])


if __name__ == "__main__":
    unittest.main()
