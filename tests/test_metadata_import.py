from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import import_media_index as M


class ImportTest(unittest.TestCase):
    def test_ambiguous_even_with_high_score(self):
        data = {"episodes": 12, "season_year": 2024, "format": "TV", "titles": {"native": "Title"}}
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(M.choose_candidate({"year": "2024"}, [(1, data), (2, data)],
                {"season": 1, "episodes": [{}] * 12}, Path(td)))

    def test_season_directory_and_conflicting_season(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            season = root / "Season 02"
            season.mkdir()
            f = season / "Title - S02E01.nfo"
            f.write_text("<episodedetails/>")
            self.assertEqual(M.find_episode_file(root, 2, 1), f)
            data = {"episodes": 12, "titles": {"native": "Title"}}
            self.assertIsNone(M.choose_candidate({}, [(1, data)], {"season": 2}, root))
