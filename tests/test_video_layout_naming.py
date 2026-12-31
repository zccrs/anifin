"""作品目录统一命名（无 {tmdb-ID} 后缀）与旧 tmdb 目录兼容复用单测。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import cloud_layout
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


if __name__ == "__main__":
    unittest.main()
