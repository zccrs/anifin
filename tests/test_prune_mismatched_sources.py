import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from prune_mismatched_sources import apply_plan, plan  # noqa: E402


def build(root, title, year, season, episodes):
    work_dir = root / "动漫" / "2025年-冬季番" / f"{title} ({year})"
    season_dir = work_dir / f"Season {season:02d}"
    season_dir.mkdir(parents=True)
    eps = []
    for ep in episodes:
        (season_dir / f"Show - S{season:02d}E{ep:02d}.strm").write_text("url\n", encoding="utf-8")
        eps.append({"ep": ep, "name": f"E{ep}", "aired": f"{year}-01-01"})
    catalog = {"count": 1, "works": [{
        "id": "w1", "title": title, "path": f"动漫/2025年-冬季番/{title} ({year})",
        "year": str(year), "seasons": [{"season": season, "episodes": eps}],
    }]}
    (root / "catalog.json.gz").write_bytes(
        gzip.compress(json.dumps(catalog, ensure_ascii=False).encode(), mtime=0))
    (root / "automation").mkdir(exist_ok=True)
    src_auto = Path(__file__).resolve().parents[1] / "builtin_meta" / "automation"
    for name in ("video_sources.py", "meta_core.py", "bilibili_sources.py"):
        src = src_auto / name
        if src.is_file():
            (root / "automation" / name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return season_dir


def sidecar(path, season, episode, titles):
    obj = {"schema": 1, "work_id": "w1", "title": "Show", "year": "2025", "season": season,
           "episode": episode, "default_index": 0,
           "sources": [{"source": "mikan_cn", "release_title": t, "torrent_url": "u", "score": 1}
                       for t in titles]}
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


class PruneMismatchedSourcesTests(unittest.TestCase):
    def test_drops_earlier_season_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = build(root, "星辰变 第六季", 2025, 6, [7, 8])
            old = "[Group][星辰变][2018][07][1080p][GB]"
            good = "[Group][星辰变 第6季][2025][07][1080p][GB]"
            sidecar(season_dir / "Show - S06E07.sources.json", 6, 7, [old, good])
            sidecar(season_dir / "Show - S06E08.sources.json", 6, 8, [old])
            actions = plan(root)
            self.assertEqual(len(actions), 2)
            by_ep = {a["episode"]: a for a in actions}
            self.assertEqual([c["release_title"] for c in by_ep[7]["keep"]], [good])
            self.assertEqual(by_ep[8]["keep"], [])
            apply_plan(actions, dry_run=False)
            kept = json.loads((season_dir / "Show - S06E07.sources.json").read_text(encoding="utf-8"))
            self.assertEqual([c["release_title"] for c in kept["sources"]], [good])
            self.assertFalse((season_dir / "Show - S06E08.sources.json").exists())

    def test_keeps_valid_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = build(root, "星辰变 第六季", 2025, 6, [1])
            good = "[Group][星辰变 第6季][2025][01][1080p][GB]"
            sidecar(season_dir / "Show - S06E01.sources.json", 6, 1, [good])
            self.assertEqual(plan(root), [])

    def test_drops_earlier_season_without_older_release_helper(self):
        """Compatible with pinned builtin_meta where video_sources lacks older_release."""
        from types import SimpleNamespace
        from unittest.mock import patch
        import prune_mismatched_sources as PMS

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = build(root, "星辰变 第六季", 2025, 6, [7])
            old = "[Group][星辰变][2018][07][1080p][GB]"
            good = "[Group][星辰变 第6季][2025][07][1080p][GB]"
            sidecar(season_dir / "Show - S06E07.sources.json", 6, 7, [old, good])
            real_vs = PMS._rules(root)
            compat_vs = SimpleNamespace(
                season_mapping=real_vs.season_mapping,
                release_season=real_vs.release_season,
                title_season=real_vs.title_season,
                release_year=real_vs.release_year,
            )
            with patch.object(PMS, "_rules", return_value=compat_vs):
                actions = plan(root)
            self.assertEqual(len(actions), 1)
            self.assertEqual([c["release_title"] for c in actions[0]["keep"]], [good])


if __name__ == "__main__":
    unittest.main()
