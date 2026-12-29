import json
import os
from unittest.mock import Mock
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import lazy_drive
import library
import meta_layout as ML
import video_manager
import video_migration as M

M0 = "m0e7731e547"


class FakeAdapter:
    def __init__(self, tree):
        self.tree = tree

    def entries(self, parent):
        return [dict(e) for e in self.tree.get(parent, [])]

    def rename(self, fid, name):
        for items in self.tree.values():
            for e in items:
                if e["id"] == fid:
                    e["name"] = name
                    return fid
        raise ValueError("not found " + str(fid))

    def delete(self, fid):
        for items in self.tree.values():
            for i, e in enumerate(items):
                if e["id"] == fid:
                    del items[i]
                    return True
        raise ValueError("not found " + str(fid))


def _cloud_entry(eid, name, size, pc=""):
    return {"id": eid, "fid": eid, "pc": pc or ("pc_" + eid),
            "name": name, "dir": False, "size": size}


class VideoMigrationCloudTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.meta = Path(self.td.name)
        self.target = {"type": "115", "mount_id": M0, "cid": "root"}

    def _ice_work(self):
        return {
            "id": "w_ice", "title": "冰之城墙 第二季", "library": "动漫", "year": "2026",
            "tmdb": "283428", "series_id": "ice", "season_number": 2,
            "path": "动漫/2026年-秋季番/冰之城墙 第二季 (2026) {tmdb-283428}",
            "seasons": [{"season": 2, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }

    def test_old_release_names_are_renamed_and_metadata_stays_in_sync(self):
        work = self._ice_work()
        season_meta = self.meta / work["path"] / "Season 02"
        season_meta.mkdir(parents=True)
        old1 = "[SweetSub&LoliHouse] Koori no Jouheki - 15 [WebRip 1080p HEVC-10bit AAC ASSx2].mkv"
        old2 = "[SweetSub&LoliHouse] Koori no Jouheki - 16 [WebRip 1080p HEVC-10bit AAC ASSx2].mkv"
        tree = {
            "root": [{"id": "cat", "name": "动漫", "dir": True, "size": 0}],
            "cat": [{"id": "work", "name": "冰之城墙 第二季 (2026) {tmdb-283428}",
                     "dir": True, "size": 0}],
            "work": [{"id": "s2", "name": "Season 02", "dir": True, "size": 0}],
            "s2": [_cloud_entry("fid1", old1, 1000, "pc1"),
                   _cloud_entry("fid2", old2, 2000, "pc2")],
        }
        adapter = FakeAdapter(tree)
        strm1 = season_meta / "冰之城墙 第二季 - S02E01 - SweetSub&LoliHouse - 1080p - 10bit.strm"
        strm2 = season_meta / "冰之城墙 第二季 - S02E02 - SweetSub&LoliHouse - 1080p - 10bit.strm"
        import urllib.parse
        strm1.write_text("http://h:8080/v/115/%s~pc1/%s" % (M0, urllib.parse.quote(old1)))
        strm2.write_text("http://h:8080/v/115/%s~pc2/%s" % (M0, urllib.parse.quote(old2)))
        nfo = season_meta / "冰之城墙 - S02E01.nfo"
        nfo.write_text("<tvshow/>")
        thumb = season_meta / "冰之城墙 - S02E01-thumb.webp"
        thumb.write_bytes(b"img")
        cfg = {"meta_dir": str(self.meta), "history": [{
            "work": "w_ice", "season": 2, "ep": 1, "name": old1,
            "download_type": "115", "strm": str(strm1)}]}
        with patch.object(library, "series_prior_episode_count", return_value=14), \
             patch.object(M.C, "patch"):
            res = M.normalize_work_target(cfg, work, self.target, adapter, "root")
        self.assertEqual(res["errors"], [])
        names = [e["name"] for e in adapter.entries("s2")]
        self.assertEqual(sorted(names), [
            "冰之城墙 第二季 - S02E01.mkv", "冰之城墙 第二季 - S02E02.mkv"])
        self.assertTrue((season_meta / "冰之城墙 第二季 - S02E01.strm").exists())
        self.assertTrue((season_meta / "冰之城墙 第二季 - S02E02.strm").exists())
        self.assertFalse(strm1.exists())
        txt1 = (season_meta / "冰之城墙 第二季 - S02E01.strm").read_text()
        self.assertIn("/v/115/%s~pc1/" % M0, txt1)
        self.assertIn(urllib.parse.quote("冰之城墙 第二季 - S02E01.mkv"), txt1)
        self.assertTrue((season_meta / "冰之城墙 第二季 - S02E01.nfo").exists())
        self.assertTrue((season_meta / "冰之城墙 第二季 - S02E01-thumb.webp").exists())
        self.assertEqual(cfg["history"][0]["name"], old1)
        self.assertTrue(cfg["history"][0]["strm"].endswith("冰之城墙 第二季 - S02E01.strm"))
        # 幂等：再次执行不产生任何改名/删除/内容更新。
        with patch.object(library, "series_prior_episode_count", return_value=14), \
             patch.object(M.C, "patch"):
            res2 = M.normalize_work_target(cfg, work, self.target, adapter, "root")
        self.assertEqual(res2["errors"], [])
        self.assertEqual(res2["renamed"], [])
        self.assertEqual(res2["deleted"], [])
        self.assertEqual(res2["strm_updated"], 0)
        self.assertEqual(res2["strm_renamed"], [])
        self.assertEqual(res2["meta_renamed"], [])

    def test_metadata_rename_replaces_english_plot_from_official_catalog(self):
        work = self._ice_work()
        season_meta = self.meta / work["path"] / "Season 02"
        season_meta.mkdir(parents=True)
        old = season_meta / "冰之城墙 - S02E01.nfo"
        old.write_text(
            "<episodedetails><plot>Gray skies mirror the group's uneasy mood "
            "as the story begins.</plot><dateadded>2026-12-16</dateadded></episodedetails>",
            encoding="utf-8")
        chinese = "烦恼再三，最终还是拒绝了阳太告白的美姬。凑担心美姬而上前搭话。"
        summary = {"meta_renamed": [], "meta_hidden": []}
        M._normalize_metadata_names(
            str(season_meta), work, 2,
            {(2, 1): "冰之城墙 第二季 - S02E01"}, summary,
            catalog_work={"seasons": [{"season": 2,
                                       "episodes": [{"ep": 1, "plot": chinese}]}]},
        )
        result = (season_meta / "冰之城墙 第二季 - S02E01.nfo").read_text(encoding="utf-8")
        self.assertIn(chinese, result)
        self.assertIn("<dateadded>2026-12-16</dateadded>", result)

    def test_metadata_rename_fills_self_closing_plot_from_official_catalog(self):
        work = self._ice_work()
        work["seasons"][0]["episodes"].append({"ep": 11})
        season_meta = self.meta / work["path"] / "Season 02"
        season_meta.mkdir(parents=True)
        (season_meta / "冰之城墙 - S02E11.nfo").write_text(
            "<episodedetails><plot /></episodedetails>", encoding="utf-8")
        chinese = "官方目录中的第十一集中文简介，迁移时应写入 NFO。"
        M._normalize_metadata_names(
            str(season_meta), work, 2,
            {(2, 11): "冰之城墙 第二季 - S02E11"},
            {"meta_renamed": [], "meta_hidden": []},
            catalog_work={"seasons": [{"season": 2,
                                       "episodes": [{"ep": 11, "plot": chinese}]}]},
        )
        result = (season_meta / "冰之城墙 第二季 - S02E11.nfo").read_text(encoding="utf-8")
        self.assertIn("<plot>" + chinese + "</plot>", result)

    def test_obsolete_placeholder_strm_nfo_are_hidden_from_merged_view(self):
        work = self._ice_work()
        work["seasons"] = [{"season": 2, "episodes": [{"ep": 1}]}]
        canonical = "冰之城墙 第二季 - S02E01.mkv"
        tree = {
            "root": [{"id": "cat", "name": "动漫", "dir": True, "size": 0}],
            "cat": [{"id": "work", "name": "冰之城墙 第二季 (2026) {tmdb-283428}",
                     "dir": True, "size": 0}],
            "work": [{"id": "s2", "name": "Season 02", "dir": True, "size": 0}],
            "s2": [_cloud_entry("fid1", canonical, 1000, "pc1")],
        }
        adapter = FakeAdapter(tree)
        with tempfile.TemporaryDirectory() as td:
            upper = Path(td) / "upper"
            view = Path(td) / "view"
            upper_season = upper / work["path"] / "Season 02"
            view_season = view / work["path"] / "Season 02"
            upper_season.mkdir(parents=True)
            view_season.mkdir(parents=True)
            canon_stem = "冰之城墙 第二季 - S02E01"
            (upper_season / (canon_stem + ".nfo")).write_text("<tvshow/>")
            (upper_season / (canon_stem + ".strm")).write_text(
                "http://h:8080/v/115/%s~pc1/%s" % (
                    M0, __import__("urllib.parse").parse.quote(canonical)))
            (view_season / (canon_stem + ".nfo")).write_text("<tvshow/>")
            (view_season / (canon_stem + ".strm")).write_text(
                (upper_season / (canon_stem + ".strm")).read_text())
            (view_season / "冰之城墙 - S02E01.strm").write_text(
                "http://anifin-placeholder.invalid:8787/v/placeholder/w_ice/S02E01")
            (view_season / "冰之城墙 - S02E01.nfo").write_text("<tvshow/>")
            (view_season / "冰之城墙 - S02E27.strm").write_text(
                "http://anifin-placeholder.invalid:8787/v/placeholder/w_ice/S02E27")
            (view_season / "冰之城墙 - S02E27.nfo").write_text("<tvshow/>")
            wh = upper_season / ".wh.冰之城墙 - S02E09.nfo"
            wh.write_text("")
            cfg = {"meta_dir": str(view), "history": []}
            target = {"type": "115", "mount_id": M0, "cid": "root"}
            with patch.object(M.C, "patch"), \
                 patch.object(ML, "USER_LAYER_ROOT", str(upper)), \
                 patch.object(ML, "META_ROOT", str(view)):
                res = M.normalize_work_target(cfg, work, target, adapter, "root")
            self.assertEqual(res["errors"], [])
            remaining = set(os.listdir(view_season))
            self.assertNotIn("冰之城墙 - S02E01.strm", remaining)
            self.assertNotIn("冰之城墙 - S02E01.nfo", remaining)
            self.assertNotIn("冰之城墙 - S02E27.strm", remaining)
            self.assertNotIn("冰之城墙 - S02E27.nfo", remaining)
            self.assertIn(canon_stem + ".strm", remaining)
            self.assertIn(canon_stem + ".nfo", remaining)
            self.assertTrue(wh.exists())
            self.assertGreaterEqual(len(res["meta_hidden"]), 4)

    def test_split_season_duplicate_original_is_deleted_and_strm_points_to_canonical(self):
        work = {
            "id": "w_mushoku", "title": "无职转生 第三季 ～到了异世界就拿出真本事～",
            "library": "动漫", "year": "2024",
            "path": "动漫/2024年-春季番/无职转生 第三季 ～到了异世界就拿出真本事～ (2024)",
            "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, 15)]}],
        }
        season_meta = self.meta / work["path"] / "Season 01"
        season_meta.mkdir(parents=True)
        orig = ("[Feibanyama] Mushoku Tensei Jobless Reincarnation S03E14 "
                "[IQIYI WebRip 2160p NVENC AAC Multi-Subs].mkv")
        canonical = "无职转生 第三季 ～到了异世界就拿出真本事～ - S01E14.mkv"
        tree = {
            "root": [{"id": "cat", "name": "动漫", "dir": True, "size": 0}],
            "cat": [{"id": "work", "name": "无职转生 第三季 ～到了异世界就拿出真本事～ (2024)",
                     "dir": True, "size": 0}],
            "work": [{"id": "s1", "name": "Season 01", "dir": True, "size": 0}],
            "s1": [_cloud_entry("fid_can", canonical, 5000, "pc_can"),
                   _cloud_entry("fid_old", orig, 5000, "pc_old")],
        }
        adapter = FakeAdapter(tree)
        strm = season_meta / "无职转生 第三季 ～到了异世界就拿出真本事～ - S01E14.strm"
        import urllib.parse
        strm.write_text("http://h:8080/v/115/%s~pc_old/%s" % (M0, urllib.parse.quote(orig)))
        cfg = {"meta_dir": str(self.meta), "history": [{
            "work": "w_mushoku", "season": 1, "ep": 14, "name": orig,
            "download_type": "115", "strm": str(strm)}]}
        with patch.object(M.C, "patch"):
            res = M.normalize_work_target(cfg, work, self.target, adapter, "root")
        self.assertEqual(res["errors"], [])
        self.assertEqual([e["name"] for e in adapter.entries("s1")], [canonical])
        self.assertEqual(len(res["deleted"]), 1)
        text = strm.read_text()
        self.assertIn("%s~pc_can" % M0, text)
        self.assertNotIn("pc_old", text)
        self.assertIn(urllib.parse.quote(canonical), text)
        self.assertEqual(cfg["history"][0]["name"], orig)
        with patch.object(M.C, "patch"):
            res2 = M.normalize_work_target(cfg, work, self.target, adapter, "root")
        self.assertEqual(res2["renamed"], [])
        self.assertEqual(res2["deleted"], [])
        self.assertEqual(res2["strm_updated"], 0)

    def test_different_versions_are_kept_with_variant_suffix(self):
        work = self._ice_work()
        work["seasons"] = [{"season": 2, "episodes": [{"ep": 1}]}]
        season_meta = self.meta / work["path"] / "Season 02"
        season_meta.mkdir(parents=True)
        low = "[SweetSub&LoliHouse] Koori no Jouheki - 15 [WebRip 1080p HEVC-10bit AAC ASSx2].mkv"
        high = "[SweetSub&LoliHouse] Koori no Jouheki - 15 [WebRip 2160p HEVC-10bit AAC ASSx2].mkv"
        tree = {
            "root": [{"id": "cat", "name": "动漫", "dir": True, "size": 0}],
            "cat": [{"id": "work", "name": "冰之城墙 第二季 (2026) {tmdb-283428}",
                     "dir": True, "size": 0}],
            "work": [{"id": "s2", "name": "Season 02", "dir": True, "size": 0}],
            "s2": [_cloud_entry("fid_low", low, 1000, "pc_low"),
                   _cloud_entry("fid_high", high, 2000, "pc_high")],
        }
        adapter = FakeAdapter(tree)
        cfg = {"meta_dir": str(self.meta), "history": []}
        with patch.object(library, "series_prior_episode_count", return_value=14), \
             patch.object(M.C, "patch"):
            res = M.normalize_work_target(cfg, work, self.target, adapter, "root")
        self.assertEqual(res["errors"], [])
        names = sorted(e["name"] for e in adapter.entries("s2"))
        base = "冰之城墙 第二季 - S02E01.mkv"
        self.assertIn(base, names)
        self.assertEqual(len(names), 2)
        variant = next(n for n in names if n != base)
        self.assertTrue(variant.startswith("冰之城墙 第二季 - S02E01 - "))
        with patch.object(library, "series_prior_episode_count", return_value=14), \
             patch.object(M.C, "patch"):
            res2 = M.normalize_work_target(cfg, work, self.target, adapter, "root")
        self.assertEqual(res2["renamed"], [])
        self.assertEqual(res2["deleted"], [])
        self.assertEqual(res2["strm_updated"], 0)


class VideoMigrationDiscoveryTests(unittest.TestCase):
    def test_discovery_scans_target_categories_and_uses_upper_metadata_root(self):
        work = {
            "id": "w_ice", "title": "冰之城墙 第二季", "library": "动漫", "year": "2026",
            "tmdb": "283428", "series_id": "133c5e3f9ae4", "season_number": 2,
            "path": "动漫/2026年-秋季番/冰之城墙 第二季 (2026) {tmdb-283428}",
            "seasons": [{"season": 2, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        old = "[SweetSub&LoliHouse] Koori no Jouheki - 16 [WebRip 1080p].mkv"
        tree = {
            "root": [{"id": "cat", "name": "动漫", "dir": True, "size": 0}],
            "cat": [{"id": "work", "name": "冰之城墙 第二季 (2026) {tmdb-283428}",
                     "dir": True, "size": 0}],
            "work": [{"id": "s2", "name": "Season 02", "dir": True, "size": 0}],
            "s2": [_cloud_entry("fid1", old, 1000, "pc1")],
        }
        adapter = FakeAdapter(tree)
        with tempfile.TemporaryDirectory() as td:
            upper = Path(td) / "upper"
            season_meta = upper / work["path"] / "Season 02"
            season_meta.mkdir(parents=True)
            nfo = season_meta / "冰之城墙 - S02E02.nfo"
            nfo.write_text("<tvshow/>")
            cfg = {"meta_dir": str(Path(td) / "missing-view"),
                   "history": [{"work": "w_ice", "season": 2, "ep": 2,
                                "name": old}]}
            target = {"type": "115", "mount_id": M0, "cid": "root"}
            with patch.object(library, "get", return_value=work), \
                 patch.object(M.C, "patch"), \
                 patch.object(M, "_make_adapter", return_value=("115", adapter, "root", target)), \
                 patch.object(library, "series_prior_episode_count", return_value=14), \
                 patch.object(ML, "USER_LAYER_ROOT", str(upper)), \
                 patch.object(ML, "META_ROOT", str(Path(td) / "missing-meta")), \
                 patch.object(library, "invalidate"), \
                 patch.object(video_manager.VideoManager, "clear_cloud_list_cache"), \
                 patch.object(ML, "request_view_reload"):
                res = M.normalize_existing_videos(
                    cfg, work_ids=["w_ice"], targets=[target])
            self.assertEqual(res["errors"], [])
            self.assertEqual([e["name"] for e in adapter.entries("s2")],
                             ["冰之城墙 第二季 - S02E02.mkv"])
            self.assertTrue((season_meta / "冰之城墙 第二季 - S02E02.nfo").exists())


class VideoMigrationLocalTests(unittest.TestCase):
    def test_local_video_and_private_url_are_canonicalized(self):
        work = {
            "id": "w_local", "title": "冰之城墙 第二季", "library": "动漫", "year": "2026",
            "path": "动漫/2026年-秋季番/冰之城墙 第二季 (2026)",
            "seasons": [{"season": 2, "episodes": [{"ep": 1}]}],
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            private = root / "private"
            uid = "u1"
            videos = home / uid / "videos"
            season = videos / "动漫" / "冰之城墙 第二季 (2026)" / "Season 02"
            season.mkdir(parents=True)
            old = "[SweetSub] Koori no Jouheki - 01 [1080p].mkv"
            old_path = season / old
            old_path.write_bytes(b"video")
            meta_season = root / "meta" / work["path"] / "Season 02"
            meta_season.mkdir(parents=True)
            key = "a" * 48
            private.mkdir()
            (private / key).write_text(json.dumps([uid, "videos/动漫/冰之城墙 第二季 (2026)/"
                                                   "Season 02/" + old]))
            strm = meta_season / "冰之城墙 第二季 - S02E01 - SweetSub - 1080p.strm"
            strm.write_text("http://h:8080/v/local/%s/%s" % (
                key, __import__("urllib.parse").parse.quote(old)))
            cfg = {"meta_dir": str(root / "meta"), "history": [{
                "work": "w_local", "season": 2, "ep": 1, "name": old,
                "download_type": "local", "strm": str(strm)}]}
            target = {"type": "local", "uid": uid, "path": "videos"}
            with patch.object(lazy_drive, "ROOT", home), \
                 patch.object(lazy_drive, "PRIVATE", private), \
                 patch.object(M.C, "patch"):
                adapter = M.LocalVideoAdapter(target)
                res = M.normalize_work_target(cfg, work, target, adapter, "")
            self.assertEqual(res["errors"], [])
            canonical = "冰之城墙 第二季 - S02E01.mkv"
            self.assertFalse(old_path.exists())
            self.assertTrue((season / canonical).exists())
            saved = json.loads((private / key).read_text())
            self.assertEqual(saved[1], "videos/动漫/冰之城墙 第二季 (2026)/"
                                       "Season 02/" + canonical)
            new_strm = meta_season / "冰之城墙 第二季 - S02E01.strm"
            self.assertTrue(new_strm.exists())
            self.assertIn(__import__("urllib.parse").parse.quote(canonical),
                          new_strm.read_text())
            self.assertEqual(cfg["history"][0]["name"], old)
            self.assertTrue(cfg["history"][0]["strm"].endswith(
                "冰之城墙 第二季 - S02E01.strm"))


class Reused115TaskTests(unittest.TestCase):
    HASH = "a" * 40
    MAGNET = "magnet:?xt=urn:btih:" + HASH

    def test_existing_task_without_wp_path_reuses_by_file_id(self):
        import video_store
        client = Mock()
        client.fs_dir_getid2.return_value = {"data": {"file_id": "900"}}
        client.fs_mkdir.return_value = {"state": True, "cid": "111"}
        client.clouddownload_task_add_url.return_value = {
            "state": False, "errcode": 10008, "error_msg": "任务已存在"}
        client.clouddownload_task_list.return_value = {"tasks": [{
            "wp_path_id": "", "file_id": "555", "status": 2, "info_hash": self.HASH}]}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client):
            res = video_store._submit_115(
                {}, {"mount_id": "m1", "cid": "123"}, self.MAGNET)
        self.assertTrue(res["reused_existing"])
        self.assertEqual(res["cloud_destination"]["task_cid"], "")
        self.assertEqual(res["cloud_destination"]["cloud_file_id"], "555")
        self.assertEqual(res["cloud_hash"], self.HASH)
        client.clouddownload_task_del.assert_not_called()
        self.assertEqual(client.clouddownload_task_add_url.call_count, 1)

    def test_existing_task_without_wp_path_or_file_id_resubmits(self):
        import video_store
        client = Mock()
        client.fs_dir_getid2.return_value = {"data": {"file_id": "900"}}
        client.fs_mkdir.side_effect = [{"state": True, "cid": "111"},
                                       {"state": True, "cid": "222"}]
        client.clouddownload_task_add_url.side_effect = [
            {"state": False, "errcode": 10008, "error_msg": "任务已存在"},
            {"state": True, "info_hash": self.HASH}]
        client.clouddownload_task_list.return_value = {"tasks": [{
            "wp_path_id": "", "file_id": "", "status": 2, "info_hash": self.HASH}]}
        client.clouddownload_task_del.return_value = {"state": True}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client):
            res = video_store._submit_115(
                {}, {"mount_id": "m1", "cid": "123"}, self.MAGNET)
        self.assertFalse(res.get("reused_existing"))
        self.assertEqual(res["cloud_destination"]["task_cid"], "222")
        client.clouddownload_task_del.assert_called_once_with(self.HASH)
        self.assertEqual(client.clouddownload_task_add_url.call_count, 2)

    def test_completed_reused_task_matches_row_by_hash_without_task_cid(self):
        import video_store
        client = Mock()
        client.clouddownload_task_list.return_value = {"tasks": [{
            "wp_path_id": "", "file_id": "10", "status": 2, "info_hash": self.HASH}]}
        client.fs_file.return_value = {"data": {"fc": 0, "cid": "10"}}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": ""},
                "cloud_hash": self.HASH}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client), \
             patch.object(video_store, "_list_115_files", return_value=[{"fid": "20"}]):
            self.assertEqual(video_store._completed_115({}, task), [{"fid": "20"}])

    def test_completed_reused_task_fetches_by_cloud_file_id_when_row_gone(self):
        import video_store
        client = Mock()
        client.clouddownload_task_list.return_value = {"tasks": []}
        client.fs_file.return_value = {"data": {"fc": 1, "fid": "10",
                                                "pc": "p1", "n": "v.mkv"}}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": "",
                                      "cloud_file_id": "10"}}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client):
            files = video_store._completed_115({}, task)
        self.assertEqual(files, [{"fid": "10", "pc": "p1", "n": "v.mkv"}])

    def test_completed_reused_task_fails_fast_when_unlocatable(self):
        import video_store
        client = Mock()
        client.clouddownload_task_list.return_value = {"tasks": []}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": ""}}
        with patch.object(video_store, "cookies", return_value="cookie"), \
             patch.object(video_store.v115, "client", return_value=client):
            with self.assertRaises(video_store.CloudTaskFailed):
                video_store._completed_115({}, task)


