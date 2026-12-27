import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import audit_anime_sources as A


class AuditAnimeSourcesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = {"id": "anime-1", "title": "样例番", "path": "动漫/样例番",
                     "library": "动漫", "seasons": [{"season": 1,
                     "episodes": [{"ep": n} for n in range(1, 5)]}]}
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(
            {"works": [self.work, {"id": "movie", "title": "电影", "path": "电影/片", "library": "电影"}]},
            ensure_ascii=False).encode()))
        self.season = self.root / "动漫/样例番/Season 01"
        self.season.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, ep, value):
        p = self.season / f"样例番 - S01E{ep:02d}.sources.json"
        p.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return p

    def report(self, **kwargs):
        return A.audit(self.root, check_links=kwargs.get("check_links", False))

    def test_classifies_missing_empty_and_malformed_files(self):
        self.put(1, {"season": 1, "episode": 1, "sources": []})
        (self.season / "样例番 - S01E02.sources.json").write_text("{broken", encoding="utf-8")
        report = self.report()
        self.assertEqual(report["works"], 1)
        self.assertEqual(report["episodes"], 4)
        self.assertEqual(report["reason_counts"], {"无来源": 1, "来源失效": 0, "文件缺失": 2, "解析失败": 1})

    def test_valid_local_magnet_and_http_candidate_are_present(self):
        self.put(1, {"season": 1, "episode": 1,
                     "sources": [{"magnet": "magnet:?xt=urn:btih:" + "a" * 40}]})
        self.put(2, {"season": 1, "episode": 2,
                     "sources": [{"torrent_url": "https://example.invalid/one.torrent"}]})
        report = self.report()
        self.assertEqual(report["reason_counts"]["无来源"], 0)
        self.assertEqual(report["missing"], 2)

    def test_only_explicit_404_or_410_is_invalid(self):
        with patch.object(A.urllib.request, "urlopen", side_effect=A.urllib.error.HTTPError(
                "https://x", 404, "gone", {}, None)):
            self.assertEqual(A._probe_url("https://x", 0.1), "invalid")
        with patch.object(A.urllib.request, "urlopen", side_effect=A.urllib.error.HTTPError(
                "https://x", 403, "blocked", {}, None)):
            self.assertEqual(A._probe_url("https://x", 0.1), "unknown")


if __name__ == "__main__":
    unittest.main()
