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


if __name__ == "__main__":
    unittest.main()
