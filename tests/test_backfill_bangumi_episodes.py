import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_bangumi_episodes as B


class FakeTranslator:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def translate_many(self, texts):
        self.calls.append(list(texts))
        return {t: self.mapping[t] for t in texts if t in self.mapping}


def raw(ep, airdate="", desc="", name="", sort=None):
    return {"ep": ep, "sort": sort if sort is not None else ep,
            "airdate": airdate, "desc": desc, "name": name}


class EpisodeMapTest(unittest.TestCase):
    def test_normalize_and_conflict(self):
        m, conflict = B.episode_map([
            raw(1, "2024-01-01", "第一集的简介内容。\r\n第二行内容。"),
            raw(1, "2024-01-08", "重复集"),
            raw("x", "2024-01-09", "非法集号"),
        ])
        self.assertTrue(conflict)
        self.assertEqual(set(m), {1})
        self.assertEqual(m[1]["desc"], "第一集的简介内容。 第二行内容。")
        self.assertEqual(m[1]["air"], "2024-01-01")

    def test_sort_fallback(self):
        m, conflict = B.episode_map([{"sort": 3, "airdate": "2024-01-02", "desc": "简介"}])
        self.assertFalse(conflict)
        self.assertIn(3, m)


class BuildPlanTest(unittest.TestCase):
    def _catalog(self, episodes, year="2024"):
        return {"works": [{
            "id": "w1", "title": "测试作品", "path": "动漫/测试 (2024)", "year": year,
            "seasons": [{"season": 1, "episodes": episodes}],
        }]}

    def _state(self):
        return {"subjects": {"9001": {"work_id": "w1"}}}

    def test_plot_zh_direct_and_ja_translate(self):
        cat = self._catalog([
            {"ep": 1, "plot": "", "aired": "2024-01-01"},
            {"ep": 2, "plot": "", "aired": "2024-01-08"},
            {"ep": 3, "plot": "已有简介不动", "aired": "2024-01-15"},
        ])
        bgm = [raw(1, "2024-01-01", "中文简介：主角踏上旅程。"),
               raw(2, "2024-01-08", "主人公が旅に出る話です。"),
               raw(3, "2024-01-15", "上書きしてはいけない")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        plots = {(p["episode"]): p for p in plan if p["field"] == "plot"}
        self.assertEqual(set(plots), {1, 2})
        self.assertFalse(plots[1]["needs_translation"])
        self.assertTrue(plots[2]["needs_translation"])
        self.assertEqual(skipped["align"], 0)

    def test_plot_short_or_placeholder_skipped(self):
        cat = self._catalog([
            {"ep": 1, "plot": "", "aired": "2024-01-01"},
            {"ep": 2, "plot": "", "aired": "2024-01-08"},
        ])
        bgm = [raw(1, "2024-01-01", "太短"),
               raw(2, "2024-01-08", "暂无英文版的简介，请添加内容帮助我们完善数据库。")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual([p for p in plan if p["field"] == "plot"], [])
        self.assertEqual(skipped["no_source"], 2)

    def test_alignment_set_mismatch_skips_all(self):
        # catalog 比 Bangumi 多集（编号对不上）→ 整部跳过
        cat = self._catalog([
            {"ep": 1, "plot": "", "aired": "2024-01-01"},
            {"ep": 2, "plot": "", "aired": "2024-01-08"},
        ])
        bgm = [raw(1, "2024-01-01", "中文简介：第一集。")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual(plan, [])
        self.assertGreaterEqual(skipped["align"], 1)

    def test_subset_alignment_fills_with_date_anchor(self):
        # catalog 只列了前 2 集，Bangumi 有 4 集；已有播出日期逐集一致 → 允许按集号补
        cat = self._catalog([
            {"ep": 1, "plot": "", "aired": "2024-01-01"},
            {"ep": 2, "plot": "", "aired": "2024-01-08"},
        ])
        bgm = [
            raw(1, "2024-01-01", "中文简介：主角踏上旅途的第一集。"),
            raw(2, "2024-01-08", "中文简介：主角抵达新城市遇见同伴。"),
            raw(3, "2024-01-15", "中文简介：第三集的剧情内容。"),
            raw(4, "2024-01-22", "中文简介：第四集的剧情内容。"),
        ]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        plots = {p["episode"]: p["value"] for p in plan if p["field"] == "plot"}
        self.assertEqual(plots, {1: "中文简介：主角踏上旅途的第一集。", 2: "中文简介：主角抵达新城市遇见同伴。"})
        self.assertEqual(skipped["align"], 0)

    def test_subset_alignment_rejects_conflicting_anchor(self):
        cat = self._catalog([
            {"ep": 1, "plot": "", "aired": "2024-01-02"},
            {"ep": 2, "plot": "", "aired": "2024-01-08"},
        ])
        bgm = [
            raw(1, "2024-01-01", "中文简介：第一集。"),
            raw(2, "2024-01-08", "中文简介：第二集。"),
            raw(3, "2024-01-15", "中文简介：第三集。"),
        ]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual(plan, [])
        self.assertGreaterEqual(skipped["align"], 1)

    def test_subset_alignment_requires_anchor_date(self):
        cat = self._catalog([
            {"ep": 1, "plot": "", "aired": ""},
            {"ep": 2, "plot": "", "aired": ""},
        ])
        bgm = [
            raw(1, "2024-01-01", "中文简介：第一集。"),
            raw(2, "2024-01-08", "中文简介：第二集。"),
            raw(3, "2024-01-15", "中文简介：第三集。"),
        ]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual(plan, [])
        self.assertGreaterEqual(skipped["align"], 1)

    def test_duplicate_catalog_ep_numbers_skipped(self):
        cat = {"works": [{
            "id": "w1", "title": "多季重号", "path": "动漫/多季 (2024)", "year": "2024",
            "seasons": [{"season": 1, "episodes": [{"ep": 1, "plot": "", "aired": "2024-01-01"}]},
                        {"season": 2, "episodes": [{"ep": 1, "plot": "", "aired": "2024-06-01"}]}],
        }]}
        bgm = [raw(1, "2024-01-01", "中文简介：第一集。")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual(plan, [])
        self.assertGreaterEqual(skipped["align"], 1)

    def test_aired_requires_exact_date_agreement(self):
        cat = self._catalog([
            {"ep": 1, "plot": "已有", "aired": "2024-01-02"},
            {"ep": 2, "plot": "已有", "aired": ""},
        ])
        bgm = [raw(1, "2024-01-01", ""), raw(2, "2024-01-08", "")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual([p for p in plan if p["field"] == "aired"], [])
        self.assertGreaterEqual(skipped["aired_guard"], 1)

    def test_aired_fill_when_dates_agree_and_year_ok(self):
        cat = self._catalog([
            {"ep": 1, "plot": "已有", "aired": "2024-01-01"},
            {"ep": 2, "plot": "已有", "aired": ""},
        ])
        bgm = [raw(1, "2024-01-01", ""), raw(2, "2024-01-08", "")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        aired = [p for p in plan if p["field"] == "aired"]
        self.assertEqual(len(aired), 1)
        self.assertEqual(aired[0]["value"], "2024-01-08")
        self.assertEqual(skipped["aired_guard"], 0)

    def test_aired_year_out_of_range_skipped(self):
        cat = self._catalog([
            {"ep": 1, "plot": "已有", "aired": "2024-01-01"},
            {"ep": 2, "plot": "已有", "aired": ""},
        ])
        bgm = [raw(1, "2024-01-01", ""), raw(2, "2019-01-08", "")]
        plan, skipped = B.build_plan(cat, self._state(), lambda sid: bgm)
        self.assertEqual([p for p in plan if p["field"] == "aired"], [])
        self.assertGreaterEqual(skipped["aired_guard"], 1)

    def test_fetch_error_skips_subject(self):
        cat = self._catalog([{"ep": 1, "plot": "", "aired": "2024-01-01"}])

        def boom(sid):
            raise RuntimeError("Bangumi HTTP 500")
        plan, skipped = B.build_plan(cat, self._state(), boom)
        self.assertEqual(plan, [])
        self.assertGreaterEqual(skipped["align"], 1)


class CreditsGuardTest(unittest.TestCase):
    def test_credit_list_rejected(self):
        self.assertTrue(B.is_credits(
            "剧本：Arya 分镜：佳菲、几维 美术设定：罗艺蓓 色指定：罗艺蓓 总作画监督：张三 摄影监督：李四 音响监督：王五"))
        self.assertTrue(B.is_credits("CAST 王司徒／王小明 王宁 白洁／黑洁 十七川 叶宵 李翰林"))
        self.assertFalse(B.is_credits("本次战场是荒凉的岩场。在此争夺最强宝座的是霸王龙与狮子！"))
        self.assertFalse(B.acceptable_plot(
            "导演：十八、黄凡 动画导演：于斌 制片人：十八 编剧：黄凡 美术指导：黄凡、十八 "
            "视效总监（资产/特效/管线）：十八 分镜：黄凡 美术总监：迟铭、韦一 概念设计：黄凡、十八"))
        self.assertFalse(B.acceptable_plot(
            "We return to the world after August 32nd, where Makoto met Kadode's father. "
            "脚本：铃木贵昭 分镜：大仓雅彦 演出：黑川智之"))


class AcceptableTranslationTest(unittest.TestCase):
    def test_kana_names_allowed_but_japanese_text_rejected(self):
        self.assertTrue(B.acceptable_translation("没心情的まめこ和神明立下了某个约定。"))
        self.assertFalse(B.acceptable_translation("まめこは意を決して、洗面台の整理整頓をはじめる。"))
        self.assertFalse(B.acceptable_translation("짧은 한국어 설명입니다"))
        self.assertFalse(B.acceptable_translation("太短"))
        self.assertFalse(B.acceptable_translation(
            "暂无英文版的简介，请添加内容帮助我们完善数据库。"))


class TranslateAndApplyTest(unittest.TestCase):
    def _setup(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(d.name)
        rel = "动漫/测试 (2024)"
        ep_dir = root / rel / "Season 01"
        ep_dir.mkdir(parents=True)
        (ep_dir / "Test - S01E01.nfo").write_text("<episodedetails/>", encoding="utf-8")
        catalog = {"works": [{
            "id": "w1", "title": "测试作品", "path": rel, "year": "2024",
            "seasons": [{"season": 1, "episodes": [{"ep": 1, "plot": "", "aired": "2024-01-01"}]}],
        }]}
        (root / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        (root / "automation").mkdir()
        (root / "automation" / "bangumi-state.json").write_text(
            json.dumps({"subjects": {"9001": {"work_id": "w1"}}}), encoding="utf-8")
        return root

    def test_translate_plan_drops_bad_translation(self):
        plan = [
            {"field": "plot", "value": "日本語のあらすじ", "needs_translation": True,
             "work_id": "w1", "title": "t", "path": "p", "season": 1, "episode": 1, "subject": "1"},
            {"field": "plot", "value": "別のあらすじ", "needs_translation": True,
             "work_id": "w1", "title": "t", "path": "p", "season": 1, "episode": 2, "subject": "1"},
            {"field": "aired", "value": "2024-01-01", "needs_translation": False,
             "work_id": "w1", "title": "t", "path": "p", "season": 1, "episode": 3, "subject": "1"},
        ]
        tr = FakeTranslator({"日本語のあらすじ": "中文译文：主角启程了。"})
        out, failed = B.translate_plan(plan, tr)
        self.assertEqual(failed, 1)
        self.assertEqual([c["episode"] for c in out], [1, 3])
        self.assertTrue(out[0]["translated"])
        self.assertEqual(out[0]["value"], "中文译文：主角启程了。")

    def test_apply_fills_only_empty_and_writes_provenance(self):
        root = self._setup()
        catalog = B.load_catalog(root)
        plan, _ = B.build_plan(catalog, B.load_state(root), lambda sid: [
            raw(1, "2024-01-01", "中文简介：主角踏上旅程。")])
        written = B.apply_plan(root, catalog, plan)
        self.assertEqual(len(written), 1)
        reloaded = B.load_catalog(root)
        ep = reloaded["works"][0]["seasons"][0]["episodes"][0]
        self.assertEqual(ep["plot"], "中文简介：主角踏上旅程。")
        self.assertEqual(ep["aired"], "2024-01-01")
        prov = json.loads((root / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(len(prov), 1)
        self.assertEqual(prov[0]["field"], "plot")
        self.assertEqual(prov[0]["source"], "bangumi")
        # 幂等：再次 apply 不重复写
        written2 = B.apply_plan(root, reloaded, plan)
        self.assertEqual(written2, [])
        prov2 = json.loads((root / B.PROVENANCE).read_text(encoding="utf-8"))
        self.assertEqual(len(prov2), 1)

    def test_apply_keeps_existing_values(self):
        root = self._setup()
        catalog = B.load_catalog(root)
        catalog["works"][0]["seasons"][0]["episodes"][0]["plot"] = "已有简介"
        B.save_catalog(root, catalog)
        plan = [{"field": "plot", "value": "新简介", "work_id": "w1", "title": "t",
                 "path": "动漫/测试 (2024)", "season": 1, "episode": 1, "subject": "9001"}]
        self.assertEqual(B.apply_plan(root, catalog, plan), [])
        self.assertEqual(B.load_catalog(root)["works"][0]["seasons"][0]["episodes"][0]["plot"],
                         "已有简介")


class GetJsonTest(unittest.TestCase):
    def test_retries_429_then_succeeds(self):
        from unittest import mock
        sleeps = []
        calls = []

        def fake(url, **kw):
            calls.append(kw)
            if len(calls) == 1:
                raise RuntimeError("Bangumi HTTP 429")
            return {"data": []}

        with mock.patch.object(B.tmdb_http, "get_json", side_effect=fake):
            out = B._get_json("https://api.bgm.tv/v0/episodes", sleep=sleeps.append)
        self.assertEqual(out, {"data": []})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].get("label"), "Bangumi")
        self.assertEqual(calls[0].get("ua"), B.UA)
        self.assertEqual(calls[0].get("attempts"), 1)
        self.assertEqual(sleeps, [2])

    def test_404_not_retried(self):
        from unittest import mock
        sleeps = []
        with mock.patch.object(B.tmdb_http, "get_json",
                               side_effect=RuntimeError("Bangumi HTTP 404")) as gj:
            with self.assertRaises(RuntimeError) as cm:
                B._get_json("https://api.bgm.tv/v0/episodes", sleep=sleeps.append)
        self.assertEqual(str(cm.exception), "Bangumi HTTP 404")
        self.assertEqual(gj.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_network_failure_retried_then_raised(self):
        from unittest import mock
        sleeps = []
        with mock.patch.object(B.tmdb_http, "get_json",
                               side_effect=RuntimeError("Bangumi request failed: URLError")) as gj:
            with self.assertRaises(RuntimeError):
                B._get_json("https://api.bgm.tv/v0/episodes", sleep=sleeps.append)
        self.assertEqual(gj.call_count, 3)
        self.assertEqual(sleeps, [2, 4])


if __name__ == "__main__":
    unittest.main()
