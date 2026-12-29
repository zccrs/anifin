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

    def test_builder_aggregates_only_visible_multi_season_series(self):
        data = self._build_map()
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["series"]), 1)
        row = data["series"][0]
        self.assertEqual(row["dir"], "动漫/冰之城墙 (2026) {tmdb-283428}")
        self.assertEqual(row["title"], "冰之城墙")
        self.assertEqual(row["tmdb"], "283428")
        self.assertEqual(row["series_id"], "133c5e3f9ae4")
        self.assertEqual(row["root_path"], REL1)
        self.assertEqual(row["seasons"], {
            "Season 01": REL1 + "/Season 01",
            "Season 02": REL2 + "/Season 02",
        })
        self.assertEqual(row["hide_paths"], sorted([REL1, REL2]))
        self.assertEqual(data["hide"], sorted([REL1, REL2]))
        self.assertIn("<title>冰之城墙</title>", row["nfo"])
        self.assertNotIn("season_number", row["nfo"])
        self.assertNotIn("season_label", row["nfo"])
        self.assertIn("<series_id>133c5e3f9ae4</series_id>", row["nfo"])
        self.assertIn("<plot>系列简介</plot>", row["nfo"])
        # Single-season work and work without series identity remain original.
        self.assertNotIn(REL_SINGLE, data["hide"])
        self.assertNotIn(REL_NO_SERIES, data["hide"])

    def test_prepare_user_library_publishes_projection_map_and_helper(self):
        allowed = [REL1, REL2, REL_SINGLE]
        jf._prepare_user_library(allowed, meta_dir=str(self.meta))
        self.assertEqual(json.loads(self.manifest.read_text()), sorted(allowed))
        data = json.loads(self.series_map.read_text())
        self.assertEqual(data["series"][0]["dir"], "动漫/冰之城墙 (2026) {tmdb-283428}")
        self.assertEqual(jf.projected_user_rel(REL1), "动漫/冰之城墙 (2026) {tmdb-283428}")
        self.assertEqual(jf.projected_user_rel(REL2), "动漫/冰之城墙 (2026) {tmdb-283428}")
        self.assertEqual(jf.projected_user_rel(REL_SINGLE), REL_SINGLE)

    def test_plan_points_user_category_library_to_category_root(self):
        (self.user_lib / "动漫" / "冰之城墙 (2026) {tmdb-283428}" / "Season 02").mkdir(parents=True)
        with patch.object(ML, "meta_quarters", return_value=[]):
            result = jf.plan(str(self.meta))
        self.assertEqual(result, [("动漫", [ML.jf_visible_path(str(self.user_lib / "动漫"))], "tvshows")])

    def test_fuse_view_aggregates_visible_series_and_keeps_single_season(self):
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
        sdir = "/动漫/冰之城墙 (2026) {tmdb-283428}"
        self.assertEqual(fs.readdir("/动漫"), [".", "..", "2026年-春季番",
                                               "冰之城墙 (2026) {tmdb-283428}"])
        self.assertIn("2026年-春季番", fs.readdir("/动漫"))
        quarter = fs.readdir("/动漫/2026年-春季番")
        self.assertIn("单季作品 (2026) {tmdb-999999}", quarter)
        self.assertNotIn("冰之城墙 第一季 (2026) {tmdb-283428}", quarter)
        self.assertIn("Season 01", fs.readdir(sdir))
        self.assertIn("Season 02", fs.readdir(sdir))
        self.assertIn("tvshow.nfo", fs.readdir(sdir))
        self.assertNotIn("Season 02", fs.readdir(sdir + "/Season 01"))
        season1 = fs.readdir(sdir + "/Season 01")
        self.assertIn("冰之城墙 第一季 - S01E01.strm", season1)
        st = fs.getattr(sdir + "/Season 02")
        self.assertTrue(stat.S_ISDIR(st["st_mode"]))
        nfo = sdir + "/tvshow.nfo"
        nst = fs.getattr(nfo)
        self.assertTrue(stat.S_ISREG(nst["st_mode"]))
        fh = fs.open(nfo, os.O_RDONLY)
        raw = fs.read(nfo, nst["st_size"], 0, fh)
        fs.release(nfo, fh)
        self.assertIn(b"<title>\xe5\x86\xb0\xe4\xb9\x8b\xe5\x9f\x8e\xe5\xa2\x99</title>", raw)
        strm = sdir + "/Season 02/冰之城墙 第二季 - S02E01.strm"
        fh = fs.open(strm, os.O_RDONLY)
        self.assertEqual(fs.read(strm, 100, 0, fh), b"http://real.example/stream")
        fs.release(strm, fh)
        # Original aggregated work paths are hidden from user-library view.
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr("/" + REL1)
        self.assertEqual(cm.exception.errno, mod_noent())
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr("/动漫/2026年-秋季番")
        self.assertEqual(cm.exception.errno, mod_noent())
        with self.assertRaises(meta_fuse.FuseOSError) as cm:
            fs.getattr(sdir + "/Season 03")
        self.assertEqual(cm.exception.errno, mod_noent())
        # Meta-view (no series map / manifest) keeps the quarterly directory layout.
        plain = meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], cache_dir=self.base / "cache2",
            fetch=lambda *_: None)
        self.addCleanup(plain.close_all)
        self.assertIn("2026年-春季番", plain.readdir("/动漫"))
        self.assertTrue(plain.getattr("/" + REL1))
        self.assertFalse(os.path.exists(self.base / "upper" / "动漫" / "冰之城墙 (2026) {tmdb-283428}"))

    def test_builder_groups_by_tmdb_when_series_id_missing(self):
        rel3 = "动漫/2026年-冬季番/无编号同系列 (2026) {tmdb-283428}"
        _write_work(self.meta, rel3, "无编号同系列", 3, "", "283428",
                    "无编号同系列 - S03E01.strm")
        data = self._build_map([REL1, rel3])
        self.assertEqual(len(data["series"]), 1)
        self.assertEqual(data["series"][0]["dir"], "动漫/冰之城墙 (2026) {tmdb-283428}")
        self.assertEqual(data["series"][0]["seasons"]["Season 03"], rel3 + "/Season 03")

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
        sdir = "/动漫/冰之城墙 (2026) {tmdb-283428}"
        vrel = "动漫/冰之城墙 (2026) {tmdb-283428}"
        new_path = sdir + "/Season 02/new.strm"
        fh = fs.create(new_path, 0o644)
        fs.write(new_path, b"uploaded", 0, fh)
        fs.release(new_path, fh)
        real_new = upper / REL2 / "Season 02" / "new.strm"
        self.assertEqual(real_new.read_bytes(), b"uploaded")
        self.assertFalse((upper / "动漫/冰之城墙 (2026) {tmdb-283428}").exists())
        self.assertIn(("entry", vrel + "/Season 02", "new.strm"), rec.events)
        self.assertIn(("inode", vrel + "/Season 02/new.strm"), rec.events)

        old_v = sdir + "/Season 01/冰之城墙 第一季 - S01E01.strm"
        fs.unlink(old_v)
        wh = upper / REL1 / "Season 01" / ".wh.冰之城墙 第一季 - S01E01.strm"
        self.assertTrue(wh.exists())
        self.assertTrue((self.meta / REL1 / "Season 01" / "冰之城墙 第一季 - S01E01.strm").exists())
        self.assertIn(("delete", vrel + "/Season 01",
                       vrel + "/Season 01/冰之城墙 第一季 - S01E01.strm",
                       "冰之城墙 第一季 - S01E01.strm"), rec.events)
        with self.assertRaises(meta_fuse.FuseOSError):
            fs.getattr(old_v)

        # chmod/truncate on a lower mapped file copy up to the real work path.
        chmod_v = sdir + "/Season 02/冰之城墙 第二季 - S02E01.strm"
        fs.chmod(chmod_v, 0o600)
        up_file = upper / REL2 / "Season 02" / "冰之城墙 第二季 - S02E01.strm"
        self.assertEqual(up_file.stat().st_mode & 0o7777, 0o600)
        self.assertIn(("inode", vrel + "/Season 02/冰之城墙 第二季 - S02E01.strm"), rec.events)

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
        sdir = "/动漫/冰之城墙 (2026) {tmdb-283428}"
        self.assertIn("poster.webp", fs.readdir(sdir))
        poster = sdir + "/poster.webp"
        fh = fs.open(poster, os.O_RDONLY)
        self.assertEqual(fs.read(poster, 100, 0, fh), image)
        fs.release(poster, fh)
        self.assertTrue(fetched)
        self.assertIn(("inode", "动漫/冰之城墙 (2026) {tmdb-283428}/poster.webp"),
                      rec.events)
        self.assertFalse((upper / "动漫/冰之城墙 (2026) {tmdb-283428}").exists())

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
                            and e[2] == "冰之城墙 (2026) {tmdb-283428}"
                            for e in rec.events))
        self.assertTrue(any(e == ("inode", "动漫") for e in rec.events))
        self.assertTrue(any(e == ("inode", "动漫/冰之城墙 (2026) {tmdb-283428}/tvshow.nfo")
                            for e in rec.events))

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
                series_map=str(self.series_map))
        cmd = recorded["cmd"]
        self.assertIn("--visible-manifest", cmd)
        self.assertIn("--series-map", cmd)
        self.assertIn(str(self.series_map), cmd)


def mod_noent():
    import errno
    return errno.ENOENT


if __name__ == "__main__":
    unittest.main()