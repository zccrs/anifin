import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "deploy")]
import jf_libraries as jf
import library
import meta_fuse
import meta_layout as ML
import overlay_supervisor as supervisor
import follow_ops


REL1 = "动漫/2026年-春季番/冰之城墙 第一季 (2026) {tmdb-283428}"
REL2 = "动漫/2026年-秋季番/冰之城墙 第二季 (2026) {tmdb-283428}"
REL_SINGLE = "动漫/2026年-春季番/单季作品 (2026) {tmdb-999999}"
REL_NO_SERIES = "动漫/2026年-春季番/无系列 (2026)"


def _write_work(meta, rel, title, season, sid, tmdb, episode_file):
    root = Path(meta) / rel
    season_dir = root / f"Season {season:02d}"
    season_dir.mkdir(parents=True, exist_ok=True)
    (root / "tvshow.nfo").write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<tvshow>\n"
        f"  <title>{title}</title>\n"
        "  <year>2026</year>\n"
        f"  <tmdbid>{tmdb}</tmdbid>\n"
        f"  <series_id>{sid}</series_id>\n"
        f"  <season_number>{season}</season_number>\n"
        f"  <season_label>第{season}季</season_label>\n"
        "  <plot>系列简介</plot>\n"
        "</tvshow>\n",
        encoding="utf-8",
    )
    (season_dir / episode_file).write_text("http://real.example/stream", encoding="utf-8")


class RecordingNotifier:
    def __init__(self):
        self.events = []
        self.closed = False
        self.captured = 0

    def capture(self):
        self.captured += 1
        return True

    def inval_inode(self, path, off=0, length=0):
        self.events.append(("inode", path))

    def inval_entry(self, parent, name):
        self.events.append(("entry", parent, name))

    def inval_delete(self, parent, child, name):
        self.events.append(("delete", parent, child, name))

    def close(self):
        self.closed = True


class SeriesAggregationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.meta = self.base / "meta"
        self.meta.mkdir()
        self.overlay = self.base / "overlay"
        self.overlay.mkdir()
        self.manifest = self.overlay / "user-mounts.json"
        self.series_map = self.overlay / "user-series.json"
        self.user_lib = self.base / "user-library"
        self.user_lib.mkdir()
        _write_work(self.meta, REL1, "冰之城墙 第一季", 1, "133c5e3f9ae4", "283428",
                    "冰之城墙 第一季 - S01E01.strm")
        _write_work(self.meta, REL2, "冰之城墙 第二季", 2, "133c5e3f9ae4", "283428",
                    "冰之城墙 第二季 - S02E01.strm")
        _write_work(self.meta, REL_SINGLE, "单季作品", 1, "single123456", "999999",
                    "单季作品 - S01E01.strm")
        _write_work(self.meta, REL_NO_SERIES, "无系列", 1, "", "888888",
                    "无系列 - S01E01.strm")
        self.patchers = [
            patch.object(jf, "USER_LIBRARY_ROOT", str(self.user_lib)),
            patch.object(jf, "USER_LIB_MANIFEST", str(self.manifest)),
            patch.object(library, "_CAT_IDX", {"data": ({}, {})}),
            patch.object(library, "_CATALOG", {"data": []}),
            patch.object(library, "_TITLE_MAP", {}),
            patch.object(library, "_DUP_ALIAS", {}),
            patch.object(ML, "META_ROOT", str(self.meta)),
        ]
        for p in self.patchers:
            p.start()
            self.addCleanup(p.stop)

    def _build_map(self, allowed=None):
        allowed = allowed or [REL1, REL2, REL_SINGLE, REL_NO_SERIES]
        return jf._build_series_map(allowed, meta_dir=str(self.meta))

    def test_user_library_mirrors_quarter_series_seasons(self):
        data = self._build_map()
        self.assertEqual(data["version"], 1)
        rows = {r["dir"]: r for r in data["series"]}
        self.assertEqual(set(rows), {
            "动漫/冰之城墙 (2026)",
            "动漫/单季作品 (2026) {tmdb-999999}",
            "动漫/无系列 (2026)",
        })
        series = rows["动漫/冰之城墙 (2026)"]
        self.assertEqual(series["title"], "冰之城墙")
        self.assertEqual(series["root_path"], REL1)
        self.assertEqual(series["seasons"], {
            "Season 01": REL1 + "/Season 01",
            "Season 02": REL2 + "/Season 02",
        })
        self.assertEqual(series["series_id"], "133c5e3f9ae4")
        self.assertEqual(series["tmdb"], "283428")
        self.assertEqual(series["hide_paths"], sorted([REL1, REL2]))
        self.assertIn("<title>冰之城墙</title>", series["nfo"])
        self.assertEqual(data["hide"], sorted([REL1, REL2, REL_SINGLE, REL_NO_SERIES]))
        # Works without a multi-work series group still map their raw dirs.
        for rel, dir_rel in (
                (REL_SINGLE, "动漫/单季作品 (2026) {tmdb-999999}"),
                (REL_NO_SERIES, "动漫/无系列 (2026)")):
            simple = rows[dir_rel]
            self.assertNotIn("flat", simple)
            self.assertEqual(simple["root_path"], rel)
            self.assertEqual(simple["seasons"], {"Season 01": rel + "/Season 01"})
            self.assertEqual(simple["hide_paths"], [rel])
            self.assertIn("<title>", simple["nfo"])

    def test_followed_episode_is_projected_to_both_jellyfin_libraries(self):
        """The same STRM is visible under two distinct JF paths today."""
        episode_rel = REL1 + "/Season 01/冰之城墙 第一季 - S01E03.strm"
        Path(self.meta / episode_rel).write_text("http://stream.example/one", encoding="utf-8")
        user_map = self._build_map([REL1])
        quarter_map = jf._build_quarter_series_map(meta_dir=str(self.meta))

        with patch.object(jf, "_series_rows_payload", return_value=user_map), \
             patch.object(jf, "_quarter_rows_payload", return_value=quarter_map):
            user_path = jf.user_virtual_rel(episode_rel)
            quarter_path = jf.quarter_virtual_rel(episode_rel)
            self.assertNotEqual(user_path, quarter_path)
            self.assertEqual(jf.user_virtual_to_real(user_path), episode_rel)
            self.assertEqual(jf.quarter_rel_to_real(quarter_path), episode_rel)

    def test_user_library_exposes_all_series_seasons_for_any_followed_work(self):
        rels = [
            "动漫/2021年-冬季番/无职转生 (2021)",
            "动漫/2023年-夏季番/无职转生 (2023)",
            "动漫/2026年-夏季番/无职转生 (2026)",
        ]
        for sn, rel in enumerate(rels, 1):
            _write_work(self.meta, rel, "无职转生", sn, "94664", "94664",
                        f"无职转生 - S{sn:02d}E01.strm")
        jf._prepare_user_library([rels[2]], meta_dir=str(self.meta))
        user_map = json.loads(self.series_map.read_text())
        self.assertEqual(len(user_map["series"]), 1)
        row = user_map["series"][0]
        expected = {f"Season {sn:02d}": rel + f"/Season {sn:02d}"
                    for sn, rel in enumerate(rels, 1)}
        self.assertEqual(row["dir"], "动漫/无职转生 (2021)")
        self.assertEqual(row["seasons"], expected)
        self.assertEqual(row["hide_paths"], sorted(rels))
        self.assertEqual(jf.projected_user_rel(rels[2]), "动漫/无职转生 (2021)")
        for sn, rel in enumerate(rels, 1):
            self.assertEqual(
                jf.user_virtual_to_real(
                    f"动漫/无职转生 (2021)/Season {sn:02d}/ep.strm"),
                rel + f"/Season {sn:02d}/ep.strm")
        quarter_map = json.loads(Path(jf._quarter_series_file()).read_text())
        quarter_row = next(r for r in quarter_map["series"]
                           if r.get("seasons") == expected)
        self.assertEqual(quarter_row["seasons"], expected)

    def test_user_work_with_duplicate_season_folders_only_exposes_real_season(self):
        # The series aggregation uses the shared series map; a stale duplicate
        # Season 01 folder under the Season 02 work adds no extra target.
        duplicate = self.meta / REL2 / "Season 01"
        duplicate.mkdir()
        (duplicate / "冰之城墙 第二季 - S01E01.strm").write_text(
            "http://stale.example/stream", encoding="utf-8")
        data = self._build_map([REL2])
        self.assertEqual(len(data["series"]), 1)
        self.assertEqual(data["series"][0]["seasons"], {
            "Season 01": REL1 + "/Season 01",
            "Season 02": REL2 + "/Season 02",
        })

    def test_prepare_user_library_publishes_projection_map_and_helper(self):
        allowed = [REL1, REL2, REL_SINGLE]
        jf._prepare_user_library(allowed, meta_dir=str(self.meta))
        self.assertEqual(json.loads(self.manifest.read_text()), sorted(allowed))
        data = json.loads(self.series_map.read_text())
        self.assertEqual(jf.projected_user_rel(REL1), "动漫/冰之城墙 (2026)")
        self.assertEqual(jf.projected_user_rel(REL2), "动漫/冰之城墙 (2026)")
        self.assertEqual(jf.projected_user_rel(REL_SINGLE),
                         "动漫/单季作品 (2026) {tmdb-999999}")
        self.assertEqual(
            jf.user_virtual_to_real("动漫/冰之城墙 (2026)/Season 02/ep.strm"),
            REL2 + "/Season 02/ep.strm")
        self.assertEqual(
            jf.user_virtual_to_real("动漫/单季作品 (2026) {tmdb-999999}"), REL_SINGLE)
        qm = json.loads(Path(jf._quarter_series_file()).read_text())
        self.assertEqual(qm["view"], "quarter")
        self.assertIn("动漫/2026年-春季番/冰之城墙 (2026)",
                      {r["dir"] for r in qm["series"]})

    def test_quarter_builder_and_path_projection(self):
        spring_nfo = self.meta / REL1 / "tvshow.nfo"
        spring_nfo.write_text(
            spring_nfo.read_text(encoding="utf-8").replace(
                "<title>冰之城墙 第一季</title>", "<title>冰之城墙</title>"),
            encoding="utf-8")
        data = jf._build_quarter_series_map(meta_dir=str(self.meta))
        self.assertEqual(data["view"], "quarter")
        rows = {r["dir"]: r for r in data["series"]}
        spring = "动漫/2026年-春季番/冰之城墙 (2026)"
        autumn = "动漫/2026年-秋季番/冰之城墙 (2026)"
        self.assertEqual(set(rows), {spring, autumn})
        expected_seasons = {
            "Season 01": REL1 + "/Season 01",
            "Season 02": REL2 + "/Season 02",
        }
        self.assertEqual(rows[spring]["seasons"], expected_seasons)
        self.assertEqual(rows[autumn]["seasons"], expected_seasons)
        self.assertEqual(rows[spring]["title"], "冰之城墙 第一季")
        self.assertEqual(rows[autumn]["title"], "冰之城墙 第二季")
        self.assertEqual(rows[spring]["root_path"], REL1)
        self.assertEqual(rows[autumn]["root_path"], REL2)
        self.assertEqual(rows[spring]["hide_paths"], sorted([REL1, REL2]))
        self.assertEqual(rows[autumn]["hide_paths"], sorted([REL1, REL2]))
        self.assertIn("<title>冰之城墙 第一季</title>", rows[spring]["nfo"])
        self.assertIn("<title>冰之城墙 第二季</title>", rows[autumn]["nfo"])
        for row in rows.values():
            self.assertIn("<series_id>133c5e3f9ae4</series_id>", row["nfo"])
            self.assertNotIn("season_number", row["nfo"])
        self.assertEqual(data["hide"], sorted([REL1, REL2]))
        self.assertNotIn(REL_SINGLE, data["hide"])
        # Persist the quarter map and verify virtual -> real relation mapping.
        Path(jf._quarter_series_file()).write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(jf.quarter_rel_to_real(spring), REL1)
        self.assertEqual(jf.quarter_rel_to_real(autumn), REL2)
        self.assertEqual(jf.quarter_rel_to_real(spring + "/Season 02/ep.strm"),
                         REL2 + "/Season 02/ep.strm")
        self.assertEqual(jf.quarter_rel_to_real(autumn + "/Season 01/ep.strm"),
                         REL1 + "/Season 01/ep.strm")
        self.assertEqual(jf.quarter_rel_to_real(REL_SINGLE), REL_SINGLE)
        self.assertEqual(
            follow_ops._jf_rel_path("/media/anif/quarter-library/" + spring +
                                    "/Season 02/ep.strm"),
            REL2 + "/Season 02/ep.strm")
        self.assertEqual(
            follow_ops._jf_rel_path("/media/anif/quarter-library/" + autumn +
                                    "/Season 01/ep.strm"),
            REL1 + "/Season 01/ep.strm")
        self.assertEqual(
            follow_ops._jf_rel_path("/media/anif/quarter-library/" + autumn),
            REL2)

    def test_quarter_builder_keeps_work_path_when_entry_name_matches(self):
        rel_a = "动漫/2024年-冬季番/作品 (2024) {tmdb-777777}"
        rel_b = "动漫/2024年-春季番/作品 第二季 (2024) {tmdb-777777}"
        _write_work(self.meta, rel_a, "作品 第一季", 1, "series777", "777777", "作品 - S01E01.strm")
        _write_work(self.meta, rel_b, "作品 第二季", 2, "series777", "777777", "作品 - S02E01.strm")
        data = jf._build_quarter_series_map(meta_dir=str(self.meta), allowed=[rel_a, rel_b])
        rows = {r["dir"]: r for r in data["series"]}
        winter = "动漫/2024年-冬季番/作品 (2024)"
        spring = "动漫/2024年-春季番/作品 (2024)"
        self.assertEqual(rows[winter]["dir"], winter)
        self.assertIn(spring, rows)
        self.assertIn(rel_a, data["hide"])
        self.assertIn(rel_b, data["hide"])
        self.assertEqual(rows[winter]["root_path"], rel_a)
        expected_seasons = {
            "Season 01": rel_a + "/Season 01",
            "Season 02": rel_b + "/Season 02",
        }
        self.assertEqual(rows[winter]["seasons"], expected_seasons)
        self.assertEqual(rows[spring]["seasons"], expected_seasons)
        self.assertIn("<title>作品 第一季</title>", rows[winter]["nfo"])
        self.assertIn("<title>作品 第二季</title>", rows[spring]["nfo"])
        # Virtual dir sharing the real work path still behaves as a series root.
        Path(jf._quarter_series_file()).write_text(json.dumps(data), encoding="utf-8")
        upper = self.base / "upper_same"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=Path(jf._quarter_series_file()),
            cache_dir=self.base / "cache_same", fetch=lambda *_: None)
        self.addCleanup(fs.close_all)
        winter_names = fs.readdir("/动漫/2024年-冬季番")
        self.assertEqual(winter_names.count("作品 (2024)"), 1)
        self.assertTrue(stat.S_ISDIR(fs.getattr("/" + winter)["st_mode"]))
        root_names = fs.readdir("/" + winter)
        self.assertIn("Season 01", root_names)
        self.assertIn("Season 02", root_names)
        with self.assertRaises(meta_fuse.FuseOSError):
            fs.getattr("/" + rel_b)

    def test_quarter_fuse_view_aggregates_each_quarter_with_cross_quarter_seasons(self):
        upper = self.base / "upper_quarter"
        upper.mkdir()
        data = jf._build_quarter_series_map(meta_dir=str(self.meta))
        qmap = Path(jf._quarter_series_file())
        qmap.write_text(json.dumps(data), encoding="utf-8")
        rec = RecordingNotifier()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=qmap, cache_dir=self.base / "cache_q",
            fetch=lambda *_: None, notifier=rec, mapping_poll_interval=0.05)
        self.addCleanup(fs.close_all)
        self.assertIn("2026年-春季番", fs.readdir("/动漫"))
        self.assertIn("2026年-秋季番", fs.readdir("/动漫"))
        spring_q = fs.readdir("/动漫/2026年-春季番")
        autumn_q = fs.readdir("/动漫/2026年-秋季番")
        sdir_name = "冰之城墙 (2026)"
        self.assertIn(sdir_name, spring_q)
        self.assertNotIn("冰之城墙 第一季 (2026) {tmdb-283428}", spring_q)
        self.assertIn(sdir_name, autumn_q)
        self.assertNotIn("冰之城墙 第二季 (2026) {tmdb-283428}", autumn_q)
        for qdir, expected_title in (
                ("/动漫/2026年-春季番/" + sdir_name, "冰之城墙 第一季"),
                ("/动漫/2026年-秋季番/" + sdir_name, "冰之城墙 第二季")):
            self.assertTrue(stat.S_ISDIR(fs.getattr(qdir)["st_mode"]))
            names = fs.readdir(qdir)
            self.assertIn("Season 01", names)
            self.assertIn("Season 02", names)
            self.assertIn("tvshow.nfo", names)
            self.assertNotIn("冰之城墙 第一季 (2026) {tmdb-283428}", names)
            self.assertNotIn("冰之城墙 第二季 (2026) {tmdb-283428}", names)
            nfo = qdir + "/tvshow.nfo"
            st = fs.getattr(nfo)
            fh = fs.open(nfo, os.O_RDONLY)
            raw = fs.read(nfo, st["st_size"], 0, fh)
            fs.release(nfo, fh)
            self.assertIn(("<title>" + expected_title + "</title>").encode(), raw)
        # Either quarter entry exposes both real seasons for Jellyfin switching.
        season2 = "/动漫/2026年-春季番/" + sdir_name + "/Season 02/冰之城墙 第二季 - S02E01.strm"
        fh = fs.open(season2, os.O_RDONLY)
        self.assertEqual(fs.read(season2, 100, 0, fh), b"http://real.example/stream")
        fs.release(season2, fh)
        season1 = "/动漫/2026年-秋季番/" + sdir_name + "/Season 01/冰之城墙 第一季 - S01E01.strm"
        fh = fs.open(season1, os.O_RDONLY)
        self.assertEqual(fs.read(season1, 100, 0, fh), b"http://real.example/stream")
        fs.release(season1, fh)
        for hidden in ("/" + REL1, "/" + REL2):
            with self.assertRaises(meta_fuse.FuseOSError) as cm:
                fs.getattr(hidden)
            self.assertEqual(cm.exception.errno, mod_noent())
        # Writes inside a virtual quarter season map to the real member work path.
        new_v = "/动漫/2026年-秋季番/" + sdir_name + "/Season 02/new.mkv"
        fh = fs.create(new_v, 0o644)
        fs.write(new_v, b"quarter-data", 0, fh)
        fs.release(new_v, fh)
        self.assertEqual((upper / REL2 / "Season 02" / "new.mkv").read_bytes(), b"quarter-data")
        self.assertFalse((upper / "动漫/2026年-秋季番" / sdir_name).exists())
        self.assertIn(("entry", "动漫/2026年-秋季番/" + sdir_name + "/Season 02", "new.mkv"),
                      rec.events)
        # Updating the quarter map notifies the quarter FUSE view.
        rec.events.clear()
        data["series"][0]["nfo"] = data["series"][0]["nfo"].replace("冰之城墙", "冰之城墙改")
        qmap.write_text(json.dumps(data), encoding="utf-8")
        deadline = time.time() + 2.0
        while time.time() < deadline and not rec.events:
            time.sleep(0.05)
        self.assertTrue(any(e[0] == "entry" and e[1] == "动漫/2026年-春季番/冰之城墙 (2026)"
                            for e in rec.events))

    def test_quarter_fuse_keeps_2020_work_visible_without_episode_thumbnails(self):
        rel = "动漫/2020年-冬季番/封面目录 (2020)"
        _write_work(self.meta, rel, "封面目录", 1, "coveronly2020", "2020001",
                    "封面目录 - S01E01.strm")
        season = self.meta / rel / "Season 01"
        self.assertFalse(any(p.suffix.lower() == ".webp" for p in season.iterdir()))

        data = jf._build_quarter_series_map(meta_dir=str(self.meta))
        self.assertNotIn(rel, data["hide"])
        self.assertFalse(any(row["root_path"] == rel for row in data["series"]))
        qmap = Path(jf._quarter_series_file())
        qmap.write_text(json.dumps(data), encoding="utf-8")
        upper = self.base / "upper_2020_no_thumbs"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=qmap, cache_dir=self.base / "cache_2020_no_thumbs",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)

        qdir = "/动漫/2020年-冬季番"
        self.assertIn("封面目录 (2020)", fs.readdir(qdir))
        work = qdir + "/封面目录 (2020)"
        self.assertIn("Season 01", fs.readdir(work))
        entries = fs.readdir(work + "/Season 01")
        self.assertIn("封面目录 - S01E01.strm", entries)
        self.assertFalse(any(name.lower().endswith(".webp") for name in entries))

    def test_plan_points_user_category_library_to_category_root(self):
        (self.user_lib / "动漫" / "冰之城墙 (2026) {tmdb-283428}" / "Season 02").mkdir(parents=True)
        with patch.object(ML, "meta_quarters", return_value=[]):
            result = jf.plan(str(self.meta))
        self.assertEqual(result, [("动漫", [ML.jf_visible_path(str(self.user_lib / "动漫"))], "tvshows")])
        with patch.object(ML, "meta_quarters", return_value=["2026年-春季番", "2026年-秋季番"]):
            result = jf.plan(str(self.meta))
        self.assertIn(("2026年-四月", ["/media/anif/quarter-library/动漫/2026年-春季番"], "mixed"), result)
        self.assertIn(("2026年-十月", ["/media/anif/quarter-library/动漫/2026年-秋季番"], "mixed"), result)

    def test_fuse_view_exposes_each_followed_work_independently(self):
        upper = self.base / "upper"
        upper.mkdir()
        allowed = [REL1, REL2, REL_SINGLE]
        row = self._build_map(allowed)
        self.manifest.write_text(json.dumps(sorted(allowed)), encoding="utf-8")
        self.series_map.write_text(json.dumps(row), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            visible_manifest=self.manifest, series_map=self.series_map,
            cache_dir=self.base / "cache", fetch=lambda *_: None,
            mapping_poll_interval=0.05)
        self.addCleanup(fs.close_all)
        self.assertEqual(fs.readdir("/动漫"),
                         [".", "..", "冰之城墙 (2026)",
                          "单季作品 (2026) {tmdb-999999}"])
        series = "/动漫/冰之城墙 (2026)"
        flat = "/动漫/单季作品 (2026) {tmdb-999999}"
        self.assertIn("Season 01", fs.readdir(flat))
        self.assertIn("tvshow.nfo", fs.readdir(flat))
        self.assertTrue(stat.S_ISDIR(fs.getattr(flat + "/Season 01")["st_mode"]))
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr("/" + REL_SINGLE)
        self.assertEqual(cm.exception.errno, mod_noent())
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr("/动漫/2026年-春季番")
        self.assertEqual(cm.exception.errno, mod_noent())
        self.assertEqual(fs.readdir(series),
                         [".", "..", "Season 01", "Season 02", "tvshow.nfo"])
        season1 = fs.readdir(series + "/Season 01")
        self.assertIn("冰之城墙 第一季 - S01E01.strm", season1)
        st = fs.getattr(series + "/Season 02")
        self.assertTrue(stat.S_ISDIR(st["st_mode"]))
        nfo = series + "/tvshow.nfo"
        nst = fs.getattr(nfo)
        self.assertTrue(stat.S_ISREG(nst["st_mode"]))
        fh = fs.open(nfo, os.O_RDONLY)
        raw = fs.read(nfo, nst["st_size"], 0, fh)
        fs.release(nfo, fh)
        self.assertIn("<title>冰之城墙</title>".encode("utf-8"), raw)
        strm = series + "/Season 02/冰之城墙 第二季 - S02E01.strm"
        fh = fs.open(strm, os.O_RDONLY)
        self.assertEqual(fs.read(strm, 100, 0, fh), b"http://real.example/stream")
        fs.release(strm, fh)
        # The user-library entry mirrors the quarter series with both seasons.
        self.assertTrue(fs.getattr(series))
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr("/动漫/2026年-秋季番")
        self.assertEqual(cm.exception.errno, mod_noent())
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr(series + "/Season 03")
        self.assertEqual(cm.exception.errno, mod_noent())
        # Meta-view (no series map / manifest) keeps the quarterly directory layout.
        plain = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], cache_dir=self.base / "cache2",
            fetch=lambda *_: None)
        self.addCleanup(plain.close_all)
        self.assertIn("2026年-春季番", plain.readdir("/动漫"))
        self.assertTrue(plain.getattr("/" + REL1))
        self.assertFalse(os.path.exists(self.base / "upper" / "动漫" / "冰之城墙 (2026)"))

    def test_user_map_mirrors_quarter_series_grouping(self):
        rel3 = "动漫/2026年-冬季番/无编号同系列 (2026)"
        rel4 = "动漫/2026年-秋季番/无编号同系列 第二季 (2026)"
        _write_work(self.meta, rel3, "无编号同系列", 1, "", "900001", "S01E01.strm")
        _write_work(self.meta, rel4, "无编号同系列 第二季", 2, "", "900002", "S02E01.strm")
        for rel in (rel3, rel4):
            fp = self.meta / rel / "tvshow.nfo"
            raw = fp.read_text(encoding="utf-8").replace(
                "  <series_id></series_id>\n", "")
            raw = raw.replace("</tvshow>", "  <series_title>无编号同系列</series_title>\n</tvshow>")
            fp.write_text(raw, encoding="utf-8")
        data = self._build_map([rel3, rel4])
        self.assertEqual({row["dir"] for row in data["series"]},
                         {"动漫/无编号同系列 (2026)"})
        row = data["series"][0]
        self.assertEqual(row["seasons"], {
            "Season 01": rel3 + "/Season 01",
            "Season 02": rel4 + "/Season 02",
        })

    def test_fuse_mapped_writes_copy_up_whiteout_and_notify_virtual_paths(self):
        upper = self.base / "upper"
        upper.mkdir()
        allowed = [REL1, REL2]
        row = self._build_map(allowed)
        self.manifest.write_text(json.dumps(sorted(allowed)), encoding="utf-8")
        self.series_map.write_text(json.dumps(row), encoding="utf-8")
        rec = RecordingNotifier()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            visible_manifest=self.manifest, series_map=self.series_map,
            cache_dir=self.base / "cache", fetch=lambda *_: None,
            notifier=rec, mapping_poll_interval=0.05)
        self.addCleanup(fs.close_all)
        sdir = "/动漫/冰之城墙 (2026)"
        vrel = "动漫/冰之城墙 (2026)"
        new_path = sdir + "/Season 02/new.strm"
        fh = fs.create(new_path, 0o644)
        fs.write(new_path, b"uploaded", 0, fh)
        fs.release(new_path, fh)
        real_new = upper / REL2 / "Season 02" / "new.strm"
        self.assertEqual(real_new.read_bytes(), b"uploaded")
        self.assertFalse((upper / "动漫/冰之城墙 (2026)").exists())
        self.assertIn(("entry", vrel + "/Season 02", "new.strm"), rec.events)
        self.assertIn(("inode", vrel + "/Season 02/new.strm"), rec.events)

        # chmod/truncate on a lower mapped file copy up to the real work path.
        chmod_v = sdir + "/Season 02/冰之城墙 第二季 - S02E01.strm"
        fs.chmod(chmod_v, 0o600)
        up_file = upper / REL2 / "Season 02" / "冰之城墙 第二季 - S02E01.strm"
        self.assertEqual(up_file.stat().st_mode & 0o7777, 0o600)
        self.assertIn(("inode", vrel + "/Season 02/冰之城墙 第二季 - S02E01.strm"), rec.events)

        old_v = sdir + "/Season 02/冰之城墙 第二季 - S02E01.strm"
        fs.unlink(old_v)
        wh = upper / REL2 / "Season 02" / ".wh.冰之城墙 第二季 - S02E01.strm"
        self.assertTrue(wh.exists())
        self.assertTrue((self.meta / REL2 / "Season 02" / "冰之城墙 第二季 - S02E01.strm").exists())
        self.assertIn(("delete", vrel + "/Season 02",
                       vrel + "/Season 02/冰之城墙 第二季 - S02E01.strm",
                       "冰之城墙 第二季 - S02E01.strm"), rec.events)
        with self.assertRaises(meta_fuse.FuseOSError):
            fs.getattr(old_v)

        # Rename a virtual root file inside the series root maps to the anchor work root.
        root_file = sdir + "/extra.txt"
        fh = fs.create(root_file, 0o644)
        fs.write(root_file, b"extra", 0, fh)
        fs.release(root_file, fh)
        fs.rename(root_file, sdir + "/renamed.txt")
        self.assertTrue((upper / REL1 / "renamed.txt").exists())
        self.assertFalse((upper / REL1 / "extra.txt").exists())
        self.assertIn(("delete", vrel, vrel + "/extra.txt", "extra.txt"), rec.events)
        self.assertIn(("entry", vrel, "renamed.txt"), rec.events)

        # Writing through the virtual series tvshow.nfo is immediately visible.
        tv_path = sdir + "/tvshow.nfo"
        fh = fs.create(tv_path, 0o644)
        fs.write(tv_path, b"<tvshow><title>new root</title></tvshow>", 0, fh)
        fs.release(tv_path, fh)
        self.assertEqual((upper / REL1 / "tvshow.nfo").read_bytes(),
                         b"<tvshow><title>new root</title></tvshow>")
        nst = fs.getattr(tv_path)
        self.assertEqual(nst["st_size"], len(b"<tvshow><title>new root</title></tvshow>"))
        fh = fs.open(tv_path, os.O_RDONLY)
        self.assertEqual(fs.read(tv_path, nst["st_size"], 0, fh),
                         b"<tvshow><title>new root</title></tvshow>")
        fs.release(tv_path, fh)

        # Removing the synthetic series tvshow.nfo hides it with a real whiteout.
        fs.unlink(sdir + "/tvshow.nfo")
        self.assertTrue((upper / REL1 / ".wh.tvshow.nfo").exists())
        with self.assertRaises(meta_fuse.FuseOSError):
            fs.getattr(sdir + "/tvshow.nfo")

    def test_mapped_virtual_image_notifies_virtual_path(self):
        root = self.meta / REL1
        image = b"fake-poster-bytes"
        doc = {
            "app": "anifin", "kind": "stat", "schema": 1,
            "path": REL1 + "/poster.webp",
            "size": len(image), "mtime": 1700000000, "mode": 0o644,
            "sha256": hashlib.sha256(image).hexdigest(),
            "content_type": "image/webp",
        }
        (root / "poster.webp.anifin-stat").write_text(
            json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        upper = self.base / "upper"
        upper.mkdir()
        allowed = [REL1, REL2]
        data = self._build_map(allowed)
        self.manifest.write_text(json.dumps(sorted(allowed)), encoding="utf-8")
        self.series_map.write_text(json.dumps(data), encoding="utf-8")
        rec = RecordingNotifier()
        fetched = []

        def fetch(url, dest):
            fetched.append(url)
            Path(dest).write_bytes(image)

        state_path = self.base / "state.json"
        state_path.write_text(json.dumps({"years": {
            "2026": {"meta_repo": "anifin-meta-2026", "meta_commit": "m2026",
                     "media_repo": "anifin-media-2026", "media_commit": "x2026"},
            "common": {"meta_repo": "anifin-meta-common", "meta_commit": "mc",
                       "media_repo": "anifin-media-common", "media_commit": "xc"},
        }}), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            visible_manifest=self.manifest, series_map=self.series_map,
            cache_dir=self.base / "cache", fetch=fetch,
            state_path=str(state_path), owner="zccrs",
            notifier=rec, mapping_poll_interval=0.05)
        self.addCleanup(fs.close_all)
        sdir = "/动漫/冰之城墙 (2026)"
        self.assertIn("poster.webp", fs.readdir(sdir))
        poster = sdir + "/poster.webp"
        fh = fs.open(poster, os.O_RDONLY)
        self.assertEqual(fs.read(poster, 100, 0, fh), image)
        fs.release(poster, fh)
        self.assertTrue(fetched)
        self.assertIn(("inode", "动漫/冰之城墙 (2026)/poster.webp"),
                      rec.events)
        self.assertFalse((upper / "动漫/冰之城墙 (2026)").exists())

    def test_mapping_change_notifies_fuse(self):
        upper = self.base / "upper"
        upper.mkdir()
        allowed = [REL1, REL2]
        data = self._build_map(allowed)
        self.manifest.write_text(json.dumps(sorted(allowed)), encoding="utf-8")
        self.series_map.write_text(json.dumps(data), encoding="utf-8")
        rec = RecordingNotifier()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            visible_manifest=self.manifest, series_map=self.series_map,
            cache_dir=self.base / "cache", fetch=lambda *_: None,
            notifier=rec, mapping_poll_interval=0.05)
        self.addCleanup(fs.close_all)
        self.assertEqual(rec.events, [])
        data["series"][0]["title"] = "冰之城墙改"
        data["series"][0]["nfo"] = data["series"][0]["nfo"].replace("冰之城墙", "冰之城墙改")
        self.series_map.write_text(json.dumps(data), encoding="utf-8")
        deadline = time.time() + 2.0
        while time.time() < deadline and not rec.events:
            time.sleep(0.05)
        self.assertTrue(rec.events)
        self.assertTrue(any(e[0] == "entry" and e[1] == "动漫"
                            and e[2] == "冰之城墙 (2026)"
                            for e in rec.events))
        self.assertTrue(any(e == ("inode", "动漫") for e in rec.events))
        self.assertTrue(any(e == ("inode", "动漫/冰之城墙 (2026)/tvshow.nfo")
                            for e in rec.events))

    def test_sync_migrates_existing_quarter_library_to_quarter_view(self):
        (self.user_lib / "动漫").mkdir(parents=True, exist_ok=True)
        libs = [
            {"Name": "动漫", "Locations": ["/media/anif/user-library/动漫"], "ItemId": "u1",
             "LibraryOptions": {"EnableAutomaticSeriesGrouping": True,
                                "EnableRealtimeMonitor": True}},
            {"Name": "2026年-十月",
             "Locations": ["/media/anif/meta-view/动漫/2026年-秋季番"], "ItemId": "q1"},
        ]
        book_calls = []
        options_calls = []
        folder_reads = 0

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                nonlocal folder_reads
                folder_reads += 1
                return 200, libs
            if url.endswith("/Library/VirtualFolders/LibraryOptions"):
                options_calls.append((method, body))
                return 204, {}
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            book_calls.append((name, paths, owned_root))
            for lib in libs:
                if lib.get("Name") == name:
                    lib["Locations"] = paths
            return {"ok": True}

        with patch.object(ML, "meta_quarters",
                          return_value=["2026年-秋季番"]), \
             patch.object(jf, "plan", return_value=[
                 ("动漫", ["/media/anif/user-library/动漫"], "tvshows"),
                 ("2026年-十月", ["/media/anif/quarter-library/动漫/2026年-秋季番"], "tvshows")]), \
             patch.object(jf, "_prepare_user_library", return_value={}), \
             patch.object(jf.jelly, "_req", side_effect=fake_req), \
             patch.object(jf.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf, "order_views", return_value={"ok": True}):
            result = jf.sync("http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        self.assertIn("2026年-十月", result["names"])
        call = next(c for c in book_calls if c[0] == "2026年-十月")
        self.assertEqual(call[1], ["/media/anif/quarter-library/动漫/2026年-秋季番"])
        owned = [os.path.normpath(x) for x in call[2]]
        self.assertIn(os.path.normpath(ML.jf_visible_path(ML.META_ROOT) + "/动漫"), owned)
        self.assertIn("/media/anif/quarter-library/动漫", owned)
        qlib = next(x for x in libs if x["Name"] == "2026年-十月")
        self.assertEqual(qlib["Locations"], ["/media/anif/quarter-library/动漫/2026年-秋季番"])
        self.assertEqual(folder_reads, 2)
        self.assertEqual([call[0] for call in options_calls], ["POST"])
        posted = options_calls[0][1]
        self.assertEqual(posted["Id"], "u1")
        self.assertIs(posted["LibraryOptions"]["EnableAutomaticSeriesGrouping"], False)
        self.assertIs(posted["LibraryOptions"]["EnableRealtimeMonitor"], True)

    def test_overlay_supervisor_mounts_quarter_view_with_series_map(self):
        recorded = {}

        class FakeProc:
            def poll(self):
                return None

        def fake_popen(cmd, env=None):
            recorded["cmd"] = cmd
            return FakeProc()

        qlib = self.base / "quarter-mount"
        qmap = self.base / "quarter-series.json"
        with patch.object(supervisor, "QUARTER_LIB", qlib), \
             patch.object(supervisor, "QUARTER_SERIES", qmap), \
             patch.object(supervisor, "_QUARTER_LIB_MOUNTED", False), \
             patch.object(supervisor, "_fuse_usable", return_value=True), \
             patch.object(supervisor.subprocess, "Popen", side_effect=fake_popen), \
             patch.object(supervisor.os.path, "ismount", return_value=True):
            supervisor.sync_quarter_mounts(
                lower=str(self.meta), official=None, upper=str(self.base / "upper"))
        cmd = recorded["cmd"]
        self.assertIn("--series-map", cmd)
        self.assertIn(str(qmap), cmd)
        self.assertIn("--read-only", cmd)
        self.assertNotIn("--visible-manifest", cmd)

    def test_overlay_supervisor_passes_series_map_to_user_fuse(self):
        recorded = {}

        class FakeProc:
            def poll(self):
                return None

        def fake_popen(cmd, env=None):
            recorded["cmd"] = cmd
            return FakeProc()

        with patch.object(supervisor.subprocess, "Popen", side_effect=fake_popen), \
             patch.object(supervisor.os.path, "ismount", return_value=True):
            supervisor._mount_fuse_layer(
                str(self.meta), str(self.base / "mnt"),
                visible_manifest=str(self.manifest),
                series_map=str(self.series_map), read_only=True)
        cmd = recorded["cmd"]
        self.assertIn("--visible-manifest", cmd)
        self.assertIn("--series-map", cmd)
        self.assertIn(str(self.series_map), cmd)
        self.assertIn("--read-only", cmd)


    def _write_mushoku_part(self, rel, title, year, season_number, episodes, sid="tmdb:94664"):
        """Mirror 无职转生 metadata: one physical Season 01 dir per split work."""
        root = self.meta / rel
        season_dir = root / "Season 01"
        season_dir.mkdir(parents=True, exist_ok=True)
        fields = [
            f"  <title>{title}</title>",
            f"  <year>{year}</year>",
            "  <tmdbid>94664</tmdbid>",
            "  <series_title>无职转生</series_title>",
            "  <season_number>%d</season_number>" % season_number,
        ]
        if sid:
            fields.append(f"  <series_id>{sid}</series_id>")
        (root / "tvshow.nfo").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<tvshow>\n" + "\n".join(fields) + "\n</tvshow>\n",
            encoding="utf-8")
        for name in episodes:
            (season_dir / name).write_text(
                "http://real.example/" + name, encoding="utf-8")

    def _write_mushoku_part_with_nfos(self, rel, title, year, season_number, count):
        """Write a split work whose physical Season 01 NFOs still say season=1."""
        root = self.meta / rel
        season_dir = root / "Season 01"
        season_dir.mkdir(parents=True, exist_ok=True)
        (root / "tvshow.nfo").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<tvshow>\n"
            f"  <title>{title}</title>\n"
            f"  <year>{year}</year>\n"
            "  <tmdbid>94664</tmdbid>\n"
            "  <series_title>无职转生</series_title>\n"
            f"  <season_number>{season_number}</season_number>\n"
            "  <series_id>tmdb:94664</series_id>\n"
            "</tvshow>\n",
            encoding="utf-8")
        for ep in range(1, count + 1):
            stem = f"{title} - S01E{ep:02d}"
            (season_dir / (stem + ".strm")).write_text(
                "http://real.example/" + stem, encoding="utf-8")
            (season_dir / (stem + ".nfo")).write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<episodedetails>\n"
                f"  <title>第{ep}话</title>\n"
                f"  <episode>{ep}</episode>\n"
                "  <season>1</season>\n"
                "  <aired>2023-07-02</aired>\n"
                "</episodedetails>\n",
                encoding="utf-8")
        return rel

    def test_quarter_virtual_episode_nfo_renumbers_merged_season_parts(self):
        # Jellyfin reads episode NFO <season>/<episode>; the virtual season view
        # must renumber split parts consistently without mutating source NFOs.
        import re
        s1 = self._write_mushoku_part_with_nfos(
            "动漫/2021年-冬季番/无职转生～到了异世界就拿出真本事～ (2021)",
            "无职转生", "2021", 1, 11)
        s2a = self._write_mushoku_part_with_nfos(
            "动漫/2023年-夏季番/无职转生 第二季 ～到了异世界就拿出真本事～ (2023)",
            "无职转生 第二季", "2023", 2, 13)
        s2b = self._write_mushoku_part_with_nfos(
            "动漫/2024年-春季番/无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分 (2024)",
            "无职转生 第二季 第2部分", "2024", 2, 12)
        s3 = self._write_mushoku_part_with_nfos(
            "动漫/2026年-夏季番/无职转生 第三季 ～到了异世界就拿出真本事～ (2026)",
            "无职转生 第三季", "2026", 3, 14)
        data = jf._build_quarter_series_map(
            meta_dir=str(self.meta), allowed=[s1, s2a, s2b, s3])
        qmap = Path(jf._quarter_series_file())
        qmap.write_text(json.dumps(data), encoding="utf-8")
        upper = self.base / "upper_mushoku_nfo"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=qmap, cache_dir=self.base / "cache_mushoku_nfo",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)

        def read_text(vpath):
            st = fs.getattr(vpath)
            fh = fs.open(vpath, os.O_RDONLY)
            try:
                return fs.read(vpath, st["st_size"] + 1, 0, fh).decode("utf-8")
            finally:
                fs.release(vpath, fh)

        for row in data["series"]:
            base = "/" + row["dir"]
            names = {sn: fs.readdir(base + "/" + sn) for sn in ("Season 01", "Season 02", "Season 03")}
            expected = {
                "Season 01": 1,
                "Season 02": 2,
                "Season 03": 3,
            }
            for sn, vsn in expected.items():
                nfos = [n for n in names[sn] if n.lower().endswith(".nfo")]
                seen = {}
                for name in nfos:
                    text = read_text(base + "/" + sn + "/" + name)
                    season = int(re.search(r"<season>\s*(\d+)\s*</season>", text).group(1))
                    ep = int(re.search(r"<episode>\s*(\d+)\s*</episode>", text).group(1))
                    self.assertEqual(season, vsn, (row["dir"], sn, name, text))
                    seen[name] = ep
                if sn == "Season 01":
                    self.assertEqual(sorted(seen.values()), list(range(1, 12)))
                elif sn == "Season 03":
                    self.assertEqual(sorted(seen.values()), list(range(1, 15)))
                else:
                    self.assertEqual(len(nfos), 25)
                    self.assertEqual(sorted(seen.values()), list(range(1, 26)))
                    part1 = sorted(ep for name, ep in seen.items() if "第2部分" not in name)
                    part2 = sorted(ep for name, ep in seen.items() if "第2部分" in name)
                    self.assertEqual(part1, list(range(1, 14)))
                    self.assertEqual(part2, list(range(14, 26)))

        # Source metadata NFOs stay untouched (season=1 / episode=1..N).
        for rel, title, n in ((s1, "无职转生", 11),
                              (s2a, "无职转生 第二季", 13),
                              (s2b, "无职转生 第二季 第2部分", 12),
                              (s3, "无职转生 第三季", 14)):
            src = (self.meta / rel / "Season 01"
                   / f"{title} - S01E01.nfo").read_text(encoding="utf-8")
            self.assertIn("<season>1</season>", src)
            self.assertIn("<episode>1</episode>", src)

        # Writing a virtual episode NFO copies up to the owning real part dir;
        # reads still derive the virtual season/episode for Jellyfin.
        applied = "/" + data["series"][0]["dir"] + "/Season 02/无职转生 第二季 第2部分 - S01E12.nfo"
        fh = fs.open(applied, os.O_WRONLY | os.O_TRUNC)
        fs.write(applied, b"<episodedetails><title>edited</title></episodedetails>",
                 0, fh)
        fs.release(applied, fh)
        upper_nfo = upper / s2b / "Season 01" / "无职转生 第二季 第2部分 - S01E12.nfo"
        self.assertTrue(upper_nfo.is_file())
        self.assertFalse((upper / s2a / "Season 01"
                          / "无职转生 第二季 第2部分 - S01E12.nfo").exists())
        derived = read_text(applied)
        self.assertIn("<season>2</season>", derived)
        self.assertIn("<episode>25</episode>", derived)

    def test_quarter_season_parts_order_by_release_season_not_unicode(self):
        # Unicode puts 夏 < 春; split parts in one year must follow broadcast order.
        s1 = self._write_mushoku_part_with_nfos(
            "动漫/2021年-冬季番/无职转生～到了异世界就拿出真本事～ (2021)",
            "无职转生", "2021", 1, 1)
        spring = self._write_mushoku_part_with_nfos(
            "动漫/2023年-春季番/无职转生 第二季 前半 (2023)",
            "无职转生 第二季 前半", "2023", 2, 1)
        summer = self._write_mushoku_part_with_nfos(
            "动漫/2023年-夏季番/无职转生 第二季 后半 (2023)",
            "无职转生 第二季 后半", "2023", 2, 1)
        self.assertLess(summer + "/Season 01", spring + "/Season 01")
        data = jf._build_quarter_series_map(
            meta_dir=str(self.meta), allowed=[s1, spring, summer])
        self.assertTrue(data["series"])
        for row in data["series"]:
            self.assertEqual(row["seasons"]["Season 02"],
                             [spring + "/Season 01", summer + "/Season 01"])
        qmap = Path(jf._quarter_series_file())
        qmap.write_text(json.dumps(data), encoding="utf-8")
        upper = self.base / "upper_part_order"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=qmap, cache_dir=self.base / "cache_part_order",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)
        base = "/" + data["series"][0]["dir"] + "/Season 02/"
        for name, want in (("无职转生 第二季 前半 - S01E01.nfo", 1),
                           ("无职转生 第二季 后半 - S01E01.nfo", 2)):
            st = fs.getattr(base + name)
            fh = fs.open(base + name, os.O_RDONLY)
            try:
                text = fs.read(base + name, st["st_size"] + 1, 0, fh).decode("utf-8")
            finally:
                fs.release(base + name, fh)
            self.assertIn(f"<episode>{want}</episode>", text)
            self.assertIn("<season>2</season>", text)

    def _mushoku_fixture(self):
        # 212bcb8bcc2f (2021 S1) originally had empty series_id/title/tmdb;
        # the 2021 year catalog/NFO now supplies tmdb + series_title + season_number.
        # Here S1 omits series_id to prove grouping via tmdb/series_title as well.
        s1 = "动漫/2021年-冬季番/无职转生～到了异世界就拿出真本事～ (2021)"
        s2a = "动漫/2023年-夏季番/无职转生 第二季 ～到了异世界就拿出真本事～ (2023)"
        s2b = "动漫/2024年-春季番/无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分 (2024)"
        s3 = "动漫/2026年-夏季番/无职转生 第三季 ～到了异世界就拿出真本事～ (2026)"
        self._write_mushoku_part(
            s1, "无职转生～到了异世界就拿出真本事～", "2021", 1,
            ["无职转生 - S01E01.strm"], sid="")
        self._write_mushoku_part(
            s2a, "无职转生 第二季 ～到了异世界就拿出真本事～", "2023", 2,
            ["无职转生 第二季 - S01E01.strm", "无职转生 第二季 - S01E13.strm"])
        self._write_mushoku_part(
            s2b, "无职转生 第二季 ～到了异世界就拿出真本事～ 第2部分", "2024", 2,
            ["无职转生 第二季 第2部分 - S01E14.strm", "无职转生 第二季 第2部分 - S01E25.strm"])
        self._write_mushoku_part(
            s3, "无职转生 第三季 ～到了异世界就拿出真本事～", "2026", 3,
            ["无职转生 第三季 - S01E01.strm"])
        return s1, s2a, s2b, s3

    def test_quarter_aggregation_merges_same_season_parts_for_all_three_seasons(self):
        # c_apz6ti / c81a32f: S2 part 1 + part 2 both carry season_number=2;
        # a season-number collision must merge into Season 02, not drop the group.
        s1, s2a, s2b, s3 = self._mushoku_fixture()
        data = jf._build_quarter_series_map(
            meta_dir=str(self.meta), allowed=[s1, s2a, s2b, s3])
        rows = {r["dir"]: r for r in data["series"]}
        quarters = {
            "动漫/2021年-冬季番/无职转生 (2021)",
            "动漫/2023年-夏季番/无职转生 (2021)",
            "动漫/2024年-春季番/无职转生 (2021)",
            "动漫/2026年-夏季番/无职转生 (2021)",
        }
        self.assertEqual(set(rows), quarters)
        expected_s2 = [s2a + "/Season 01", s2b + "/Season 01"]
        for qdir, row in rows.items():
            self.assertEqual(set(row["seasons"]), {"Season 01", "Season 02", "Season 03"})
            self.assertEqual(row["seasons"]["Season 01"], s1 + "/Season 01")
            self.assertEqual(row["seasons"]["Season 02"], expected_s2)
            self.assertEqual(row["seasons"]["Season 03"], s3 + "/Season 01")
            self.assertEqual(row["series_id"], "tmdb:94664")
            self.assertEqual(row["hide_paths"], sorted([s1, s2a, s2b, s3]))
        self.assertEqual(data["hide"], sorted([s1, s2a, s2b, s3]))
        Path(jf._quarter_series_file()).write_text(json.dumps(data), encoding="utf-8")
        entry = "动漫/2023年-夏季番/无职转生 (2021)"
        part2_ep = "无职转生 第二季 第2部分 - S01E25.strm"
        virtual_part2 = "无职转生 第二季 第2部分 - S02E04.strm"
        self.assertEqual(jf.quarter_rel_to_real(entry + "/Season 02/" + virtual_part2),
                         s2b + "/Season 01/" + part2_ep)
        self.assertEqual(jf.quarter_rel_to_real(entry + "/Season 02/" + part2_ep),
                         s2b + "/Season 01/" + part2_ep)
        self.assertEqual(
            follow_ops._jf_rel_path("/media/anif/quarter-library/" + entry +
                                    "/Season 02/" + virtual_part2),
            s2b + "/Season 01/" + part2_ep)
        self.assertEqual(jf.quarter_virtual_rel(s2b + "/Season 01/" + part2_ep),
                         "动漫/2024年-春季番/无职转生 (2021)/Season 02/" + virtual_part2)

    def test_quarter_fuse_view_switches_all_three_seasons_from_any_entry(self):
        # c_apz6ti: every entry exposes Season 01/02/03 and Season 02 merges
        # both 2023/2024 part directories into one browsable season.
        s1, s2a, s2b, s3 = self._mushoku_fixture()
        data = jf._build_quarter_series_map(
            meta_dir=str(self.meta), allowed=[s1, s2a, s2b, s3])
        qmap = Path(jf._quarter_series_file())
        qmap.write_text(json.dumps(data), encoding="utf-8")
        upper = self.base / "upper_mushoku"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=qmap, cache_dir=self.base / "cache_mushoku",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)
        entries = [r["dir"] for r in data["series"]]
        self.assertEqual(len(entries), 4)
        for virtual in entries:
            self.assertIn("Season 01", fs.readdir("/" + virtual))
            self.assertIn("Season 02", fs.readdir("/" + virtual))
            self.assertIn("Season 03", fs.readdir("/" + virtual))
            s2 = "/" + virtual + "/Season 02"
            self.assertTrue(stat.S_ISDIR(fs.getattr(s2)["st_mode"]))
            names = fs.readdir(s2)
            self.assertIn("无职转生 第二季 - S02E01.strm", names)
            self.assertIn("无职转生 第二季 - S02E02.strm", names)
            self.assertIn("无职转生 第二季 第2部分 - S02E03.strm", names)
            self.assertIn("无职转生 第二季 第2部分 - S02E04.strm", names)
            for rel, expect in (
                    ("/" + virtual + "/Season 01/无职转生 - S01E01.strm",
                     "http://real.example/无职转生 - S01E01.strm"),
                    (s2 + "/无职转生 第二季 - S02E01.strm",
                     "http://real.example/无职转生 第二季 - S01E01.strm"),
                    (s2 + "/无职转生 第二季 第2部分 - S02E04.strm",
                     "http://real.example/无职转生 第二季 第2部分 - S01E25.strm"),
                    ("/" + virtual + "/Season 03/无职转生 第三季 - S01E01.strm",
                     "http://real.example/无职转生 第三季 - S01E01.strm")):
                st = fs.getattr(rel)
                fh = fs.open(rel, os.O_RDONLY)
                self.assertEqual(fs.read(rel, st["st_size"], 0, fh).decode(), expect)
                fs.release(rel, fh)
        for hidden in (s1, s2a, s2b, s3):
            with self.assertRaises(meta_fuse.FuseOSError) as cm:
                fs.getattr("/" + hidden)
            self.assertEqual(cm.exception.errno, mod_noent())
        # Writes inside a merged season land in the real part directory.
        part2_file = "无职转生 第二季 第2部分 - S01E25.strm"
        part2_virtual = "无职转生 第二季 第2部分 - S02E04.strm"
        new_v = "/" + entries[0] + "/Season 02/" + part2_virtual
        fh = fs.open(new_v, os.O_WRONLY | os.O_TRUNC)
        fs.write(new_v, b"http://updated.example/part2", 0, fh)
        fs.release(new_v, fh)
        self.assertEqual(
            (upper / s2b / "Season 01" / part2_file).read_bytes(),
            b"http://updated.example/part2")
        self.assertFalse((upper / s2a / "Season 01" / part2_file).exists())

    def test_s1_part2_merges_into_23_episode_season(self):
        import re
        s1 = self._write_mushoku_part_with_nfos(
            "动漫/2021年-冬季番/无职转生～到了异世界就拿出真本事～ (2021)",
            "无职转生", "2021", 1, 11)
        s1b = self._write_mushoku_part_with_nfos(
            "动漫/2021年-秋季番/无职转生～到了异世界就拿出真本事～ 第2部分 (2021)",
            "无职转生 第2部分", "2021", 1, 12)
        data = jf._build_quarter_series_map(
            meta_dir=str(self.meta), allowed=[s1, s1b])
        self.assertTrue(data["series"])
        rows = data["series"]
        for row in rows:
            self.assertEqual(sorted(row["seasons"].keys()), ["Season 01"])
            self.assertEqual(row["seasons"]["Season 01"], [s1 + "/Season 01", s1b + "/Season 01"])
        user = jf._build_series_map([s1], meta_dir=str(self.meta))
        self.assertTrue(user["series"])
        urow = user["series"][0]
        self.assertEqual(urow["seasons"], {"Season 01": [s1 + "/Season 01", s1b + "/Season 01"]})
        qmap = Path(jf._quarter_series_file())
        qmap.write_text(json.dumps(data), encoding="utf-8")
        upper = self.base / "upper_s1_part2"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=upper,
            series_map=qmap, cache_dir=self.base / "cache_s1_part2",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)
        row = rows[0]
        base = "/" + row["dir"] + "/Season 01"
        names = fs.readdir(base)
        ep_names = [n for n in names if n.lower().endswith(".strm")]
        self.assertEqual(len(ep_names), 23)
        self.assertIn("无职转生 - S01E11.strm", names)
        self.assertIn("无职转生 第2部分 - S01E12.strm", names)
        seen = {}
        for name in [n for n in names if n.lower().endswith(".nfo")]:
            st = fs.getattr(base + "/" + name)
            fh = fs.open(base + "/" + name, os.O_RDONLY)
            try:
                text = fs.read(base + "/" + name, st["st_size"] + 1, 0, fh).decode("utf-8")
            finally:
                fs.release(base + "/" + name, fh)
            sn = int(re.search(r"<season>\s*(\d+)\s*</season>", text).group(1))
            ep = int(re.search(r"<episode>\s*(\d+)\s*</episode>", text).group(1))
            self.assertEqual(sn, 1)
            seen[name] = ep
        self.assertEqual(sorted(seen.values()), list(range(1, 24)))


def mod_noent():
    import errno
    return errno.ENOENT


if __name__ == "__main__":
    unittest.main()
