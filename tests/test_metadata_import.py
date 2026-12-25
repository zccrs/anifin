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


class DownloadThumbTransportTest(unittest.TestCase):
    def test_delegates_to_tmdb_http_get_bytes(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "thumb.webp"
            with mock.patch.object(M.tmdb_http, "get_bytes",
                                   side_effect=RuntimeError("MediaIndex HTTP 404")) as gb:
                with self.assertRaises(RuntimeError) as cm:
                    M.download_thumb("https://img/still.jpg", dest)
            self.assertEqual(str(cm.exception), "MediaIndex HTTP 404")
            kwargs = gb.call_args.kwargs
            self.assertEqual(kwargs.get("label"), "MediaIndex")
            self.assertEqual(kwargs.get("max_bytes"), M.MAX_THUMB_BYTES)
            self.assertEqual(kwargs.get("attempts"), 3)
            self.assertFalse(dest.exists())
