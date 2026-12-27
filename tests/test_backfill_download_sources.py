import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import backfill_download_sources as B
import collect_download_sources as C


class BackfillSourcesTest(unittest.TestCase):
    def test_progress_report_is_written_as_json(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "progress.json"
            B.write_report(path, {"completed_works": 1, "written": 3})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"completed_works": 1, "written": 3})

    def test_mikan_mirror_is_opt_in_and_passed_to_existing_adapter(self):
        with patch.object(C.engine, "mikan_search", return_value=[]) as search:
            C.search_one({"id": "mikan_cn", "url": "https://mikanime.tv"},
                         "样例番", mikan_base_url="https://mikanani.me")
        self.assertEqual(search.call_args.kwargs["base_url"], "https://mikanani.me")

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

    def test_empty_or_malformed_sidecar_is_selected_for_refill(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "动漫" / "作品 (2026)" / "Season 01"
            d.mkdir(parents=True)
            stem = "作品 - S01E01"
            (d / f"{stem}.strm").write_text("/v/placeholder/w/S01E01\n", encoding="utf-8")
            (d / "作品 - S01E02.strm").write_text("/v/placeholder/w/S01E02\n", encoding="utf-8")
            sidecar = d / f"{stem}.sources.json"
            work = {"id": "w", "title": "作品", "path": "动漫/作品 (2026)",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}]}
            sidecar.write_text('{"sources":[]}', encoding="utf-8")
            self.assertEqual(len(B.missing_slots(work, root)), 2)
            self.assertEqual([(x[0], x[1]) for x in B.missing_slots(work, root, only_empty=True)], [(1, 1)])
            self.assertTrue(B.write_sidecar(work, B.missing_slots(work, root, only_empty=True)[0],
                                            [{"source": "dmhy", "release_title": "作品 01"}], root))
            self.assertEqual(B.missing_slots(work, root, only_empty=True), [])
            sidecar.write_text("{broken", encoding="utf-8")
            self.assertEqual(len(B.missing_slots(work, root)), 2)


if __name__ == "__main__":
    unittest.main()
