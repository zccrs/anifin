import unittest
from pathlib import Path
import tempfile
from unittest import mock
import os, sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import video_store as VS
import videolayout as VL


class ExistingVideoPathTests(unittest.TestCase):
    def test_detail_map_does_not_scan_local_storage_directories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = {"title": "冰之城墙", "year": "2026", "library": "动漫"}
            folder = root / "动漫" / VL.series_folder_name(work)
            (folder / "Season 01").mkdir(parents=True)
            f = folder / "Season 01" / "冰之城墙 - S01E03.mkv"
            f.write_bytes(b"x" * 1234)
            cfg = {"video_target": {"path": "/videos", "uid": "u1"}}
            with mock.patch.object(VS.drive, "resolve",
                                   side_effect=AssertionError("detail must not inspect target")) as resolve:
                result = VS.existing_video_map(cfg, work)
            self.assertEqual(result, {})
            resolve.assert_not_called()

    def test_detail_map_does_not_list_115_target_directories(self):
        work = {"title": "冰之城墙", "year": "2026", "library": "动漫", "tmdb": "283428"}
        cfg = {"video_target": {"mount_id": "m1", "type": "115", "cid": "10",
                                "virtual": "/115网盘/视频"}}
        series = VL.series_folder_name(work)
        tree = {
            "10": [{"n": "动漫", "cid": "11"}],
            "11": [{"n": series, "cid": "12"}],
            "12": [{"n": "Season 02", "cid": "13"}],
            "13": [{"n": "冰之城墙 - S02E10.mkv", "fid": "f1", "s": 4567}],
        }
        with mock.patch.object(VS, "cookies", return_value="ck"), \
             mock.patch.object(VS.v115, "list_dir",
                               side_effect=AssertionError("detail must not list cloud directories")) as ls:
            result = VS.existing_video_map(cfg, work)
        self.assertEqual(result, {})
        ls.assert_not_called()

    def test_no_target_returns_empty(self):
        self.assertEqual(VS.existing_video_map({}, {"title": "x"}), {})


if __name__ == "__main__":
    unittest.main()