class VideoParserRegressionTests(unittest.TestCase):
    def test_series_prior_uses_parent_catalog_work(self):
        work = {
            "id": "w_new", "title": "冰之城墙 第二季", "library": "动漫",
            "series_id": "133c5e3f9ae4", "season_number": 2,
            "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 14)]}],
        }
        catalog = [{
            "id": "133c5e3f9ae4", "title": "冰之城墙", "library": "动漫",
            "seasons": [{"season": 1, "episodes": [{"ep": i} for i in range(1, 15)]},
                        {"season": 2, "episodes": [{"ep": i} for i in (1, 2)]}],
        }]
        with patch.object(library, "catalog", return_value=catalog):
            library._SERIES_PRIOR_CACHE.clear()
            self.assertEqual(library.series_prior_episode_count(work, 2), 14)

    def test_explicit_season_episode_is_not_remapped_to_another_episode(self):
        work = {
            "id": "w_ice", "title": "冰之城墙 第二季", "library": "动漫",
            "seasons": [{"season": 2, "episodes": [{"ep": i} for i in range(1, 14)]}],
            "season_number": 2,
        }
        self.assertIsNone(video_manager._episode_from_video_name(
            "冰之城墙 - S02E27.nfo", season=2, work=work))
        with patch.object(library, "series_prior_episode_count", return_value=14):
            parsed = video_manager._episode_from_video_name(
                "[SweetSub&LoliHouse] Koori no Jouheki - 27 [WebRip 1080p].mkv",
                season=2, work=work)
        self.assertEqual(parsed, (2, 13))


if __name__ == "__main__":
    unittest.main()
