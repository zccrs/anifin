import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import validate_bangumi_mapping as V


def _work(wid, title, year="2026", tmdb="1001", season=1, episodes=12):
    return {
        "id": wid, "title": title, "year": year, "episodes": episodes,
        "path": f"动漫/{title} ({year})",
        "seasons": [{"season": season, "episodes": [{"ep": 1}]}],
        "tmdb": tmdb,
    }


class ValidateBangumiMappingTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        (self.root / "automation").mkdir()

    def tearDown(self):
        self.td.cleanup()

    def write(self, works, index, state=None, tmdb_ids=None):
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(
            json.dumps({"count": len(works), "works": works}, ensure_ascii=False).encode()))
        (self.root / "bangumi_tmdb.json").write_text(json.dumps(index), encoding="utf-8")
        (self.root / "automation" / "bangumi-state.json").write_text(
            json.dumps({"subjects": state or {}}), encoding="utf-8")
        if tmdb_ids is not None:
            (self.root / "tmdb_ids.json").write_text(json.dumps(tmdb_ids), encoding="utf-8")

    def test_judge_accepts_matching_subject(self):
        ok, reason = V.judge(_work("w1", "某番 第二季", "2026"),
                             {"name": "某番 2nd Season", "name_cn": "某番 第二季",
                              "date": "2026-04-01", "eps": 12})
        self.assertTrue(ok, reason)

    def test_judge_rejects_year_mismatch(self):
        # 实测踩过的例子：2025 年的《画江湖之不良人》被季号匹配到 2014 年第一季
        ok, reason = V.judge(_work("w1", "画江湖之不良人", "2025"),
                             {"name": "画江湖之不良人", "name_cn": "画江湖之不良人",
                              "date": "2014-07-31", "eps": 54})
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("year"))

    def test_judge_rejects_unrelated_title(self):
        ok, reason = V.judge(_work("w1", "完全不同的作品", "2026"),
                             {"name": "ぜんぜん違う", "name_cn": "另一个标题",
                              "date": "2026-01-10", "eps": 12})
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("title"))

    def test_judge_rejects_episode_magnitude_conflict(self):
        ok, reason = V.judge(_work("w1", "某番", "2026", episodes=12),
                             {"name": "某番", "name_cn": "某番",
                              "date": "2026-01-10", "eps": 60})
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("eps"))

    def test_candidates_require_unique_season_and_single_season(self):
        works = [
            _work("w1", "某番 第二季", "2026", tmdb="1001", season=1),
            _work("w2", "另一个作品", "2026", tmdb="1002", season=1),
            _work("w3", "双季作品", "2026", tmdb="1003"),
        ]
        works[2]["seasons"].append({"season": 2, "episodes": [{"ep": 1}]})
        index = {
            "500": {"targets": [{"type": "tv", "id": 1001, "season": 1}]},
            "501": {"targets": [{"type": "tv", "id": 1001, "season": 2}]},
            "502": {"targets": [{"type": "tv", "id": 1002, "season": 1}]},
            "503": {"targets": [{"type": "tv", "id": 1002, "season": 1}]},
            "504": {"targets": [{"type": "tv", "id": 1003, "season": 1}]},
        }
        self.write(works, index)
        reverse = V.load_index(self.root)
        catalog = V.load_catalog(self.root)
        got = {w["id"]: sid for w, sid in V.candidates(self.root, catalog, reverse, {})}
        self.assertEqual(got, {"w1": "500"})

    def test_candidates_skip_works_with_curated_mapping(self):
        works = [_work("w1", "某番", "2026", tmdb="1001")]
        index = {"500": {"targets": [{"type": "tv", "id": 1001, "season": 1}]}}
        self.write(works, index, state={"777": {"work_id": "w1"}})
        reverse = V.load_index(self.root)
        self.assertEqual(V.candidates(self.root, V.load_catalog(self.root), reverse, {}), [])

    def test_candidates_skip_subject_claimed_by_sibling_work(self):
        # 兄弟条目（同名下半季）已经占用了该 subject，apply() 只能跳过，
        # 候选里不该再出现这种「接受但写不进去」的幽灵结果。
        works = [
            _work("w1", "两不疑 第二季", "2022", tmdb="1001", episodes=12),
            _work("w2", "两不疑 第二季 下部", "2023", tmdb="1001", episodes=12),
        ]
        index = {"500": {"targets": [{"type": "tv", "id": 1001, "season": 1}]}}
        self.write(works, index, state={"500": {"work_id": "w1"}})
        reverse = V.load_index(self.root)
        catalog = V.load_catalog(self.root)
        self.assertEqual(V.candidates(self.root, catalog, reverse, {}), [])

    def test_apply_skips_occupied_subject_and_writes_new(self):
        works = [_work("w1", "某番", "2026"), _work("w2", "另一番", "2026")]
        index = {}
        self.write(works, index, state={"900": {"work_id": "w9"}})
        added = V.apply(self.root, [(works[0], "900", "ok"), (works[1], "901", "ok")])
        self.assertEqual(added, 1)
        state = json.loads((self.root / "automation" / "bangumi-state.json").read_text())
        self.assertEqual(state["subjects"]["901"], {"work_id": "w2"})
        self.assertEqual(state["subjects"]["900"], {"work_id": "w9"})

    def test_plan_uses_injected_fetch(self):
        works = [_work("w1", "某番 第二季", "2026", tmdb="1001")]
        index = {"500": {"targets": [{"type": "tv", "id": 1001, "season": 1}]}}
        self.write(works, index)
        accepted, rejected = V.plan(
            self.root, Path(self.td.name) / "cache", 0, 0.6,
            fetch=lambda sid: {"name": "某番 2nd Season", "name_cn": "某番 第二季",
                               "date": "2026-04-01", "eps": 12})
        self.assertEqual(len(accepted), 1)
        self.assertEqual(rejected, [])


if __name__ == "__main__":
    unittest.main()
