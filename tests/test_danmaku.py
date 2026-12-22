import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import danmaku
import main


class DanmakuTest(unittest.TestCase):
    def test_sidecars_and_identity(self):
        with tempfile.TemporaryDirectory() as td:
            season = Path(td) / "Season 01"
            season.mkdir()
            path = season / "Title - S01E01.danmaku.json"
            obj = {"schema": 1, "work_id": "abc", "season": 1, "episode": 1,
                   "format": "xml", "data": "<i><d>hi</d></i>"}
            path.write_text(json.dumps(obj))
            self.assertEqual(danmaku.read(td, "abc", 1, 1), obj)
            self.assertIsNone(danmaku.read(td, "other", 1, 1))
            (season / "Other - S01E01.danmaku.json").write_text(json.dumps(obj))
            self.assertIsNone(danmaku.read(td, "abc", 1, 1))

    def test_reject_symlinks_and_wrong_season(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "work"
            season = root / "Season 01"
            season.mkdir(parents=True)
            outside = Path(td) / "outside"
            outside.write_text("{}")
            (season / "Title - S01E01.danmaku.json").symlink_to(outside)
            (season / "Title - S02E02.danmaku.json").write_text("{}")
            self.assertEqual(danmaku.files(root), {})

    def test_merged_view_preferred_for_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            view, base = Path(td) / "view", Path(td) / "base"
            for root in (view, base):
                (root / "动漫/work").mkdir(parents=True)
            with patch.object(main.ML, "META_ROOT", str(view)), patch.object(main.library, "builtin_dir", return_value=str(base)):
                self.assertEqual(main._work_metadata_root({}, {"path": "动漫/work", "local": False}),
                                 str(view / "动漫/work"))
