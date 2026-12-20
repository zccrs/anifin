import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import download_sources as DS
import engine


class DownloadSourcesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old_env = os.environ.get("CHASEANIME_DOWNLOAD_SOURCES_ROOT")
        os.environ["CHASEANIME_DOWNLOAD_SOURCES_ROOT"] = str(self.root)
        DS._cat_cache.update(path="", mtime=0.0, map=None)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("CHASEANIME_DOWNLOAD_SOURCES_ROOT", None)
        else:
            os.environ["CHASEANIME_DOWNLOAD_SOURCES_ROOT"] = self.old_env
        DS._cat_cache.update(path="", mtime=0.0, map=None)

    def test_per_episode_source_file(self):
        wd = self.root / "动漫" / "测试作品 (2024) {tmdb-1}" / "Season 01"
        wd.mkdir(parents=True)
        ep = {
            "schema": 1, "work_id": "w1", "title": "测试作品", "season": 1, "episode": 1,
            "default_index": 0,
            "sources": [
                {"source": "mikan_cn", "release_title": "[组] 测试 - 01 [1080p 10bit]",
                 "torrent_url": "https://x/a.torrent", "magnet": "", "score": 660},
                {"source": "dmhy", "release_title": "[组] 测试 - 01 [720p]",
                 "magnet": "magnet:?xt=urn:btih:" + "a" * 40, "score": 150},
            ],
        }
        (wd / "测试作品 S01E01.sources.json").write_text(json.dumps(ep, ensure_ascii=False), encoding="utf-8")
        defs = DS.defaults_for_work("w1", meta_dir=str(self.root), rel_path="动漫/测试作品 (2024) {tmdb-1}")
        self.assertIn((1, 1), defs)
        c = defs[(1, 1)]
        self.assertEqual(c["source"], "mikan_cn")
        self.assertEqual(c["torrent_url"], "https://x/a.torrent")
        self.assertEqual(c["ep"], 1)
        self.assertEqual(c["season"], 1)
        self.assertTrue(DS.summary("w1", meta_dir=str(self.root), rel_path="动漫/测试作品 (2024) {tmdb-1}")["ok"])

    def test_missing_file_is_empty(self):
        self.assertEqual(DS.defaults_for_work("nope", meta_dir=str(self.root), rel_path="无此作品"), {})
        self.assertFalse(DS.summary("nope", meta_dir=str(self.root), rel_path="无此作品")["ok"])

    def test_resolve_infohash_from_magnet_and_b64(self):
        h = "b" * 40
        self.assertEqual(engine._resolve_infohash({"magnet": "magnet:?xt=urn:btih:" + h}), h)
        with patch.object(engine, "infohash_of_torrent", lambda raw: "c" * 40):
            self.assertEqual(engine._resolve_infohash({"torrent_b64": "ZDQ6aW5mbw=="}), "c" * 40)


if __name__ == "__main__":
    unittest.main()
