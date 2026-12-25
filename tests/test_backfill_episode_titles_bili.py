import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_titles_bili as B  # noqa: E402

REL = "动漫/2026年-春季番/测试作品 (2026)"
NFO_BODY = "<episodedetails>\n  <title>第1集</title>\n</episodedetails>\n"


def make_rec(title="测试作品", eps=("甲", "乙"), eps_total=None, season_id=123):
    epmap = {}
    for i, t in enumerate(eps, 1):
        epmap[str(i)] = {"id": 1000 + i, "cover": "https://example/x.jpg",
                         "long_title": t}
    return {"season_id": season_id, "title": title,
            "eps_total": len(eps) if eps_total is None else eps_total,
            "our_total": len(eps), "cover_cnt": len(eps), "epmap": epmap}


def make_work(episodes, title="测试作品", seasons=None):
    if seasons is None:
        seasons = [{"season": 1, "episodes": episodes}]
    return {"id": "w1", "title": title, "path": REL, "seasons": seasons}


class TitleRulesTest(unittest.TestCase):
    def test_placeholder_detection(self):
        for bad in ("", "  ", "第 1 集", "第1集", "第2话", "Episode 3", "EP.7",
                    "第一集", "第十二话"):
            self.assertTrue(B.is_placeholder_title(bad), bad)
        for ok in ("宗门大战", "你！无灵根！", "滑板穿越成了祥瑞？"):
            self.assertFalse(B.is_placeholder_title(ok), ok)

    def test_acceptable_title_chinese_only(self):
        for ok in ("绛君赠伞", "买保险回本的教程", "喜提“优先被坑”特权"):
            self.assertTrue(B.acceptable_title(ok), ok)
        for bad in ("", "第 1 集", "第一集", "プロポーズ",
                    "어떻게 개가 사람", "MOON Sandwich", "x" * (B.MAX_TITLE_LEN + 1)):
            self.assertFalse(B.acceptable_title(bad), bad)

    def test_strip_em_and_version_suffix(self):
        self.assertEqual(B.clean_ver('<em class="keyword">百妖谱</em>·洛阳篇'),
                         "百妖谱·洛阳篇")
        self.assertEqual(B.clean_ver("测试作品 中配版"), "测试作品")
        self.assertEqual(B.norm_title("剑网3·沈剑心的365天"),
                         B.norm_title("剑网3·沈剑心的365天"))

    def test_title_matches_requires_normalized_equality(self):
        work = make_work([{"ep": 1, "name": "第 1 集"}], title="百妖谱·洛阳篇")
        self.assertTrue(B.title_matches(work, make_rec(title="百妖谱·洛阳篇")))
        self.assertFalse(B.title_matches(work, make_rec(title="百妖谱·司府篇")))
        self.assertFalse(B.title_matches(make_work([], title=""), make_rec(title="")))


class SingleEpisodesTest(unittest.TestCase):
    def test_requires_single_contiguous_season(self):
        ok = make_work([{"ep": 1, "name": "a"}, {"ep": 2, "name": "b"}])
        sn, eps = B.single_episodes(ok)
        self.assertEqual((sn, len(eps)), (1, 2))
        # 集号不连续
        bad = make_work([{"ep": 1}, {"ep": 3}])
        self.assertIsNone(B.single_episodes(bad))
        # 多季
        multi = make_work([], seasons=[
            {"season": 1, "episodes": [{"ep": 1}]},
            {"season": 2, "episodes": [{"ep": 1}]}])
        self.assertIsNone(B.single_episodes(multi))


