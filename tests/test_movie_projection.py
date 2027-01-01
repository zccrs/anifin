"""Movie projection for JF quarter/user libraries (card c_uy2aaz)."""
import gzip
import hashlib
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "deploy")]
import jf_libraries as jf
import jf_refresh
import library
import meta_fuse
import meta_layout as ML


MOVIE_REL = "电影/魔法使之夜 (2026)"
MOVIE_TITLE = "魔法使之夜"
MOVIE_YEAR = "2026"
POSTER = b"fake-movie-poster"


class MovieProjectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.meta = self.base / "meta"
        self.user_lib = self.base / "user-library"
        self.quarter_lib = self.base / "quarter-library"
        self.overlay = self.base / "overlay"
        self.upper = self.base / "upper"
        for p in (self.meta / "动漫", self.meta / "电视剧", self.meta / "电影",
                  self.user_lib, self.quarter_lib / "动漫", self.overlay,
                  self.upper):
            p.mkdir(parents=True, exist_ok=True)
        self.manifest = self.overlay / "user-mounts.json"
        self.user_map = self.overlay / "user-series.json"
        self.quarter_map = self.overlay / "quarter-series.json"
        self.state_path = self.base / "state.json"
        self.state_path.write_text(json.dumps({"years": {
            "2026": {"meta_repo": "anifin-meta-2026", "meta_commit": "m2026",
                     "media_repo": "anifin-media-2026", "media_commit": "x2026"},
            "common": {"meta_repo": "anifin-meta-common", "meta_commit": "mc",
                       "media_repo": "anifin-media-common", "media_commit": "xc"},
        }}), encoding="utf-8")
        self.patches = [
            patch.object(ML, "META_ROOT", str(self.meta)),
            patch.object(ML, "DEFAULT_USER_ROOT", str(self.meta)),
            patch.object(ML, "USER_LAYER_ROOT", str(self.upper)),
            patch.object(jf, "USER_LIBRARY_ROOT", str(self.user_lib)),
            patch.object(jf, "QUARTER_LIBRARY_ROOT", str(self.quarter_lib)),
            patch.object(jf, "USER_LIB_MANIFEST", str(self.manifest)),
            patch.object(library, "_CAT_IDX", {"data": ({}, {})}),
            patch.object(library, "_CATALOG", {"data": []}),
            patch.object(library, "_TITLE_MAP", {}),
            patch.object(library, "_DUP_ALIAS", {}),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _set_catalog(self, works):
        by_path = {}
        by_id = {}
        for work in works:
            rel = os.path.normpath(str(work.get("path") or ""))
            if rel:
                by_path[rel] = work
            if work.get("id"):
                by_id[str(work["id"])] = work
        library._CAT_IDX["data"] = (by_path, by_id)

    def _write_movie(self, rel=MOVIE_REL, title=MOVIE_TITLE, year=MOVIE_YEAR,
                     tmdb="12345", poster=False):
        root = self.meta / rel
        root.mkdir(parents=True, exist_ok=True)
        (root / "movie.nfo").write_text(
            '<?xml version="1.0" encoding="utf-8"?>\n'
            f"<movie>\n  <title>{title}</title>\n  <year>{year}</year>\n"
            f"  <tmdbid>{tmdb}</tmdbid>\n</movie>\n",
            encoding="utf-8")
        (root / f"{title} ({year}).strm").write_text(
            "http://movie.example/stream", encoding="utf-8")
        if poster:
            doc = {
                "app": "anifin", "kind": "stat", "schema": 1,
                "path": rel + "/poster.jpg",
                "size": len(POSTER), "mtime": 1700000000, "mode": 0o644,
                "sha256": hashlib.sha256(POSTER).hexdigest(),
                "content_type": "image/jpeg",
            }
            (root / "poster.jpg.anifin-stat").write_text(
                json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return root

    def _movie_work(self, rel=MOVIE_REL, title=MOVIE_TITLE, year=MOVIE_YEAR,
                    tmdb="12345", quarters=None):
        return {
            "id": "movie1234567", "path": rel, "title": title, "year": year,
            "tmdb": tmdb, "library": "电影",
            "quarters": list(quarters or []),
        }

    def _write_anime_work(self, rel):
        root = self.meta / rel
        season = root / "Season 01"
        season.mkdir(parents=True, exist_ok=True)
        (root / "tvshow.nfo").write_text(
            f"<tvshow><title>{root.name}</title><year>2026</year></tvshow>",
            encoding="utf-8")
        (season / "ep01.strm").write_text("http://anime.example/stream",
                                          encoding="utf-8")

    def _fuse(self, series_map, visible_manifest=None, fetch=None):
        return meta_fuse.ImageFilesystem(
            self.meta, lower_roots=[self.meta], upper=self.upper,
            visible_manifest=visible_manifest, series_map=series_map,
            cache_dir=self.base / "cache", fetch=fetch or (lambda *_: None),
            state_path=str(self.state_path), owner="zccrs",
            mapping_poll_interval=0.05)

    def _read_file(self, fs, path):
        st = fs.getattr(path)
        fh = fs.open(path, os.O_RDONLY)
        try:
            return fs.read(path, st["st_size"], 0, fh)
        finally:
            fs.release(path, fh)

    def test_collect_series_groups_keeps_movies_as_singletons(self):
        self._write_movie()
        rel_b = "电影/另一部 (2026)"
        self._write_movie(rel_b, "另一部")
        rel_series = "动漫/2026年-春季番/冰之城墙 第一季 (2026)"
        self._write_anime_work(rel_series)
        works = [
            self._movie_work(),
            self._movie_work(rel_b, "另一部", tmdb="12345"),
            {"id": "s1", "path": rel_series, "title": "冰之城墙 第一季",
             "library": "动漫", "series_id": "sid-1", "season_number": 1,
             "tmdb": "999"},
        ]
        self._set_catalog(works)
        by_path, _ = library._catalog_index()
        groups = jf._collect_series_groups(
            [MOVIE_REL, rel_b, rel_series], str(self.meta), by_path=by_path)
        movie_groups = [g for g in groups if g[0][2] == "电影"]
        self.assertEqual(len(movie_groups), 2)
        self.assertTrue(all(len(g) == 1 for g in movie_groups))
        self.assertEqual({g[0][0] for g in movie_groups}, {MOVIE_REL, rel_b})

    def test_quarter_map_mixes_movie_by_path_quarter_then_quarters(self):
        self._write_movie()
        rel_path_quarter = "电影/2026年-春季番/目录季度电影 (2026)"
        self._write_movie(rel_path_quarter, "目录季度电影")
        rel_multi = "电影/多季度电影 (2026)"
        self._write_movie(rel_multi, "多季度电影", tmdb="54321")
        self._write_anime_work("动漫/2026年-秋季番/番剧 (2026)")
        self._set_catalog([
            self._movie_work(quarters=["2026年-秋季番"]),
            self._movie_work(rel_path_quarter, "目录季度电影",
                             quarters=["2026年-夏季番"]),
            self._movie_work(rel_multi, "多季度电影", tmdb="54321",
                             quarters=["2026年-秋季番", "2026年-冬季番"]),
        ])

        data = jf._build_quarter_series_map(meta_dir=str(self.meta))
        rows = {r["dir"]: r for r in data["series"]}

        autumn = "动漫/2026年-秋季番/魔法使之夜 (2026)"
        self.assertIn(autumn, rows)
        movie = rows[autumn]
        self.assertEqual(movie["kind"], "movie")
        self.assertEqual(movie["category"], "电影")
        self.assertEqual(movie["root_path"], MOVIE_REL)
        self.assertEqual(movie["seasons"], {})
        self.assertEqual(movie["nfo"], "")
        self.assertEqual(movie["hide_paths"], [MOVIE_REL])
        self.assertIn(MOVIE_REL, data["hide"])
        self.assertNotIn("Season", autumn)
        # Path quarter wins over catalog quarters.
        self.assertIn("动漫/2026年-春季番/目录季度电影 (2026)", rows)
        self.assertNotIn("动漫/2026年-夏季番/目录季度电影 (2026)", rows)
        # One movie enters only the first sorted quarter.
        self.assertIn("动漫/2026年-冬季番/多季度电影 (2026)", rows)
        self.assertNotIn("动漫/2026年-秋季番/多季度电影 (2026)", rows)
        movie_dirs = [r["dir"] for r in data["series"]
                      if r.get("kind") == "movie"]
        self.assertEqual(len(movie_dirs), len(set(movie_dirs)))
        self.assertEqual(len(movie_dirs), 3)

    def test_quarter_movie_name_collision_gets_suffix(self):
        self._write_movie()
        self._write_anime_work("动漫/2026年-秋季番/魔法使之夜 (2026)")
        self._set_catalog([self._movie_work(quarters=["2026年-秋季番"])])
        data = jf._build_quarter_series_map(meta_dir=str(self.meta))
        movie_dirs = [r["dir"] for r in data["series"]
                      if r.get("kind") == "movie"]
        self.assertEqual(movie_dirs, ["动漫/2026年-秋季番/魔法使之夜 (2026) (2)"])

    def test_user_map_projects_followed_movie_without_hiding_its_root(self):
        self._write_movie()
        data = jf._build_series_map([MOVIE_REL], meta_dir=str(self.meta))
        self.user_map.write_text(json.dumps(data), encoding="utf-8")
        rows = {r["dir"]: r for r in data["series"]}
        self.assertIn(MOVIE_REL, rows)
        row = rows[MOVIE_REL]
        self.assertEqual(row["kind"], "movie")
        self.assertEqual(row["category"], "电影")
        self.assertEqual(row["root_path"], MOVIE_REL)
        self.assertEqual(row["seasons"], {})
        self.assertEqual(row["hide_paths"], [])
        self.assertNotIn(MOVIE_REL, data["hide"])
        self.assertEqual(jf.projected_user_rel(MOVIE_REL), MOVIE_REL)
        self.assertEqual(jf.projected_user_rel(MOVIE_REL + "/movie.nfo"),
                         MOVIE_REL + "/movie.nfo")
        self.assertEqual(jf.user_virtual_to_real(MOVIE_REL), MOVIE_REL)
        self.assertEqual(jf.user_virtual_to_real(MOVIE_REL + "/movie.nfo"),
                         MOVIE_REL + "/movie.nfo")

    def test_user_map_flattens_nested_movie_to_movie_library_root(self):
        rel = "电影/2024/Demo (2024)"
        self._write_movie(rel, "Demo", "2024")
        data = jf._build_series_map([rel], meta_dir=str(self.meta))
        self.user_map.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual([r["dir"] for r in data["series"]], ["电影/Demo (2024)"])
        self.assertEqual(data["series"][0]["root_path"], rel)
        self.assertIn(rel, data["hide"])
        self.assertNotIn("电影/Demo (2024)", data["hide"])
        self.assertEqual(jf.projected_user_rel(rel + "/Demo (2024).strm"),
                         "电影/Demo (2024)/Demo (2024).strm")
        self.assertEqual(
            jf.user_virtual_to_real("电影/Demo (2024)/Demo (2024).strm"),
            rel + "/Demo (2024).strm")

    def test_prepare_user_library_and_plan_publish_movie_maps(self):
        self._write_movie()
        self._set_catalog([self._movie_work(quarters=["2026年-秋季番"])])
        (self.meta / "动漫" / "2026年-秋季番").mkdir(parents=True)
        (self.user_lib / "电影" / "魔法使之夜 (2026)").mkdir(parents=True)
        jf._prepare_user_library([MOVIE_REL], meta_dir=str(self.meta))
        self.assertEqual(json.loads(self.manifest.read_text()), [MOVIE_REL])
        user_map = json.loads(self.user_map.read_text())
        self.assertIn(MOVIE_REL, {r["dir"] for r in user_map["series"]})
        self.assertNotIn(MOVIE_REL, user_map["hide"])
        quarter_map = json.loads(self.quarter_map.read_text())
        self.assertIn("动漫/2026年-秋季番/魔法使之夜 (2026)",
                      {r["dir"] for r in quarter_map["series"]})
        plan = jf.plan(str(self.meta))
        self.assertIn(("电影", [ML.jf_visible_path(str(self.user_lib / "电影"))],
                       "movies"), plan)
        quarter_entries = [x for x in plan if x[0] == "2026年-十月"]
        self.assertEqual(len(quarter_entries), 1)
        self.assertEqual(quarter_entries[0][2], "mixed")

    def test_fuse_user_library_projects_movie_root_files_without_seasons(self):
        self._write_movie(poster=True)
        (self.meta / "catalog.json.gz").write_bytes(gzip.compress(
            json.dumps({"works": [{"path": MOVIE_REL, "year": MOVIE_YEAR}]},
                       ensure_ascii=False).encode("utf-8"), mtime=0))
        data = jf._build_series_map([MOVIE_REL], meta_dir=str(self.meta))
        self.manifest.write_text(json.dumps([MOVIE_REL]), encoding="utf-8")
        self.user_map.write_text(json.dumps(data), encoding="utf-8")
        fetched = []

        def fetch(url, dest):
            fetched.append(url)
            Path(dest).write_bytes(POSTER)

        fs = self._fuse(self.user_map, visible_manifest=self.manifest, fetch=fetch)
        self.addCleanup(fs.close_all)
        self.assertIn("魔法使之夜 (2026)", fs.readdir("/电影"))
        movie_dir = "/" + MOVIE_REL
        self.assertTrue(stat.S_ISDIR(fs.getattr(movie_dir)["st_mode"]))
        names = fs.readdir(movie_dir)
        self.assertIn("movie.nfo", names)
        self.assertIn("魔法使之夜 (2026).strm", names)
        self.assertIn("poster.jpg", names)
        self.assertNotIn("tvshow.nfo", names)
        self.assertNotIn("Season 01", names)
        self.assertIn(b"<movie>", self._read_file(fs, movie_dir + "/movie.nfo"))
        self.assertEqual(
            self._read_file(fs, movie_dir + "/魔法使之夜 (2026).strm"),
            b"http://movie.example/stream")
        self.assertEqual(self._read_file(fs, movie_dir + "/poster.jpg"), POSTER)
        self.assertTrue(fetched)
        for missing in (movie_dir + "/Season 01", movie_dir + "/tvshow.nfo"):
            with self.assertRaises(meta_fuse.FuseOSError):
                fs.getattr(missing)
        new_file = movie_dir + "/extra.strm"
        fh = fs.create(new_file, 0o644)
        fs.write(new_file, b"upper-data", 0, fh)
        fs.release(new_file, fh)
        self.assertEqual(
            (self.upper / MOVIE_REL / "extra.strm").read_bytes(), b"upper-data")

    def test_fuse_user_library_projects_flattened_nested_movie(self):
        rel = "电影/2024/Demo (2024)"
        self._write_movie(rel, "Demo", "2024")
        data = jf._build_series_map([rel], meta_dir=str(self.meta))
        self.manifest.write_text(json.dumps([rel]), encoding="utf-8")
        self.user_map.write_text(json.dumps(data), encoding="utf-8")
        fs = self._fuse(self.user_map, visible_manifest=self.manifest)
        self.addCleanup(fs.close_all)
        self.assertIn("Demo (2024)", fs.readdir("/电影"))
        self.assertNotIn("2024", fs.readdir("/电影"))
        movie_dir = "/电影/Demo (2024)"
        names = fs.readdir(movie_dir)
        self.assertIn("movie.nfo", names)
        self.assertIn("Demo (2024).strm", names)
        self.assertNotIn("tvshow.nfo", names)
        self.assertNotIn("Season 01", names)
        self.assertIn(b"<movie>", self._read_file(fs, movie_dir + "/movie.nfo"))
        self.assertEqual(
            self._read_file(fs, movie_dir + "/Demo (2024).strm"),
            b"http://movie.example/stream")
        with self.assertRaises(meta_fuse.FuseOSError):
            fs.getattr("/" + rel)

    def test_fuse_quarter_library_exposes_movie_as_movie_not_series(self):
        self._write_movie()
        self._set_catalog([self._movie_work(quarters=["2026年-秋季番"])])
        (self.meta / "动漫" / "2026年-秋季番").mkdir(parents=True)
        data = jf._build_quarter_series_map(meta_dir=str(self.meta))
        self.quarter_map.write_text(json.dumps(data), encoding="utf-8")
        fs = self._fuse(self.quarter_map)
        self.addCleanup(fs.close_all)
        self.assertIn("魔法使之夜 (2026)", fs.readdir("/动漫/2026年-秋季番"))
        movie_dir = "/动漫/2026年-秋季番/魔法使之夜 (2026)"
        names = fs.readdir(movie_dir)
        self.assertIn("movie.nfo", names)
        self.assertIn("魔法使之夜 (2026).strm", names)
        self.assertNotIn("tvshow.nfo", names)
        self.assertNotIn("Season 01", names)
        self.assertIn(b"<movie>", self._read_file(fs, movie_dir + "/movie.nfo"))
        self.assertEqual(
            self._read_file(fs, movie_dir + "/魔法使之夜 (2026).strm"),
            b"http://movie.example/stream")
        # The real metadata path is hidden in the quarter view; one quarter only.
        with self.assertRaises(meta_fuse.FuseOSError):
            fs.getattr("/" + MOVIE_REL)

    def test_refresh_maps_movie_change_to_user_and_quarter_library(self):
        self._write_movie()
        self._set_catalog([self._movie_work(quarters=["2026年-秋季番"])])
        jf._prepare_user_library([MOVIE_REL], meta_dir=str(self.meta))
        user_abs = self.user_lib / MOVIE_REL
        quarter_abs = self.quarter_lib / "动漫/2026年-秋季番/魔法使之夜 (2026)"
        user_abs.mkdir(parents=True, exist_ok=True)
        quarter_abs.mkdir(parents=True, exist_ok=True)
        targets = jf_refresh._targets_for_rel(MOVIE_REL)
        self.assertEqual(set(targets), {
            ML.jf_visible_path(user_abs),
            ML.jf_visible_path(quarter_abs),
        })

    def test_sync_migrates_quarter_and_movie_library_collection_types(self):
        self._write_anime_work("动漫/2026年-秋季番/番剧 (2026)")
        self._write_movie()
        (self.user_lib / "电影" / "魔法使之夜 (2026)").mkdir(parents=True)
        quarter_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫/2026年-秋季番"))
        movie_view = ML.jf_visible_path(str(self.user_lib / "电影"))
        libs = [
            {"Name": "电影", "Locations": [movie_view], "CollectionType": "tvshows"},
            {"Name": "2026年-十月", "Locations": [quarter_view],
             "CollectionType": "tvshows"},
        ]
        deleted = []
        posts = []
        booked = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            if method == "POST" and "/Library/VirtualFolders?" in url:
                posts.append(url)
                return 204, ""
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            booked.append((name, list(paths), kind))
            return {"ok": True}

        def fake_delete(url, token, name, refresh=False):
            deleted.append(name)
            return {"ok": True}

        with patch.object(jf.jelly, "_req", side_effect=fake_req), \
             patch.object(jf.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf.jelly, "delete_library", side_effect=fake_delete), \
             patch.object(jf, "_followed_paths", return_value={MOVIE_REL}), \
             patch.object(jf.jelly, "refresh_all", return_value={"ok": True}), \
             patch.object(jf, "order_views", return_value={"ok": True}):
            result = jf.sync("http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        self.assertIn("2026年-十月", result["names"])
        self.assertIn("电影", result["names"])
        self.assertCountEqual(deleted, ["电影", "2026年-十月"])
        movie_books = [b for b in booked if b[0] == "电影"]
        self.assertEqual(len(movie_books), 1)
        self.assertEqual(movie_books[0][2], "movies")
        self.assertEqual(movie_books[0][1], [movie_view])
        quarter_posts = [u for u in posts if "collectionType=mixed" in u]
        self.assertEqual(len(quarter_posts), 1)
        self.assertIn("name=2026%E5%B9%B4-%E5%8D%81%E6%9C%88", quarter_posts[0])
        self.assertIn("refreshLibrary=false", quarter_posts[0])

    def test_sync_preserves_non_owned_movie_library_with_stale_type(self):
        self._write_anime_work("动漫/2026年-秋季番/番剧 (2026)")
        (self.user_lib / "电影" / "魔法使之夜 (2026)").mkdir(parents=True)
        libs = [{"Name": "电影",
                 "Locations": ["/media/anif/user-media/my-movies"],
                 "CollectionType": "tvshows"}]
        deleted = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        with patch.object(jf.jelly, "_req", side_effect=fake_req), \
             patch.object(jf.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf, "_followed_paths", return_value={MOVIE_REL}), \
             patch.object(jf, "order_views", return_value={"ok": True}):
            result = jf.sync("http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["name"], "电影")
        self.assertEqual(deleted, [])

    def test_sync_preserves_stale_movie_library_nested_in_meta_tree(self):
        self._write_anime_work("动漫/2026年-秋季番/番剧 (2026)")
        (self.user_lib / "电影" / "魔法使之夜 (2026)").mkdir(parents=True)
        custom_dir = self.meta / "电影" / "自建电影库"
        custom_dir.mkdir(parents=True)
        original = {"Name": "电影", "Locations": [str(custom_dir)],
                    "CollectionType": "tvshows"}
        libs = [original]
        deleted = []
        booked = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        with patch.object(jf.jelly, "_req", side_effect=fake_req), \
             patch.object(jf.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf.jelly, "book_library",
                          side_effect=lambda *a, **k: (booked.append(a[2]) or {"ok": True})), \
             patch.object(jf, "_followed_paths", return_value={MOVIE_REL}), \
             patch.object(jf, "order_views", return_value={"ok": True}):
            result = jf.sync("http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["name"], "电影")
        self.assertEqual(deleted, [])
        self.assertEqual(booked, [])
        self.assertEqual(libs, [original])

    def test_sync_preserves_stale_movie_library_nested_in_user_tree(self):
        self._write_anime_work("动漫/2026年-秋季番/番剧 (2026)")
        user_root = self.base / "user-root"
        custom_dir = user_root / "电影" / "自建电影库"
        custom_dir.mkdir(parents=True)
        original = {"Name": "电影", "Locations": [str(custom_dir)],
                    "CollectionType": "tvshows"}
        libs = [original]
        deleted = []
        booked = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        with patch.object(jf.jelly, "_req", side_effect=fake_req), \
             patch.object(jf.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf.jelly, "book_library",
                          side_effect=lambda *a, **k: (booked.append(a[2]) or {"ok": True})), \
             patch.object(jf, "_followed_paths", return_value={MOVIE_REL}), \
             patch.object(jf, "order_views", return_value={"ok": True}):
            result = jf.sync("http://jf", "key", str(user_root), log=lambda *_: None)
        self.assertFalse(result["ok"])
        self.assertIn("电影", [e["name"] for e in result["errors"]])
        self.assertEqual(deleted, [])
        self.assertNotIn("电影", [b[0] for b in booked])
        self.assertEqual(libs, [original])

    def test_sync_preserves_non_owned_quarter_library_with_stale_type(self):
        self._write_anime_work("动漫/2026年-秋季番/番剧 (2026)")
        libs = [{"Name": "2026年-十月",
                 "Locations": ["/media/anif/user-media/my-quarter"],
                 "CollectionType": "tvshows"}]
        deleted = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        with patch.object(jf.jelly, "_req", side_effect=fake_req), \
             patch.object(jf.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf, "_followed_paths", return_value=set()), \
             patch.object(jf, "order_views", return_value={"ok": True}):
            result = jf.sync("http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"][0]["name"], "2026年-十月")
        self.assertEqual(deleted, [])


if __name__ == "__main__":
    unittest.main()
