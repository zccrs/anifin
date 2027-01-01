import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import meta_stat as MS
import meta_storage
import jf_libraries
import library


def stat_doc(rel, data, mtime=1700000000, mode=0o644):
    return {
        "app": "anifin",
        "kind": "stat",
        "schema": 1,
        "path": rel,
        "size": len(data),
        "mtime": mtime,
        "mode": mode,
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": "image/webp",
    }


class MetaStatTest(unittest.TestCase):
    def test_repo_prefixed_path_and_legacy_path(self):
        prefixed = "anifin-media-2026/动漫/2024年-秋季番/乱马1／2 (2026)/Season 03/36df3ad18af4-S03E01-tmdb.webp"
        doc = MS.parse_stat_bytes(json.dumps(stat_doc(prefixed, b"x"), ensure_ascii=False).encode())
        self.assertEqual(doc["media_repo"], "anifin-media-2026")
        self.assertEqual(doc["media_path"], prefixed.split("/", 1)[1])
        legacy = MS.parse_stat_bytes(json.dumps(stat_doc("动漫/2024年-冬季番/a/poster.webp", b"x"), ensure_ascii=False).encode())
        self.assertEqual(legacy["media_repo"], "")
        self.assertEqual(legacy["media_path"], legacy["path"])

    def test_parse_and_helpers(self):
        data = b"RIFFxxxxWEBP"
        rel = "动漫/2024年-冬季番/作品 (2024)/poster.webp"
        raw = json.dumps(stat_doc(rel, data), ensure_ascii=False).encode()
        doc = MS.parse_stat_bytes(raw)
        self.assertEqual(doc["path"], rel)
        self.assertEqual(doc["size"], len(data))
        self.assertEqual(doc["mtime"], 1700000000.0)
        self.assertEqual(doc["mode"], 0o644)
        self.assertEqual(doc["content_type"], "image/webp")
        self.assertEqual(doc["sha256"], hashlib.sha256(data).hexdigest())
        self.assertTrue(MS.is_stat_name("poster.webp.anifin-stat"))
        self.assertFalse(MS.is_stat_name(".anifin-stat"))
        self.assertEqual(MS.virtual_name("poster.webp.anifin-stat"), "poster.webp")
        self.assertEqual(MS.stat_name("poster.webp"), "poster.webp.anifin-stat")
        names = MS.visible_names(["poster.webp.anifin-stat", "tvshow.nfo", "poster.webp", "x.jpg.anifin-stat"])
        self.assertEqual(sorted(names), ["poster.webp", "tvshow.nfo", "x.jpg"])

    def test_invalid_documents_rejected(self):
        good = stat_doc("动漫/2024年-冬季番/a/poster.webp", b"x")
        cases = []
        for mutate in (
            lambda d: d.update(path="../escape.webp"),
            lambda d: d.update(path="/abs/poster.webp"),
            lambda d: d.update(size=-1),
            lambda d: d.update(size="huge"),
            lambda d: d.update(mtime=-5),
            lambda d: d.update(sha256="nothex"),
            lambda d: d.pop("path"),
        ):
            d = dict(good)
            mutate(d)
            cases.append(d)
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNone(MS.parse_stat_bytes(json.dumps(case, ensure_ascii=False).encode()))
        self.assertIsNone(MS.parse_stat_bytes(b"not-json"))
        self.assertIsNone(MS.parse_stat_bytes(b"[]"))
        # Mode outside permission bits falls back to default; numeric string mtime accepted.
        d = dict(good, mode=999999, mtime="1700000001")
        parsed = MS.parse_stat_bytes(json.dumps(d, ensure_ascii=False).encode())
        self.assertEqual(parsed["mode"], 0o644)
        self.assertEqual(parsed["mtime"], 1700000001.0)

    def test_read_stat_for_matches_embedded_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = "动漫/2024年-冬季番/作品 (2024)/poster.webp"
            side = root / (rel + ".anifin-stat")
            side.parent.mkdir(parents=True)
            side.write_text(json.dumps(stat_doc(rel, b"abc"), ensure_ascii=False), encoding="utf-8")
            doc = MS.read_stat_for(root, rel)
            self.assertEqual(doc["path"], rel)
            self.assertIsNone(MS.read_stat_for(root, "动漫/2024年-冬季番/作品 (2024)/other.webp"))
            side.write_text(json.dumps(stat_doc("动漫/2024年-冬季番/other/poster.webp", b"abc"),
                                       ensure_ascii=False), encoding="utf-8")
            self.assertIsNone(MS.read_stat_for(root, rel))
            side.write_text(json.dumps(stat_doc("anifin-media-2024/" + rel, b"abc"),
                                       ensure_ascii=False), encoding="utf-8")
            prefixed = MS.read_stat_for(root, rel)
            self.assertEqual(prefixed["media_repo"], "anifin-media-2024")
            self.assertEqual(prefixed["media_path"], rel)

    def test_storage_browser_hides_sidecars_and_exposes_virtual_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = "动漫/2024年-冬季番/作品 (2024)"
            work = root / rel
            work.mkdir(parents=True)
            (work / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
            (work / "poster.webp.anifin-stat").write_text(
                json.dumps(stat_doc(rel + "/poster.webp", b"12345"), ensure_ascii=False),
                encoding="utf-8")
            spec = {"id": "builtin", "label": "x", "path": str(root), "extra_paths": []}
            with patch.object(meta_storage, "layers", return_value=[spec]):
                items = meta_storage.list_children("builtin", rel)
            by_name = {x["name"]: x for x in items}
            self.assertNotIn("poster.webp.anifin-stat", by_name)
            self.assertIn("poster.webp", by_name)
            self.assertEqual(by_name["poster.webp"]["size"], 5)
            self.assertIn("tvshow.nfo", by_name)

    def test_storage_browser_exposes_worktree_sidecar_virtual_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            official = root / "meta-git"
            current = official / "worktree"
            builtin = root / "builtin"
            work = "动漫/2015年-冬季番/作品 (2015)"
            (current / work).mkdir(parents=True)
            (current / work / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
            (current / work / "poster.jpg.anifin-stat").write_text(
                json.dumps(stat_doc("anifin-media-2015/" + work + "/poster.jpg", b"poster"),
                           ensure_ascii=False), encoding="utf-8")
            (builtin / work).mkdir(parents=True)
            (builtin / work / "fanart.jpg.anifin-stat").write_text(
                json.dumps(stat_doc("anifin-media-2015/" + work + "/fanart.jpg", b"fan"),
                           ensure_ascii=False), encoding="utf-8")
            (builtin / work / "bad.jpg.anifin-stat").write_text(
                json.dumps(stat_doc("anifin-media-2015/动漫/2015年-冬季番/other/bad.jpg", b"bad"),
                           ensure_ascii=False), encoding="utf-8")
            spec = {"id": "builtin", "label": "x", "path": str(current), "extra_paths": []}
            with patch.object(meta_storage, "layers", return_value=[spec]):
                direct_items = meta_storage.list_children("builtin", work)
            with patch.object(meta_storage.ML, "BUILTIN_ROOT", str(builtin)), \
                 patch.object(meta_storage, "_official_root_path", return_value=str(current)):
                git_items = meta_storage.list_children("git", work)
        direct = {x["name"]: x for x in direct_items}
        self.assertNotIn("poster.jpg.anifin-stat", direct)
        self.assertEqual(direct["poster.jpg"]["size"], 6)
        git_by_name = {x["name"]: x for x in git_items}
        self.assertEqual(git_by_name["poster.jpg"]["size"], 6)
        self.assertNotIn("fanart.jpg", git_by_name)
        self.assertNotIn("bad.jpg", git_by_name)
        self.assertNotIn("poster.jpg.anifin-stat", git_by_name)

    def test_git_storage_browser_reads_single_worktree_lower(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            official = root / "meta-git"
            current = official / "worktree"
            builtin = root / "builtin"
            work = "动漫/2024年-冬季番/作品 (2024)"
            (current / work).mkdir(parents=True)
            (current / work / "tvshow.nfo").write_text("official", encoding="utf-8")
            (current / work / "poster.webp.anifin-stat").write_text(
                json.dumps(stat_doc(work + "/poster.webp", b"12345"), ensure_ascii=False),
                encoding="utf-8")
            (builtin / work).mkdir(parents=True)
            (builtin / work / "tvshow.nfo").write_text("builtin", encoding="utf-8")
            (builtin / work / "fanart.jpg.anifin-stat").write_text(
                json.dumps(stat_doc(work + "/fanart.jpg", b"fan"), ensure_ascii=False),
                encoding="utf-8")
            (builtin / "动漫/2024年-冬季番/删除作品").mkdir(parents=True)
            (builtin / "电视剧/2024年-冬季番/剧 (2024)").mkdir(parents=True)
            with patch.object(meta_storage.ML, "BUILTIN_ROOT", str(builtin)), \
                 patch.object(meta_storage, "_official_root_path", return_value=str(current)):
                root_items = meta_storage.list_children("git")
                season_items = meta_storage.list_children("git", "动漫/2024年-冬季番")
                work_items = meta_storage.list_children("git", work)
        root_names = {x["name"] for x in root_items}
        self.assertEqual(root_names, {"动漫"})
        season_names = {x["name"] for x in season_items}
        self.assertEqual(season_names, {"作品 (2024)"})
        by_name = {x["name"]: x for x in work_items}
        self.assertNotIn("poster.webp.anifin-stat", by_name)
        self.assertEqual(by_name["tvshow.nfo"]["size"], len("official"))
        self.assertEqual(by_name["poster.webp"]["size"], 5)
        self.assertNotIn("fanart.jpg", by_name)

    def test_image_cache_browser_shows_metadata_relative_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            work = "动漫/2024年-冬季番/作品 (2024)"
            cached = cache / work / "poster.webp"
            cached.parent.mkdir(parents=True)
            cached.write_bytes(b"12345")
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}):
                top = meta_storage.list_children("image_cache")
                items = meta_storage.list_children("image_cache", work)
        self.assertEqual([x["name"] for x in top], ["动漫"])
        by_name = {x["name"]: x for x in items}
        self.assertEqual(by_name["poster.webp"]["dir"], False)
        self.assertEqual(by_name["poster.webp"]["size"], 5)

    def test_metadata_storage_layers_include_image_cache_middle(self):
        with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": "/tmp/anifin-cache-test"}):
            with patch.object(meta_storage, "_official_root_path", return_value="/tmp/anifin-git-test"):
                specs = meta_storage.layers()
        self.assertEqual([s["id"] for s in specs], ["upper", "image_cache", "git"])
        self.assertEqual([s["path"] for s in specs], [
            meta_storage.ML.USER_LAYER_ROOT, "/tmp/anifin-cache-test", "/tmp/anifin-git-test"])
        cache_spec = specs[1]
        self.assertEqual(cache_spec["label"], "图片缓存")
        self.assertEqual(cache_spec["extra_paths"], [])
        self.assertIn("临时数据写入层", cache_spec["description"])
        self.assertIn("按需下载", cache_spec["description"])
        self.assertIn("自动清理", cache_spec["description"])
        with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": ""}):
            with patch.object(meta_storage, "_official_root_path", return_value="/tmp/anifin-git-test"):
                default_specs = meta_storage.layers()
        self.assertEqual(default_specs[1]["path"], "/data/.anifin-image-cache")

    def test_metadata_storage_analysis_counts_image_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upper = root / "upper"
            cache = root / "cache"
            official = root / "official"
            builtin = root / "builtin"
            for path in (upper, cache, official, builtin):
                path.mkdir()
            (upper / "tvshow.nfo").write_bytes(b"12345")
            (cache / "poster.webp").write_bytes(b"x" * 37)
            (official / "work.nfo").write_bytes(b"y" * 11)
            with patch.object(meta_storage.ML, "USER_LAYER_ROOT", str(upper)), \
                 patch.object(meta_storage.ML, "BUILTIN_ROOT", str(builtin)), \
                 patch.object(meta_storage, "_official_root_path", return_value=str(official)), \
                 patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._cache, {"at": 0.0, "data": None}):
                data = meta_storage.analysis(force=True)
        self.assertEqual([x["id"] for x in data["layers"]], ["upper", "image_cache", "git"])
        by_id = {x["id"]: x for x in data["layers"]}
        self.assertTrue(by_id["image_cache"]["exists"])
        self.assertEqual(by_id["image_cache"]["bytes"], 37)
        self.assertEqual(by_id["image_cache"]["files"], 1)
        self.assertEqual(by_id["upper"]["bytes"], 5)
        self.assertEqual(by_id["git"]["bytes"], 11)
        self.assertEqual(data["total_bytes"], 53)

    def test_metadata_storage_missing_image_cache_is_empty_without_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upper = root / "upper"
            official = root / "official"
            builtin = root / "builtin"
            cache = root / "missing-cache"
            for path in (upper, official, builtin):
                path.mkdir()
            with patch.object(meta_storage.ML, "USER_LAYER_ROOT", str(upper)), \
                 patch.object(meta_storage.ML, "BUILTIN_ROOT", str(builtin)), \
                 patch.object(meta_storage, "_official_root_path", return_value=str(official)), \
                 patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._cache, {"at": 0.0, "data": None}):
                data = meta_storage.analysis(force=True)
                children = meta_storage.list_children("image_cache")
        image = next(x for x in data["layers"] if x["id"] == "image_cache")
        self.assertFalse(image["exists"])
        self.assertEqual(image["bytes"], 0)
        self.assertEqual(image["files"], 0)
        self.assertEqual(children, [])
        self.assertEqual(data["total_bytes"], 0)

    def test_library_scan_ignores_sidecars(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rel = "动漫/2024年-冬季番/作品 (2024)"
            work = root / rel
            (work / "Season 01").mkdir(parents=True)
            (work / "tvshow.nfo").write_text(
                "<tvshow><title>作品</title><year>2024</year></tvshow>", encoding="utf-8")
            (work / "Season 01" / "作品 - S01E01.strm").write_text(
                "https://example.com/video.mp4", encoding="utf-8")
            (work / "poster.webp.anifin-stat").write_text(
                json.dumps(stat_doc(rel + "/poster.webp", b"poster")), encoding="utf-8")
            (work / "fanart.jpg.anifin-stat").write_text(
                json.dumps(stat_doc(rel + "/fanart.jpg", b"fanart")), encoding="utf-8")
            rec = library._scan_work(str(work), rel)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["episodes"], 1)
            # Without FUSE the sidecar is not mistaken for a visible image file.
            self.assertFalse(rec["has_poster"])
            self.assertFalse(rec["has_fanart"])
            self.assertIn(rec["seasons"][0]["episodes"][0].get("thumb"), ("", None))

    def test_user_library_sync_publishes_paths_without_copying_files(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            meta = tmp / "meta"
            rel = "动漫/2024年-冬季番/作品 (2024)"
            work = meta / rel
            work.mkdir(parents=True)
            (work / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
            lib = tmp / "user-library"
            manifest = tmp / "user-mounts.json"
            with patch.object(jf_libraries, "ML") as ml, \
                 patch.object(jf_libraries, "USER_LIBRARY_ROOT", str(lib)), \
                 patch.object(jf_libraries, "USER_LIB_MANIFEST", str(manifest)):
                ml.META_ROOT = str(meta)
                jf_libraries._prepare_user_library([rel])
            self.assertEqual(json.loads(manifest.read_text()), [rel])
            self.assertEqual(list(lib.iterdir()), [])


class ImageCacheListTest(unittest.TestCase):
    def test_lists_cache_files_with_stats_and_times(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            a = cache / "动漫" / "2026年-秋季番" / "作品" / "poster.webp"
            b = cache / "动漫" / "2026年-秋季番" / "作品" / "fanart.jpg"
            synthetic = cache / ".series-nfo" / "abc.nfo"
            tmp = cache / "动漫" / "poster.webp.tmp-1"
            for p, data in ((a, b"abc"), (b, b"12345"),
                            (synthetic, b"synthetic metadata"), (tmp, b"xx")):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            os.utime(a, (1700000200, 1700000100))
            os.utime(b, (1700000300, 1700000150))
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}):
                out = meta_storage.image_cache_list()
        self.assertTrue(out["ok"])
        self.assertTrue(out["exists"])
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["total_bytes"], 8)
        by_path = {x["path"]: x for x in out["items"]}
        self.assertEqual(set(by_path), {
            "动漫/2026年-秋季番/作品/poster.webp",
            "动漫/2026年-秋季番/作品/fanart.jpg",
        })
        self.assertNotIn("动漫/poster.webp.tmp-1", by_path)
        self.assertNotIn(".series-nfo/abc.nfo", by_path)
        self.assertEqual(by_path["动漫/2026年-秋季番/作品/poster.webp"]["size"], 3)
        self.assertEqual(by_path["动漫/2026年-秋季番/作品/poster.webp"]["downloaded_at"], 1700000100)
        self.assertNotIn("atime", by_path["动漫/2026年-秋季番/作品/poster.webp"])
        self.assertEqual(out["items"][0]["path"], "动漫/2026年-秋季番/作品/fanart.jpg")

    def test_revision_change_invalidates_cached_list(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir()
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}), \
                 patch.dict(meta_storage._image_cache_list_cache,
                            {"root": "", "at": 0.0, "data": None}):
                first = meta_storage.image_cache_list()
                self.assertEqual(first["count"], 0)
                (cache / "new.webp").write_bytes(b"abc")
                meta_storage.touch_image_cache_revision(str(cache))
                second = meta_storage.image_cache_list()
        self.assertEqual(second["count"], 1)
        self.assertEqual(second["items"][0]["path"], "new.webp")

    def test_missing_cache_directory_is_empty(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(Path(td) / "missing")}):
                out = meta_storage.image_cache_list()
        self.assertTrue(out["ok"])
        self.assertFalse(out["exists"])
        self.assertEqual(out["count"], 0)
        self.assertEqual(out["total_bytes"], 0)
        self.assertEqual(out["items"], [])

    def test_paginated_list_default_size_and_cached_pages(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir(parents=True)
            for i in range(105):
                p = cache / ("img-%03d.webp" % i)
                p.write_bytes(b"x")
                os.utime(p, (1700000000 + i, 1700000000 + i))
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}), \
                 patch.dict(meta_storage._image_cache_list_cache,
                            {"root": "", "at": 0.0, "data": None}):
                page1 = meta_storage.image_cache_list()
                with patch.object(meta_storage.os, "walk",
                                  side_effect=AssertionError("unexpected rescan")):
                    page2 = meta_storage.image_cache_list(offset=100, limit=100)
                    page3 = meta_storage.image_cache_list(offset=200, limit=100)
                refreshed = meta_storage.image_cache_list(offset=0, limit=1, force=True)
        self.assertTrue(page1["ok"])
        self.assertEqual(page1["total"], 105)
        self.assertEqual(page1["count"], 105)
        self.assertEqual(page1["limit"], meta_storage.IMAGE_CACHE_PAGE_SIZE)
        self.assertEqual(len(page1["items"]), 100)
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["items"][0]["path"], "img-104.webp")
        self.assertEqual(page2["offset"], 100)
        self.assertEqual(len(page2["items"]), 5)
        self.assertFalse(page2["has_more"])
        self.assertEqual(page3["items"], [])
        self.assertFalse(page3["has_more"])
        self.assertEqual(len(refreshed["items"]), 1)
        self.assertEqual(refreshed["items"][0]["path"], "img-104.webp")

    def test_summary_persists_and_serves_stale_while_refreshing(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir(parents=True)
            (cache / "a.webp").write_bytes(b"abc")
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}):
                first = meta_storage.image_cache_summary(force=True)
                self.assertEqual(first["count"], 1)
                self.assertEqual(first["total_bytes"], 3)
                self.assertTrue((Path(td) / "cache.summary.json").is_file())
                with patch.dict(meta_storage._image_cache_summary,
                                {"root": "", "at": 0.0, "data": None}):
                    (cache / "b.webp").write_bytes(b"12345")
                    with patch.object(meta_storage,
                                      "_start_image_cache_summary_refresh") as refresh:
                        stale = meta_storage.image_cache_summary()
                    self.assertEqual(stale["count"], 1)
                    self.assertEqual(stale["total_bytes"], 3)
                    refresh.assert_called_once_with(str(cache))
                    fresh = meta_storage.image_cache_summary(force=True)
                    self.assertEqual(fresh["count"], 2)
                    self.assertEqual(fresh["total_bytes"], 8)

    def test_old_persisted_summary_is_not_served_after_counting_semantics_change(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir(parents=True)
            (cache / "poster.webp").write_bytes(b"img")
            synthetic = cache / ".series-nfo" / "series.nfo"
            synthetic.parent.mkdir()
            synthetic.write_bytes(b"synthetic nfo")
            (Path(td) / "cache.summary.json").write_text(json.dumps({
                "ok": True, "exists": True, "count": 2, "total_bytes": 16,
                "generated_at": 1700000000,
            }), encoding="utf-8")
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}):
                summary = meta_storage.image_cache_summary()
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["total_bytes"], 3)

    def test_summary_scans_without_items_and_caches(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            a = cache / "动漫" / "作品" / "poster.webp"
            b = cache / "动漫" / "作品" / "fanart.jpg"
            tmp = cache / "动漫" / "作品" / "poster.webp.tmp-1"
            hidden = cache / ".cache-meta"
            for p, data in ((a, b"abc"), (b, b"12345"), (tmp, b"xx"), (hidden, b"zz")):
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}):
                first = meta_storage.image_cache_summary()
                self.assertTrue(first["ok"])
                self.assertTrue(first["exists"])
                self.assertEqual(first["count"], 2)
                self.assertEqual(first["total_bytes"], 8)
                self.assertNotIn("items", first)
                with patch.object(meta_storage.os, "walk",
                                  side_effect=AssertionError("unexpected rescan")):
                    cached = meta_storage.image_cache_summary()
                self.assertEqual(cached["count"], 2)
                self.assertEqual(cached["total_bytes"], 8)
                listed = meta_storage.image_cache_list()
                with patch.object(meta_storage.os, "walk",
                                  side_effect=AssertionError("unexpected rescan")):
                    primed = meta_storage.image_cache_summary()
                self.assertEqual(primed["count"], listed["count"])
                self.assertEqual(primed["total_bytes"], listed["total_bytes"])
                (cache / "new.webp").write_bytes(b"1234")
                refreshed = meta_storage.image_cache_summary(force=True)
                self.assertEqual(refreshed["count"], 3)
                self.assertEqual(refreshed["total_bytes"], 12)


if __name__ == "__main__":
    unittest.main()
