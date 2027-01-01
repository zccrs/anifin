import ctypes
import errno
import gzip
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import meta_fuse
import meta_storage
import config

IMAGE = b"RIFF\x10\x00\x00\x00WEBPVP8 " + bytes(range(32))
THUMB = b"RIFFxxxxWEBPthumb"
CAST = b"RIFFxxxxWEBPcast"
REL = "动漫/2024年-冬季番/作品 (2024)/poster.webp"
THUMB_REL = "动漫/2024年-冬季番/作品 (2024)/Season 01/作品 - S01E01-thumb.webp"
CAST_REL = "cast/actor.webp"

STATE = {
    "years": {
        "2024": {
            "meta_repo": "anifin-meta-2024",
            "meta_commit": "m2024",
            "media_repo": "anifin-media-2024",
            "media_commit": "media2024",
        },
        "common": {
            "meta_repo": "anifin-meta-common",
            "meta_commit": "mcommon",
            "media_repo": "anifin-media-common",
            "media_commit": "mediacommon",
        },
    },
}


def write_sidecar(root, rel, data, path=None, mtime=1700000000):
    doc = {
        "app": "anifin", "kind": "stat", "schema": 1,
        "path": path or rel,
        "size": len(data),
        "mtime": mtime,
        "mode": 0o644,
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_type": "image/webp",
    }
    p = Path(root) / (rel + ".anifin-stat")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return p


class _FakeFn:
    def __init__(self, result=0):
        self.argtypes = None
        self.restype = None
        self.result = result
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.result


class _FakeLibfuse:
    def __init__(self, context=True, channel=0x3333):
        self.fuse_get_context = _FakeFn(
            types.SimpleNamespace(contents=types.SimpleNamespace(fuse=0x1111))
            if context else None)
        self.fuse_get_session = _FakeFn(0x2222)
        self.fuse_session_next_chan = _FakeFn(channel)
        self.fuse_lowlevel_notify_inval_inode = _FakeFn(0)
        self.fuse_lowlevel_notify_inval_entry = _FakeFn(0)
        self.fuse_lowlevel_notify_delete = _FakeFn(0)


def _fake_fuse_module(lib=None):
    mod = types.ModuleType("fuse")
    if lib is not None:
        mod._libfuse = lib
    return mod


class RecordingNotifier:
    def __init__(self):
        self.events = []
        self.captured = 0
        self.closed = False

    def capture(self):
        self.captured += 1
        return True

    def inval_inode(self, ino, off=0, length=0):
        self.events.append(("inode", ino))

    def inval_entry(self, parent, name):
        self.events.append(("entry", parent, name))

    def inval_delete(self, parent, child, name):
        self.events.append(("delete", parent, child, name))

    def close(self):
        self.closed = True


class MetaFuseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "meta"
        self.root.mkdir()
        self.state_path = self.base / "state.json"
        self.state_path.write_text(json.dumps(STATE), encoding="utf-8")
        self.cache = self.base / "cache"
        self.fetched = []

        work = self.root / "动漫/2024年-冬季番/作品 (2024)"
        work.mkdir(parents=True)
        (work / "tvshow.nfo").write_text("<tvshow><title>作品</title></tvshow>", encoding="utf-8")
        (work / "Season 01").mkdir()
        write_sidecar(self.root, REL, IMAGE)
        write_sidecar(self.root, THUMB_REL, THUMB)
        write_sidecar(self.root, CAST_REL, CAST)

        def fetch(url, dest):
            self.fetched.append(url)
            if "missing.webp" in url or "broken.webp" in url:
                raise OSError("network down")
            if "actor.webp" in url:
                payload = CAST
            elif "thumb.webp" in url:
                payload = THUMB
            else:
                payload = IMAGE
            Path(dest).write_bytes(payload)

        self.fetch = fetch
        self.fs = self.make_fs()

    def make_fs(self, fetch=None):
        return meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path), owner="zccrs",
            cache_dir=str(self.cache), fetch=fetch or self.fetch)

    def test_image_cache_expiry_covers_synthetic_files_and_ignores_access_time(self):
        cache = self.cache / "old" / "cached"
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"old")
        synthetic = self.cache / ".series-nfo" / "series.nfo"
        synthetic.parent.mkdir(parents=True)
        synthetic.write_bytes(b"synthetic")
        old = time.time() - 100 * 86400
        os.utime(cache, (time.time(), old))
        os.utime(synthetic, (time.time(), old))
        cfg = self.base / "cfg.json"
        cfg.write_text(json.dumps({"image_cache_ttl_days": 90}), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(self.root, cache_dir=str(self.cache),
                                       config_path=str(cfg), fetch=self.fetch)
        fs._maybe_clean_image_cache(force=True)
        self.assertFalse(cache.exists())
        self.assertFalse(cache.parent.exists())
        self.assertFalse(synthetic.exists())
        self.assertFalse(synthetic.parent.exists())

        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"keep")
        os.utime(cache, (old, old))
        cfg.write_text(json.dumps({"image_cache_ttl_days": 0}), encoding="utf-8")
        fs._maybe_clean_image_cache(force=True)
        self.assertTrue(cache.exists())

    def test_cache_write_and_cleanup_bump_revision(self):
        doc = json.loads((self.root / (REL + ".anifin-stat")).read_text(encoding="utf-8"))
        before = meta_storage.image_cache_revision(str(self.cache))
        cache_file = Path(self.fs.ensure_cached(REL, doc))
        after_write = meta_storage.image_cache_revision(str(self.cache))
        self.assertGreater(after_write, before)
        old = time.time() - 100 * 86400
        os.utime(cache_file, (old, old))
        cfg = self.base / "rev-cfg.json"
        cfg.write_text(json.dumps({"image_cache_ttl_days": 90}), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(self.root, cache_dir=str(self.cache),
                                       config_path=str(cfg), fetch=self.fetch)
        fs._maybe_clean_image_cache(force=True)
        self.assertFalse(cache_file.exists())
        self.assertGreater(meta_storage.image_cache_revision(str(self.cache)), after_write)

    def test_cache_hit_does_not_touch_times_and_ttl_is_download_age(self):
        self.assertEqual(config.DEFAULTS["image_cache_ttl_days"], 90)
        doc = json.loads((self.root / (REL + ".anifin-stat")).read_text(encoding="utf-8"))
        cache = Path(self.fs.ensure_cached(REL, doc))
        before = cache.stat()
        revision = meta_storage.image_cache_revision(str(self.cache))
        self.fs.ensure_cached(REL, doc)
        after = cache.stat()
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(after.st_atime_ns, before.st_atime_ns)
        self.assertEqual(meta_storage.image_cache_revision(str(self.cache)), revision)
        old = time.time() - 100 * 86400
        os.utime(cache, (time.time(), old))
        fs = meta_fuse.ImageFilesystem(self.root, cache_dir=str(self.cache),
                                       config_path=str(self.base / "missing-config"), fetch=self.fetch)
        fs._maybe_clean_image_cache(force=True)
        self.assertFalse(cache.exists())

    def test_root_and_directory_getattr_are_directories(self):
        st = self.fs.getattr("/")
        self.assertTrue(stat.S_ISDIR(st["st_mode"]))
        root_st = os.stat(self.root)
        self.assertEqual(st["st_mode"] & 0o7777, root_st.st_mode & 0o7777)
        self.assertEqual(st["st_nlink"], root_st.st_nlink)
        names = self.fs.readdir("/")
        self.assertIn("动漫", names)
        self.assertNotIn("manifest.json", names)
        work_st = self.fs.getattr("/动漫/2024年-冬季番/作品 (2024)")
        self.assertTrue(stat.S_ISDIR(work_st["st_mode"]))
        self.assertEqual(self.fetched, [])

    def test_readdir_hides_directories_with_no_visible_descendants(self):
        stale = self.root / "动漫/2023年-夏季番/百姓贵族 第二季 (2023)/Season 01"
        stale.mkdir(parents=True)
        names = self.fs.readdir("/动漫/2023年-夏季番")
        self.assertNotIn("百姓贵族 第二季 (2023)", names)
        self.assertIn("作品 (2024)", self.fs.readdir("/动漫/2024年-冬季番"))

    def test_catalog_path_year_and_state_pair_use_work_year(self):
        work_rel = "动漫/2024年-秋季番/乱马1／2 (2026)"
        rel = work_rel + "/Season 03/poster.webp"
        write_sidecar(self.root, rel, IMAGE)
        (self.root / "catalog.json.gz").write_bytes(gzip.compress(json.dumps({
            "count": 1,
            "works": [{"path": work_rel, "year": "2026"}],
        }, ensure_ascii=False).encode("utf-8"), mtime=0))
        state_path = self.base / "state.json"
        state_path.write_text(json.dumps({
            "years": {
                "2024": {"meta_commit": "m2024", "media_repo": "anifin-media-2024",
                         "media_commit": "media2024"},
                "2026": {"meta_commit": "mold2026", "media_repo": "anifin-media-2026",
                         "media_commit": "synced2026"},
            },
        }), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, owner="zccrs", cache_dir=str(self.cache), fetch=self.fetch,
            state_path=str(state_path))
        fh = fs.open("/" + rel, os.O_RDONLY)
        self.assertEqual(fs.read("/" + rel, len(IMAGE), 0, fh), IMAGE)
        fs.release("/" + rel, fh)
        self.assertEqual(
            self.fetched,
            ["https://raw.githubusercontent.com/zccrs/anifin-media-2026/synced2026/"
             + quote(rel, safe="/")])

    def test_fuse_scans_meta_year_catalog(self):
        work_rel = "动漫/2024年-秋季番/乱马1／2 (2026)"
        rel = work_rel + "/Season 03/poster.webp"
        write_sidecar(self.root, rel, IMAGE)
        state_path = self.base / "state2.json"
        state_path.write_text(json.dumps({
            "years": {
                "2024": {"meta_commit": "m2024", "media_repo": "anifin-media-2024",
                         "media_commit": "media2024"},
                "2026": {"meta_commit": "m2026", "media_repo": "anifin-media-2026",
                         "media_commit": "media2026"},
            },
        }), encoding="utf-8")
        (self.root / "meta/2026").mkdir(parents=True)
        (self.root / "meta/2026/catalog.json.gz").write_bytes(gzip.compress(json.dumps({
            "count": 1,
            "works": [{"path": work_rel, "year": "2026"}],
        }, ensure_ascii=False).encode("utf-8"), mtime=0))
        fs = meta_fuse.ImageFilesystem(
            self.root, owner="zccrs", cache_dir=str(self.cache), fetch=self.fetch,
            state_path=str(state_path))
        fh = fs.open("/" + rel, os.O_RDONLY)
        self.assertEqual(fs.read("/" + rel, len(IMAGE), 0, fh), IMAGE)
        fs.release("/" + rel, fh)
        self.assertEqual(
            self.fetched,
            ["https://raw.githubusercontent.com/zccrs/anifin-media-2026/media2026/"
             + quote(rel, safe="/")])

    def test_getattr_and_readdir_do_not_download(self):
        st = self.fs.getattr("/" + REL)
        self.assertTrue(stat.S_ISREG(st["st_mode"]))
        self.assertEqual(st["st_size"], len(IMAGE))
        self.assertEqual(int(st["st_mtime"]), 1700000000)
        self.assertEqual(st["st_mode"] & 0o777, 0o644)
        self.assertEqual(self.fetched, [])

    def test_merged_layers_upper_priority_whiteout_and_copy_up(self):
        local, official, upper = (self.base / n for n in ("local", "official", "upper"))
        for root in (local, official, upper): root.mkdir()
        (self.root / "priority.txt").write_text("base")
        (official / "priority.txt").write_text("official")
        (local / "priority.txt").write_text("local")
        (upper / "priority.txt").write_text("upper")
        (self.root / "hidden.txt").write_text("base")
        fs = meta_fuse.ImageFilesystem(self.root, lower_roots=[local, official, self.root],
                                       upper=upper, cache_dir=self.cache, fetch=lambda *_: None)
        self.assertEqual(fs.open("/priority.txt", os.O_RDONLY) > 0, True)
        self.assertIn("priority.txt", fs.readdir("/"))
        fs.unlink("/hidden.txt")
        self.assertNotIn("hidden.txt", fs.readdir("/"))
        fs.unlink("/" + REL)
        self.assertNotIn("poster.webp", fs.readdir("/" + REL.rsplit("/", 1)[0]))
        fh = fs.create("/new.txt", 0o644)
        fs.write("/new.txt", b"upper write", 0, fh)
        fs.release("/new.txt", fh)
        self.assertEqual((upper / "new.txt").read_bytes(), b"upper write")

        work_rel = "动漫/2024年-冬季番/作品 (2024)"
        names = self.fs.readdir("/" + work_rel)
        self.assertIn(".", names)
        self.assertIn("..", names)
        self.assertIn("poster.webp", names)
        self.assertIn("tvshow.nfo", names)
        self.assertIn("Season 01", names)
        self.assertFalse(any(n.endswith(".anifin-stat") for n in names))
        season_names = self.fs.readdir("/" + work_rel + "/Season 01")
        self.assertIn("作品 - S01E01-thumb.webp", season_names)
        self.assertFalse(any(n.endswith(".anifin-stat") for n in season_names))

        with self.assertRaises(OSError) as ctx:
            self.fs.getattr("/" + REL + ".anifin-stat")
        self.assertEqual(ctx.exception.errno, errno.ENOENT)
        self.assertEqual(self.fetched, [])

    def test_upper_files_in_existing_lower_work_are_visible(self):
        upper = self.base / "upper-existing"
        work = "动漫/2024年-冬季番/作品 (2024)"
        rel = work + "/Season 01/download.strm"
        (upper / rel).parent.mkdir(parents=True)
        (upper / rel).write_text("http://upper.example/stream", encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=upper,
            cache_dir=self.cache, fetch=self.fetch)
        self.assertIn("作品 (2024)", fs.readdir("/动漫/2024年-冬季番"))
        self.assertIn("Season 01", fs.readdir("/" + work))
        self.assertIn("download.strm", fs.readdir("/" + work + "/Season 01"))
        fh = fs.open("/" + rel, os.O_RDONLY)
        self.assertEqual(fs.read("/" + rel, 100, 0, fh),
                         b"http://upper.example/stream")
        fs.release("/" + rel, fh)

    def test_upper_work_directory_missing_from_lower_is_hidden(self):
        upper = self.base / "upper-deleted"
        deleted = "动漫/2024年-冬季番/已删除作品 (2024)"
        (upper / deleted / "Season 01").mkdir(parents=True)
        (upper / deleted / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
        (upper / deleted / "Season 01/ep.strm").write_text(
            "http://stale.example/stream", encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=upper,
            cache_dir=self.cache, fetch=self.fetch)
        self.assertIn("动漫", fs.readdir("/"))
        self.assertIn("2024年-冬季番", fs.readdir("/动漫"))
        self.assertIn("作品 (2024)", fs.readdir("/动漫/2024年-冬季番"))
        self.assertNotIn("已删除作品 (2024)", fs.readdir("/动漫/2024年-冬季番"))
        for path in ("/" + deleted, "/" + deleted + "/tvshow.nfo",
                     "/" + deleted + "/Season 01/ep.strm"):
            with self.assertRaises(meta_fuse.FuseOSError) as ctx:
                fs.getattr(path)
            self.assertEqual(ctx.exception.errno, errno.ENOENT)
        with self.assertRaises(meta_fuse.FuseOSError) as ctx:
            fs.readdir("/" + deleted)
        self.assertEqual(ctx.exception.errno, errno.ENOENT)
        self.assertTrue((upper / deleted / "Season 01/ep.strm").is_file())
        self.assertTrue((upper / deleted / "tvshow.nfo").is_file())

    def test_upper_series_root_hidden_when_lower_work_deleted(self):
        virtual = "动漫/已删除番剧 (2024)"
        real = "动漫/2024年-冬季番/已删除番剧 (2024)"
        upper = self.base / "upper-series"
        (upper / real / "Season 01").mkdir(parents=True)
        (upper / real / "Season 01/ep.strm").write_text("http://upper/ep", encoding="utf-8")
        (upper / virtual).mkdir(parents=True)
        (upper / virtual / "stale.strm").write_text("http://upper/stale", encoding="utf-8")
        series_map = self.base / "series.json"
        series_map.write_text(json.dumps({
            "version": 1,
            "series": [{
                "dir": virtual, "root_path": real,
                "seasons": {"Season 01": real + "/Season 01"},
                "nfo": "<tvshow><title>已删除番剧</title></tvshow>",
                "hide_paths": [real],
            }],
            "hide": [real],
        }, ensure_ascii=False), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=upper,
            series_map=series_map, cache_dir=self.cache, fetch=self.fetch)
        self.addCleanup(fs.close_all)
        self.assertNotIn("已删除番剧 (2024)", fs.readdir("/动漫"))
        for path in ("/" + virtual, "/" + virtual + "/stale.strm",
                     "/" + real + "/Season 01/ep.strm"):
            with self.assertRaises(meta_fuse.FuseOSError) as ctx:
                fs.getattr(path)
            self.assertEqual(ctx.exception.errno, errno.ENOENT)
        self.assertTrue((upper / real / "Season 01/ep.strm").is_file())

        (self.root / real / "Season 01").mkdir(parents=True)
        (self.root / real / "Season 01/base.strm").write_text("base", encoding="utf-8")
        fs2 = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=upper,
            series_map=series_map, cache_dir=self.cache, fetch=self.fetch)
        self.addCleanup(fs2.close_all)
        self.assertIn("已删除番剧 (2024)", fs2.readdir("/动漫"))
        fh = fs2.open("/" + virtual + "/Season 01/ep.strm", os.O_RDONLY)
        self.assertEqual(fs2.read("/" + virtual + "/Season 01/ep.strm", 100, 0, fh),
                         b"http://upper/ep")
        fs2.release("/" + virtual + "/Season 01/ep.strm", fh)

    def test_virtual_episode_nfo_rewrites_season_and_episode_number(self):
        import re
        real_a = "动漫/2023年-夏季番/作品A (2023)"
        real_b = "动漫/2024年-春季番/作品B 第2部分 (2024)"
        real_c = "动漫/2026年-夏季番/作品C 第三季 (2026)"
        for rel, title, eps in ((real_a, "作品A", 1),
                                (real_b, "作品B 第2部分", 2),
                                (real_c, "作品C 第三季", 1)):
            season = self.root / rel / "Season 01"
            season.mkdir(parents=True, exist_ok=True)
            for ep in range(1, eps + 1):
                stem = f"{title} - S01E{ep:02d}"
                (season / (stem + ".strm")).write_text(
                    "http://real.example/" + stem, encoding="utf-8")
                os.utime(season / (stem + ".strm"), (1700000000, 1700000000))
                body = ('<?xml version="1.0" encoding="utf-8"?>\n'
                        "<episodedetails>\n"
                        f"  <title>{title} {ep}</title>\n"
                        + ("" if rel == real_b and ep == 2 else
                           f"  <episode>{ep}</episode>\n  <season>1</season>\n")
                        + "</episodedetails>\n")
                (season / (stem + ".nfo")).write_text(body, encoding="utf-8")
        upper = self.base / "upper-episode-nfo"
        series_map = self.base / "series-episode-nfo.json"
        series_map.write_text(json.dumps({
            "version": 1,
            "series": [
                {"dir": "动漫/作品 (2021)", "root_path": real_a,
                 "seasons": {"Season 02": [real_a + "/Season 01",
                                           real_b + "/Season 01"]},
                 "nfo": "<tvshow><title>作品</title></tvshow>",
                 "hide_paths": [real_a, real_b]},
                {"dir": "动漫/作品C (2026)", "root_path": real_c,
                 "seasons": {"Season 03": real_c + "/Season 01"},
                 "nfo": "<tvshow><title>作品C</title></tvshow>",
                 "hide_paths": [real_c]},
            ],
            "hide": [real_a, real_b, real_c],
        }, ensure_ascii=False), encoding="utf-8")
        os.utime(self.root / real_a / "Season 01" / "作品A - S01E01.nfo",
                 (1700000000, 1700000000))
        os.utime(series_map, (1700000000, 1700000000))
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=upper,
            series_map=series_map, cache_dir=self.base / "cache-episode-nfo",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)

        def read_virtual(vpath):
            st = fs.getattr(vpath)
            fh = fs.open(vpath, os.O_RDONLY)
            try:
                data = fs.read(vpath, st["st_size"] + 1, 0, fh)
            finally:
                fs.release(vpath, fh)
            self.assertEqual(len(data), st["st_size"])
            return data.decode("utf-8")

        b = "/动漫/作品 (2021)/Season 02/"
        self.assertIn("作品A - S02E01.nfo", fs.readdir(b.rstrip("/")))
        a_nfo = read_virtual(b + "作品A - S02E01.nfo")
        self.assertEqual(int(re.search(r"<season>\s*(\d+)", a_nfo).group(1)), 2)
        self.assertEqual(int(re.search(r"<episode>\s*(\d+)", a_nfo).group(1)), 1)
        b1 = read_virtual(b + "作品B 第2部分 - S02E02.nfo")
        self.assertEqual(int(re.search(r"<season>\s*(\d+)", b1).group(1)), 2)
        self.assertEqual(int(re.search(r"<episode>\s*(\d+)", b1).group(1)), 2)
        # Missing <season>/<episode> tags are inserted, not dropped.
        b2 = read_virtual(b + "作品B 第2部分 - S02E03.nfo")
        self.assertIn("<season>2</season>", b2)
        self.assertIn("<episode>3</episode>", b2)
        c_nfo = read_virtual("/动漫/作品C (2026)/Season 03/作品C 第三季 - S03E01.nfo")
        self.assertIn("<season>3</season>", c_nfo)
        self.assertIn("<episode>1</episode>", c_nfo)
        # Reading the virtual view never modifies the source metadata NFO.
        raw_a = (self.root / real_a / "Season 01" / "作品A - S01E01.nfo").read_text(
            encoding="utf-8")
        self.assertIn("<season>1</season>", raw_a)
        self.assertNotIn("<season>2</season>", raw_a)
        st = fs.getattr(b + "作品A - S02E01.nfo")
        self.assertEqual(st["st_mtime"], meta_fuse.VIRTUAL_EPISODE_NFO_MTIME)
        self.assertEqual((self.root / real_a / "Season 01" / "作品A - S01E01.nfo")
                         .stat().st_mtime, 1700000000)
        newer = meta_fuse.VIRTUAL_EPISODE_NFO_MTIME + 500
        os.utime(series_map, (newer, newer))
        self.assertGreaterEqual(fs.getattr(b + "作品A - S02E01.nfo")["st_mtime"], newer)
        # Non-NFO files keep their original content; media mtime is bumped so
        # Jellyfin rescans and re-reads the derived NFO.
        fh = fs.open(b + "作品A - S02E01.strm", os.O_RDONLY)
        self.assertEqual(fs.read(b + "作品A - S02E01.strm", 100, 0, fh),
                         "http://real.example/作品A - S01E01".encode("utf-8"))
        fs.release(b + "作品A - S02E01.strm", fh)
        self.assertEqual(fs.getattr(b + "作品A - S02E01.strm")["st_mtime"], newer)
        self.assertEqual((self.root / real_a / "Season 01" / "作品A - S01E01.strm")
                         .stat().st_mtime, 1700000000)

    def test_virtual_episode_nfo_cache_tracks_layer_and_file_changes(self):
        import re
        real_a = "动漫/2023年-夏季番/作品A (2023)"
        real_b = "动漫/2024年-春季番/作品B 第2部分 (2024)"
        for rel, title, ep in ((real_a, "作品A", 1), (real_a, "作品A", 2),
                               (real_b, "作品B 第2部分", 1)):
            season = self.root / rel / "Season 01"
            season.mkdir(parents=True, exist_ok=True)
            stem = f"{title} - S01E{ep:02d}"
            (season / (stem + ".strm")).write_text("http://real.example/x", encoding="utf-8")
            (season / (stem + ".nfo")).write_text(
                "<episodedetails><episode>%d</episode><season>1</season></episodedetails>" % ep,
                encoding="utf-8")
            os.utime(season / (stem + ".nfo"), (1700000000, 1700000000))
        upper = self.base / "upper-cache-test"
        # Upper target dir exists; old signature only sampled the upper dir.
        (upper / real_a / "Season 01").mkdir(parents=True)
        series_map = self.base / "series-cache-test.json"
        series_map.write_text(json.dumps({
            "version": 1,
            "series": [{
                "dir": "动漫/作品缓存 (2021)", "root_path": real_a,
                "seasons": {"Season 02": [real_a + "/Season 01", real_b + "/Season 01"]},
                "nfo": "<tvshow><title>作品缓存</title></tvshow>",
                "hide_paths": [real_a, real_b],
            }],
            "hide": [real_a, real_b],
        }, ensure_ascii=False), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=upper,
            series_map=series_map, cache_dir=self.base / "cache-episode-nfo-2",
            fetch=lambda *_: None)
        self.addCleanup(fs.close_all)
        base = "/动漫/作品缓存 (2021)/Season 02/"

        def read_ep(vpath):
            st = fs.getattr(vpath)
            fh = fs.open(vpath, os.O_RDONLY)
            try:
                text = fs.read(vpath, st["st_size"] + 1, 0, fh).decode("utf-8")
            finally:
                fs.release(vpath, fh)
            return int(re.search(r"<episode>\s*(\d+)", text).group(1))

        self.assertEqual(read_ep(base + "作品A - S02E01.nfo"), 1)
        self.assertEqual(read_ep(base + "作品B 第2部分 - S02E03.nfo"), 3)
        # In-place lower NFO edit (dir mtime unchanged) must refresh content.
        a1 = self.root / real_a / "Season 01" / "作品A - S01E01.nfo"
        a1.write_text(
            "<episodedetails><title>edited-title</title><episode>1</episode>"
            "<season>1</season></episodedetails>",
            encoding="utf-8")
        os.utime(a1, (1700000100, 1700000100))
        fh = fs.open(base + "作品A - S02E01.nfo", os.O_RDONLY)
        st = fs.getattr(base + "作品A - S02E01.nfo")
        text = fs.read(base + "作品A - S02E01.nfo", st["st_size"] + 1, 0, fh).decode("utf-8")
        fs.release(base + "作品A - S02E01.nfo", fh)
        self.assertIn("edited-title", text)
        self.assertEqual(read_ep(base + "作品A - S02E01.nfo"), 1)
        # A lower-file addition is visible even when an upper target dir exists.
        (self.root / real_b / "Season 01" / "作品B 第2部分 - S01E02.strm").write_text(
            "http://real.example/x", encoding="utf-8")
        (self.root / real_b / "Season 01" / "作品B 第2部分 - S01E02.nfo").write_text(
            "<episodedetails><episode>2</episode><season>1</season></episodedetails>",
            encoding="utf-8")
        self.assertEqual(read_ep(base + "作品B 第2部分 - S02E04.nfo"), 4)
        # Media variants without a sibling NFO get a synthesized virtual NFO
        # carrying the same virtual season/episode as the canonical episode.
        (self.root / real_b / "Season 01"
         / "作品B 第2部分 - S01E01 - 1080p.strm").write_text(
            "http://real.example/x", encoding="utf-8")
        self.assertIn("作品B 第2部分 - S02E03 - 1080p.nfo",
                      fs.readdir(base.rstrip("/")))
        self.assertEqual(read_ep(base + "作品B 第2部分 - S02E03 - 1080p.nfo"), 3)
        # Stale/partial cache entry without the file must force a recompute.
        key = ((real_a + "/Season 01", real_b + "/Season 01"), "Season 02")
        fs._episode_map_cache[key] = (fs._episode_cache_signature(key[0]), {})
        self.assertEqual(read_ep(base + "作品B 第2部分 - S02E03.nfo"), 3)

    def test_lower_layer_whiteout_device_is_hidden(self):
        lower = self.base / "official-whiteout"
        lower.mkdir()
        whiteout = lower / "episode.strm"
        try:
            os.mknod(whiteout, stat.S_IFCHR, os.makedev(0, 0))
            is_whiteout = meta_fuse.ImageFilesystem._is_whiteout_device
        except PermissionError:
            # CI containers may not have CAP_MKNOD. Keep a placeholder at the
            # exact lower-layer path and simulate the kernel's lstat result.
            whiteout.touch()
            original = meta_fuse.ImageFilesystem._is_whiteout_device
            is_whiteout = lambda path: path == str(whiteout) or original(path)
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[lower, self.root],
            cache_dir=str(self.cache), fetch=self.fetch)

        with patch.object(meta_fuse.ImageFilesystem, "_is_whiteout_device",
                          side_effect=is_whiteout):
            self.assertNotIn("episode.strm", fs.readdir("/"))
            for operation in (lambda: fs.getattr("/episode.strm"),
                              lambda: fs.open("/episode.strm", os.O_RDONLY)):
                with self.assertRaises(meta_fuse.FuseOSError) as ctx:
                    operation()
                self.assertEqual(ctx.exception.errno, errno.ENOENT)

    def test_metadata_ops_copy_up_lower_files(self):
        upper = self.base / "meta-upper"
        fs = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path),
            owner="zccrs", cache_dir=str(self.cache), fetch=self.fetch, upper=upper)
        work_rel = "动漫/2024年-冬季番/作品 (2024)"
        target = "/" + work_rel + "/tvshow.nfo"
        lower_path = self.root / work_rel / "tvshow.nfo"
        lower_mode = lower_path.stat().st_mode & 0o7777
        fs.chmod(target, 0o600)
        upper_path = upper / work_rel / "tvshow.nfo"
        self.assertEqual(upper_path.stat().st_mode & 0o7777, 0o600)
        self.assertEqual(lower_path.stat().st_mode & 0o7777, lower_mode)
        self.assertEqual(fs.getattr(target)["st_mode"] & 0o7777, 0o600)
        fs.utimens(target, (1234567890, 1234567890))
        self.assertEqual(int(upper_path.stat().st_mtime), 1234567890)
        fs.chown(target, os.getuid(), os.getgid())

        name = "/" + work_rel + "/danmu.xml"
        fh = fs.create(name, 0o644)
        fs.write(name, b"<i><d>hi</d></i>", 0, fh)
        fs.release(name, fh)
        fs.chmod(name, 0o600)
        self.assertEqual((upper / work_rel / "danmu.xml").read_bytes(), b"<i><d>hi</d></i>")
        self.assertEqual((upper / work_rel / "danmu.xml").stat().st_mode & 0o7777, 0o600)

    def test_open_read_downloads_and_caches(self):
        fh = self.fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(
            self.fetched,
            ["https://raw.githubusercontent.com/zccrs/anifin-media-2024/media2024/" + quote(REL, safe="/")])
        # Second open hits the cache (no additional download).
        fh2 = self.fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(self.fs.read("/" + REL, len(IMAGE), 0, fh2), IMAGE)
        self.fs.release("/" + REL, fh2)
        self.assertEqual(len(self.fetched), 1)

        cache_file = self.cache / REL
        self.assertTrue(cache_file.is_file())
        self.assertEqual(cache_file.read_bytes(), IMAGE)

        fs2 = self.make_fs(fetch=lambda *_: self.fail("cache should be reused"))
        fh3 = fs2.open("/" + REL, os.O_RDONLY)
        self.assertEqual(fs2.read("/" + REL, len(IMAGE), 0, fh3), IMAGE)
        fs2.release("/" + REL, fh3)
        first = self.fs.read("/" + REL, 7, 0, fh)
        rest = self.fs.read("/" + REL, len(IMAGE), 7, fh)
        self.assertEqual(first + rest, IMAGE)
        self.assertEqual(self.fs.read("/" + REL, 10, len(IMAGE), fh), b"")
        self.fs.release("/" + REL, fh)

    def test_prefixed_sidecar_exposes_virtual_image_and_uses_original_url_path(self):
        rel = "动漫/2015年-冬季番/作品 (2015)/poster.jpg"
        bad_rel = "动漫/2015年-冬季番/作品 (2015)/bad.jpg"
        prefixed = "anifin-media-2015/" + rel
        data = b"RIFFxxxxWEBPprefixed"
        write_sidecar(self.root, rel, data, path=prefixed)
        write_sidecar(self.root, bad_rel, b"bad",
                      path="anifin-media-2015/动漫/2015年-冬季番/other/bad.jpg")
        state_path = self.base / "state-prefixed.json"
        state_path.write_text(json.dumps({
            "years": {
                "2015": {"meta_repo": "anifin-meta-2015", "meta_commit": "m2015",
                         "media_repo": "anifin-media-2015", "media_commit": "media2015"},
            },
        }), encoding="utf-8")
        fetched = []

        def fetch(url, dest):
            fetched.append(url)
            Path(dest).write_bytes(data)

        fs = meta_fuse.ImageFilesystem(
            self.root, owner="zccrs", cache_dir=str(self.cache),
            fetch=fetch, state_path=str(state_path))
        names = fs.readdir("/动漫/2015年-冬季番/作品 (2015)")
        self.assertIn("poster.jpg", names)
        self.assertNotIn("poster.jpg.anifin-stat", names)
        self.assertNotIn("bad.jpg", names)
        with self.assertRaises(OSError) as ctx:
            fs.getattr("/" + bad_rel)
        self.assertEqual(ctx.exception.errno, errno.ENOENT)
        st = fs.getattr("/" + rel)
        self.assertEqual(st["st_size"], len(data))
        with patch.object(meta_fuse.MM, "raw_urls", wraps=meta_fuse.MM.raw_urls) as raw_urls:
            fh = fs.open("/" + rel, os.O_RDONLY)
            self.assertEqual(fs.read("/" + rel, len(data), 0, fh), data)
            fs.release("/" + rel, fh)
            self.assertEqual(raw_urls.call_args.kwargs.get("stat_path"), prefixed)
        self.assertEqual(
            fetched,
            ["https://raw.githubusercontent.com/zccrs/anifin-media-2015/media2015/"
             + quote(rel, safe="/")])
        self.assertTrue((self.cache / rel).is_file())
        self.assertFalse((self.cache / prefixed).exists())

    def test_visible_manifest_projects_followed_paths_and_writes_shared_upper(self):
        visible = self.base / "followed.json"
        visible.write_text(json.dumps([REL.split("/poster.webp")[0], "动漫/2024年-冬季番/另一部"]))
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=self.base / "upper",
            visible_manifest=visible, cache_dir=self.cache, fetch=self.fetch)
        names = fs.readdir("/动漫/2024年-冬季番")
        self.assertIn("作品 (2024)", names)
        self.assertIn("另一部", names)
        with self.assertRaises(OSError):
            fs.getattr("/动漫/2024年-冬季番/未追番")
        fh = fs.create("/" + REL.split("/poster.webp")[0] + "/user.txt", 0o644)
        fs.write("/" + REL.split("/poster.webp")[0] + "/user.txt", b"upper", 0, fh)
        self.assertEqual((self.base / "upper" / REL.split("/poster.webp")[0] / "user.txt").read_bytes(), b"upper")
        with self.assertRaises(OSError):
            fs.create("/动漫/2024年-冬季番/未追番/user.txt", 0o644)

    def test_default_owner_uses_environment(self):
        with patch.dict(os.environ, {
            "ANIFIN_GITHUB_OWNER": "acme",
            "ANIFIN_GITHUB_REPO": "acme/anifin",
            "ANIFIN_META_REPO": "acme/anifin-meta",
        }):
            fs = meta_fuse.ImageFilesystem(
                self.root, state_path=str(self.state_path),
                cache_dir=str(self.cache), fetch=self.fetch)
            fh = fs.open("/" + REL, os.O_RDONLY)
            self.assertEqual(fs.read("/" + REL, len(IMAGE), 0, fh), IMAGE)
            fs.release("/" + REL, fh)
        self.assertEqual(
            self.fetched,
            ["https://raw.githubusercontent.com/acme/anifin-media-2024/media2024/"
             + quote(REL, safe="/")])

    def test_common_cast_uses_common_media_repo(self):
        fh = self.fs.open("/" + CAST_REL, os.O_RDONLY)
        self.assertEqual(self.fs.read("/" + CAST_REL, len(CAST), 0, fh), CAST)
        self.fs.release("/" + CAST_REL, fh)
        self.assertEqual(
            self.fetched,
            ["https://raw.githubusercontent.com/zccrs/anifin-media-common/mediacommon/" + quote(CAST_REL, safe="/")])

    def test_real_files_pass_through_and_writes_are_readonly(self):
        path = "/动漫/2024年-冬季番/作品 (2024)/tvshow.nfo"
        fh = self.fs.open(path, os.O_RDONLY)
        self.assertIn("作品", self.fs.read(path, 100, 0, fh).decode())
        self.fs.release(path, fh)
        self.assertEqual(self.fetched, [])
        with self.assertRaises(OSError) as ctx:
            self.fs.open("/" + REL, os.O_RDWR)
        self.assertEqual(ctx.exception.errno, errno.EROFS)

    def test_read_only_mode_keeps_upper_visible_but_rejects_mutations(self):
        upper = self.base / "upper"
        upper.mkdir()
        fs = meta_fuse.ImageFilesystem(
            self.root, lower_roots=[self.root], upper=str(upper),
            cache_dir=str(self.cache), fetch=self.fetch, read_only=True)
        path = "/动漫/2024年-冬季番/作品 (2024)/tvshow.nfo"
        with self.assertRaises(OSError) as ctx:
            fs.open(path, os.O_WRONLY)
        self.assertEqual(ctx.exception.errno, errno.EROFS)
        for operation in (
                lambda: fs.create("/new.txt", 0o644),
                lambda: fs.mkdir("/new-dir", 0o755),
                lambda: fs.unlink(path),
                lambda: fs.rename(path, path + ".renamed"),
                lambda: fs.truncate(path, 0),
                lambda: fs.chmod(path, 0o600),
                lambda: fs.chown(path, -1, -1),
                lambda: fs.utimens(path, None)):
            with self.assertRaises(OSError) as ctx:
                operation()
            self.assertEqual(ctx.exception.errno, errno.EROFS)

    def test_download_failure_is_reported_without_breaking_getattr(self):
        rel = "动漫/2024年-冬季番/作品 (2024)/broken.webp"
        write_sidecar(self.root, rel, b"broken")
        st = self.fs.getattr("/" + rel)
        self.assertEqual(st["st_size"], 6)
        with self.assertRaises(OSError) as ctx:
            self.fs.open("/" + rel, os.O_RDONLY)
        self.assertEqual(ctx.exception.errno, errno.EIO)
        self.assertGreaterEqual(len(self.fetched), 1)
        self.assertTrue(all("broken.webp" in url for url in self.fetched))
        self.assertFalse(any(p.name.startswith("broken") for p in self.cache.rglob("*")))

    def test_corrupt_cache_is_redownloaded(self):
        fh = self.fs.open("/" + REL, os.O_RDONLY)
        self.fs.release("/" + REL, fh)
        cache_file = self.cache / REL
        cache_file.write_bytes(b"x" * len(IMAGE))  # same size, wrong content
        rec = RecordingNotifier()
        fs2 = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path), owner="zccrs",
            cache_dir=str(self.cache), fetch=self.fetch, notifier=rec)
        fh2 = fs2.open("/" + REL, os.O_RDONLY)
        self.assertEqual(fs2.read("/" + REL, len(IMAGE), 0, fh2), b"x" * len(IMAGE))
        fs2.release("/" + REL, fh2)
        self.assertEqual(len(self.fetched), 1)
        self.assertTrue(fs2._verify_flush(2.0))
        self.assertEqual(len(self.fetched), 2)
        self.assertEqual(cache_file.read_bytes(), IMAGE)
        self.assertIn(("inode", REL), rec.events)
        fs2.close_all()

    def test_cache_size_hit_returns_before_async_sha_and_dedupes(self):
        cache_file = self.cache / REL
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(IMAGE)
        started = threading.Event()
        release = threading.Event()
        calls = []

        def slow_sha(path):
            calls.append(path)
            started.set()
            release.wait(5)
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()

        fs = self.make_fs()
        fs._sha256_file = slow_sha
        doc = json.loads((self.root / (REL + ".anifin-stat")).read_text(encoding="utf-8"))
        begin = time.monotonic()
        dest = fs.ensure_cached(REL, doc)
        dest2 = fs.ensure_cached(REL, doc)
        self.assertEqual(dest, dest2)
        self.assertLess(time.monotonic() - begin, 1.0)
        self.assertTrue(started.wait(2.0))
        self.assertEqual(len(calls), 1)
        release.set()
        self.assertTrue(fs._verify_flush(2.0))
        self.assertEqual(self.fetched, [])
        self.assertIn(fs._validated_key(dest, doc), fs._validated)
        fs.close_all()

    def test_cache_size_mismatch_redownloads_immediately_and_notifies(self):
        cache_file = self.cache / REL
        cache_file.parent.mkdir(parents=True)
        cache_file.write_bytes(b"bad")
        rec = RecordingNotifier()
        fs = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path), owner="zccrs",
            cache_dir=str(self.cache), fetch=self.fetch, notifier=rec)
        fh = fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(fs.read("/" + REL, len(IMAGE), 0, fh), IMAGE)
        fs.release("/" + REL, fh)
        self.assertEqual(cache_file.read_bytes(), IMAGE)
        self.assertEqual(len(self.fetched), 1)
        self.assertIn(("inode", REL), rec.events)
        fs.close_all()

    def test_cache_paths_are_relative_without_dedup_and_reject_escape(self):
        other_rel = "动漫/2024年-冬季番/作品 (2024)/fanart.webp"
        write_sidecar(self.root, other_rel, IMAGE)
        self.assertEqual(self.fs._cache_key(REL), str(self.cache / REL))
        self.assertEqual(self.fs._cache_key(other_rel), str(self.cache / other_rel))
        for bad in ("../escape.webp", "/abs/escape.webp", "动漫/../../escape.webp"):
            with self.subTest(bad=bad):
                with self.assertRaises(OSError) as ctx:
                    self.fs._cache_key(bad)
                self.assertEqual(ctx.exception.errno, errno.EINVAL)

        fh1 = self.fs.open("/" + REL, os.O_RDONLY)
        fh2 = self.fs.open("/" + other_rel, os.O_RDONLY)
        self.fs.release("/" + REL, fh1)
        self.fs.release("/" + other_rel, fh2)
        self.assertEqual(len(self.fetched), 2)
        self.assertEqual((self.cache / REL).read_bytes(), IMAGE)
        self.assertEqual((self.cache / other_rel).read_bytes(), IMAGE)
        self.assertFalse(any(p.name == hashlib.sha256(IMAGE).hexdigest()
                             for p in self.cache.rglob("*")))

    def test_invalid_or_mismatched_sidecar_is_hidden(self):
        rel = "动漫/2024年-冬季番/作品 (2024)/bad.webp"
        write_sidecar(self.root, rel, b"bad", path="动漫/2024年-冬季番/other/bad.webp")
        with self.assertRaises(OSError) as ctx:
            self.fs.getattr("/" + rel)
        self.assertEqual(ctx.exception.errno, errno.ENOENT)
        names = self.fs.readdir("/动漫/2024年-冬季番/作品 (2024)")
        self.assertNotIn("bad.webp", names)
        self.assertNotIn("bad.webp.anifin-stat", names)

    def test_fuse_uses_synced_state_pair(self):
        state_path = self.base / "state-synced.json"
        state_path.write_text(json.dumps({
            "active_commit": "root-old",
            "years": {
                "2024": {"meta_repo": "anifin-meta-2024", "meta_commit": "mold",
                         "media_repo": "anifin-media-2024", "media_commit": "oldmedia",
                         "root_commit": "root-old"},
            },
        }), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, owner="zccrs", cache_dir=str(self.cache), fetch=self.fetch,
            state_path=str(state_path))
        fh = fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(fs.read("/" + REL, len(IMAGE), 0, fh), IMAGE)
        fs.release("/" + REL, fh)
        self.assertEqual(
            self.fetched,
            ["https://raw.githubusercontent.com/zccrs/anifin-media-2024/oldmedia/" + quote(REL, safe="/")])
        self.assertNotIn("media2024", self.fetched[0])

    def test_fuse_rejects_unpaired_meta_commit_without_media(self):
        state_path = self.base / "state-unpaired.json"
        state_path.write_text(json.dumps({
            "years": {
                "2024": {"meta_repo": "anifin-meta-2024", "meta_commit": "unknown",
                         "media_repo": "anifin-media-2024", "media_commit": ""},
            },
        }), encoding="utf-8")
        fs = meta_fuse.ImageFilesystem(
            self.root, owner="zccrs", cache_dir=str(self.cache), fetch=self.fail_fetch,
            state_path=str(state_path))
        with self.assertRaises(OSError) as ctx:
            fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(ctx.exception.errno, errno.EIO)

    def test_missing_state_means_no_download(self):
        fs = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.base / "missing" / "state.json"),
            owner="zccrs", cache_dir=str(self.cache), fetch=self.fail_fetch)
        st = fs.getattr("/" + REL)
        self.assertEqual(st["st_size"], len(IMAGE))
        with self.assertRaises(OSError) as ctx:
            fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(ctx.exception.errno, errno.EIO)

    def test_fuse_notifier_captures_libfuse_and_calls_notify(self):
        lib = _FakeLibfuse()
        logs = []
        with patch.dict(sys.modules, {"fuse": _fake_fuse_module(lib)}):
            notifier = meta_fuse.FuseNotifier(log=logs.append, delay=0)
            self.assertTrue(notifier.capture())
            self.assertEqual(notifier.session, 0x2222)
            self.assertEqual(notifier.channel, 0x3333)
            self.assertEqual(lib.fuse_get_session.argtypes, [ctypes.c_void_p])
            self.assertEqual(lib.fuse_get_session.restype, ctypes.c_void_p)
            self.assertEqual(lib.fuse_session_next_chan.argtypes,
                             [ctypes.c_void_p, ctypes.c_void_p])
            self.assertEqual(lib.fuse_session_next_chan.restype, ctypes.c_void_p)
            self.assertEqual(
                lib.fuse_lowlevel_notify_inval_inode.argtypes[0], ctypes.c_void_p)
            notifier.inval_inode(123, 0, 0)
            notifier.inval_entry(7, "poster.webp")
            notifier.inval_delete(7, 8, "poster.webp")
            self.assertTrue(notifier.flush(1.0))
            notifier.close()
        self.assertEqual(logs, [])
        inode_call = lib.fuse_lowlevel_notify_inval_inode.calls[0]
        self.assertEqual(inode_call[0].value, 0x3333)
        self.assertEqual(inode_call[1].value, 123)
        self.assertEqual(inode_call[2].value, 0)
        self.assertEqual(inode_call[3].value, 0)
        entry_call = lib.fuse_lowlevel_notify_inval_entry.calls[0]
        self.assertEqual(entry_call[1].value, 7)
        self.assertEqual(entry_call[2].value, b"poster.webp")
        self.assertEqual(entry_call[3].value, len(b"poster.webp"))
        delete_call = lib.fuse_lowlevel_notify_delete.calls[0]
        self.assertEqual(delete_call[1].value, 7)
        self.assertEqual(delete_call[2].value, 8)
        self.assertEqual(delete_call[3].value, b"poster.webp")

    def test_fuse_notifier_resolves_paths_against_mountpoint(self):
        mount = self.base / "mount"
        mount.mkdir()
        child = mount / "poster.webp"
        child.write_bytes(b"x")
        lib = _FakeLibfuse()
        with patch.dict(sys.modules, {"fuse": _fake_fuse_module(lib)}):
            notifier = meta_fuse.FuseNotifier(mountpoint=mount, delay=0)
            self.assertTrue(notifier.capture())
            notifier.inval_inode("poster.webp")
            notifier.inval_entry("", "poster.webp")
            notifier.inval_delete("", "poster.webp", "poster.webp")
            self.assertTrue(notifier.flush(1.0))
            notifier.close()
        self.assertEqual(
            lib.fuse_lowlevel_notify_inval_inode.calls[0][1].value,
            os.lstat(child).st_ino)
        self.assertEqual(
            lib.fuse_lowlevel_notify_inval_entry.calls[0][1].value,
            os.lstat(mount).st_ino)
        self.assertEqual(
            lib.fuse_lowlevel_notify_delete.calls[0][2].value,
            os.lstat(child).st_ino)

    def test_fuse_notifier_degrades_silently_without_symbols_or_fuse(self):
        lib = _FakeLibfuse()
        del lib.fuse_lowlevel_notify_delete
        logs = []
        with patch.dict(sys.modules, {"fuse": _fake_fuse_module(lib)}):
            notifier = meta_fuse.FuseNotifier(log=logs.append, delay=0)
            self.assertFalse(notifier.capture())
            self.assertFalse(notifier.inval_inode(1))
            self.assertFalse(notifier.inval_entry(1, "a"))
            self.assertFalse(notifier.inval_delete(1, 2, "a"))
        self.assertEqual(logs, [])

    def test_fuse_notifier_degrades_when_context_or_channel_missing(self):
        for lib, expected in ((_FakeLibfuse(context=False), "context"),
                              (_FakeLibfuse(channel=0), "channel")):
            logs = []
            with patch.dict(sys.modules, {"fuse": _fake_fuse_module(lib)}):
                notifier = meta_fuse.FuseNotifier(log=logs.append, delay=0)
                self.assertFalse(notifier.capture())
                self.assertFalse(notifier.inval_inode(1))
                self.assertFalse(notifier.inval_entry(1, "a"))
                self.assertFalse(notifier.inval_delete(1, 2, "a"))
            self.assertEqual(logs, [])
        logs = []
        with patch.dict(sys.modules, {"fuse": None}):
            notifier = meta_fuse.FuseNotifier(log=logs.append, delay=0)
            self.assertFalse(notifier.capture())
            self.assertFalse(notifier.inval_inode(1))
            self.assertFalse(notifier.inval_delete(1, 2, "a"))
        self.assertEqual(logs, [])

    def test_missing_fuse_handle_does_not_break_upper_write_or_log(self):
        logs = []
        upper = self.base / "quiet-upper"
        fs = meta_fuse.ImageFilesystem(
            self.root, upper=upper, cache_dir=str(self.cache), fetch=self.fetch,
            log=logs.append, mountpoint=str(self.base / "not-mounted"))
        fh = fs.create("/quiet.txt", 0o644)
        self.assertEqual(fs.write("/quiet.txt", b"still works", 0, fh), 11)
        self.assertEqual((upper / "quiet.txt").read_bytes(), b"still works")
        fs.release("/quiet.txt", fh)
        self.assertEqual(logs, [])
        fs.close_all()

    def test_notifications_follow_completed_mutation_and_cache_install(self):
        upper = self.base / "ordered-upper"
        cache_dir = self.base / "ordered-cache"
        observations = []

        class InspectNotifier(RecordingNotifier):
            def inval_inode(inner, rel, off=0, length=0):
                if rel == "ordered.txt":
                    observations.append(("write", (upper / rel).read_bytes()))
                elif str(rel).endswith("poster.webp"):
                    cached_files = [p for p in cache_dir.rglob("*") if p.is_file()]
                    observations.append(("cache", bool(cached_files)))
                super().inval_inode(rel, off, length)

            def inval_entry(inner, parent, name):
                if name == "ordered.txt":
                    observations.append(("create", (upper / name).exists()))
                super().inval_entry(parent, name)

        rec = InspectNotifier()
        fs = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path),
            cache_dir=str(cache_dir), fetch=self.fetch,
            upper=upper, notifier=rec)
        fh = fs.create("/ordered.txt", 0o644)
        fs.write("/ordered.txt", b"done", 0, fh)
        fh_img = fs.open("/" + REL, os.O_RDONLY)
        self.assertEqual(observations[:2], [("create", True), ("write", b"done")])
        self.assertEqual(observations[:3], [
            ("create", True), ("write", b"done"), ("cache", True)])
        fs.release("/ordered.txt", fh)
        fs.release("/" + REL, fh_img)
        fs.close_all()

    def test_notifier_hooks_for_write_truncate_tree_and_cache(self):
        upper = self.base / "upper"
        upper.mkdir()
        rec = RecordingNotifier()
        fs = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path),
            cache_dir=str(self.cache), fetch=self.fetch, upper=upper,
            notifier=rec, mountpoint=str(self.base / "mount"))
        fh = fs.create("/new.txt", 0o644)
        self.assertIn(("entry", "", "new.txt"), rec.events)
        fs.write("/new.txt", b"data", 0, fh)
        self.assertIn(("inode", "new.txt"), rec.events)
        fs.truncate("/new.txt", 2)
        self.assertGreaterEqual(rec.events.count(("inode", "new.txt")), 2)
        fs.unlink("/new.txt")
        self.assertIn(("delete", "", "new.txt", "new.txt"), rec.events)
        fs.mkdir("/dir", 0o755)
        self.assertIn(("entry", "", "dir"), rec.events)
        fs.rename("/dir", "/dir2")
        self.assertIn(("delete", "", "dir", "dir"), rec.events)
        self.assertIn(("entry", "", "dir2"), rec.events)
        fs.rmdir("/dir2")
        self.assertIn(("delete", "", "dir2", "dir2"), rec.events)
        fs.release("/new.txt", fh)

        cache_rec = RecordingNotifier()
        cache_fs = meta_fuse.ImageFilesystem(
            self.root, state_path=str(self.state_path),
            owner="zccrs", cache_dir=str(self.base / "cache2"), fetch=self.fetch,
            notifier=cache_rec, mountpoint=str(self.base / "mount"))
        fh2 = cache_fs.open("/" + REL, os.O_RDONLY)
        self.assertIn(("inode", REL), cache_rec.events)
        cache_fs.release("/" + REL, fh2)
        cache_fs.close_all()
        self.assertTrue(cache_rec.closed)

    def test_serve_ops_init_and_destroy_close_notifier(self):
        lib = _FakeLibfuse()
        logs = []
        fake = _fake_fuse_module(lib)
        fake.Operations = object
        calls = []

        def run_fuse(ops, mountpoint, **kwargs):
            calls.append(mountpoint)
            ops.init("/")
            ops.destroy("/")
            return 0

        fake.FUSE = run_fuse
        mount = self.base / "mount2"
        with patch.dict(sys.modules, {"fuse": fake}):
            meta_fuse.serve(str(mount), str(self.root), state_path=str(self.state_path),
                            cache_dir=str(self.cache), log=logs.append)
        self.assertEqual(calls, [str(mount)])
        self.assertEqual(len(lib.fuse_get_session.calls), 1)
        self.assertEqual(lib.fuse_get_session.calls[0][0].value, 0x1111)
        self.assertIsNone(lib.fuse_session_next_chan.calls[0][1])
        self.assertEqual(logs, [])

    def fail_fetch(self, *args):
        self.fail("download must not run: %r" % (args,))


if __name__ == "__main__":
    unittest.main()
