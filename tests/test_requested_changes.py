import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "deploy"))
import assistant
import download_sources as ds
import jf_libraries
import jelly
import lazy_drive
import library
import meta_layout as ml
import seasons
import v115
import video_store
import videolayout
import overlay_supervisor as supervisor


class RequestedChanges(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_115_selected_device_exchanges_even_if_status_has_cookie(self):
        for app in v115.APPS:
            with self.subTest(app=app), patch.object(v115, "_get", return_value=json.dumps(
                {"data": {"status": 2, "cookie": {"UID": "wrong"}}}).encode()), patch.object(
                v115, "_post_form", return_value=json.dumps(
                    {"data": {"cookie": {"UID": app, "CID": "c"}}}).encode()) as post:
                result = v115.qr_poll("id", "time", "sign", app)
                self.assertEqual(result["cookies"], "UID=" + app + "; CID=c")
                self.assertIn("/" + app + "/", post.call_args.args[0])
                self.assertEqual(post.call_args.args[1]["app"], app)
        with self.assertRaises(ValueError):
            v115.qr_poll("id", "time", "sign", "unknown")

    def test_quarter_delete_restore_all_files_and_dereference(self):
        lower = self.root / "lower"
        view = self.root / "view"
        name = "2018年-冬季番"
        original = lower / "动漫" / name / "作品" / "Season 01"
        original.mkdir(parents=True)
        for f in ("E01.nfo", "E01-thumb.jpg", "E01.sources.json", "E01.strm"):
            (original / f).write_text(f)
        (original / "linked.nfo").symlink_to("E01.nfo")
        import shutil
        shutil.copytree(lower / "动漫" / name, view / "动漫" / name)
        with patch.object(seasons, "META_ROOT", str(view)), patch.object(ml, "BUILTIN_ROOT", str(lower)), \
             patch.object(ml, "USER_LAYER_ROOT", str(view)), \
             patch.object(seasons.bgm, "season_subjects", return_value=[]):
            seasons.remove_quarter("", name, log=lambda _: None)
            self.assertFalse((view / "动漫" / name).exists())
            seasons.add_quarter("", 2018, "冬季番", log=lambda _: None)
        restored = view / "动漫" / name / "作品" / "Season 01"
        self.assertEqual(sorted(p.name for p in restored.iterdir()), sorted(p.name for p in original.iterdir()))
        for p in original.iterdir():
            self.assertEqual((restored / p.name).read_bytes(), p.read_bytes())
            self.assertFalse((restored / p.name).is_symlink())

    def test_cancel_restore_leaves_no_partial_quarter(self):
        lower, view = self.root / "lower", self.root / "view"
        q = lower / "动漫" / "2018年-冬季番"
        q.mkdir(parents=True)
        (q / "one.nfo").write_text("one")
        with patch.object(seasons, "META_ROOT", str(view)), patch.object(ml, "BUILTIN_ROOT", str(lower)), \
             patch.object(ml, "USER_LAYER_ROOT", str(view)):
            with self.assertRaises(Exception):
                seasons.add_quarter("", 2018, "冬季番", check=lambda: False)
        self.assertFalse((view / "动漫" / q.name).exists())
        self.assertEqual([p for p in (view / "动漫").iterdir() if p.is_dir()], [])

    def test_create_directory_validates_and_never_overwrites(self):
        (self.root / "u").mkdir()
        headers = {"X-HC-User-ID": "u", "X-HC-User-Role": "ADMIN"}
        with patch.object(lazy_drive, "ROOT", self.root):
            self.assertEqual(video_store.create_directory({}, headers, "/懒猫网盘", "视频"), "/懒猫网盘/视频")
            self.assertTrue((self.root / "u" / "视频").is_dir())
            with self.assertRaises(FileExistsError):
                video_store.create_directory({}, headers, "/懒猫网盘", "视频")
            for name in ("../bad", "a/b", ".", "..", "a\\b"):
                with self.assertRaises(ValueError):
                    video_store.create_directory({}, headers, "/懒猫网盘", name)
            with self.assertRaises(ValueError):
                video_store.create_directory({}, {}, "/懒猫网盘", "x")

    def test_video_duplicate_is_episode_specific(self):
        (self.root / "u" / "videos").mkdir(parents=True)
        work = videolayout.work_for("作品", "动漫", "2024", "123")
        target = {"uid": "u", "path": "/videos"}
        folder = Path(videolayout.target_path({"video_dir": str(self.root / "u" / "videos")}, work, 1, 2)).parent
        folder.mkdir(parents=True)
        (folder / "作品 - S01E01.mkv").write_bytes(b"video")
        (folder / "作品 - S01E02-trailer.mp4").write_bytes(b"trailer")
        cfg = {"video_target": target}
        with patch.object(lazy_drive, "ROOT", self.root):
            self.assertTrue(video_store.has_video(cfg, work, 1, 1))
            self.assertFalse(video_store.has_video(cfg, work, 1, 2))
            (folder / "作品 - S01E02.mkv").write_bytes(b"video")
            self.assertTrue(video_store.has_video(cfg, work, 1, 2))
            self.assertFalse(video_store.has_video(cfg, work, 2, 2))

    def test_sources_and_episode_rating(self):
        (self.root / "Season 01").mkdir()
        (self.root / "Season 01" / "one.sources.json").write_text(json.dumps({
            "season": 1, "episode": 2, "default_index": 0,
            "sources": [{"source": "mikan", "release_title": "release", "score": 42,
                         "magnet": "secret"}]}))
        (self.root / "bad.sources.json").write_text("{")
        data = ds.episode_sources(self.root)
        self.assertEqual(data[(1, 2)]["sources"][0]["score"], 42)
        self.assertEqual(data[(1, 2)]["sources"][0]["magnet"], "secret")
        nfo = self.root / "episode.nfo"
        nfo.write_text('<episodedetails><ratings><rating default="true"><value>8.4</value></rating></ratings></episodedetails>')
        self.assertEqual(library._parse_nfo(nfo)["rating"], "8.4")

    def test_assistant_test_queues_and_delivers(self):
        cfg = {"assistant": {"endpoint": "http://localhost/test"}, "assistant_tasks": []}
        response = MagicMock()
        response.__enter__.return_value = response
        with patch.object(assistant.C, "load", return_value=cfg), patch.object(assistant.C, "patch") as save, \
             patch.object(assistant.urllib.request, "urlopen", return_value=response) as send, \
             patch("notify.push"):
            result = assistant.test_connection()
            self.assertTrue(result["sent"])
            self.assertEqual(save.call_args.args[0]["assistant_tasks"][0]["type"], "connection_test")
            payload = json.loads(send.call_args.args[0].data)
            self.assertIn("联动测试", payload["text"])
        with patch.object(assistant.C, "load", return_value={"assistant": {}}), \
             patch.object(assistant.C, "patch"), patch("notify.push"):
            self.assertFalse(assistant.test_connection()["sent"])

    def test_server_identity_survives_restart_and_recovers(self):
        config, data = self.root / "config", self.root / "data"
        old = uuid.uuid4().hex
        (config / "data").mkdir(parents=True)
        device = config / "data" / "device.txt"
        device.write_text(old)
        self.assertEqual(supervisor.preserve_server_id(config, data), old)
        device.unlink()
        self.assertEqual(supervisor.preserve_server_id(config, data), old)
        self.assertEqual(device.read_text(), old)
        self.assertEqual(supervisor.preserve_server_id(config, data), old)

    def test_order_views_writes_ordered_ids_for_every_user(self):
        calls = []
        def fake_req(url, key, method="GET", body=None, timeout=None):
            calls.append((method, url, body))
            if url.endswith("/Library/VirtualFolders"):
                return 200, [
                    {"Name": "动漫", "ItemId": "id-anime"},
                    {"Name": "电视剧", "ItemId": "id-tv"},
                    {"Name": "电影", "ItemId": "id-movie"},
                    {"Name": "2026年-十月", "ItemId": "id-q4"},
                    {"Name": "2026年-七月", "ItemId": "id-q3"},
                ]
            if url.endswith("/Users"):
                return 200, [{"Name": "admin", "Id": "u1"}, {"Name": "kt", "Id": "u2"}]
            if url.endswith("/Users/u1/Views"):
                return 200, {"Items": [{"Name": "2026年-七月", "Id": "id-q3"},
                                       {"Name": "2026年-十月", "Id": "id-q4"}]}
            if url.endswith("/Users/u2/Views"):
                return 200, {"Items": [{"Name": "动漫", "Id": "id-anime"},
                                       {"Name": "电视剧", "Id": "id-tv"},
                                       {"Name": "电影", "Id": "id-movie"},
                                       {"Name": "2026年-十月", "Id": "id-q4"},
                                       {"Name": "2026年-七月", "Id": "id-q3"}]}
            if method == "POST" and url.endswith("/Users/u1/Configuration"):
                return 200, {}
            if method == "POST" and url.endswith("/Users/u2/Configuration"):
                return 200, {}
            if url.endswith("/Users/u1"):
                return 200, {"Configuration": {"OrderedViews": ["old"], "Keep": True}}
            if url.endswith("/Users/u2"):
                return 200, {"Configuration": {"OrderedViews": [], "Keep": True}}
            raise AssertionError((method, url))
        names = ["动漫", "电视剧", "电影", "2026年-十月", "2026年-七月"]
        with patch.object(jelly, "_req", side_effect=fake_req):
            result = jf_libraries.order_views("http://jf", "key", names)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["updated"], 2)
        posts = [c for c in calls if c[0] == "POST"]
        self.assertEqual(len(posts), 2)
        u1 = next(c[2] for c in posts if c[1].endswith("/Users/u1/Configuration"))
        self.assertEqual(u1["OrderedViews"],
                         ["id-anime", "id-tv", "id-movie", "id-q4", "id-q3", "old"])
        self.assertTrue(u1["Keep"])
        u2 = next(c[2] for c in posts if c[1].endswith("/Users/u2/Configuration"))
        self.assertEqual(u2["OrderedViews"],
                         ["id-anime", "id-tv", "id-movie", "id-q4", "id-q3"])

    def test_order_views_sorts_all_existing_quarters_newest_first_after_categories(self):
        """Regression for ee905fa: order_views canonically sorts categories, all existing quarters newest-first, then others."""
        calls = []

        def fake_req(url, key, method="GET", body=None, timeout=None):
            calls.append((method, url, body))
            if url.endswith("/Library/VirtualFolders"):
                return 200, [
                    {"Name": "自定义库", "ItemId": "id-custom"},
                    {"Name": "2025年-秋季番", "ItemId": "id-2025-q4"},
                    {"Name": "2026年-一月", "ItemId": "id-2026-q1"},
                    {"Name": "电影", "ItemId": "id-movie"},
                    {"Name": "2026年-十月", "ItemId": "id-2026-q4"},
                    {"Name": "动漫", "ItemId": "id-anime"},
                    {"Name": "2026年-七月", "ItemId": "id-2026-q3"},
                    {"Name": "电视剧", "ItemId": "id-tv"},
                ]
            if url.endswith("/Users"):
                return 200, [{"Name": "admin", "Id": "u1"}]
            if url.endswith("/Users/u1/Views"):
                return 200, {"Items": [{"Name": "自定义库", "Id": "id-custom"}]}
            if url.endswith("/Users/u1"):
                return 200, {"Configuration": {"OrderedViews": []}}
            if method == "POST" and url.endswith("/Users/u1/Configuration"):
                return 200, {}
            raise AssertionError((method, url))

        # Only a partial/scrambled subset is passed in names; existing quarters must still be ordered newest-first.
        with patch.object(jelly, "_req", side_effect=fake_req):
            result = jf_libraries.order_views("http://jf", "key", ["2025年-秋季番", "自定义库"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["updated"], 1)
        posted = next(c[2] for c in calls if c[0] == "POST")
        self.assertEqual(
            posted["OrderedViews"],
            ["id-anime", "id-tv", "id-movie",
             "id-2026-q4", "id-2026-q3", "id-2026-q1", "id-2025-q4", "id-custom"],
        )

    def test_jellyfin_plan_uses_exact_quarter_names_and_order(self):
        for cat in jf_libraries.USER_CATEGORIES:
            (self.root / "user" / cat).mkdir(parents=True)
        with patch.object(ml, "META_ROOT", str(self.root / "meta")), patch.object(
            ml, "meta_quarters", return_value=["2024年-冬季番", "2024年-秋季番", "other"]):
            names = [x[0] for x in jf_libraries.plan(str(self.root / "user"))]
        self.assertEqual(names, ["动漫", "电视剧", "电影", "2024年-十月", "2024年-一月"])


if __name__ == "__main__":
    unittest.main()
