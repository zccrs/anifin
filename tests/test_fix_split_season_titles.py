import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import fix_split_season_titles as F


class FixSplitSeasonTitlesTests(unittest.TestCase):
    def test_unnumbered_first_season_gets_label_and_sibling_unchanged(self):
        works = [
            {"id": "a", "title": "胆大党", "path": "动漫/2024/胆大党"},
            {"id": "b", "title": "胆大党 第二季", "path": "动漫/2026/胆大党 第二季"},
            {"id": "c", "title": "独立作品", "path": "动漫/2024/独立作品"},
        ]
        renames = {w["id"]: (old, new) for w, old, new, _ in F.compute_renames(works)}
        self.assertEqual(renames, {"a": ("胆大党", "胆大党 第一季")})

    def test_part_marker_normalized_to_chinese_season(self):
        works = [
            {"id": "a", "title": "我爱我", "path": "p1"},
            {"id": "b", "title": "我爱我 Part 2", "path": "p2"},
            {"id": "c", "title": "我爱我 Part 1", "path": "p3"},
        ]
        renames = {w["id"]: (old, new) for w, old, new, _ in F.compute_renames(works)}
        self.assertEqual(renames["a"][1], "我爱我 第一季")
        self.assertEqual(renames["b"][1], "我爱我 第二季")
        self.assertEqual(renames["c"][1], "我爱我 第一季")

    def test_apply_updates_catalog_nfo_and_provenance(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "动漫" / "2024" / "胆大党"
            work_dir.mkdir(parents=True)
            (work_dir / "tvshow.nfo").write_text(
                "<tv><title>胆大党</title><originaltitle>Dandadan</originaltitle></tv>", encoding="utf-8")
            (root / "provenance").mkdir()
            catalog = {"count": 2, "works": [
                {"id": "a", "title": "胆大党", "path": "动漫/2024/胆大党"},
                {"id": "b", "title": "胆大党 第二季", "path": "动漫/2026/胆大党 第二季"},
            ]}
            (root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps(catalog).encode(), mtime=0))
            renames = F.compute_renames(catalog["works"])
            F.apply_renames(root, catalog, renames, apply=True)
            saved = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()))
            self.assertEqual(saved["works"][0]["title"], "胆大党 第一季")
            self.assertEqual(saved["works"][1]["title"], "胆大党 第二季")
            self.assertIn("<title>胆大党 第一季</title>", (work_dir / "tvshow.nfo").read_text(encoding="utf-8"))
            prov = json.loads((root / "provenance" / "season_titles.json").read_text(encoding="utf-8"))
            self.assertEqual(len(prov), 1)
            self.assertEqual(prov[0]["new"], "胆大党 第一季")


if __name__ == "__main__":
    unittest.main()
