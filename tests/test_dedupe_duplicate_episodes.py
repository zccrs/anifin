import gzip
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from dedupe_duplicate_episodes import (  # noqa: E402
    apply_plan,
    duplicate_groups,
    plan_catalog,
    save_catalog,
)


def catalog_with(episodes):
    return {"count": 1, "works": [{
        "id": "w1", "title": "Show", "path": "动漫/x/Show (2022)", "episodes": len(episodes),
        "seasons": [{"season": 2, "episodes": episodes}],
    }]}


class DuplicateEpisodeDedupeTests(unittest.TestCase):
    def test_duplicate_groups_require_identical_plot(self):
        season = {"season": 2, "episodes": [
            {"ep": 1, "name": "A", "aired": "2022-04-08", "plot": "p1"},
            {"ep": 2, "name": "A", "aired": "2022-04-08", "plot": "p1"},
        ]}
        self.assertEqual(len(duplicate_groups(season)), 1)
        season["episodes"][1]["plot"] = "p2"
        self.assertEqual(duplicate_groups(season), [])

    def test_duplicate_groups_ignore_placeholder_plot(self):
        season = {"season": 2, "episodes": [
            {"ep": 1, "name": "A", "aired": "2022-04-08", "plot": ""},
            {"ep": 2, "name": "A", "aired": "2022-04-08",
             "plot": "暂无英文版的简介，请添加内容帮助我们完善数据库。"},
        ]}
        self.assertEqual(len(duplicate_groups(season)), 1)

    def test_plan_keeps_lowest_episode_number(self):
        catalog = catalog_with([
            {"ep": 1, "name": "A", "aired": "2022-04-08", "plot": "p"},
            {"ep": 2, "name": "B", "aired": "2022-04-15", "plot": "q"},
            {"ep": 3, "name": "A", "aired": "2022-04-08", "plot": "p"},
            {"ep": 4, "name": "B", "aired": "2022-04-15", "plot": "q"},
        ])
        actions = plan_catalog(catalog)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["keep"], [1, 2])
        self.assertEqual(actions[0]["drop"], [3, 4])

    def test_apply_removes_episodes_and_sidecars(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = root / "动漫/x/Show (2022)/Season 02"
            season_dir.mkdir(parents=True)
            for tag in ("S02E01", "S02E02", "S02E03"):
                (season_dir / f"Show - {tag}.nfo").write_text("<x/>", encoding="utf-8")
                (season_dir / f"Show - {tag}.strm").write_text("url\n", encoding="utf-8")
            (season_dir / "w1-S02E03-tmdb.webp").write_bytes(b"webp")
            (season_dir / "w1-S02E01-tmdb.webp").write_bytes(b"webp")
            catalog = catalog_with([
                {"ep": 1, "name": "A", "aired": "2022-04-08", "plot": "p",
                 "thumb": "Season 02/w1-S02E01-tmdb.webp"},
                {"ep": 2, "name": "B", "aired": "2022-04-15", "plot": "q"},
                {"ep": 3, "name": "A", "aired": "2022-04-08", "plot": "p",
                 "thumb": "Season 02/w1-S02E03-tmdb.webp"},
            ])
            actions = plan_catalog(catalog)
            result = apply_plan(root, catalog, actions, dry_run=False)
            self.assertEqual(result["removed_episodes"], 1)
            self.assertEqual(len(result["removed_files"]), 3)
            eps = catalog["works"][0]["seasons"][0]["episodes"]
            self.assertEqual([e["ep"] for e in eps], [1, 2])
            self.assertEqual(catalog["works"][0]["episodes"], 2)
            self.assertFalse((season_dir / "Show - S02E03.nfo").exists())
            self.assertFalse((season_dir / "w1-S02E03-tmdb.webp").exists())
            self.assertTrue((season_dir / "Show - S02E01.nfo").exists())
            self.assertTrue((season_dir / "w1-S02E01-tmdb.webp").exists())

    def test_dry_run_leaves_catalog_and_files_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = root / "动漫/x/Show (2022)/Season 02"
            season_dir.mkdir(parents=True)
            (season_dir / "Show - S02E02.nfo").write_text("<x/>", encoding="utf-8")
            catalog = catalog_with([
                {"ep": 1, "name": "A", "aired": "2022-04-08", "plot": "p"},
                {"ep": 2, "name": "A", "aired": "2022-04-08", "plot": "p"},
            ])
            actions = plan_catalog(catalog)
            result = apply_plan(root, catalog, actions, dry_run=True)
            self.assertEqual(result["removed_episodes"], 1)
            self.assertEqual(len(catalog["works"][0]["seasons"][0]["episodes"]), 2)
            self.assertEqual(catalog["works"][0]["episodes"], 2)
            self.assertTrue((season_dir / "Show - S02E02.nfo").exists())

    def test_save_catalog_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = catalog_with([{"ep": 1, "name": "A", "aired": "", "plot": ""}])
            save_catalog(root, catalog)
            data = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()))
            self.assertEqual(data["count"], 1)
            self.assertEqual(data["works"][0]["id"], "w1")


if __name__ == "__main__":
    unittest.main()
