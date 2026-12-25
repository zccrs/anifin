import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import backfill_aired_media_index as A


def _eps(n, start_day=1, same_date=False):
    out = []
    for i in range(1, n + 1):
        out.append({"ep": i, "name": "第%d集" % i, "plot": "p", "aired": "", "rating": "", "thumb": ""})
    return out


def _write_catalog(meta, works):
    (meta / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps({"works": works}, ensure_ascii=False).encode("utf-8")))


def _anime_entry(mi, aid, year, episodes, dates):
    d = mi / "anime" / str(aid // 1000) / str(aid // 1000 if False else aid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "index.json").write_text(json.dumps({
        "ids": {"anilist": aid}, "titles": {"native": "t%d" % aid},
        "season_year": year, "episodes": episodes}), encoding="utf-8")
    (d / "episodes.json").write_text(json.dumps([
        {"number": i + 1, "air_date": dates[i]} for i in range(len(dates))
    ]), encoding="utf-8")


def _fixture(d):
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    mi = Path(d) / "mi"
    (mi / "anime").mkdir(parents=True)
    works = [
        {"id": "w1", "title": "甲 第二季", "year": "2025", "tmdb": "501",
         "seasons": [{"season": 2, "episodes": _eps(3)}]},
        {"id": "w2", "title": "乙", "year": "2024", "tmdb": "",
         "seasons": [{"season": 1, "episodes": _eps(3)}]},
        {"id": "w3", "title": "丙", "year": "2024", "tmdb": "503",
         "seasons": [{"season": 2, "episodes": _eps(3)},
                     {"season": 1, "episodes": _eps(3)}]},
        {"id": "w4", "title": "丁", "year": "2024", "tmdb": "504",
         "seasons": [{"season": 1, "episodes": _eps(3)}]},
    ]
    _write_catalog(meta, works)
    (meta / "automation" / "bangumi-state.json").write_text(json.dumps(
        {"subjects": {"700": {"work_id": "w2"}}}), encoding="utf-8")
    idmap = {
        "9001": {"tmdb": 501, "tmdb_type": "tv", "bangumi": 800},
        "9002": {"tmdb": None, "bangumi": 700},
        "9003": {"tmdb": 503},
        "9004": {"tmdb": 504},
    }
    (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
    _anime_entry(mi, 9001, 2025, 3, ["2025-07-06", "2025-07-13", "2025-07-20"])
    _anime_entry(mi, 9002, 2024, 3, ["2024-04-01", "2024-04-08", "2024-04-15"])
    _anime_entry(mi, 9003, 2024, 3, ["2024-01-01", "2024-01-08", "2024-01-15"])
    _anime_entry(mi, 9004, 2024, 3, ["2023-01-01", "2023-01-08", "2023-01-15"])
    return meta, mi


class AiredBackfillTest(unittest.TestCase):
    def test_plan_by_tmdb_and_bangumi(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            res = A.plan(meta, mi)
            by_id = {it["work_id"]: it for it in res["items"]}
            self.assertEqual(set(by_id), {"w1", "w2"})
            self.assertEqual([x["aired"] for x in by_id["w1"]["episodes"]],
                             ["2025-07-06", "2025-07-13", "2025-07-20"])
            self.assertEqual(by_id["w2"]["anilist"], 9002)
            # w3 多季跳过；w4 air_date 年份与作品年份不符跳过
            self.assertEqual(res["skipped_multi_season"], 1)
            self.assertEqual(res["skipped_invalid"], 1)

    def test_ambiguous_and_mismatched_candidates_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            idmap = json.loads((mi / "id-map.json").read_text(encoding="utf-8"))
            idmap["9005"] = {"tmdb": 501}
            (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
            _anime_entry(mi, 9005, 2024, 3, ["2025-07-05", "2025-07-12", "2025-07-19"])
            res = A.plan(meta, mi)
            self.assertEqual({it["work_id"] for it in res["items"]}, {"w2"})
            self.assertEqual(res["skipped_ambiguous"], 1)

    def test_apply_fills_only_empty_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            # w1 第 2 集已有日期，不能被覆盖
            cat = A.load_catalog(meta)
            cat["works"][0]["seasons"][0]["episodes"][1]["aired"] = "2025-07-14"
            A.save_catalog(meta, cat)
            res = A.plan(meta, mi)
            written = A.apply_plan(meta, res["items"])
            self.assertEqual(written, 2 + 3)
            cat2 = A.load_catalog(meta)
            eps = cat2["works"][0]["seasons"][0]["episodes"]
            self.assertEqual([e["aired"] for e in eps],
                             ["2025-07-06", "2025-07-14", "2025-07-20"])
            self.assertEqual(eps[0]["name"], "第1集")
            self.assertEqual(cat2["works"][1]["seasons"][0]["episodes"][0]["aired"], "2024-04-01")
            self.assertEqual(A.plan(meta, mi)["count"], 0)
            self.assertEqual(A.apply_plan(meta, A.plan(meta, mi)["items"]), 0)

    def test_valid_candidate_requires_complete_dates_and_count(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _fixture(d)
            self.assertIsNotNone(A.valid_candidate(mi, 9001, "2025", 3))
            self.assertIsNone(A.valid_candidate(mi, 9001, "2025", 4))
            self.assertIsNone(A.valid_candidate(mi, 9001, "2022", 3))
            # 缺一集日期
            _anime_entry(mi, 9006, 2025, 3, ["2025-07-06", "2025-07-13", ""])
            self.assertIsNone(A.valid_candidate(mi, 9006, "2025", 3))

    def test_valid_candidate_rejects_mixed_season_dates(self):
        """整季日期里混进另一季：年份越界 / 集号倒序 都要拒（2026-12-25 实测两类）。"""
        with tempfile.TemporaryDirectory() as d:
            _meta, mi = _fixture(d)
            # 药屋少女的呢喃 第二季 型：前 12 集 2025、后 12 集 2024（上一季日期）
            _anime_entry(mi, 9011, 2025, 4,
                         ["2025-01-10", "2025-01-17", "2024-01-07", "2024-01-14"])
            self.assertIsNone(A.valid_candidate(mi, 9011, "2025", 4))
            # 世界尽头的圣骑士 型：末集倒回 2022 年
            _anime_entry(mi, 9012, 2023, 3,
                         ["2023-10-07", "2023-10-14", "2022-01-03"])
            self.assertIsNone(A.valid_candidate(mi, 9012, "2023", 3))
            # 合法：同一天放出多集（非降序、同年）仍接受
            _anime_entry(mi, 9013, 2025, 3,
                         ["2025-09-04", "2025-09-04", "2025-09-04"])
            self.assertEqual(A.valid_candidate(mi, 9013, "2025", 3),
                             {1: "2025-09-04", 2: "2025-09-04", 3: "2025-09-04"})


if __name__ == "__main__":
    unittest.main()

def _anime_entry_titles(mi, aid, year, episodes, dates, titles, bangumi=None):
    d = mi / "anime" / str(aid // 1000) / str(aid)
    d.mkdir(parents=True, exist_ok=True)
    data = {
        "ids": {"anilist": aid},
        "anilist": {"id": aid, "title": titles},
        "season_year": year,
        "episodes": episodes,
    }
    if bangumi:
        data["bangumi"] = bangumi
    (d / "index.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (d / "episodes.json").write_text(json.dumps([
        {"number": i + 1, "air_date": dates[i]} for i in range(len(dates))
    ]), encoding="utf-8")


def _title_fixture(d):
    meta = Path(d) / "meta"
    (meta / "automation").mkdir(parents=True)
    (meta / "automation" / "bangumi-state.json").write_text(
        json.dumps({"subjects": {}}), encoding="utf-8")
    mi = Path(d) / "mi"
    (mi / "anime").mkdir(parents=True)
    (mi / "id-map.json").write_text("{}", encoding="utf-8")
    works = [
        {"id": "t1", "title": "无映射之一", "year": "2024", "tmdb": "",
         "path": "动漫/2024年-春季番/无映射之一 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(3)}]},
        {"id": "t2", "title": "年份不符", "year": "2025", "tmdb": "",
         "path": "动漫/2025年-冬季番/年份不符 (2025)",
         "seasons": [{"season": 1, "episodes": _eps(3)}]},
        {"id": "t3", "title": "星・空 第二季", "year": "2024", "tmdb": "",
         "path": "动漫/2024年-夏季番/星・空 第二季 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(2)}]},
        {"id": "t4", "title": "同名作", "year": "2024", "tmdb": "",
         "path": "动漫/2024年-秋季番/同名作 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(2)}]},
        {"id": "t6", "title": "九", "year": "2024", "tmdb": "",
         "path": "动漫/2024年-秋季番/九 (2024)",
         "seasons": [{"season": 1, "episodes": _eps(1)}]},
    ]
    _write_catalog(meta, works)
    _anime_entry_titles(mi, 9101, 2024, 3,
                        ["2024-04-01", "2024-04-08", "2024-04-15"],
                        {"native": "无映射之一"})
    # season_year 与作品年份差 1，但分集日期跨到 2025：标题来源须严格同年 → 拒绝
    _anime_entry_titles(mi, 9102, 2024, 3,
                        ["2024-12-30", "2025-01-06", "2025-01-13"],
                        {"native": "年份不符"})
    # 标点空白差异 + 靠 Bangumi 别名命中
    _anime_entry_titles(mi, 9103, 2024, 2,
                        ["2024-07-01", "2024-07-08"],
                        {"romaji": "Hoshi Sora S2"},
                        bangumi={"name_cn": "星 空 第二季"})
    # 同名同年同集数两个条目 → 歧义
    _anime_entry_titles(mi, 9104, 2024, 2,
                        ["2024-01-01", "2024-01-08"], {"native": "同名作"})
    _anime_entry_titles(mi, 9105, 2024, 2,
                        ["2024-02-01", "2024-02-08"], {"native": "同名作"})
    # 单字标题不参与标题回退
    _anime_entry_titles(mi, 9106, 2024, 1, ["2024-03-01"], {"native": "九"})
    return meta, mi


class TitleFallbackTest(unittest.TestCase):
    def test_title_match_fills_unmapped_works(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _title_fixture(d)
            res = A.plan(meta, mi)
            by_id = {it["work_id"]: it for it in res["items"]}
            self.assertEqual(set(by_id), {"t1", "t3"})
            self.assertEqual([x["aired"] for x in by_id["t1"]["episodes"]],
                             ["2024-04-01", "2024-04-08", "2024-04-15"])
            self.assertEqual(by_id["t3"]["anilist"], 9103)
            self.assertEqual(by_id["t3"]["path"], "动漫/2024年-夏季番/星・空 第二季 (2024)")
            # t2 标题候选 season_year 差 1 被严格同年拒绝；t4 双候选歧义；t6 单字标题不匹配
            self.assertEqual(res["skipped_ambiguous"], 1)
            self.assertEqual(res["skipped_invalid"], 1)
            self.assertEqual(res["skipped_no_candidate"], 1)
            self.assertEqual(res["title_candidate_works"], 4)

    def test_title_fallback_not_used_when_mapping_exists(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _title_fixture(d)
            cat = A.load_catalog(meta)
            cat["works"][0]["tmdb"] = "999"
            A.save_catalog(meta, cat)
            idmap = {"9201": {"tmdb": 999}}
            (mi / "id-map.json").write_text(json.dumps(idmap), encoding="utf-8")
            _anime_entry_titles(mi, 9201, 2024, 3,
                                ["2022-01-01", "2022-01-08", "2022-01-15"],
                                {"native": "无映射之一"})
            res = A.plan(meta, mi)
            self.assertEqual({it["work_id"] for it in res["items"]}, {"t3"})
            self.assertEqual(res["skipped_invalid"], 2)

    def test_apply_writes_title_source_provenance_idempotently(self):
        with tempfile.TemporaryDirectory() as d:
            meta, mi = _title_fixture(d)
            res = A.plan(meta, mi)
            rows = []
            written = A.apply_plan(meta, res["items"], rows)
            self.assertEqual(written, 5)
            prov = meta / "provenance" / "media_index_episode_aired.json"
            self.assertEqual(A.merge_provenance(prov, rows), 5)
            stored = json.loads(prov.read_text(encoding="utf-8"))
            self.assertEqual(len(stored), 5)
            self.assertEqual({r["source"] for r in stored}, {"media-index"})
            self.assertEqual({r["anilist"] for r in stored}, {9101, 9103})
            self.assertEqual({r["path"] for r in stored},
                             {"动漫/2024年-春季番/无映射之一 (2024)",
                              "动漫/2024年-夏季番/星・空 第二季 (2024)"})
            self.assertEqual(A.merge_provenance(prov, rows), 0)
            self.assertEqual(A.plan(meta, mi)["count"], 0)
