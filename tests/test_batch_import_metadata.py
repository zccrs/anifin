import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import batch_import_metadata as B


def catalog_bytes(works):
    return gzip.compress(json.dumps({"count": len(works), "works": works},
                                    ensure_ascii=False).encode())


class BatchImportTests(unittest.TestCase):
    def test_plan_dry_run_omits_apply_and_apply_adds_it(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "builtin_meta"
            root.mkdir()
            fribb = Path(td) / "anime-list-full.json"
            fribb.write_text("[]", encoding="utf-8")
            md = Path(td) / "media-index"
            (md / "anime").mkdir(parents=True)
            btm = Path(td) / "bangumi-tmdb"
            btm.mkdir()
            steps = B.plan_steps(root, bangumi_tmdb_dir=btm, fribb_source=fribb,
                                 media_index=md, tmdb_config="/tmp/config.json",
                                 with_tmdb=True, with_cast=True, apply=False)
            scripts = [s["script"] for s in steps]
            self.assertIn("import_fribb.py", scripts)
            self.assertIn("import_media_index.py", scripts)
            self.assertIn("import_bangumi_tmdb.py", scripts)
            self.assertIn("backfill_cast_tmdb.py", scripts)
            for s in steps:
                if s["script"] == "import_bangumi_tmdb.py":
                    self.assertNotIn("--apply", s["args"])
                else:
                    self.assertNotIn("--apply", s["args"])
            applied = B.plan_steps(root, bangumi_tmdb_dir=btm, fribb_source=fribb,
                                   media_index=md, tmdb_config="/tmp/config.json",
                                   with_tmdb=True, with_cast=True, apply=True)
            by_script = {s["script"]: s for s in applied}
            self.assertIn("--apply", by_script["import_fribb.py"]["args"])
            self.assertIn("--apply", by_script["import_media_index.py"]["args"])
            self.assertIn("--apply", by_script["backfill_cast_tmdb.py"]["args"])
            # import_bangumi_tmdb writes directly to --out and has no --apply flag
            self.assertNotIn("--apply", by_script["import_bangumi_tmdb.py"]["args"])

    def test_missing_inputs_produce_no_steps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(B.plan_steps(root), [])

    def test_run_steps_invokes_runner_and_apply_records_provenance(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fribb = root / "anime-list-full.json"
            fribb.write_text("[]", encoding="utf-8")
            steps = B.plan_steps(root, fribb_source=fribb, apply=True)
            self.assertEqual(len(steps), 1)
            calls = []

            def runner(script, args):
                calls.append((script, list(args)))
                return {"returncode": 0}

            results = B.run_steps(steps, root, runner=runner)
            self.assertEqual(calls, [("import_fribb.py", steps[0]["args"])])
            self.assertIn("--apply", calls[0][1])
            entries = B.provenance_entries(steps, results, apply=True)
            self.assertEqual(entries[0]["dataset"], "fribb")
            self.assertEqual(entries[0]["license"], B.DATASETS["fribb"]["license"])
            self.assertEqual(entries[0]["source_url"], B.DATASETS["fribb"]["source_url"])
            n = B.merge_provenance(root, entries)
            self.assertEqual(n, 1)
            doc = json.loads((root / "provenance" / "datasets.json").read_text(encoding="utf-8"))
            self.assertEqual(doc["count"], 1)
            self.assertEqual(doc["entries"][0]["apply"], True)
            self.assertIn("source", doc["entries"][0])

    def test_merge_provenance_dedupes_dataset(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            B.merge_provenance(root, [{"dataset": "tmdb", "license": "old"}])
            n = B.merge_provenance(root, [{"dataset": "tmdb", "license": "new"},
                                          {"dataset": "fribb", "license": "x"}])
            self.assertEqual(n, 2)
            doc = json.loads((root / "provenance" / "datasets.json").read_text(encoding="utf-8"))
            by = {e["dataset"]: e for e in doc["entries"]}
            self.assertEqual(by["tmdb"]["license"], "new")
            self.assertIn("fribb", by)

    def test_gap_summary_counts_missing_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_path = "动漫/2026年-秋季番/示例 (2026)"
            (root / "catalog.json.gz").write_bytes(catalog_bytes([
                {"id": "a", "title": "A", "tmdb": "1", "path": work_path,
                 "seasons": [{"season": 1, "episodes": [
                     {"ep": 1, "thumb": "x.webp", "plot": "p", "aired": "2026-10-01"},
                     {"ep": 2, "thumb": "", "plot": "", "aired": ""}]}]},
                {"id": "b", "title": "B", "tmdb": "", "path": "动漫/x/B (2026)",
                 "seasons": [{"season": 1, "episodes": [{"ep": 1}]}]},
            ]))
            folder = root / work_path
            folder.mkdir(parents=True)
            (folder / "cast.json").write_text("{}", encoding="utf-8")
            gaps = B.gap_summary(root)
            self.assertEqual(gaps["works"], 2)
            self.assertEqual(gaps["no_tmdb"], 1)
            self.assertEqual(gaps["missing_cast"], 1)
            self.assertEqual(gaps["missing_fanart"], 2)
            self.assertEqual(gaps["episodes"], 3)
            self.assertEqual(gaps["missing_thumb"], 2)
            self.assertEqual(gaps["missing_plot"], 2)
            self.assertEqual(gaps["missing_aired"], 2)

    def test_failed_runner_raises(self):
        with tempfile.TemporaryDirectory() as td:
            steps = [{"dataset": "fribb", "script": "import_fribb.py", "args": []}]
            with self.assertRaisesRegex(RuntimeError, "import_fribb.py failed"):
                B.run_steps(steps, td, runner=lambda script, args: {"returncode": 2, "stderr": "boom"})


if __name__ == "__main__":
    unittest.main()
