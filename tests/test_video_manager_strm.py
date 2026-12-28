"""VideoManager .strm 写入/解析/占位回退/季目录分离单测。"""
import hashlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import library
import meta_layout as ML
import placeholder
import video_manager
import video_store
import videolayout as VL

WORK = {
    "id": "abcdef123456", "title": "Test", "library": "动漫", "year": "2026",
    "tmdb": "1", "path": "动漫/2026年-春季番/Test (2026) {tmdb-1}",
    "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]},
                {"season": 2, "episodes": [{"ep": 1}]}],
}
MOVIE = {
    "id": "abc123456789", "title": "电影", "library": "电影", "year": "2024",
    "tmdb": "9", "path": "电影/电影 (2024)", "seasons": [],
}


class Fake115Client:
    def __init__(self, tree):
        self.tree = tree
        self.deleted = []

    def fs_delete(self, arg):
        fid = str(arg.get("fid") if isinstance(arg, dict) else arg)
        self.deleted.append(fid)
        for entries in self.tree.values():
            for item in list(entries):
                if str(item.get("fid") or item.get("cid") or "") == fid:
                    entries.remove(item)
        return {"state": True}


class StrmWriteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.cfg = {
            "meta_dir": str(self.meta), "public_base": "http://example.test",
            "follow": [],
            "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                             "virtual": "/115网盘/视频"},
            "mounts": [{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}],
        }

    def _write(self, work, fname, fid="m1~f1", provider="115", season=1, ep=1, cfg=None):
        cfg = cfg or self.cfg
        with patch("videolayout.ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch("video_events.playback_ready") as ready:
            dst = video_manager.VideoManager(cfg).write_strm(
                work, work["title"], fid, fname, provider, season, ep)
        return dst, ready

    def test_write_strm_uses_season_directory_and_resolved_playback_event(self):
        dst, ready = self._write(WORK, "Test - S02E01.mkv", "m1~f2", season=2, ep=1)
        self.assertEqual(Path(dst), self.meta / WORK["path"] / "Season 02" / "Test - S02E01.strm")
        self.assertFalse((self.meta / WORK["path"] / "Season 01").exists())
        self.assertIn("/v/115/m1~f2/Test%20-%20S02E01.mkv", Path(dst).read_text(encoding="utf-8"))
        ready.assert_called_once_with(WORK["id"], 2, 1)

        # 未显式传季集时，必须用解析后的季集唤醒点播等待，而不是 None。
        work = dict(WORK, seasons=[{"season": 2, "episodes": [{"ep": 3}]}])
        with patch("videolayout.ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch("video_events.playback_ready") as ready2:
            dst2 = video_manager.VideoManager(self.cfg).write_strm(
                work, "Test", "m1~f3", "Test - S02E03.mkv", "115")
        self.assertEqual(Path(dst2).name, "Test - S02E03.strm")
        self.assertEqual(Path(dst2).parent.name, "Season 02")
        ready2.assert_called_once_with(WORK["id"], 2, 3)

    def test_write_strm_publishes_file_landed_event(self):
        with patch("videolayout.ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch("video_events.playback_ready"), \
             patch("events.publish") as publish:
            dst = video_manager.VideoManager(self.cfg).write_strm(
                WORK, WORK["title"], "m1~f9", "Test - S01E01.mkv", "115", 1, 1)
        publish.assert_any_call("file.landed", {
            "work_id": WORK["id"], "season": 1, "episode": 1,
            "provider": "115", "path": dst})

    def test_write_strm_keeps_seasons_separate(self):
        season1 = self.meta / WORK["path"] / "Season 01"
        season1.mkdir(parents=True)
        s1 = season1 / "Test - S01E01.strm"
        s1.write_text("http://example.test/v/115/m1~old/Test - S01E01.mkv", encoding="utf-8")
        dst, _ = self._write(WORK, "Test - S02E01.mkv", "m1~new", season=2, ep=1)
        self.assertEqual(Path(dst).parent.name, "Season 02")
        self.assertIn("m1~old", s1.read_text(encoding="utf-8"))
        vm = video_manager.VideoManager(self.cfg)
        self.assertIn("m1~old", vm.find_real_url(WORK, 1, 1))
        self.assertIn("m1~new", vm.find_real_url(WORK, 2, 1))

    def test_write_strm_replaces_versioned_placeholder_in_place(self):
        season = self.meta / WORK["path"] / "Season 01"
        season.mkdir(parents=True)
        ph = season / "Test - S01E01 - 1080p.strm"
        ph.write_text("http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        dst, _ = self._write(WORK, "Test - S01E01 - 1080p.mkv", "m1~f1", season=1, ep=1)
        self.assertEqual(Path(dst), ph)
        self.assertEqual(sorted(p.name for p in season.iterdir()),
                         ["Test - S01E01 - 1080p.strm"])
        self.assertIn("/v/115/m1~f1/", ph.read_text(encoding="utf-8"))

    def test_write_strm_preserves_other_version_and_updates_same_version(self):
        season = self.meta / WORK["path"] / "Season 01"
        season.mkdir(parents=True)
        first, _ = self._write(WORK, "Test - S01E01 - 1080p.mkv", "m1~a", season=1, ep=1)
        second, _ = self._write(WORK, "Test - S01E01 - 2160p.mkv", "m1~b", season=1, ep=1)
        again, _ = self._write(WORK, "Test - S01E01 - 1080p.mkv", "m1~c", season=1, ep=1)
        self.assertEqual(Path(first).name, "Test - S01E01 - 1080p.strm")
        self.assertEqual(Path(second).name, "Test - S01E01 - 2160p.strm")
        self.assertEqual(Path(again), Path(first))
        self.assertIn("m1~c", Path(first).read_text(encoding="utf-8"))
        self.assertIn("m1~b", Path(second).read_text(encoding="utf-8"))

    def test_write_strm_movie_versions_in_work_root(self):
        root = self.meta / MOVIE["path"]
        root.mkdir(parents=True)
        a, _ = self._write(MOVIE, "电影 (2024).mkv", "m1~1", season=1, ep=1)
        b, _ = self._write(MOVIE, "电影 (2024) - 1080p.mkv", "m1~2", season=1, ep=1)
        c, _ = self._write(MOVIE, "电影 (2024) - 2160p.mkv", "m1~3", season=1, ep=1)
        self.assertEqual(Path(a), root / "电影.strm")
        self.assertEqual(Path(b), root / "电影 - 1080p.strm")
        self.assertEqual(Path(c), root / "电影 - 2160p.strm")
        self.assertFalse((root / "Season 01").exists())
        vm = video_manager.VideoManager(self.cfg)
        url = vm.find_real_url(MOVIE, 1, 1, movie=True)
        self.assertIn("/v/115/", url)

    def test_write_strm_returns_none_without_stream_base(self):
        cfg = dict(self.cfg, public_base="", user_meta_host="")
        with patch.object(video_manager.C, "stream_base", return_value=""):
            dst = video_manager.VideoManager(cfg).write_strm(
                WORK, "Test", "m1~f1", "Test - S01E01.mkv", "115", 1, 1)
        self.assertIsNone(dst)
        self.assertFalse((self.meta / WORK["path"]).exists())

    def test_write_strm_infers_episode_from_filename(self):
        dst, ready = self._write(WORK, "Test - 03.mkv", "m1~f3", season=1, ep=None)
        self.assertEqual(Path(dst).name, "Test - S01E03.strm")
        ready.assert_called_once_with(WORK["id"], 1, 3)

    def test_write_strm_followed_work_uses_shared_writable_upper(self):
        upper = self.root / "upper"
        cfg = dict(self.cfg, follow=[{"id": WORK["id"]}])
        with patch.object(ML, "USER_LAYER_ROOT", str(upper)), \
             patch("jf_libraries.sync_user_work") as sync, \
             patch("videolayout.ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch("played_guard.clear_local_path"), \
             patch("video_events.notify"), \
             patch("video_events.playback_ready"):
            dst = video_manager.VideoManager(cfg).write_strm(
                WORK, "Test", "m1~f1", "Test - S01E01.mkv", "115", 1, 1)
        self.assertTrue(Path(dst).is_file())
        self.assertEqual(Path(dst).parent, upper / WORK["path"] / "Season 01")
        sync.assert_called_once_with(WORK["path"])

    def test_write_strm_clears_played_guard_when_replacing_placeholder(self):
        season = self.meta / WORK["path"] / "Season 01"
        season.mkdir(parents=True)
        ph = season / "Test - S01E01.strm"
        ph.write_text("http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        called = threading.Event()
        seen = []
        def clear(path, log=None):
            seen.append((path, log))
            called.set()
        with patch("videolayout.ensure_work_dir"), \
             patch.object(library, "invalidate"), \
             patch("played_guard.clear_local_path", side_effect=clear), \
             patch("video_events.notify"), \
             patch("video_events.playback_ready"):
            dst = video_manager.VideoManager(self.cfg).write_strm(
                WORK, "Test", "m1~f1", "Test - S01E01.mkv", "115", 1, 1)
        self.assertTrue(called.wait(2))
        self.assertEqual(seen[0][0], dst)


class StrmResolveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.meta = self.root / "meta"
        self.cfg = {
            "meta_dir": str(self.meta), "public_base": "http://example.test",
            "follow": [],
            "video_target": {"mount_id": "m1", "type": "115", "cid": "root",
                             "virtual": "/115网盘/视频"},
            "mounts": [{"id": "m1", "type": "115", "name": "115网盘", "cookies": "ck"}],
        }

    def test_find_real_url_and_file_skip_placeholder_and_wrong_season(self):
        s1 = self.meta / WORK["path"] / "Season 01"
        s2 = self.meta / WORK["path"] / "Season 02"
        s1.mkdir(parents=True)
        s2.mkdir(parents=True)
        (s1 / "Test - S01E01.strm").write_text(
            "http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        real = s1 / "Test - S01E01 - 1080p.strm"
        real.write_text("http://example.test/v/115/m1~f1/Test - S01E01.mkv", encoding="utf-8")
        (s1 / "Test - S01E01 - bad.strm").write_text("not-a-url", encoding="utf-8")
        (s2 / "Test - S02E01.strm").write_text(
            "http://example.test/v/placeholder/abcdef123456/S02E01", encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        self.assertEqual(vm.find_real_url(WORK, 1, 1),
                         "http://example.test/v/115/m1~f1/Test - S01E01.mkv")
        self.assertEqual(vm.find_real_strm_file(WORK, 1, 1),
                         (str(real), "http://example.test/v/115/m1~f1/Test - S01E01.mkv"))
        self.assertEqual(vm.find_real_url(WORK, 2, 1), "")
        self.assertEqual(vm.find_real_strm_file(WORK, 2, 1), ("", ""))

    def test_find_real_url_checks_later_root_when_meta_has_placeholder(self):
        s1 = self.meta / WORK["path"] / "Season 01"
        s1.mkdir(parents=True)
        (s1 / "Test - S01E01.strm").write_text(
            "http://example.test/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        alt = self.root / "alt"
        s1_alt = alt / WORK["path"] / "Season 01"
        s1_alt.mkdir(parents=True)
        (s1_alt / "Test - S01E01.strm").write_text(
            "http://example.test/v/115/m1~alt/Test - S01E01.mkv", encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        with patch.object(ML, "META_ROOT", str(alt)), \
             patch.object(video_manager, "library_builtin_dir", return_value=""):
            self.assertEqual(vm.find_real_url(WORK, 1, 1),
                             "http://example.test/v/115/m1~alt/Test - S01E01.mkv")

    def test_find_real_url_movie(self):
        root = self.meta / MOVIE["path"]
        root.mkdir(parents=True)
        (root / "电影.strm").write_text(
            "http://example.test/v/placeholder/abc123456789/movie", encoding="utf-8")
        (root / "电影 - 1080p.strm").write_text(
            "http://example.test/v/115/m1~m/电影.mkv", encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        self.assertEqual(vm.find_real_url(MOVIE, 1, 1, movie=True),
                         "http://example.test/v/115/m1~m/电影.mkv")

    def test_parse_strm_url_kinds(self):
        vm = video_manager.VideoManager(self.cfg)
        empty = vm.parse_strm_url("  ")
        self.assertEqual(empty["kind"], "empty")
        self.assertFalse(empty["is_real"])

        ph = vm.parse_strm_url("http://x/v/placeholder/abcdef123456/S02E03.mp4/")
        self.assertEqual(ph["kind"], "placeholder")
        self.assertTrue(ph["is_placeholder"])
        self.assertEqual((ph["work_id"], ph["season"], ph["episode"], ph["movie"]),
                         ("abcdef123456", 2, 3, False))
        movie_ph = vm.parse_strm_url("http://x/v/placeholder/abcdef123456/movie")
        self.assertTrue(movie_ph["movie"])

        real = vm.parse_strm_url(
            "http://x/v/115/m1~f1/Test%20-%20S01E01.mkv")
        self.assertEqual(real["kind"], "real")
        self.assertTrue(real["is_real"])
        self.assertEqual((real["provider"], real["fid"], real["name"]),
                         ("115", "m1~f1", "Test - S01E01.mkv"))
        self.assertEqual(real["request_path"], "/v/115/m1~f1/Test - S01E01.mkv")

        quark = vm.parse_strm_url("https://x/v/quark/mq~f1")
        self.assertEqual((quark["provider"], quark["fid"], quark["name"]),
                         ("quark", "mq~f1", ""))
        local = vm.parse_strm_url("https://x/v/local/key/Video.mp4")
        self.assertEqual((local["provider"], local["name"]), ("local", "Video.mp4"))
        ext = vm.parse_strm_url("https://cdn.example/path/Video.mp4?token=1")
        self.assertEqual((ext["provider"], ext["name"]), ("external", "Video.mp4"))
        self.assertEqual(vm.parse_strm_url("ftp://x/v/115/a/b.mkv")["kind"], "invalid")
        self.assertEqual(vm.parse_strm_url("magnet:?xt=urn:btih:" + "a" * 40)["kind"],
                         "invalid")

    def test_parse_strm_storage_path_and_file(self):
        vm = video_manager.VideoManager(self.cfg)
        info = vm.parse_strm("http://x/v/115/m1~f1/Test%20-%20S01E01.mkv",
                             work=WORK, season=1, episode=1)
        self.assertEqual(
            info["storage_path"],
            "/115网盘/视频/动漫/Test (2026) {tmdb-1}/Season 01/Test - S01E01.mkv")
        movie_info = vm.parse_strm("http://x/v/115/m1~m/电影.mkv", work=MOVIE)
        self.assertEqual(movie_info["storage_path"], "/115网盘/视频/电影/电影 (2024)/电影.mkv")
        no_ext = vm.parse_strm("http://x/v/115/m1~f1/Test", work=WORK, season=2, episode=1)
        self.assertEqual(
            no_ext["storage_path"],
            "/115网盘/视频/动漫/Test (2026) {tmdb-1}/Season 02/Test.mkv")
        ph = vm.parse_strm("http://x/v/placeholder/abcdef123456/S01E01", work=WORK)
        self.assertEqual(ph["storage_path"], "")

        fp = self.root / "a.strm"
        fp.write_text("http://x/v/115/m1~f1/a.mkv\n", encoding="utf-8")
        self.assertEqual(vm.parse_strm_file(str(fp))["url"], "http://x/v/115/m1~f1/a.mkv")
        self.assertEqual(vm.parse_strm_file(str(self.root / "missing.strm"))["kind"], "empty")

    def test_downgrade_invalid_real_strm_only_target_episode_and_season(self):
        s1 = self.meta / WORK["path"] / "Season 01"
        s2 = self.meta / WORK["path"] / "Season 02"
        s1.mkdir(parents=True)
        s2.mkdir(parents=True)
        ep1 = s1 / "Test - S01E01 - 1080p.strm"
        ep1.write_text("http://x/v/115/m1~f1/Test - S01E01.mkv", encoding="utf-8")
        ep2 = s1 / "Test - S01E02.strm"
        ep2.write_text("http://x/v/115/m1~f2/Test - S01E02.mkv", encoding="utf-8")
        ph = s1 / "Test - S01E01.strm"
        ph.write_text("http://x/v/placeholder/abcdef123456/S01E01", encoding="utf-8")
        other_season = s2 / "Test - S02E01.strm"
        other_season.write_text("http://x/v/115/m1~f3/Test - S02E01.mkv", encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        count = vm.downgrade_invalid_real_strm(WORK["id"], WORK, 1, 1)
        self.assertEqual(count, 1)
        self.assertTrue(placeholder.is_placeholder_url(ep1.read_text(encoding="utf-8")))
        self.assertIn("m1~f2", ep2.read_text(encoding="utf-8"))
        self.assertTrue(placeholder.is_placeholder_url(ph.read_text(encoding="utf-8")))
        self.assertIn("m1~f3", other_season.read_text(encoding="utf-8"))

    def test_downgrade_invalid_real_strm_movie_and_failure(self):
        root = self.meta / MOVIE["path"]
        root.mkdir(parents=True)
        a = root / "电影 - 1080p.strm"
        a.write_text("http://x/v/115/m1~m/电影.mkv", encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        self.assertEqual(vm.downgrade_invalid_real_strm(MOVIE["id"], MOVIE, 1, 1), 1)
        self.assertTrue(placeholder.is_placeholder_url(a.read_text(encoding="utf-8")))
        b = root / "电影 - 2160p.strm"
        b.write_text("http://x/v/115/m1~m2/电影.mkv", encoding="utf-8")
        with patch.object(placeholder, "make_url", side_effect=RuntimeError("no base")):
            self.assertEqual(vm.downgrade_invalid_real_strm(MOVIE["id"], MOVIE, 1, 1), 0)
        self.assertIn("m1~m2", b.read_text(encoding="utf-8"))

    def test_playable_url_and_episode_status_prefer_real_then_storage(self):
        s1 = self.meta / WORK["path"] / "Season 01"
        s1.mkdir(parents=True)
        (s1 / "Test - S01E01.strm").write_text(
            "http://example.test/v/115/m1~real/Test - S01E01.mkv", encoding="utf-8")
        (s1 / "Test - S01E02.strm").write_text(
            "http://example.test/v/placeholder/abcdef123456/S01E02", encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        st1 = vm.episode_status(WORK, 1, 1)
        self.assertTrue(st1["exists"])
        self.assertFalse(st1["placeholder"])
        self.assertEqual(st1["url"], "http://example.test/v/115/m1~real/Test - S01E01.mkv")
        records = [{"provider": "115", "fid": "f2", "pc": "p2", "mount_id": "m1",
                    "name": "Test - S01E02.mkv"}]
        with patch.object(video_manager.VideoManager, "list_videos", return_value=records):
            st2 = vm.episode_status(WORK, 1, 2)
        self.assertTrue(st2["exists"])
        self.assertTrue(st2["placeholder"])
        self.assertEqual(st2["url"],
                         "http://example.test/v/115/m1~p2/Test%20-%20S01E02.mkv")
        with patch.object(video_manager.VideoManager, "list_videos", return_value=records):
            self.assertEqual(vm.playable_url(WORK, 1, 2), st2["url"])
        with patch.object(video_manager.VideoManager, "list_videos", return_value=[]):
            st3 = vm.episode_status(WORK, 2, 1)
        self.assertFalse(st3["exists"])
        self.assertEqual(st3["url"], "")
        self.assertTrue(st3["placeholder"])

    def test_playable_url_from_storage_skips_local_and_missing_fid(self):
        vm = video_manager.VideoManager(self.cfg)
        with patch.object(video_manager.VideoManager, "list_videos", return_value=[
                {"provider": "local", "fid": "k", "name": "a.mp4"},
                {"provider": "115", "fid": "", "name": "b.mkv"},
                {"provider": "quark", "fid": "f3", "pc": "", "mount_id": "",
                 "name": "c mkv"}]):
            url = vm.playable_url_from_storage(WORK, 1, 1)
        self.assertEqual(url, "http://example.test/v/quark/f3/c%20mkv")

    def test_resolve_strm_file_target_series_movie_and_catalog(self):
        vm = video_manager.VideoManager(self.cfg)
        rel = "动漫/2026年-春季番/Work (2026) {tmdb-1}"
        season = self.root / rel / "Season 02"
        season.mkdir(parents=True)
        fp = season / "Work - S02E03.strm"
        fp.write_text("http://x/v/115/m1~f/a.mkv", encoding="utf-8")
        with patch.object(library, "catalog_entry", return_value=None), \
             patch.object(library, "catalog", return_value=[]):
            parsed = vm.resolve_strm_file_target(str(fp), str(self.root))
        wid = hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(parsed["work"]["id"], wid)
        self.assertEqual(parsed["work"]["path"], rel)
        self.assertEqual(parsed["work"]["title"], "Work")
        self.assertEqual(parsed["work"]["library"], "动漫")
        self.assertEqual((parsed["season"], parsed["episode"], parsed["movie"]), (2, 3, False))

        movie_rel = "电影/Film (2024)"
        mroot = self.root / movie_rel
        mroot.mkdir(parents=True)
        mfp = mroot / "Film.strm"
        mfp.write_text("http://x/v/115/m1~m/f.mkv", encoding="utf-8")
        with patch.object(library, "catalog_entry", return_value=None), \
             patch.object(library, "catalog", return_value=[]):
            mp = vm.resolve_strm_file_target(str(mfp), str(self.root))
        self.assertTrue(mp["movie"])
        self.assertEqual((mp["season"], mp["episode"]), (1, 1))
        self.assertEqual(mp["work"]["title"], "Film")

        bad = season / "unknown.strm"
        bad.write_text("x", encoding="utf-8")
        with patch.object(library, "catalog_entry", return_value=None), \
             patch.object(library, "catalog", return_value=[]):
            self.assertIsNone(vm.resolve_strm_file_target(str(bad), str(self.root)))
        self.assertIsNone(vm.resolve_strm_file_target(str(self.root / "a.strm"), str(self.root)))

        catalog_work = {"id": "cat1", "title": "From Catalog", "library": "动漫",
                        "path": rel}
        with patch.object(library, "catalog_entry", return_value=None), \
             patch.object(library, "catalog", return_value=[catalog_work]):
            cp = vm.resolve_strm_file_target(str(fp), str(self.root))
        self.assertEqual(cp["work"]["id"], "cat1")

    def test_placeholder_route_and_reset_strm_to_placeholder(self):
        vm = video_manager.VideoManager(self.cfg)
        parsed = {"work": {"id": "w1"}, "season": 2, "episode": 3, "movie": False}
        self.assertEqual(vm.placeholder_route(parsed), "/v/placeholder/w1/S02E03")
        self.assertEqual(vm.placeholder_route(dict(parsed, movie=True)),
                         "/v/placeholder/w1/movie")
        fp = self.root / "a.strm"
        fp.write_text("real", encoding="utf-8")
        with patch.object(placeholder, "make_url",
                          return_value="http://example.test/v/placeholder/w1/S02E03"):
            self.assertTrue(vm.reset_strm_to_placeholder(str(fp), parsed))
        self.assertEqual(fp.read_text(encoding="utf-8"),
                         "http://example.test/v/placeholder/w1/S02E03")
        with patch.object(placeholder, "make_url", return_value=""):
            self.assertTrue(vm.reset_strm_to_placeholder(str(fp), parsed))
        self.assertEqual(fp.read_text(encoding="utf-8"), "/v/placeholder/w1/S02E03")
        with patch.object(video_manager.VideoManager, "write_strm_text",
                          side_effect=OSError("disk full")):
            self.assertFalse(vm.reset_strm_to_placeholder(str(fp), parsed))

    def test_find_strm_for_stream_matches_only_real_small_strm(self):
        work_rel = WORK["path"]
        s1 = self.meta / work_rel / "Season 01"
        s1.mkdir(parents=True)
        real = s1 / "Test - S01E01.strm"
        real.write_text("http://example.test/v/115/m1~f1/Test - S01E01.mkv", encoding="utf-8")
        (s1 / "Test - S01E02.strm").write_text(
            "http://example.test/v/placeholder/abcdef123456/S01E02", encoding="utf-8")
        large = s1 / "large.strm"
        large.write_text("http://example.test/v/115/m1~big/a.mkv" + " " * 9000,
                         encoding="utf-8")
        vm = video_manager.VideoManager(self.cfg)
        fp, root = vm.find_strm_for_stream("115/m1~f1/Test%20-%20S01E01.mkv")
        self.assertEqual(Path(fp), real)
        self.assertEqual(Path(root), Path(os.path.realpath(self.meta)))
        self.assertEqual(vm.find_strm_for_stream("/v/115/m1~f1/Test - S01E01.mkv")[0], str(real))
        self.assertEqual(vm.find_strm_for_stream("115/m1~f1/Test%20-%20S01E01.mkv")[0], str(real))
        self.assertEqual(vm.find_strm_for_stream("/v/115/m1~big/a.mkv"), ("", ""))
        self.assertEqual(vm.find_strm_for_stream(
            "http://example.test/v/placeholder/abcdef123456/S01E02"), ("", ""))

    def test_target_virtual_base_variants(self):
        vm = video_manager.VideoManager(self.cfg)
        self.assertEqual(vm.target_virtual_base({"virtual": "/115网盘/视频/"}),
                         "/115网盘/视频")
        self.assertEqual(vm.target_virtual_base({"mount_id": "m1"}), "/115网盘")
        self.assertEqual(vm.target_virtual_base({"path": "/videos/"}),
                         "/懒猫网盘/videos")
        self.assertEqual(vm.target_virtual_base({}), "")

    def test_find_existing_video_supports_quark_target(self):
        work = {"id": "q1234567890", "title": "番", "library": "动漫", "year": "2025"}
        cfg = {"meta_dir": str(self.meta), "storage": {"quark": {"cookies": "qk"}},
               "mounts": [{"id": "mq", "type": "quark", "name": "夸克", "cookies": "qk"}],
               "video_target": {"mount_id": "mq", "type": "quark", "cid": "root",
                                "virtual": "/夸克/视频"}}
        tree = {
            "root": [{"fid": "c1", "name": "动漫", "is_dir": True}],
            "c1": [{"fid": "c2", "name": "番 (2025)", "is_dir": True}],
            "c2": [{"fid": "c3", "name": "Season 01", "is_dir": True}],
            "c3": [{"fid": "ok", "name": "番 - S01E01.mkv", "is_dir": False, "size": 9}],
        }
        def fake_list(cookie, cid, page_size=100):
            return {"files": list(tree.get(str(cid), [])), "total": len(tree.get(str(cid), []))}
        with patch.object(video_store, "quark_cookie", return_value="qk"), \
             patch.object(video_store.quark_offline, "list_dir", side_effect=fake_list):
            vm = video_manager.VideoManager(cfg)
            hit = vm.find_existing_video(cfg["video_target"], work, 1, 1)
        self.assertEqual(hit["provider"], "quark")
        self.assertEqual((hit["fid"], hit["name"], hit["mount_id"], hit["size"]),
                         ("ok", "番 - S01E01.mkv", "mq", 9))

    def test_cleanup_115_directory_without_cid_uses_fid(self):
        tree = {
            "root": [{"n": "动漫", "cid": "c_cat"}],
            "c_cat": [{"n": "Test (2026) {tmdb-1}", "cid": "c_work"}],
            "c_work": [{"n": "Season 01", "cid": "c_s1"}],
            "c_s1": [{"n": "Test - S01E01.mkv", "fid": "d_empty", "fc": 0}],
            "d_empty": [],
        }
        client = Fake115Client(tree)
        cfg = dict(self.cfg)
        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(video_store.v115, "list_dir",
                          side_effect=lambda ck, cid: list(tree.get(str(cid), []))), \
             patch.object(video_store.v115, "client", return_value=client):
            removed = video_manager.VideoManager(cfg).cleanup_invalid_entries(WORK, 1, 1)
        self.assertEqual([x["id"] for x in removed], ["d_empty"])
        self.assertEqual(client.deleted, ["d_empty"])


if __name__ == "__main__":
    unittest.main()
