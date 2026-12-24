import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_episode_titles_media_index as T


def _eps(n, names=None):
    out = []
    for i in range(1, n + 1):
        name = names[i - 1] if names and i - 1 < len(names) else "第%d集" % i
        out.append({"ep": i, "name": name, "plot": "p", "aired": "",
                    "rating": "", "thumb": ""})
    return out


def _write_catalog(meta, works):
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps({"works": works}, ensure_ascii=False).encode("utf-8")))


def _anime_entry(mi, aid, year, episodes, titles, bangumi=None):
    d = mi / "anime" / str(aid // 1000) / str(aid)
    d.mkdir(parents=True, exist_ok=True)
    data = {"ids": {"anilist": aid}, "season_year": year, "episodes": episodes}
    if bangumi:
        data["bangumi"] = bangumi
    (d / "index.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (d / "episodes.json").write_text(json.dumps([
        {"number": i + 1, "title": titles[i] if i < len(titles) else "",
         "air_date": "2024-01-01"}
        for i in range(episodes)
    ], ensure_ascii=False), encoding="utf-8")


def _fixture(d):
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    mi = Path(d) / "mi"
    (mi / "anime").mkdir(parents=True)
    works = [
        {"id": "w1", "title": "甲", "year": "2024", "tmdb": "501",
         "path": "动漫/2024年-冬季番/甲 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(3)}]},
        {"id": "w2", "title": "乙", "year": "2024", "tmdb": "",
         "path": "动漫/2024年-春季番/乙 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(3)}]},
        {"id": "w3", "title": "丙", "year": "2024", "tmdb": "503",
         "path": "动漫/2024年-夏季番/丙 (2024)",
         "seasons": [{"season": 2, "episodes": _eps(2)},
                     {"season": 1, "episodes": _eps(2)}]},
        {"id": "w4", "title": "丁", "year": "2024", "tmdb": "504",
         "path": "动漫/2024年-夏季番/丁 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(2)}]},
        {"id": "w5", "title": "无名作", "year": "2024", "tmdb": "",
         "path": "动漫/2024年-秋季番/无名作 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(2)}]},
        {"id": "w6", "title": "戊", "year": "2024", "tmdb": "506",
         "path": "动漫/2024年-秋季番/戊 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(2, ["真正的标题", ""])}]},
    ]
    _write_catalog(meta, works)
    (meta / "automation" / "bangumi-state.json").write_text(json.dumps(
        {"subjects": {"700": {"work_id": "w2"}}}), encoding="utf-8")
    idmap = {
        "9001": {"tmdb": 501, "bangumi": 800},
        "9002": {"tmdb": None, "bangumi": 700},
        "9003": {"tmdb": 503},
        "9004": {"tmdb": 504},
        "9006": {"tmdb": 506},
    }
    (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
    _anime_entry(mi, 9001, 2024, 3, ["Alpha", "Beta", "Gamma"])
    _anime_entry(mi, 9002, 2024, 3, ["一", "二", "三"])
    _anime_entry(mi, 9003, 2024, 2, ["X", "Y"])
    _anime_entry(mi, 9004, 2024, 2, ["Episode 1", "Episode 2"])
    _anime_entry(mi, 9005, 2024, 2, ["Title A", "Title B"],
                 bangumi={"name_cn": "无名作"})
    _anime_entry(mi, 9006, 2024, 2, ["Real 1", "Real 2"])
    (mi / "anime" / "9" / "9005").mkdir(parents=True, exist_ok=True)
    (mi / "anime" / "9" / "9005" / "index.json").write_text(
        json.dumps({"ids": {"anilist": 9005}, "season_year": 2024,
                    "episodes": 2, "bangumi": {"name_cn": "无名作"}}),
        encoding="utf-8")
    (mi / "anime" / "9" / "9005" / "episodes.json").write_text(
        json.dumps([{"number": 1, "title": "Title A"},
                    {"number": 2, "title": "Title B"}]), encoding="utf-8")
    return meta, mi


class PlaceholderTest(unittest.TestCase):
    def test_is_placeholder_name(self):
        for s in ("", "   ", "第1集", "第 12 集", "第3话", "第4話",
                  "Episode 1", "EP 2", "EP.3",
                  "第一集", "第二集", "第十一集", "第 三 集", "第二十一话"):
            self.assertTrue(T.is_placeholder_name(s), s)
        for s in ("真正的标题", "第101次告白", "Episode of Savanaclaw",
                  "S01E01", "Alpha", "第一集 上", "第N集", "三集"):
            self.assertFalse(T.is_placeholder_name(s), s)

    def test_apply_title_to_nfo_only_placeholder(self):
        tpl = ("<?xml version=\"1.0\"?>\n<episodedetails>\n"
               "  <title>第1集</title>\n  <season>1</season>\n</episodedetails>\n")
        out = T.apply_title_to_nfo(tpl, "Alpha & Omega")
        self.assertIn("<title>Alpha &amp; Omega</title>", out)
        real = tpl.replace("第1集", "真实标题")
        self.assertIsNone(T.apply_title_to_nfo(real, "Alpha"))
        # 无 title 标签时插到闭合标签前
        notag = "<episodedetails>\n  <season>1</season>\n</episodedetails>\n"
        out2 = T.apply_title_to_nfo(notag, "Alpha")
        self.assertIn("<title>Alpha</title>", out2)
        # 空 title 也补
        empty = tpl.replace("第1集", "")
        self.assertIn("<title>Alpha</title>", T.apply_title_to_nfo(empty, "Alpha"))


class PlanTest(unittest.TestCase):
    def test_plan_fills_from_tmdb_bangumi_and_title(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            res = T.plan(meta, mi)
            by_id = {it["work_id"]: it for it in res["items"]}
            self.assertEqual(set(by_id), {"w1", "w2", "w5", "w6"})
            self.assertEqual([e["name"] for e in by_id["w1"]["episodes"]],
                             ["Alpha", "Beta", "Gamma"])
            self.assertEqual(by_id["w2"]["anilist"], 9002)
            self.assertEqual([e["name"] for e in by_id["w5"]["episodes"]],
                             ["Title A", "Title B"])
            # w6 已有真实标题的集跳过、占位集补
            self.assertEqual([e["ep"] for e in by_id["w6"]["episodes"]], [2])
            # w4 的 media-index 标题也是占位 → 无填充；w3 多季跳过
            self.assertEqual(res["skipped_multi_season"], 1)
            self.assertEqual(res["count"], 9)

    def test_ambiguous_and_mismatch_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            idmap = json.loads((mi / "id-map.json").read_text(encoding="utf-8"))
            idmap["9007"] = {"tmdb": 501}
            (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
            _anime_entry(mi, 9007, 2024, 3, ["A2", "B2", "C2"])
            res = T.plan(meta, mi)
            self.assertNotIn("w1", {it["work_id"] for it in res["items"]})
            self.assertGreaterEqual(res["skipped_ambiguous"], 1)

    def test_title_fallback_requires_exact_year_and_ignored_with_mapping(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            cat = T.aired.load_catalog(meta)
            cat["works"][4]["year"] = "2025"  # w5 年份与 9005 season_year 不符
            T.aired.save_catalog(meta, cat)
            res = T.plan(meta, mi)
            self.assertNotIn("w5", {it["work_id"] for it in res["items"]})
            self.assertGreaterEqual(res["skipped_invalid"], 1)

    def test_episode_count_mismatch_and_empty_episodes_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            _anime_entry(mi, 9001, 2024, 4, ["A", "B", "C", "D"])
            res = T.plan(meta, mi)
            self.assertNotIn("w1", {it["work_id"] for it in res["items"]})

    def test_duplicate_episode_numbers_in_media_index_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            p = mi / "anime" / "9" / "9001" / "episodes.json"
            eps = json.loads(p.read_text(encoding="utf-8"))
            eps.append({"number": 1, "title": "Dup Title"})
            p.write_text(json.dumps(eps), encoding="utf-8")
            res = T.plan(meta, mi)
            by_id = {it["work_id"]: it for it in res["items"]}
            self.assertEqual([e["ep"] for e in by_id["w1"]["episodes"]], [2, 3])


class ApplyTest(unittest.TestCase):
    def test_apply_writes_catalog_nfo_and_provenance_idempotently(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            w1 = meta / "动漫/2024年-冬季番/甲 (2024)" / "Season 01"
            w1.mkdir(parents=True)
            nfo1 = w1 / "Jia - S01E01.nfo"
            nfo1.write_text("<?xml version=\"1.0\"?>\n<episodedetails>\n"
                            "  <title>第1集</title>\n  <episode>1</episode>\n"
                            "</episodedetails>\n", encoding="utf-8")
            nfo2 = w1 / "Jia - S01E02.nfo"
            nfo2.write_text("<?xml version=\"1.0\"?>\n<episodedetails>\n"
                            "  <title>原本标题</title>\n  <episode>2</episode>\n"
                            "</episodedetails>\n", encoding="utf-8")

            res = T.plan(meta, mi)
            rows = []
            applied = T.apply_plan(meta, res["items"], rows)
            self.assertEqual(applied["written"], res["count"])
            self.assertEqual(applied["nfo_written"], 1)

            cat = T.aired.load_catalog(meta)
            eps = cat["works"][0]["seasons"][0]["episodes"]
            self.assertEqual([e["name"] for e in eps], ["Alpha", "Beta", "Gamma"])
            self.assertEqual(cat["works"][5]["seasons"][0]["episodes"][0]["name"],
                             "真正的标题")
            self.assertEqual(cat["works"][5]["seasons"][0]["episodes"][1]["name"],
                             "Real 2")

            text1 = nfo1.read_text(encoding="utf-8")
            self.assertIn("<title>Alpha</title>", text1)
            self.assertNotIn("第1集", text1)
            self.assertIn("<title>原本标题</title>", nfo2.read_text(encoding="utf-8"))

            prov = meta / "provenance" / "media_index_episode_titles.json"
            self.assertEqual(T.merge_provenance(prov, rows), res["count"])
            stored = json.loads(prov.read_text(encoding="utf-8"))
            self.assertEqual({r["source"] for r in stored}, {"media-index"})
            self.assertEqual(T.merge_provenance(prov, rows), 0)

            # 幂等：第二次计划 0 条
            self.assertEqual(T.plan(meta, mi)["count"], 0)

    def test_apply_skips_missing_nfo_and_records_rows(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            res = T.plan(meta, mi)
            rows = []
            applied = T.apply_plan(meta, res["items"], rows)
            self.assertEqual(applied["nfo_written"], 0)
            self.assertEqual(len(rows), res["count"])


if __name__ == "__main__":
    unittest.main()
