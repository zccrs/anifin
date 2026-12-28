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


    def test_batch_candidates_are_filtered_by_season_and_range(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "动漫" / "作品 (2026)" / "Season 01"
            d.mkdir(parents=True)
            for ep in (1, 2, 3):
                (d / f"作品 - S01E{ep:02d}.strm").write_text("/v/x\n", encoding="utf-8")
            work = {"id": "w", "title": "作品", "path": "动漫/作品 (2026)",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}, {"ep": 3}]}]}
            batch_range = {"source": "mikan_cn", "batch": True, "season": 1,
                           "release_title": "[组] 作品 [01-02 合集]", "magnet": "magnet:?xt=urn:btih:" + "a" * 40,
                           "episode_range": [1, 2]}
            batch_all = {"source": "dmhy", "batch": True, "season": 1,
                         "release_title": "[组] 作品 全集", "magnet": "magnet:?xt=urn:btih:" + "b" * 40,
                         "episode_range": None}
            batch_s2 = {"source": "mikan_cn", "batch": True, "season": 2,
                        "release_title": "[组] 作品 第二季 合集", "magnet": "magnet:?xt=urn:btih:" + "c" * 40,
                        "episode_range": None}
            rec = {"title": "作品", "seasons": {}, "batches": [batch_range, batch_all, batch_s2], "stats": {}}
            with patch.object(B.C, "collect_work", return_value=("w", rec)):
                r = B.define_work(work, root)
            self.assertEqual(r["written"], 3)
            e1 = json.loads((d / "作品 - S01E01.sources.json").read_text(encoding="utf-8"))
            e3 = json.loads((d / "作品 - S01E03.sources.json").read_text(encoding="utf-8"))
            self.assertEqual([s["release_title"] for s in e1["sources"]],
                             ["[组] 作品 [01-02 合集]", "[组] 作品 全集"])
            self.assertTrue(all(s["batch"] is True for s in e1["sources"]))
            self.assertTrue(all("episode" not in s for s in e1["sources"]))
            self.assertEqual(e1["sources"][0]["episode_range"], [1, 2])
            self.assertIsNone(e1["sources"][1]["episode_range"])
            self.assertEqual([s["release_title"] for s in e3["sources"]], ["[组] 作品 全集"])

    def test_write_sidecar_keeps_single_priority_and_batch_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "动漫" / "作品 (2026)" / "Season 01"
            d.mkdir(parents=True)
            (d / "作品 - S01E01.strm").write_text("/v/x\n", encoding="utf-8")
            work = {"id": "w", "title": "作品", "path": "动漫/作品 (2026)",
                    "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]}
            existing = {"schema": 1, "season": 1, "episode": 1, "sources": [
                {"source": "mikan_cn", "release_title": "[组] 作品 - 01", "episode": 1,
                 "magnet": "magnet:?xt=urn:btih:" + "d" * 40}]}
            dest = d / "作品 - S01E01.sources.json"
            dest.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
            slot = (1, 1, "作品 - S01E01", d)
            B.write_sidecar(work, slot, [
                {"source": "dmhy", "batch": True, "release_title": "[组] 作品 全集",
                 "magnet": "magnet:?xt=urn:btih:" + "e" * 40, "episode_range": None}], root)
            out = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual([s["release_title"] for s in out["sources"]],
                             ["[组] 作品 - 01", "[组] 作品 全集"])
            self.assertEqual(out["sources"][0]["episode"], 1)
            self.assertTrue(out["sources"][1]["batch"])
            self.assertNotIn("episode", out["sources"][1])


if __name__ == "__main__":
    unittest.main()