class PlanForWorkTest(unittest.TestCase):
    def test_happy_path_only_placeholders(self):
        work = make_work([{"ep": 1, "name": "第 1 集"},
                          {"ep": 2, "name": "已有标题"}])
        item, reason = B.plan_for_work(work, make_rec(eps=("滑板穿越", "乙")))
        self.assertEqual(reason, "ok")
        self.assertEqual([e["ep"] for e in item["episodes"]], [1])
        self.assertEqual(item["episodes"][0]["name"], "滑板穿越")
        self.assertEqual(item["season_id"], 123)

    def test_skips_on_mismatch(self):
        work = make_work([{"ep": 1, "name": "第 1 集"}])
        cases = [
            ({}, "no_bili_match"),
            (make_rec(title="别的作品", eps=("甲",)), "title_mismatch"),
            (make_rec(eps=("甲", "乙")), "count_mismatch"),
            (make_rec(eps=("第 1 集",)), "no_title"),
        ]
        for rec, want in cases:
            item, reason = B.plan_for_work(work, rec)
            self.assertIsNone(item, want)
            self.assertEqual(reason, want)

    def test_skips_multi_season_work(self):
        work = make_work([], seasons=[
            {"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]},
            {"season": 2, "episodes": [{"ep": 1, "name": "第1集"}]}])
        item, reason = B.plan_for_work(work, make_rec(eps=("甲",)))
        self.assertEqual((item, reason), (None, "multi_season"))

    def test_long_title_non_chinese_skipped(self):
        work = make_work([{"ep": 1, "name": "第 1 集"}])
        item, reason = B.plan_for_work(work, make_rec(eps=("プロポーズ",)))
        self.assertEqual((item, reason), (None, "no_title"))


class BuildPlanTest(unittest.TestCase):
    def test_counts_and_skips(self):
        catalog = {"works": [
            make_work([{"ep": 1, "name": "第 1 集"}]),  # 命中
            {"id": "w2", "title": "无缓存", "path": REL,
             "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}]},
            {"id": "w3", "title": "无占位", "path": REL,
             "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "已有"}]}]},
        ]}
        cache = {"w1": make_rec(eps=("宗门大战",))}
        plan = B.build_plan(catalog, cache)
        self.assertEqual((plan["works"], plan["count"]), (1, 1))
        self.assertEqual(plan["skipped"], {"no_bili_match": 1})


class ApplyTest(unittest.TestCase):
    def _build(self, episodes, nfo_body=NFO_BODY, nfo_ep=1):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        meta = Path(d.name) / "meta"
        sdir = meta / REL / "Season 01"
        sdir.mkdir(parents=True)
        (sdir / ("Test - S01E%02d.nfo" % nfo_ep)).write_text(nfo_body, encoding="utf-8")
        catalog = {"works": [make_work(episodes)]}
        (meta / "catalog.json.gz").write_bytes(
            gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8")))
        return meta, catalog

    @staticmethod
    def _item(ep, name):
        return {"work_id": "w1", "title": "测试作品", "path": REL, "season": 1,
                "season_id": 123, "episodes": [{"ep": ep, "old": "第 1 集", "name": name}]}

    def test_apply_updates_catalog_and_nfo_and_is_idempotent(self):
        meta, catalog = self._build([{"ep": 1, "name": "第 1 集"},
                                     {"ep": 2, "name": "已有标题"}])
        written, nfo_written, rows = B.apply_plan(meta, catalog, [
            self._item(1, "滑板穿越成了祥瑞？"), self._item(2, "不要覆盖")])
        self.assertEqual((written, nfo_written), (1, 1))
        self.assertEqual(rows[0]["name"], "滑板穿越成了祥瑞？")
        saved = json.loads(gzip.decompress((meta / "catalog.json.gz").read_bytes()))
        eps = saved["works"][0]["seasons"][0]["episodes"]
        self.assertEqual([e["name"] for e in eps],
                         ["滑板穿越成了祥瑞？", "已有标题"])
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>滑板穿越成了祥瑞？</title>", nfo)
        written2, _, rows2 = B.apply_plan(meta, saved, [self._item(1, "滑板穿越成了祥瑞？")])
        self.assertEqual((written2, rows2), (0, []))

    def test_apply_keeps_real_nfo_title(self):
        meta, catalog = self._build(
            [{"ep": 1, "name": "第 1 集"}],
            nfo_body="<episodedetails>\n  <title>已有真实名</title>\n</episodedetails>\n")
        written, nfo_written, _ = B.apply_plan(meta, catalog, [self._item(1, "新标题")])
        self.assertEqual((written, nfo_written), (1, 0))
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("已有真实名", nfo)

    def test_apply_inserts_title_when_missing_tag(self):
        meta, catalog = self._build(
            [{"ep": 1, "name": "第 1 集"}],
            nfo_body="<episodedetails>\n  <plot>简介</plot>\n</episodedetails>\n")
        written, nfo_written, _ = B.apply_plan(meta, catalog, [self._item(1, "宗门大战")])
        self.assertEqual((written, nfo_written), (1, 1))
        nfo = (meta / REL / "Season 01" / "Test - S01E01.nfo").read_text(encoding="utf-8")
        self.assertIn("<title>宗门大战</title>", nfo)

    def test_apply_title_to_nfo_escapes_and_ignores_existing(self):
        out = B.apply_title_to_nfo("<episodedetails>\n  <title/>\n</episodedetails>\n",
                                   "甲&B 第二话")
        self.assertIn("<title>甲&amp;B 第二话</title>", out)
        self.assertIsNone(B.apply_title_to_nfo(
            "<episodedetails>\n  <title>已有</title>\n</episodedetails>\n", "新标题"))
        self.assertIsNone(B.apply_title_to_nfo("<episodedetails>\n</episodedetails>\n", ""))

    def test_merge_provenance_dedupes(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "p.json"
        rows = [{"path": REL, "work_id": "w1", "title": "测试作品", "season_id": 123,
                 "season": 1, "episode": 1, "old": "第 1 集", "name": "宗门大战",
                 "source": "bilibili"}]
        self.assertEqual(B.merge_provenance(path, rows), 1)
        self.assertEqual(B.merge_provenance(path, rows), 0)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["source"], "bilibili")


class SearchCacheTest(unittest.TestCase):
    def test_record_from_item_gates(self):
        work = make_work([{"ep": 1, "name": "第1集"}, {"ep": 2, "name": "第2集"}])
        item = {"season_id": 9, "title": "<em>测试</em>作品",
                "eps": [{"id": 1, "cover": "c1", "long_title": "甲"},
                        {"id": 2, "cover": "c2", "long_title": "乙"}]}
        rec = B.record_from_item(item, work)
        self.assertEqual((rec["season_id"], rec["eps_total"]), (9, 2))
        self.assertEqual(rec["epmap"]["1"]["long_title"], "甲")
        self.assertIsNone(B.record_from_item(dict(item, title="别的"), work))
        self.assertIsNone(B.record_from_item(dict(item, eps=item["eps"][:1]), work))

    def test_search_into_cache_only_caches_hits(self):
        catalog = {"works": [
            {"id": "w1", "title": "命中作", "path": REL,
             "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}]},
            {"id": "w2", "title": "未命中作", "path": REL,
             "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集"}]}]},
        ]}
        cache = {}

        def fake_fetch(kw, cookie):
            if kw == "命中作":
                return [{"season_id": 5, "title": "命中作",
                         "eps": [{"id": 1, "cover": "c", "long_title": "宗门大战"}]}]
            return []

        hits = B.search_into_cache(catalog, cache, 2, "cookie", sleep=lambda s: None,
                                   delay=0, fetch=fake_fetch)
        self.assertEqual([h["work_id"] for h in hits], ["w1"])
        self.assertEqual(list(cache), ["w1"])
        self.assertEqual(cache["w1"]["eps_total"], 1)


if __name__ == "__main__":
    unittest.main()
