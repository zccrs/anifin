import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from audit_duplicate_episodes import audit, season_duplicates


class DuplicateEpisodeAuditTests(unittest.TestCase):
    def test_flags_repeated_title_and_air_date(self):
        season = {"season": 2, "episodes": [
            {"ep": 1, "name": "第一集", "aired": "2022-04-08"},
            {"ep": 2, "name": "第二集", "aired": "2022-04-15"},
            {"ep": 3, "name": "第一集", "aired": "2022-04-08"},
        ]}
        dups = season_duplicates(season)
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0]["episodes"], [1, 3])

    def test_same_title_on_different_dates_is_not_a_duplicate(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "name": "总集篇", "aired": "2022-04-08"},
            {"ep": 2, "name": "总集篇", "aired": "2022-04-15"},
        ]}
        self.assertEqual(season_duplicates(season), [])

    def test_unnamed_episodes_are_ignored(self):
        season = {"season": 1, "episodes": [
            {"ep": 1, "name": "", "aired": "2022-04-08"},
            {"ep": 2, "name": "", "aired": "2022-04-08"},
        ]}
        self.assertEqual(season_duplicates(season), [])

    def test_audit_counts_extra_episodes(self):
        catalog = {"works": [{
            "id": "w", "title": "Show", "year": "2022", "path": "动漫/x/Show",
            "seasons": [{"season": 2, "episodes": [
                {"ep": 1, "name": "A", "aired": "2022-04-08"},
                {"ep": 2, "name": "B", "aired": "2022-04-15"},
                {"ep": 3, "name": "A", "aired": "2022-04-08"},
                {"ep": 4, "name": "B", "aired": "2022-04-15"},
            ]}],
        }]}
        result = audit(catalog)
        self.assertEqual(result["work_count"], 1)
        self.assertEqual(result["duplicate_groups"], 2)
        self.assertEqual(result["extra_episodes"], 2)


if __name__ == "__main__":
    unittest.main()
