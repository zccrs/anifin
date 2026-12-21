import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import backfill_download_sources as B


class BackfillSourcesTest(unittest.TestCase):
    def test_missing_slots_and_write_sidecar(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "动漫" / "作品 (2026)" / "Season 01"
            d.mkdir(parents=True)
            (d / "作品 - S01E01.strm").write_text("/v/placeholder/w/S01E01\n", encoding="utf-8")
            work = {"id": "w", "title": "作品", "path": "动漫/作品 (2026)",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
            slots = B.missing_slots(work, root)
            self.assertEqual(len(slots), 1)
            ok = B.write_sidecar(work, slots[0], [{"source": "mikan_cn", "release_title": "x", "episode": 1}], root)
            self.assertTrue(ok)
            out = json.loads((d / "作品 - S01E01.sources.json").read_text(encoding="utf-8"))
            self.assertEqual(out["season"], 1)
            self.assertEqual(out["episode"], 1)
            self.assertEqual(B.missing_slots(work, root), [])


if __name__ == "__main__":
    unittest.main()
