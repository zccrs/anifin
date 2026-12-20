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
        self.p = Path(self.tmp.name) / "download_sources.json"
        self.old_env = os.environ.get("CHASEANIME_DOWNLOAD_SOURCES")
        os.environ["CHASEANIME_DOWNLOAD_SOURCES"] = str(self.p)
        self._cand = patch.object(DS, "_candidates", lambda: [str(self.p)])
        self._cand.start()
        self.addCleanup(self._cand.stop)
        DS._cache.update(path="", mtime=0.0, data=None)

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("CHASEANIME_DOWNLOAD_SOURCES", None)
        else:
            os.environ["CHASEANIME_DOWNLOAD_SOURCES"] = self.old_env
        DS._cache.update(path="", mtime=0.0, data=None)

    def test_defaults_and_summary(self):
        data = {
            "schema": 1, "generated_at": "2026-12-20T00:00:00+0800",
            "works": {"w1": {"title": "测试", "seasons": {"1": {"episodes": {
                "1": {"default_index": 0, "sources": [
                    {"source": "mikan_cn", "release_title": "A - 01", "torrent_url": "https://x/a.torrent"},
                    {"source": "dmhy", "release_title": "A - 01 b", "magnet": "magnet:?xt=urn:btih:" + "a" * 40},
                ]},
            }}}}},
        }
        self.p.write_text(json.dumps(data), encoding="utf-8")
        defs = DS.defaults_for_work("w1")
        self.assertIn((1, 1), defs)
        self.assertEqual(defs[(1, 1)]["source"], "mikan_cn")
        self.assertEqual(defs[(1, 1)]["torrent_url"], "https://x/a.torrent")
        s = DS.summary()
        self.assertTrue(s["ok"])
        self.assertEqual(s["works"], 1)
        self.assertEqual(s["episodes"], 1)

    def test_missing_file_is_empty(self):
        self.assertEqual(DS.defaults_for_work("nope"), {})
        self.assertFalse(DS.summary()["ok"])

    def test_resolve_infohash_from_magnet_and_b64(self):
        h = "b" * 40
        self.assertEqual(engine._resolve_infohash({"magnet": "magnet:?xt=urn:btih:" + h}), h)
        with patch.object(engine, "infohash_of_torrent", lambda raw: "c" * 40):
            self.assertEqual(engine._resolve_infohash({"torrent_b64": "ZDQ6aW5mbw=="}), "c" * 40)


if __name__ == "__main__":
    unittest.main()
