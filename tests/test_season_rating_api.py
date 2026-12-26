import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import library


class SeasonRatingApiTest(unittest.TestCase):
    def test_season_meta_exposes_rating_provenance(self):
        work = {
            "title": "Test",
            "year": "2026",
            "seasons": [{
                "season": 1,
                "episodes": [{"ep": 1, "aired": "2026-01-01"}],
                "rating": "8.1",
                "rating_source": "anilist",
                "rating_source_id": "12345",
                "rating_raw": 81,
            }],
        }
        row = library.season_meta(work)[0]
        self.assertEqual(row["rating"], "8.1")
        self.assertEqual(row["rating_source"], "anilist")
        self.assertEqual(row["rating_source_id"], "12345")
        self.assertEqual(row["rating_raw"], 81)

    def test_season_meta_defaults_are_empty_when_no_rating(self):
        work = {"title": "Test", "year": "2026", "seasons": [{"season": 1, "episodes": []}]}
        row = library.season_meta(work)[0]
        self.assertEqual(row["rating"], "")
        self.assertEqual(row["rating_source"], "")
        self.assertEqual(row["rating_source_id"], "")
        self.assertEqual(row["rating_raw"], "")

    def test_multi_season_labels_follow_each_season(self):
        work = {
            "id": "w1", "title": "冰之城墙 第一季", "year": "2026",
            "series_id": "w1", "season_number": 1, "season_label": "第一季",
            "seasons": [
                {"season": 1, "episodes": [{"ep": 1, "aired": "2026-04-02"}]},
                {"season": 2, "episodes": [{"ep": 1, "aired": "2026-10-01"}]},
            ],
        }
        rows = library.season_meta(work)
        self.assertEqual([r["season"] for r in rows], [1, 2])
        self.assertEqual([r["title"] for r in rows], ["冰之城墙 第一季", "冰之城墙 第二季"])
        self.assertEqual([r["season_label"] for r in rows], ["第一季", "第二季"])
        self.assertEqual([r["season_number"] for r in rows], [1, 2])

        split = {
            "id": "w2", "title": "冰之城墙 第二季", "year": "2026",
            "series_id": "w1", "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 2, "episodes": [{"ep": 1}]}],
        }
        row = library.season_meta(split)[0]
        self.assertEqual((row["season"], row["season_label"], row["season_number"]),
                         (2, "第二季", 2))


if __name__ == "__main__":
    unittest.main()
