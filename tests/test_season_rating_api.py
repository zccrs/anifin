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


if __name__ == "__main__":
    unittest.main()
