"""作品目录统一命名（无 {tmdb-ID} 后缀）与旧 tmdb 目录兼容复用单测。

来源：c_2dppd8（c7a5d20/0ee334a/4492a88/a773ab8 网盘目录命名统一与旧目录复用）；
c_8p1koy 旧目录兼容保留结论（69e2b336）。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_layout
import engine
import library
import video_manager
import video_store
import videolayout as VL


class _MemoryDrive:
    def __init__(self):
        self.data = {"root": []}
        self.counter = 0
        self.mkdir_calls = []

    def entries(self, parent):
        return [dict(x) for x in self.data[str(parent)]]

    def mkdir(self, parent, name):
        self.counter += 1
        self.mkdir_calls.append(name)
        fid = "dir" + str(self.counter)
        self.data[str(parent)].append({"id": fid, "name": name, "dir": True})
        self.data[fid] = []
        return fid

    def move(self, fid, parent):
        for entries in self.data.values():
            for item in list(entries):
                if item["id"] == fid:
                    entries.remove(item)
                    self.data[str(parent)].append(item)
                    return
        raise ValueError("missing")

    def rename(self, fid, name):
        for entries in self.data.values():
            for item in entries:
                if item["id"] == fid:
                    item["name"] = name
                    return
        raise ValueError("missing")


class SeriesFolderNamingTest(unittest.TestCase):
    def test_series_folder_follows_metadata_basename_without_tmdb_suffix(self):
        work = {
            "title": "时光代理人 第二季", "year": "2026", "tmdb": "314364",
            "library": "动漫", "path": "动漫/2026年-春季番/时光代理人 (2026) {tmdb-314364}",
        }
        self.assertEqual(VL.series_folder_name(work), "时光代理人 (2026)")
        self.assertEqual(VL.series_folder_name({
            "title": "愚者之夜", "year": "2026", "tmdb": "326247",
            "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
        }), "愚者之夜 (2026)")
        self.assertEqual(VL.series_folder_name({
            "title": "测试番", "year": "2026", "tmdb": "123", "library": "动漫",
        }), "测试番 (2026)")
        self.assertEqual(VL.movie_folder_name({
            "title": "片名", "year": "2024", "tmdb": "9", "library": "电影",
        }), "片名 (2024)")

    def test_legacy_tmdb_folder_matches_and_prefers_canonical(self):
        self.assertTrue(VL.folder_matches("愚者之夜 (2026) {tmdb-326247}", "愚者之夜 (2026)"))
        self.assertFalse(VL.folder_matches("愚者之夜 (2025)", "愚者之夜 (2026)"))
        with tempfile.TemporaryDirectory() as td:
            cat = Path(td) / "动漫"
            cat.mkdir()
            (cat / "愚者之夜 (2026) {tmdb-326247}").mkdir()
            self.assertEqual(
                VL.find_existing_folder(str(cat), "愚者之夜 (2026)"),
                "愚者之夜 (2026) {tmdb-326247}")
            (cat / "愚者之夜 (2026)").mkdir()
            self.assertEqual(
                VL.find_existing_folder(str(cat), "愚者之夜 (2026)"),
                "愚者之夜 (2026)")


class CloudLayoutLegacyFolderCompatTest(unittest.TestCase):
    work = {
        "title": "愚者之夜", "year": "2026", "tmdb": "326247", "library": "动漫",
        "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
    }
    task = {"season": 1, "ep": 13}

    def _drive_with_legacy_dir(self):
        d = _MemoryDrive()
        d.data["root"].append({"id": "cat", "name": "动漫", "dir": True})
        d.data["cat"] = [{
            "id": "legacy", "name": "愚者之夜 (2026) {tmdb-326247}", "dir": True}]
        d.data["legacy"] = []
        d.data["root"].append({"id": "incoming", "name": "ep13.mkv", "dir": False})
        return d

    def test_new_download_reuses_legacy_tmdb_dir_without_duplicate(self):
        d = self._drive_with_legacy_dir()
        out = cloud_layout.normalize(
            d, "root", self.work, self.task,
            [{"fid": "incoming", "n": "愚者之夜 - S01E13.mkv"}])
        self.assertEqual(out[0]["std_path"],
                         "动漫/愚者之夜 (2026)/Season 01/愚者之夜 - S01E13.mkv")
        names = [x["name"] for x in d.data["root"] if x["dir"]]
        self.assertEqual(names, ["动漫"])
        work_dirs = [x["name"] for x in d.data["cat"] if x["dir"]]
        self.assertEqual(work_dirs, ["愚者之夜 (2026) {tmdb-326247}"])
        self.assertEqual([x["name"] for x in d.data["legacy"]], ["Season 01"])
        self.assertEqual([x["name"] for x in d.data["dir1"]],
                         ["愚者之夜 - S01E13.mkv"])

    def test_canonical_dir_wins_when_both_exist(self):
        d = self._drive_with_legacy_dir()
        d.data["cat"].append({"id": "canon", "name": "愚者之夜 (2026)", "dir": True})
        d.data["canon"] = []
        cloud_layout.normalize(
            d, "root", self.work, self.task,
            [{"fid": "incoming", "n": "愚者之夜 - S01E13.mkv"}])
        self.assertEqual(d.data["legacy"], [])
        season = next(x for x in d.data["canon"] if x["dir"])
        self.assertEqual(season["name"], "Season 01")


class LocalWorkDirLegacyCompatTest(unittest.TestCase):
    def test_ensure_work_dir_reuses_legacy_tmdb_dir(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Path(td) / "动漫"
            legacy = cat / "愚者之夜 (2026) {tmdb-326247}"
            legacy.mkdir(parents=True)
            work = {
                "title": "愚者之夜", "year": "2026", "tmdb": "326247",
                "library": "动漫", "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
            }
            got = VL.ensure_work_dir({"video_dir": td}, work, season=1)
            self.assertEqual(Path(got), legacy)
            self.assertFalse((cat / "愚者之夜 (2026)").exists())
            self.assertTrue((legacy / "Season 01").is_dir())


class EngineBiliLegacyDirTest(unittest.TestCase):
    def test_bili_dest_path_reuses_legacy_local_dir(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Path(td) / "动漫"
            legacy = cat / "愚者之夜 (2026) {tmdb-326247}"
            legacy.mkdir(parents=True)
            work = {
                "title": "愚者之夜", "year": "2026", "tmdb": "326247",
                "library": "动漫", "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
            }
            target = {"uid": "u1", "path": td}
            with patch.object(engine.lazy_drive, "resolve", return_value=str(td)):
                path, rel = engine._bili_dest_path(target, work, 1, 1, "愚者之夜")
            self.assertTrue(path.startswith(str(cat)), path)
            self.assertEqual(rel.split(os.sep)[:2],
                             ["动漫", "愚者之夜 (2026) {tmdb-326247}"])

    def test_bili_upload_prefers_exact_canonical_dir_over_legacy(self):
        calls = []
        children = {
            "1": [{"n": "动漫", "cid": "2"}],
            "2": [
                {"n": "愚者之夜 (2026) {tmdb-326247}", "cid": "4"},
                {"n": "愚者之夜 (2026)", "cid": "3"},
            ],
        }

        def fake_list(cookie, cid):
            return list(children.get(str(cid), []))

        def fake_call(cookie, client, method, *args, **kwargs):
            calls.append((method, args, kwargs))
            if method == "upload_file":
                return {"state": True, "data": {"file_id": "fid-uploaded"}}
            return {"state": True, "cid": "made"}

        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(engine.v115, "client", return_value=object()), \
             patch.object(engine.v115, "list_dir", side_effect=fake_list), \
             patch.object(engine.v115, "call", side_effect=fake_call):
            fid = engine._bili_upload_115({}, "m1", "1",
                                          ["动漫", "愚者之夜 (2026)"],
                                          "/tmp/x.mp4", "x.mp4")
        self.assertEqual(fid, "fid-uploaded")
        upload = next(c for c in calls if c[0] == "upload_file")
        self.assertEqual(upload[2].get("pid"), "3")

    def test_bili_upload_falls_back_to_legacy_dir_when_canonical_missing(self):
        calls = []
        children = {
            "1": [{"n": "动漫", "cid": "2"}],
            "2": [{"n": "愚者之夜 (2026) {tmdb-326247}", "cid": "4"}],
        }

        def fake_list(cookie, cid):
            return list(children.get(str(cid), []))

        def fake_call(cookie, client, method, *args, **kwargs):
            calls.append((method, args, kwargs))
            if method == "upload_file":
                return {"state": True, "data": {"file_id": "fid-uploaded"}}
            return {"state": True, "cid": "made"}

        with patch.object(video_store, "cookies", return_value="ck"), \
             patch.object(engine.v115, "client", return_value=object()), \
             patch.object(engine.v115, "list_dir", side_effect=fake_list), \
             patch.object(engine.v115, "call", side_effect=fake_call):
            fid = engine._bili_upload_115({}, "m1", "1",
                                          ["动漫", "愚者之夜 (2026)"],
                                          "/tmp/x.mp4", "x.mp4")
        self.assertEqual(fid, "fid-uploaded")
        upload = next(c for c in calls if c[0] == "upload_file")
        self.assertEqual(upload[2].get("pid"), "4")
        self.assertFalse(any(c[0] == "fs_mkdir" for c in calls))

    def test_repair_bili_history_uses_exact_canonical_dir(self):
        seen = []

        class Adapter:
            def entries(self, parent):
                seen.append(str(parent))
                if str(parent) == "root":
                    return [{"id": "cat", "name": "动漫", "dir": True}]
                if str(parent) == "cat":
                    return [
                        {"id": "legacy", "name": "愚者之夜 (2026) {tmdb-326247}", "dir": True},
                        {"id": "canon", "name": "愚者之夜 (2026)", "dir": True},
                    ]
                if str(parent) == "canon":
                    return [{"id": "f1", "name": "old.mkv", "dir": False}]
                if str(parent) == "legacy":
                    return []
                return []

            def rename(self, fid, name):
                seen.append(("rename", str(fid), name))

        adapter = Adapter()
        cfg = {
            "meta_dir": "/tmp/meta",
            "history": [{
                "work": "w1", "season": 1, "ep": 1, "status": "done",
                "bili_job": "bj", "strm": "/tmp/a.strm",
                "bili_mount_id": "m1", "bili_cid": "root",
                "bili_dir_parts": ["动漫", "愚者之夜 (2026)"],
                "bili_ep": {"ep_id": 1, "cid": 2},
            }],
        }
        work = {
            "id": "w1", "title": "愚者之夜", "year": "2026", "library": "动漫",
            "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
        }
        vm = MagicMock()
        vm.parse_strm_file.return_value = {"provider": "115", "fid": "m1~f1"}
        vm.cloud_adapter.return_value = adapter
        with patch.object(engine.video_manager, "VideoManager", return_value=vm), \
             patch.object(library, "get", return_value=work), \
             patch.object(engine.vbili, "find_work_episodes",
                          return_value=({1: {"ep_id": 1, "cid": 2}}, None)), \
             patch.object(engine.vbili, "playurl", return_value={}), \
             patch.object(engine.vbili, "stream_variant", return_value="1080p"), \
             patch.object(engine, "_write_strm", return_value="/tmp/a.strm"), \
             patch.object(engine.C, "update"):
            res = engine.repair_bili_history_name(cfg, "w1", 1, 1, log=lambda *_: None)
        self.assertTrue(res["ok"])
        self.assertIn(("rename", "f1", res["filename"]), seen)
        self.assertIn("canon", seen)
        self.assertNotIn("legacy", seen)

    def test_repair_bili_history_falls_back_to_legacy_dir_when_canonical_missing(self):
        seen = []

        class Adapter:
            def entries(self, parent):
                seen.append(str(parent))
                if str(parent) == "root":
                    return [{"id": "cat", "name": "动漫", "dir": True}]
                if str(parent) == "cat":
                    return [{"id": "legacy",
                             "name": "愚者之夜 (2026) {tmdb-326247}", "dir": True}]
                if str(parent) == "legacy":
                    return [{"id": "f1", "name": "old.mkv", "dir": False}]
                return []

            def rename(self, fid, name):
                seen.append(("rename", str(fid), name))

        adapter = Adapter()
        cfg = {
            "meta_dir": "/tmp/meta",
            "history": [{
                "work": "w1", "season": 1, "ep": 1, "status": "done",
                "bili_job": "bj", "strm": "/tmp/a.strm",
                "bili_mount_id": "m1", "bili_cid": "root",
                "bili_dir_parts": ["动漫", "愚者之夜 (2026)"],
                "bili_ep": {"ep_id": 1, "cid": 2},
            }],
        }
        work = {
            "id": "w1", "title": "愚者之夜", "year": "2026", "library": "动漫",
            "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
        }
        vm = MagicMock()
        vm.parse_strm_file.return_value = {"provider": "115", "fid": "m1~f1"}
        vm.cloud_adapter.return_value = adapter
        with patch.object(engine.video_manager, "VideoManager", return_value=vm), \
             patch.object(library, "get", return_value=work), \
             patch.object(engine.vbili, "find_work_episodes",
                          return_value=({1: {"ep_id": 1, "cid": 2}}, None)), \
             patch.object(engine.vbili, "playurl", return_value={}), \
             patch.object(engine.vbili, "stream_variant", return_value="1080p"), \
             patch.object(engine, "_write_strm", return_value="/tmp/a.strm"), \
             patch.object(engine.C, "update"):
            res = engine.repair_bili_history_name(cfg, "w1", 1, 1, log=lambda *_: None)
        self.assertTrue(res["ok"])
        self.assertIn("legacy", seen)
        self.assertIn(("rename", "f1", res["filename"]), seen)


class VideoManagerLegacyDirTest(unittest.TestCase):
    def test_child_dir_prefers_exact_canonical_name(self):
        entries = [
            {"cid": "legacy", "n": "愚者之夜 (2026) {tmdb-326247}"},
            {"cid": "canon", "n": "愚者之夜 (2026)"},
        ]
        got = video_manager.VideoManager._child_dir(
            "115", entries, "愚者之夜 (2026)")
        self.assertEqual(got["cid"], "canon")
        only_legacy = [entries[0]]
        got2 = video_manager.VideoManager._child_dir(
            "115", only_legacy, "愚者之夜 (2026)")
        self.assertEqual(got2["cid"], "legacy")

    def test_iter_local_records_reads_legacy_tmdb_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy = root / "videos" / "动漫" / "愚者之夜 (2026) {tmdb-326247}" / "Season 01"
            legacy.mkdir(parents=True)
            (legacy / "愚者之夜 - S01E01.mkv").write_bytes(b"x")
            work = {
                "title": "愚者之夜", "year": "2026", "tmdb": "326247",
                "library": "动漫", "path": "动漫/2026年-秋季番/愚者之夜 (2026)",
            }
            target = {"uid": "u1", "path": "videos", "virtual": "/懒猫网盘/videos"}

            def fake_resolve(uid, rel, directory=False):
                return root / str(rel).lstrip("/")

            vm = video_manager.VideoManager({"video_target": target})
            with patch.object(video_store.drive, "resolve", side_effect=fake_resolve):
                recs = list(vm._iter_local_records(target, work))
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["name"], "愚者之夜 - S01E01.mkv")
        self.assertEqual(recs[0]["season"], 1)
        self.assertEqual(recs[0]["episode"], 1)


class CloudWorkDirsCompatTest(unittest.TestCase):
    def test_cloud_work_dirs_keeps_legacy_tmdb_and_renamed_title_dirs(self):
        """c_8p1koy 结论：保留旧目录兼容扫描。

        生产仍有大量带 {tmdb-ID} 的云端目录（元数据 path 含 tmdb 或历史目录），
        去掉 _cloud_work_dirs 会把可播 strm 隐藏；同时保留旧标题目录扫描，
        规范目录排在前面。
        """
        canonical = "你好，我是受心上人所托来做恋爱药的魔女。 (2026)"
        legacy = canonical + " {tmdb-313068}"
        old_title = "旧标题 (2026) {tmdb-313068}"
        work = {
            "title": "你好，我是受心上人所托来做恋爱药的魔女。",
            "year": "2026", "tmdb": "313068", "library": "动漫",
            "path": "动漫/2026年-秋季番/" + canonical,
        }
        vm = video_manager.VideoManager({})
        entries = [
            {"n": legacy, "cid": "legacy"},
            {"n": old_title, "cid": "old"},
            {"n": canonical, "cid": "canon"},
        ]
        with patch.object(vm, "_walk_115", return_value="cat"), \
             patch.object(vm, "_list_115", return_value=entries):
            dirs = vm._cloud_work_dirs("115", "ck", "root", "动漫",
                                       canonical, work, False)
        names = [name for name, _cid in dirs]
        self.assertEqual(names[0], canonical)
        self.assertEqual(set(names), {canonical, legacy, old_title})


if __name__ == "__main__":
    unittest.main()
