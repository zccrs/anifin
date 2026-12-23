import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import cleanup_tmdb_ids as C


def _work(wid, title, year="2024", tmdb=""):
    return {"id": wid, "title": title, "year": year, "tmdb": tmdb,
            "path": f"动漫/{title} ({year})", "episodes": 12,
            "seasons": [{"season": 1, "eps": [[1, "x - S01E01"]]}]}


class CleanupTmdbIdsTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def write(self, works, tmdb_ids):
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(
            {"count": len(works), "works": works}, ensure_ascii=False).encode()))
        (self.root / "tmdb_ids.json").write_text(
            json.dumps(tmdb_ids, ensure_ascii=False), encoding="utf-8")

    def test_classify_splits_duplicate_dirty_backlog(self):
        works = [_work("w1", "某番", tmdb="111"), _work("w2", "缺 TMDB 的番", tmdb="")]
        ids = {
            "w1": {"tmdb": "111", "source": "existing"},            # 有效，保留
            "old1": {"tmdb": "111", "title": "某番", "year": "2024"},  # duplicate
            "old2": {"tmdb": "999"},                               # dirty（无 title）
            "old3": {"tmdb": "888", "title": "尚未收录的番", "year": "2026"},  # backlog
            "old4": {"tmdb": "777", "title": "缺 TMDB 的番", "year": "2024"},  # backlog + remap?
        }
        self.write(works, ids)
        rep = C.classify(C.load_catalog(self.root), C.load_ids(self.root))
        self.assertEqual([i["id"] for i in rep["duplicate"]], ["old1"])
        self.assertEqual([i["id"] for i in rep["dirty"]], ["old2"])
        self.assertEqual({i["id"] for i in rep["backlog"]}, {"old3", "old4"})
        # 同名 + 现存作品 tmdb 为空 → 只列出来，不自动改键
        self.assertEqual([i["id"] for i in rep["remap_candidates"]], ["old4"])

    def test_apply_removes_only_duplicate_and_dirty(self):
        works = [_work("w1", "某番", tmdb="111")]
        ids = {
            "w1": {"tmdb": "111"},
            "old1": {"tmdb": "111", "title": "某番"},
            "old2": {"tmdb": "999"},
            "old3": {"tmdb": "888", "title": "尚未收录的番"},
        }
        self.write(works, ids)
        rep = C.classify(C.load_catalog(self.root), C.load_ids(self.root))
        res = C.apply_cleanup(self.root, rep)
        self.assertEqual(res, {"before": 4, "after": 2, "removed": 2})
        kept = json.loads((self.root / "tmdb_ids.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(kept), ["old3", "w1"])

    def test_classify_ignores_non_dict_rows(self):
        works = [_work("w1", "某番", tmdb="111")]
        self.write(works, {"w1": {"tmdb": "111"}, "bad": "oops"})
        rep = C.classify(C.load_catalog(self.root), C.load_ids(self.root))
        self.assertEqual([i["id"] for i in rep["dirty"]], ["bad"])


if __name__ == "__main__":
    unittest.main()
