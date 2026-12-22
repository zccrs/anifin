import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from cleanup_misplaced_sources import apply_plan, plan  # noqa: E402


def build_tree(root, work_eps=(1, 2), season=1):
    work_dir = root / "动漫" / "x" / "Show (2022)"
    season_dir = work_dir / ("Season %02d" % season)
    season_dir.mkdir(parents=True)
    episodes = []
    for ep in work_eps:
        stem = f"Show - S{season:02d}E{ep:02d}"
        (season_dir / f"{stem}.strm").write_text("url\n", encoding="utf-8")
        (season_dir / f"{stem}.nfo").write_text("<x/>", encoding="utf-8")
        episodes.append({"ep": ep, "name": f"E{ep}", "aired": "2022-01-01"})
    catalog = {"count": 1, "works": [{
        "id": "w1", "title": "Show", "path": "动漫/x/Show (2022)", "episodes": len(episodes),
        "seasons": [{"season": season, "episodes": episodes}],
    }]}
    (root / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode(), mtime=0))
    return work_dir, season_dir


def sidecar(path, season, episode):
    path.write_text(json.dumps({"season": season, "episode": episode, "sources": []}),
                    encoding="utf-8")


class CleanupMisplacedSourcesTests(unittest.TestCase):
    def test_orphan_and_duplicate_and_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir, season_dir = build_tree(root, work_eps=(1, 2), season=2)
            sidecar(work_dir / "S02E01.sources.json", 2, 1)          # misplaced
            sidecar(work_dir / "S01E09.sources.json", 1, 9)          # orphan
            sidecar(season_dir / "Show - S02E02.sources.json", 2, 2)  # already correct
            sidecar(work_dir / "S02E02.sources.json", 2, 2)          # duplicate
            actions = plan(root)
            kinds = sorted((a["action"], a["path"].name) for a in actions)
            self.assertEqual(kinds, [
                ("duplicate", "S02E02.sources.json"),
                ("move", "S02E01.sources.json"),
                ("orphan", "S01E09.sources.json"),
            ])
            moved = next(a for a in actions if a["action"] == "move")
            self.assertEqual(moved["target"].name, "Show - S02E01.sources.json")

    def test_dry_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir, _ = build_tree(root, work_eps=(1,), season=1)
            sidecar(work_dir / "S01E01.sources.json", 1, 1)
            actions = plan(root)
            stats = apply_plan(actions, dry_run=True)
            self.assertEqual(stats["move"], 1)
            self.assertTrue((work_dir / "S01E01.sources.json").exists())

    def test_apply_moves_and_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir, season_dir = build_tree(root, work_eps=(1,), season=1)
            sidecar(work_dir / "S01E01.sources.json", 1, 1)
            sidecar(work_dir / "S03E04.sources.json", 3, 4)
            actions = plan(root)
            stats = apply_plan(actions, dry_run=False)
            self.assertEqual(stats["move"], 1)
            self.assertEqual(stats["orphan"], 1)
            self.assertFalse((work_dir / "S01E01.sources.json").exists())
            self.assertFalse((work_dir / "S03E04.sources.json").exists())
            target = season_dir / "Show - S01E01.sources.json"
            self.assertTrue(target.exists())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["episode"], 1)

    def test_missing_episode_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work_dir, _ = build_tree(root, work_eps=(1,), season=1)
            sidecar(work_dir / "S01E02.sources.json", 1, 2)
            # catalog only has ep 1, so ep 2 is an orphan; add it to catalog
            catalog = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()))
            catalog["works"][0]["seasons"][0]["episodes"].append({"ep": 2, "name": "E2"})
            (root / "catalog.json.gz").write_bytes(
                gzip.compress(json.dumps(catalog, ensure_ascii=False).encode(), mtime=0))
            actions = plan(root)
            self.assertEqual(actions[0]["action"], "skip")
            self.assertEqual(actions[0]["reason"], "no episode file")


if __name__ == "__main__":
    unittest.main()
