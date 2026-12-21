import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import split_download_sources as S


class SplitDownloadSourcesTest(unittest.TestCase):
    def test_split_writes_episode_sidecar_and_batches(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            wdir = meta / "动漫" / "测试作品 (2026)"
            sdir = wdir / "Season 01"
            sdir.mkdir(parents=True)
            (sdir / "测试作品 - S01E01.strm").write_text("/v/placeholder/w1/S01E01\n", encoding="utf-8")
            (sdir / "测试作品 - S01E01.nfo").write_text("<episodedetails><title>第1集</title></episodedetails>", encoding="utf-8")
            payload = {"schema": 1, "works": {"w1": {
                "title": "测试作品", "year": "2026", "path": "动漫/测试作品 (2026)",
                "seasons": {"1": {"episodes": {"1": {
                    "default_index": 0,
                    "sources": [{"source": "mikan_cn", "release_title": "[组] 测试作品 - 01 [1080p]",
                                 "torrent_url": "https://x/a.torrent", "score": 600}],
                }}}},
                "batches": [{"source": "mikan_cn", "release_title": "[组] 测试作品 [01-10Fin]"}],
            }}}
            src = meta / "download_sources.json"
            src.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            with patch.object(S, "META", meta), patch.object(S, "SRC", src):
                S.main()
            side = sdir / "测试作品 - S01E01.sources.json"
            self.assertTrue(side.is_file())
            obj = json.loads(side.read_text(encoding="utf-8"))
            self.assertEqual(obj["episode"], 1)
            self.assertEqual(obj["sources"][0]["source"], "mikan_cn")
            self.assertTrue((wdir / "download_sources.batches.json").is_file())
            self.assertFalse(src.exists())


if __name__ == "__main__":
    unittest.main()
