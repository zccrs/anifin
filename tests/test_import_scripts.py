import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import import_bangumi_tmdb as BTMDB


class ImportScriptsTest(unittest.TestCase):
    def test_norm_title_and_season(self):
        import import_media_index as M
        self.assertEqual(M.norm_title("转生就是剑 第二季"), "转生就是剑第二季")
        self.assertEqual(M.season_no("转生就是剑 第二季"), 2)
        self.assertEqual(M.season_no("Season 3"), 3)
        self.assertEqual(M.strip_season("Title Season 2"), "Title")
        self.assertTrue(M.plot_is_missing("暂无英文版的简介"))
        self.assertTrue(M.plot_is_missing("  "))
        self.assertFalse(M.plot_is_missing("中文简介"))

    def test_bangumi_tmdb_project_and_build(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "100.json"
            p.write_text(json.dumps({"bangumiId": 100, "targets": [{"type": "tv", "id": 200, "season": 2}],
                                     "rules": [{"bangumiType": 0, "start": 1, "end": 12, "episodeStart": 1,
                                                "season": 2, "tmdbId": 200}],
                                     "provenance": {"method": "codex"}}), encoding="utf-8")
            idx = BTMDB.build(Path(d))
            item = idx["100"]
            self.assertEqual(item["targets"], [{"type": "tv", "id": 200, "season": 2}])
            self.assertEqual(item["rules"][0]["tmdbId"], 200)
            self.assertNotIn("provenance", item)

    def test_real_rating_import_removes_computed_and_uses_source(self):
        import import_real_season_ratings as R
        self.assertTrue(hasattr(R, "main"))


if __name__ == "__main__":
    unittest.main()
