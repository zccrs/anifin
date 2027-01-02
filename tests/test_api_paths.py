"""HTTP 路由生命周期测试。所有配置均写入临时目录，外部服务使用替身。"""
import json
import os
import secrets
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import main as A


class ApiPathsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.cfg.start()
        cls.ready = A._LAYOUT_READY.is_set()
        A._LAYOUT_READY.set()
        cls.server = A.ThreadingHTTPServer(("127.0.0.1", 0), A.H)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.cfg.stop()
        if not cls.ready:
            A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def call(self, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req_headers = {"Content-Type": "application/json"} if data else {}
        req_headers.update(headers or {})
        req = urllib.request.Request(self.url + path, data=data, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            return {"http": e.code}

    def raw_get(self, path):
        try:
            with urllib.request.urlopen(self.url + path, timeout=10) as r:
                return r.status, r.headers.get("content-type", ""), r.read()
        except urllib.error.HTTPError as e:
            return e.code, "", b""

    def setUp(self):
        Path(A.C.CFG_PATH).unlink(missing_ok=True)
        A.C.load()

    def catalog_work_detail(self, meta, entry):
        with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}), \
             patch.object(A.library, "get", return_value=None), \
             patch.object(A.library, "catalog_entry", return_value=entry), \
             patch.object(A, "_work_metadata_root", return_value=str(meta)), \
             patch("platforms.for_work", return_value=[]), \
             patch("download_sources.episode_sources", return_value={}), \
             patch("danmaku.files", return_value=set()), \
             patch.object(A.video_manager.VideoManager, "existing_video_map", return_value={}):
            return self.call("/api/work?id=" + str(entry.get("id") or ""))

    def test_about_info(self):
        r = self.call("/api/about")
        self.assertTrue(r["ok"])
        self.assertIn("repo", r.get("project") or {})
        self.assertEqual(r["stats"]["works"], len(A.library.catalog()))
        self.assertGreater(r["stats"]["episodes"], 0)
        self.assertIn("avatars", r["stats"])

    def test_catalog_work_without_poster_fields_resolves_metadata_view(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2026年-秋季番/罗梅莉亚战记 (2026)"
            poster = meta / rel / "poster.jpg"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"meta-poster-bytes")
            work = {
                "id": "7a0df88b94b8", "title": "罗梅莉亚战记", "path": rel,
                "year": "2026", "seasons": [{"season": 1, "episodes": []}],
                "episodes": 0, "local": True,
            }
            with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}), \
                 patch.object(A.library, "merged", return_value=([work], False)):
                r = self.call("/api/library")
            self.assertTrue(r["ok"])
            got = r["works"][0]
            self.assertTrue(got["has_poster"])
            self.assertEqual(got["poster"], "poster.jpg")
            self.assertFalse(got["poster_cache"])
            self.assertTrue(got["poster_v"])
            with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}):
                st, ct, body = self.raw_get("/api/img?path=" + urllib.parse.quote(rel + "/poster.jpg"))
            self.assertEqual(st, 200)
            self.assertEqual(body, b"meta-poster-bytes")
            self.assertEqual(ct, "image/jpeg")

    def test_library_cache_signature_survives_json_roundtrip(self):
        sig = A.library._cache_signature("/tmp/meta")
        self.assertIsInstance(sig, str)
        self.assertEqual(A.library._sig_key(json.loads(json.dumps(sig))), sig)
        legacy = [2, "/tmp/meta", ["/tmp/catalog", 1, 2], "meta-key"]
        loaded = json.loads(json.dumps(legacy))
        self.assertEqual(A.library._sig_key(loaded), A.library._sig_key(legacy))

    def test_library_api_reuses_cached_payload(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2026年-秋季番/缓存示例 (2026)"
            poster = meta / rel / "poster.jpg"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"poster-bytes")
            work = {
                "id": "7a0df88b94b8", "title": "缓存示例", "path": rel,
                "year": "2026", "seasons": [{"season": 1, "episodes": []}],
                "episodes": 0, "local": True,
            }
            calls = []
            original_light = A._library_light_work

            def fake_light(w):
                calls.append(w["id"])
                return original_light(w)

            with patch.dict(A._LIBRARY_API_CACHE, {"key": None, "body": None}), \
                 patch.object(A.C, "load", return_value={"meta_dir": str(meta)}), \
                 patch.object(A.library, "merged", return_value=([work], False)), \
                 patch.object(A, "_library_light_work", side_effect=fake_light):
                r1 = self.call("/api/library")
                r2 = self.call("/api/library")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["works"], r2["works"])
            self.assertEqual(len(calls), 1)

    def test_library_home_view_is_paginated_without_display_works(self):
        works = [
            {"id": "aa0001", "title": f"作品{i}", "year": "2026", "rating": "8.0",
             "path": f"动漫/2026年-秋季番/作品{i}", "updated": 100 - i,
             "episodes": 12, "plot": "长简介" * 100,
             "season_meta": [{"season": 1, "title": f"作品{i}", "rating": "8.0",
                              "overview": "x" * 600}],
             "seasons": [{"season": 1, "episodes": []}]}
            for i in range(5)
        ]
        quarter = urllib.parse.quote("2026年-秋季番")
        with tempfile.TemporaryDirectory() as td, \
             patch.dict(A._LIBRARY_HOME_CACHE, {"key": None, "visible": None,
                                                 "by_quarter": {}, "counts": {}, "quarters": []}), \
             patch.dict(A._LIBRARY_HOME_INFLIGHT, {}, clear=True), \
             patch.object(A.C, "load", return_value={"meta_dir": td}), \
             patch.object(A.library, "merged", return_value=(works, False)):
            r1 = self.call(f"/api/library?view=home&quarter={quarter}&offset=0&limit=2&sort=updated")
            r2 = self.call(f"/api/library?view=home&quarter={quarter}&offset=2&limit=2&sort=updated")
            r3 = self.call(f"/api/library?view=home&quarter={quarter}&offset=4&limit=2&sort=updated")
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["partial"])
        self.assertEqual(len(r1["works"]), 2)
        self.assertEqual(r1["total"], 5)
        self.assertTrue(r1["has_more"])
        self.assertNotIn("display_works", r1)
        self.assertNotIn("plot", r1["works"][0])
        self.assertNotIn("overview", r1["works"][0]["season_meta"][0])
        self.assertEqual(len(r2["works"]), 2)
        self.assertEqual(r2["total"], 5)
        self.assertTrue(r2["has_more"])
        self.assertEqual(len(r3["works"]), 1)
        self.assertEqual(r3["total"], 5)
        self.assertFalse(r3["has_more"])

    def test_library_index_row_has_poster_and_season_fields(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2026年-秋季番/索引示例 (2026)"
            poster = meta / rel / "poster.jpg"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"poster-bytes")
            work = {"id": "7a0df88b94b8", "title": "索引示例", "path": rel,
                    "year": "2026", "local": True, "episodes": 1,
                    "seasons": [{"season": 1, "episodes": [
                        {"ep": 1, "aired": "2026-10-01"}]}]}
            row = A._library_index_row(work, "map", str(meta))
        self.assertTrue(row["has_poster"])
        self.assertEqual(row["poster"], "poster.jpg")
        self.assertTrue(row["poster_v"])
        self.assertTrue(row["season_meta"])
        self.assertTrue(row["season_by_quarter"])
        self.assertIn("weekdays", row)

    def test_library_api_keeps_works_hidden_by_display_preferences(self):
        works = [
            {"id": "kids", "title": "熊熊帮帮团", "year": "2026", "path": "动漫/儿童作品",
             "plot": "帮助孩子成长", "genres": ["子供向"],
             "seasons": [{"season": 1, "episodes": []}], "episodes": 0},
            {"id": "adult", "title": "成人作品", "year": "2026", "path": "动漫/成人作品",
             "genres": ["成人"], "seasons": [{"season": 1, "episodes": []}], "episodes": 0},
        ]
        with patch.dict(A._LIBRARY_API_CACHE, {"key": None, "body": None}), \
             patch.object(A.library, "merged", return_value=(works, False)):
            payload = json.loads(A._library_payload_cached({"filter": {
                "min_rating": 9, "filter_kids": True, "filter_r18": True}}))
        self.assertEqual({w["id"] for w in payload["works"]}, {"kids", "adult"})
        self.assertEqual(payload["display_works"], [])

    def test_poster_metadata_fast_path_skips_fuse_probe(self):
        w = {"id": "7a0df88b94b8", "path": "动漫/2026年-秋季番/罗梅莉亚战记 (2026)",
             "has_poster": True, "poster": "poster.jpg", "poster_v": "abc-1"}
        with patch.object(A.os.path, "isdir", return_value=False), \
             patch.object(A, "_find_metadata_poster") as find:
            out = A._apply_poster_cache(dict(w), "/tmp/meta")
        self.assertEqual(out["poster_v"], "abc-1")
        self.assertEqual(out["poster"], "poster.jpg")
        find.assert_not_called()

    def test_scan_work_records_poster_fanart_and_thumb_versions(self):
        with tempfile.TemporaryDirectory() as td:
            rel = "动漫/2026年-秋季番/版本示例 (2026)"
            root = Path(td) / rel
            (root / "Season 01").mkdir(parents=True)
            (root / "poster.jpg").write_bytes(b"poster")
            (root / "fanart.jpg").write_bytes(b"fanart")
            (root / "Season 01" / "S01E01.strm").write_text("x", encoding="utf-8")
            (root / "Season 01" / "S01E01-thumb.jpg").write_bytes(b"thumb")
            w = A.library._scan_work(str(root), rel, episode_detail=True)
            self.assertTrue(w["has_poster"])
            self.assertTrue(w["poster_v"])
            self.assertTrue(w["fanart_v"])
            ep = w["seasons"][0]["episodes"][0]
            self.assertTrue(ep["thumb_v"])
            light = A._library_light_work(w)
            self.assertTrue(light["poster_v"])
            self.assertTrue(light["fanart_v"])

    def test_scan_work_movie_episode_uses_explicit_thumb_then_poster(self):
        # 卡片 c_5w0ci1：电影根目录单集没有分集 NFO/-thumb 时封面为空。
        with tempfile.TemporaryDirectory() as td:
            rel = "电影/青春猪头少年不会梦到亲爱好朋友 (2026)"
            root = Path(td) / rel
            root.mkdir(parents=True)
            (root / "movie.nfo").write_text(
                "<movie><title>青春猪头少年不会梦到亲爱好朋友</title><year>2026</year></movie>",
                encoding="utf-8")
            (root / "青春猪头少年不会梦到亲爱好朋友 (2026).strm").write_text(
                "http://placeholder", encoding="utf-8")
            (root / "poster.jpg").write_bytes(b"poster")
            w = A.library._scan_work(str(root), rel, episode_detail=True)
            ep = w["seasons"][0]["episodes"][0]
            self.assertEqual(ep["thumb"], "poster.jpg")
            self.assertTrue(ep["thumb_v"])
            explicit = "青春猪头少年不会梦到亲爱好朋友 (2026)-thumb.webp"
            (root / explicit).write_bytes(b"thumb")
            w2 = A.library._scan_work(str(root), rel, episode_detail=True)
            ep2 = w2["seasons"][0]["episodes"][0]
            self.assertEqual(ep2["thumb"], explicit)
            self.assertTrue(ep2["thumb_v"])
            # A stale empty Season 01 dir must not hide the root movie strm.
            stale = root / "Season 01"
            stale.mkdir()
            (stale / "S01E01.sources.json").write_text("{}", encoding="utf-8")
            w3 = A.library._scan_work(str(root), rel, episode_detail=True)
            self.assertEqual(len(w3["seasons"]), 1)
            self.assertEqual(w3["seasons"][0]["episodes"][0]["ep"], 1)
            self.assertEqual(w3["seasons"][0]["episodes"][0]["thumb"], explicit)

    def test_catalog_movie_episode_thumb_falls_back_to_poster(self):
        # 线上电影详情（章鱼哔的原罪，e9f4b3b7410f）：catalog 分集 thumb 为空，
        # 电影又走 catalog 路径不进本地扫描，详情页剧集卡片必须回退作品 poster。
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "电影/章鱼哔的原罪 -谢谢你，明天见- (2026)"
            poster = meta / rel / "poster.jpg"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"movie-poster")
            entry = {
                "id": "e9f4b3b7410f", "title": "章鱼哔的原罪 -谢谢你，明天见-",
                "year": "2026", "library": "电影", "path": rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "章鱼哔的罪孽 -谢谢你，明天见-", "thumb": ""}]}],
            }
            r = self.catalog_work_detail(meta, entry)
            self.assertTrue(r["ok"])
            work = r["work"]
            ep = work["seasons"][0]["episodes"][0]
            self.assertEqual(ep["thumb"], "poster.jpg")
            self.assertEqual(ep["thumb_v"], work["poster_v"])
            self.assertTrue(ep["thumb_v"])
            with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}):
                st, ct, body = self.raw_get(
                    "/api/img?path=" + urllib.parse.quote(rel + "/poster.jpg"))
            self.assertEqual(st, 200)
            self.assertEqual(body, b"movie-poster")
            self.assertEqual(ct, "image/jpeg")

    def test_catalog_movie_episode_keeps_explicit_thumb(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "电影/显式剧照示例 (2026)"
            root = meta / rel
            root.mkdir(parents=True)
            (root / "poster.jpg").write_bytes(b"movie-poster")
            explicit = "Season 01/ep01-thumb.webp"
            (root / explicit).parent.mkdir(parents=True)
            (root / explicit).write_bytes(b"episode-thumb")
            entry = {
                "id": "b0b000000001", "title": "显式剧照示例", "year": "2026",
                "library": "电影", "path": rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "正片", "thumb": explicit}]}],
            }
            r = self.catalog_work_detail(meta, entry)
            self.assertTrue(r["ok"])
            ep = r["work"]["seasons"][0]["episodes"][0]
            self.assertEqual(ep["thumb"], explicit)
            self.assertTrue(ep["thumb_v"])

    def test_catalog_entry_movie_falls_back_to_poster_without_mutating_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "电影/章鱼哔的原罪 -谢谢你，明天见- (2026)"
            poster = meta / rel / "poster.jpg"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"movie-poster")
            entry = {
                "id": "e9f4b3b7410f", "title": "章鱼哔的原罪 -谢谢你，明天见-",
                "year": "2026", "library": "电影", "path": rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "正片", "thumb": ""}]}],
            }
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library, "catalog", return_value=[entry]):
                got = A.library.catalog_entry(entry["id"])
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb"], "poster.jpg")
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb_v"], got["poster_v"])
            self.assertEqual(got["poster"], "poster.jpg")
            self.assertTrue(got["has_poster"])
            self.assertEqual(entry["seasons"][0]["episodes"][0]["thumb"], "")
            thumb = got["seasons"][0]["episodes"][0]["thumb"]
            with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}):
                st, ct, body = self.raw_get(
                    "/api/img?path=" + urllib.parse.quote(rel + "/" + thumb))
            self.assertEqual(st, 200)
            self.assertEqual(body, b"movie-poster")
            self.assertEqual(ct, "image/jpeg")

    def test_catalog_entry_anime_without_servable_poster_keeps_thumb_empty(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            other = Path(td) / "user-library"
            rel = "动漫/2019年-夏季番/不可达海报示例 (2019)"
            (meta / "动漫").mkdir(parents=True)
            (other / rel).mkdir(parents=True)
            (other / rel / "poster.jpg").write_bytes(b"not-served")
            entry = {
                "id": "deadbeef0003", "title": "不可达海报示例", "year": "2019",
                "library": "动漫", "path": rel, "poster": "poster.jpg",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "第1集", "thumb": ""}]}],
            }
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library.ML, "DEFAULT_USER_ROOT", str(meta)), \
                 patch.object(A.library, "catalog", return_value=[entry]):
                got = A.library.catalog_entry(entry["id"])
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb"], "")
            self.assertFalse(got.get("has_poster"))

    def test_catalog_entry_movie_without_servable_poster_keeps_thumb_empty(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td) / "meta"
            other = Path(td) / "user-library"
            rel = "电影/不可达海报示例 (2026)"
            (meta / "电影").mkdir(parents=True)
            (other / rel).mkdir(parents=True)
            (other / rel / "poster.jpg").write_bytes(b"not-served")
            entry = {
                "id": "deadbeef0001", "title": "不可达海报示例", "year": "2026",
                "library": "电影", "path": rel, "poster": "poster.jpg",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "正片", "thumb": ""}]}],
            }
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library.ML, "DEFAULT_USER_ROOT", str(meta)), \
                 patch.object(A.library, "catalog", return_value=[entry]):
                got = A.library.catalog_entry(entry["id"])
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb"], "")
            self.assertFalse(got.get("has_poster"))

    def test_catalog_movie_episode_without_servable_poster_stays_empty(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "电影/无海报示例 (2026)"
            (meta / rel).mkdir(parents=True)
            entry = {
                "id": "deadbeef0002", "title": "无海报示例", "year": "2026",
                "library": "电影", "path": rel, "poster": "poster.jpg",
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "正片", "thumb": ""}]}],
            }
            r = self.catalog_work_detail(meta, entry)
            self.assertTrue(r["ok"])
            work = r["work"]
            ep = work["seasons"][0]["episodes"][0]
            self.assertEqual(ep["thumb"], "")
            self.assertFalse(work.get("has_poster"))

    def test_catalog_entry_keeps_explicit_thumb_and_falls_back_for_anime(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            movie_rel = "电影/显式剧照示例 (2026)"
            movie_root = meta / movie_rel
            movie_root.mkdir(parents=True)
            (movie_root / "poster.jpg").write_bytes(b"movie-poster")
            movie = {
                "id": "b0b000000001", "title": "显式剧照示例", "year": "2026",
                "library": "电影", "path": movie_rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "正片", "thumb": "Season 01/ep01-thumb.webp"}]}],
            }
            anime_rel = "动漫/2026年-冬季番/番剧示例 (2026)"
            anime_root = meta / anime_rel
            anime_root.mkdir(parents=True)
            (anime_root / "poster.jpg").write_bytes(b"anime-poster")
            anime = {
                "id": "a11ce0000001", "title": "番剧示例", "year": "2026",
                "library": "动漫", "path": anime_rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "第1集", "thumb": ""}]}],
            }
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library, "catalog", return_value=[movie, anime]):
                got_movie = A.library.catalog_entry(movie["id"])
                got_anime = A.library.catalog_entry(anime["id"])
            self.assertEqual(got_movie["seasons"][0]["episodes"][0]["thumb"],
                             "Season 01/ep01-thumb.webp")
            self.assertFalse(got_movie["seasons"][0]["episodes"][0].get("_thumb_poster_fallback"))
            ep = got_anime["seasons"][0]["episodes"][0]
            self.assertEqual(ep["thumb"], "poster.jpg")
            self.assertEqual(ep["thumb_v"], got_anime["poster_v"])
            self.assertTrue(ep["_thumb_poster_fallback"])
            self.assertEqual(got_anime["poster"], "poster.jpg")
            self.assertTrue(got_anime["has_poster"])
            self.assertEqual(anime["seasons"][0]["episodes"][0]["thumb"], "")
            self.assertEqual(sorted(p.name for p in anime_root.iterdir()), ["poster.jpg"])

    def test_work_at_path_movie_uses_poster_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "电影/路径解析示例 (2026)"
            root = meta / rel
            root.mkdir(parents=True)
            (root / "movie.nfo").write_text("<movie/>", encoding="utf-8")
            (root / "poster.jpg").write_bytes(b"movie-poster")
            entry = {
                "id": "c0ffee000001", "title": "路径解析示例", "year": "2026",
                "library": "电影", "path": rel,
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "正片", "thumb": ""}]}],
            }
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library, "_catalog_index",
                              return_value=({rel: entry}, {entry["id"]: entry})):
                got = A.library.work_at_path(rel, root_dir=str(meta))
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb"], "poster.jpg")
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb_v"], got["poster_v"])
            self.assertEqual(entry["seasons"][0]["episodes"][0]["thumb"], "")

    def test_work_at_path_anime_uses_poster_fallback_for_catalog_and_local(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2019年-夏季番/路径番剧示例 (2019)"
            root = meta / rel
            root.mkdir(parents=True)
            (root / "tvshow.nfo").write_text("<tvshow/>", encoding="utf-8")
            (root / "poster.jpg").write_bytes(b"anime-poster")
            entry = {
                "id": "a11ce0000004", "title": "路径番剧示例", "year": "2019",
                "library": "动漫", "path": rel,
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集", "thumb": ""}]}],
            }
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library, "_catalog_index",
                              return_value=({rel: entry}, {entry["id"]: entry})):
                got = A.library.work_at_path(rel, root_dir=str(meta))
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb"], "poster.jpg")
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb_v"], got["poster_v"])
            self.assertEqual(entry["seasons"][0]["episodes"][0]["thumb"], "")
            season = root / "Season 01"
            season.mkdir()
            (season / "S01E01.strm").write_text("https://example/e1", encoding="utf-8")
            with patch.object(A.library.ML, "META_ROOT", str(meta)), \
                 patch.object(A.library, "_catalog_index", return_value=({}, {})):
                local = A.library.work_at_path(rel, root_dir=str(meta))
            self.assertEqual(local["seasons"][0]["episodes"][0]["thumb"], "poster.jpg")
            self.assertTrue(local["seasons"][0]["episodes"][0]["thumb_v"])

    def test_catalog_anime_episode_thumb_falls_back_to_poster(self):
        # 卡片 c_c46ds8：宝贝赳赳 52 集 catalog thumb 全为空，但作品 poster.jpg 存在；
        # 详情页分集卡片应回退作品海报，不能把空白灰板留给前端。
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2019年-夏季番/宝贝赳赳 (2019)"
            poster = meta / rel / "poster.jpg"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"52-episodes-poster")
            entry = {
                "id": "1cbb7f58c15e", "title": "宝贝赳赳", "year": "2019",
                "library": "动漫", "path": rel, "has_poster": True,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": i, "name": "第%d集" % i, "thumb": ""} for i in range(1, 53)]}],
            }
            r = self.catalog_work_detail(meta, entry)
            self.assertTrue(r["ok"])
            work = r["work"]
            self.assertTrue(work["has_poster"])
            eps = work["seasons"][0]["episodes"]
            self.assertEqual(len(eps), 52)
            for ep in eps:
                self.assertEqual(ep["thumb"], "poster.jpg")
                self.assertEqual(ep["thumb_v"], work["poster_v"])
                self.assertTrue(ep["thumb_v"])
                self.assertNotIn("_thumb_poster_fallback", ep)
            self.assertEqual(entry["seasons"][0]["episodes"][0]["thumb"], "")
            self.assertEqual(sorted(p.name for p in (meta / rel).iterdir()), ["poster.jpg"])
            with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}):
                st, ct, body = self.raw_get(
                    "/api/img?path=" + urllib.parse.quote(rel + "/poster.jpg"))
            self.assertEqual(st, 200)
            self.assertEqual(body, b"52-episodes-poster")
            self.assertEqual(ct, "image/jpeg")

    def test_catalog_anime_episode_fallback_preserves_explicit_thumb(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2019年-夏季番/混合剧照示例 (2019)"
            root = meta / rel
            root.mkdir(parents=True)
            (root / "poster.jpg").write_bytes(b"anime-poster")
            explicit = "Season 01/S01E01-thumb.webp"
            (root / explicit).parent.mkdir(parents=True)
            (root / explicit).write_bytes(b"episode-thumb")
            entry = {
                "id": "a11ce0000002", "title": "混合剧照示例", "year": "2019",
                "library": "动漫", "path": rel,
                "seasons": [{"season": 1, "episodes": [
                    {"ep": 1, "name": "第1集", "thumb": explicit},
                    {"ep": 2, "name": "第2集", "thumb": ""}]}],
            }
            r = self.catalog_work_detail(meta, entry)
            self.assertTrue(r["ok"])
            eps = r["work"]["seasons"][0]["episodes"]
            self.assertEqual(eps[0]["thumb"], explicit)
            self.assertEqual(eps[1]["thumb"], "poster.jpg")
            self.assertEqual(eps[1]["thumb_v"], r["work"]["poster_v"])
            self.assertEqual(entry["seasons"][0]["episodes"][0]["thumb"], explicit)
            self.assertEqual(entry["seasons"][0]["episodes"][1]["thumb"], "")
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["Season 01", "poster.jpg"])

    def test_scan_work_anime_season_episode_uses_explicit_thumb_then_poster(self):
        with tempfile.TemporaryDirectory() as td:
            rel = "动漫/2019年-夏季番/本地分集示例 (2019)"
            root = Path(td) / rel
            season = root / "Season 01"
            season.mkdir(parents=True)
            (root / "tvshow.nfo").write_text("<tvshow><title>本地分集示例</title></tvshow>",
                                             encoding="utf-8")
            (root / "poster.jpg").write_bytes(b"anime-poster")
            (season / "S01E01.strm").write_text("https://example/e1", encoding="utf-8")
            (season / "S01E02.strm").write_text("https://example/e2", encoding="utf-8")
            (season / "S01E02-thumb.webp").write_bytes(b"episode-thumb")
            w = A.library._scan_work(str(root), rel, episode_detail=True)
            eps = w["seasons"][0]["episodes"]
            self.assertEqual(eps[0]["thumb"], "poster.jpg")
            self.assertEqual(eps[0]["thumb_v"], w["poster_v"])
            self.assertTrue(eps[0]["_thumb_poster_fallback"])
            self.assertEqual(eps[1]["thumb"], "Season 01/S01E02-thumb.webp")
            self.assertTrue(eps[1]["thumb_v"])
            self.assertFalse(eps[1].get("_thumb_poster_fallback"))
            self.assertEqual(len(list(season.iterdir())), 3)

    def test_scan_work_poster_symlink_outside_root_keeps_episode_thumb_empty(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            meta = base / "meta"
            rel = "动漫/2019年-夏季番/越界海报示例 (2019)"
            root = meta / rel
            season = root / "Season 01"
            season.mkdir(parents=True)
            (root / "tvshow.nfo").write_text("<tvshow><title>越界海报示例</title></tvshow>",
                                             encoding="utf-8")
            outside = base / "outside-poster.jpg"
            outside.write_bytes(b"outside")
            (root / "poster.jpg").symlink_to(outside)
            (season / "S01E01.strm").write_text("https://example/e1", encoding="utf-8")
            for kwargs in ({"meta_dir": str(meta)}, {}):
                w = A.library._scan_work(str(root), rel, episode_detail=True, **kwargs)
                ep = w["seasons"][0]["episodes"][0]
                self.assertEqual(ep["thumb"], "")
                self.assertFalse(ep.get("_thumb_poster_fallback"))
            with patch.object(A.library, "scan", return_value=[w]):
                got = A.library.get(str(meta), w["id"])
            self.assertEqual(got["seasons"][0]["episodes"][0]["thumb"], "")
            self.assertFalse(got["seasons"][0]["episodes"][0].get("_thumb_poster_fallback"))
            with patch.object(A.library, "_catalog_index", return_value=({}, {})):
                got_path = A.library.work_at_path(rel, root_dir=str(meta))
            self.assertEqual(got_path["seasons"][0]["episodes"][0].get("thumb", ""), "")

    def test_merge_local_poster_fallback_keeps_catalog_explicit_thumb(self):
        rel = "动漫/2019年-夏季番/合并示例 (2019)"
        local = {
            "id": "a11ce0000003", "title": "合并示例", "path": rel, "library": "动漫",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "thumb": "poster.jpg", "thumb_v": "pv-1",
                 "_thumb_poster_fallback": True},
                {"ep": 2, "thumb": "poster.jpg", "thumb_v": "pv-1",
                 "_thumb_poster_fallback": True},
            ]}],
        }
        cat = {
            "id": "a11ce0000003", "title": "合并示例", "path": rel, "library": "动漫",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "name": "第1集", "thumb": "Season 01/S01E01-thumb.webp",
                 "thumb_v": "tv-1"},
                {"ep": 2, "name": "第2集", "thumb": ""},
            ]}],
        }
        with patch.object(A.library, "_catalog_index",
                          return_value=({rel: cat}, {cat["id"]: cat})):
            out = A.library._enrich_work(local)
        eps = out["seasons"][0]["episodes"]
        self.assertEqual(eps[0]["thumb"], "Season 01/S01E01-thumb.webp")
        self.assertFalse(eps[0].get("_thumb_poster_fallback"))
        self.assertEqual(eps[1]["thumb"], "poster.jpg")
        self.assertEqual(eps[1]["thumb_v"], "pv-1")
        self.assertTrue(eps[1]["_thumb_poster_fallback"])

    def test_poster_api_resolves_metadata_view_for_catalog_entry(self):
        with tempfile.TemporaryDirectory() as td:
            meta = Path(td)
            rel = "动漫/2026年-秋季番/萤火虫的出嫁 (2026)"
            poster = meta / rel / "poster.webp"
            poster.parent.mkdir(parents=True)
            poster.write_bytes(b"webp-poster-bytes")
            entry = {"id": "02356d06b501", "title": "萤火虫的出嫁", "path": rel}
            with patch.object(A.C, "load", return_value={"meta_dir": str(meta)}), \
                 patch.object(A.library, "catalog_entry", return_value=entry):
                st, ct, body = self.raw_get("/api/poster?id=02356d06b501&v=1")
            self.assertEqual(st, 200)
            self.assertEqual(body, b"webp-poster-bytes")
            self.assertEqual(ct, "image/webp")

    def test_about_project_links_follow_git_owner_env(self):
        env = {
            "ANIFIN_GITHUB_OWNER": "acme",
            "ANIFIN_GITHUB_REPO": "acme/anifin-fork",
            "ANIFIN_META_REPO": "acme/custom-meta",
        }
        with patch.dict(os.environ, env):
            p = self.call("/api/about")["project"]
        self.assertEqual(p["repo"], "https://github.com/acme/anifin-fork")
        self.assertEqual(p["meta_repo"], "https://github.com/acme/custom-meta")
        self.assertEqual(p["releases"], "https://github.com/acme/anifin-fork/releases")
        self.assertEqual(p["issues"], "https://github.com/acme/anifin-fork/issues")

    def test_default_stream_mode_and_legacy_favorite_mode(self):
        self.assertEqual(self.call("/api/state")["config"]["stream_mode"], "direct")
        Path(A.C.CFG_PATH).write_text(json.dumps({
            "stream_mode": "proxy",
            "engine": {"favorite_download_mode": "all", "interval_minutes": 60,
                       "schedule_mode": "daily", "daily_time": "22:45",
                       "timezone": "Asia/Shanghai", "last_daily": "2026-12-20"},
            "timing": {"network_seconds": 33, "scheduler_poll_seconds": 5,
                       "pending_retry_seconds": 10, "segment_delay_seconds": 1,
                       "placeholder_wait_seconds": 2},
        }), encoding="utf-8")
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg["stream_mode"], "proxy")
        self.assertEqual(cfg["timing"]["network_seconds"], 33)
        self.assertNotIn("scheduler_poll_seconds", cfg["timing"])
        for key, expected in (("pending_retry_seconds", 10),
                              ("segment_delay_seconds", 1),
                              ("placeholder_wait_seconds", 2)):
            self.assertEqual(cfg["timing"][key], expected)
        for key, expected in (("interval_minutes", 60), ("schedule_mode", "daily"),
                              ("daily_time", "22:45"), ("timezone", "Asia/Shanghai"),
                              ("last_daily", "2026-12-20")):
            self.assertEqual(cfg["engine"][key], expected)
        self.assertNotIn("favorite_download_mode", cfg["engine"])

    def test_vod_mode_field_removed_with_legacy_values_ignored(self):
        self.assertNotIn("vod_mode", A.C.DEFAULTS)
        self.assertNotIn("vod_mode", self.call("/api/state")["config"])
        for legacy in ("wait", "hls", "invalid", None):
            payload = {"stream_mode": "proxy"}
            if legacy is not None:
                payload["vod_mode"] = legacy
            Path(A.C.CFG_PATH).write_text(json.dumps(payload), encoding="utf-8")
            cfg = self.call("/api/state")["config"]
            self.assertEqual(cfg["stream_mode"], "proxy")
            self.assertNotIn("vod_mode", cfg)
        for legacy in ("wait", "hls", "invalid"):
            r = self.call("/api/config", {"vod_mode": legacy})
            self.assertTrue(r["ok"], r)
            self.assertNotIn("vod_mode", self.call("/api/state")["config"])

    def test_placeholder_hls_ready_mode_default_legacy_and_validation(self):
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg["placeholder_hls_ready_mode"], "fmp4")
        # 老配置缺少新字段或含旧字段时升级读取不崩，使用默认值。
        Path(A.C.CFG_PATH).write_text(json.dumps({
            "stream_mode": "proxy", "vod_mode": "hls", "timing": {},
            "placeholder_hls_subtitles": False,
        }), encoding="utf-8")
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "fmp4")
        Path(A.C.CFG_PATH).write_text(
            json.dumps({"placeholder_hls_ready_mode": "invalid"}), encoding="utf-8")
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "fmp4")
        Path(A.C.CFG_PATH).write_text(
            json.dumps({"placeholder_hls_ready_mode": "continue"}), encoding="utf-8")
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "continue")
        self.assertTrue(self.call(
            "/api/config", {"placeholder_hls_ready_mode": "endlist"})["ok"])
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "endlist")
        bad = self.call("/api/config", {"placeholder_hls_ready_mode": "bad"})
        self.assertFalse(bad["ok"])
        self.assertIn("HLS 真实就绪处理", bad["error"])
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "endlist")
        self.assertTrue(self.call(
            "/api/config", {"placeholder_hls_ready_mode": "continue"})["ok"])
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "continue")
        self.assertTrue(self.call(
            "/api/config", {"placeholder_hls_ready_mode": "fmp4"})["ok"])
        self.assertEqual(
            self.call("/api/state")["config"]["placeholder_hls_ready_mode"], "fmp4")

    def test_events_snapshot_covers_download_page_data_sources(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            jobs = Path(td) / "meta_jobs.json"
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.object(A.metajobs, "PATH", str(jobs)):
                base = A._events_snapshot()
                jobs.write_text("{}", encoding="utf-8")
                after_job = A._events_snapshot()
                self.assertNotEqual(after_job, base)
                cache.mkdir()
                (cache / "poster.webp").write_bytes(b"x")
                A.meta_storage.touch_image_cache_revision(str(cache))
                after_cache = A._events_snapshot()
                self.assertNotEqual(after_cache, after_job)
                A.C.save(dict(A.C.load(), image_cache_ttl_days=30))
                after_cfg = A._events_snapshot()
                self.assertNotEqual(after_cfg, after_cache)

    def test_meta_job_history_exposes_catalog_total_for_meta_git_rows(self):
        history = [
            {"id": 1, "kind": "meta_git", "title": "oldsha", "done": 0,
             "changelog": "新增 0 部；修改 0 部；删除 0 部；更改 0 个文件。"},
            {"id": 2, "kind": "meta_git", "title": "newsha", "done": 0, "total_works": 3},
        ]
        with patch.object(A.metajobs, "snapshot", return_value={"history": history, "labels": {}}), \
             patch.object(A.library, "catalog", return_value=[{}, {}, {}, {}]), \
             patch.object(A.backfill_history, "status", return_value={"ok": True, "current": None, "history": []}):
            r = self.call("/api/meta/job")
        by_id = {x["id"]: x for x in r["history"] if x.get("kind") == "meta_git"}
        self.assertEqual(by_id[1]["total_works"], 4)
        self.assertEqual(by_id[2]["total_works"], 3)

    def test_meta_job_history_total_is_not_frozen_when_catalog_is_temporarily_empty(self):
        history = [{"id": 1, "kind": "meta_git", "title": "oldsha", "done": 0,
                    "changelog": "新增 0 部；修改 0 部；删除 0 部；更改 0 个文件。"}]
        snapshot = {"history": history, "labels": {}}
        with patch.object(A.metajobs, "snapshot", return_value=snapshot), \
             patch.object(A.library, "catalog", return_value=[]), \
             patch.object(A.backfill_history, "status", return_value={"ok": True, "current": None, "history": []}):
            first = self.call("/api/meta/job")
        self.assertEqual(first["history"][0]["total_works"], 0)
        self.assertNotIn("total_works", history[0])
        with patch.object(A.metajobs, "snapshot", return_value=snapshot), \
             patch.object(A.library, "catalog", return_value=[{}, {}, {}]), \
             patch.object(A.backfill_history, "status", return_value={"ok": True, "current": None, "history": []}):
            second = self.call("/api/meta/job")
        self.assertEqual(second["history"][0]["total_works"], 3)

    def test_meta_job_history_skips_catalog_read_when_total_is_stored(self):
        history = [{"id": 1, "kind": "meta_git", "title": "newsha", "done": 0, "total_works": 5}]
        with patch.object(A.metajobs, "snapshot", return_value={"history": history, "labels": {}}), \
             patch.object(A.library, "catalog") as catalog, \
             patch.object(A.backfill_history, "status", return_value={"ok": True, "current": None, "history": []}):
            r = self.call("/api/meta/job")
        self.assertEqual(r["history"][0]["total_works"], 5)
        catalog.assert_not_called()

    def test_metajobs_progress_persists_for_event_stream(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "meta_jobs.json"
            with patch.object(A.metajobs, "PATH", str(jobs)), \
                 patch.dict(A.metajobs._state, {"current": None, "history": []}, clear=True):
                job = A.metajobs.start("work_refresh", "测试", total=2)
                self.assertIsNotNone(job)
                before = A._events_snapshot()
                A.metajobs.add_result(job["id"], "作品一", "ok", "")
                data = json.loads(jobs.read_text(encoding="utf-8"))
                self.assertEqual(data["current"]["done"], 1)
                self.assertEqual(data["current"]["current"], "作品一")
                after_result = A._events_snapshot()
                self.assertNotEqual(after_result, before)
                A.metajobs.update(job["id"], paused=True)
                data = json.loads(jobs.read_text(encoding="utf-8"))
                self.assertTrue(data["current"]["paused"])
                self.assertNotEqual(A._events_snapshot(), after_result)

    def test_meta_storage_layers_api_includes_image_cache(self):
        specs = [
            {"id": "upper", "label": "用户可写元数据", "path": "/u", "description": "upper"},
            {"id": "image_cache", "label": "图片缓存", "path": "/c",
             "description": "临时数据写入层：按需下载的图片缓存，按设置的保留天数自动清理"},
            {"id": "git", "label": "git 拉取元数据", "path": "/g", "description": "git"},
        ]
        with patch.object(A.meta_storage, "layers", return_value=specs):
            r = self.call("/api/meta/storage/layers")
        self.assertTrue(r["ok"])
        self.assertEqual([x["id"] for x in r["layers"]], ["upper", "image_cache", "git"])
        self.assertEqual(r["layers"][1]["label"], "图片缓存")
        self.assertIn("临时数据写入层", r["layers"][1]["description"])

    def test_image_cache_list_route(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            target = cache / "动漫" / "作品" / "poster.webp"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"abc")
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}):
                r = self.call("/api/image-cache/list")
        self.assertTrue(r["ok"])
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["total_bytes"], 3)
        self.assertEqual(r["items"][0]["path"], "动漫/作品/poster.webp")
        self.assertEqual(r["items"][0]["relative_path"], "动漫/作品/poster.webp")
        self.assertIn("downloaded_at", r["items"][0])
        self.assertNotIn("atime", r["items"][0])

    def test_image_cache_summary_route_is_light_and_cached(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            target = cache / "动漫" / "作品" / "poster.webp"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"abc")
            (cache / ".hidden").write_bytes(b"zz")
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(A.meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}):
                r = self.call("/api/image-cache/summary")
                with patch.object(A.meta_storage.os, "walk",
                                  side_effect=AssertionError("unexpected rescan")):
                    cached = self.call("/api/image-cache/summary")
        self.assertTrue(r["ok"])
        self.assertTrue(r["exists"])
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["total_bytes"], 3)
        self.assertNotIn("items", r)
        self.assertEqual(cached["count"], 1)
        self.assertEqual(cached["total_bytes"], 3)

    def test_image_cache_list_pagination_route(self):
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td) / "cache"
            cache.mkdir(parents=True)
            for i in range(3):
                p = cache / ("img-%d.webp" % i)
                p.write_bytes(b"x")
                os.utime(p, (1700000000 + i, 1700000000 + i))
            with patch.dict(os.environ, {"ANIFIN_META_IMAGE_CACHE": str(cache)}), \
                 patch.dict(A.meta_storage._image_cache_summary,
                            {"root": "", "at": 0.0, "data": None}), \
                 patch.dict(A.meta_storage._image_cache_list_cache,
                            {"root": "", "at": 0.0, "data": None}):
                r = self.call("/api/image-cache/list?offset=1&limit=1")
                r2 = self.call("/api/image-cache/list?offset=2&limit=1")
                r3 = self.call("/api/image-cache/list?offset=-5&limit=0")
                r4 = self.call("/api/image-cache/list?offset=bad&limit=bad")
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], 3)
        self.assertEqual(r["count"], 3)
        self.assertEqual(r["offset"], 1)
        self.assertEqual(r["limit"], 1)
        self.assertTrue(r["has_more"])
        self.assertEqual([x["path"] for x in r["items"]], ["img-1.webp"])
        self.assertFalse(r2["has_more"])
        self.assertEqual([x["path"] for x in r2["items"]], ["img-0.webp"])
        self.assertEqual(r3["offset"], 0)
        self.assertEqual(r3["limit"], A.meta_storage.IMAGE_CACHE_PAGE_SIZE)
        self.assertEqual(len(r3["items"]), 3)
        self.assertEqual(r4["offset"], 0)
        self.assertEqual(r4["limit"], A.meta_storage.IMAGE_CACHE_PAGE_SIZE)
        self.assertEqual(len(r4["items"]), 3)

    def test_meta_sync_probe_route(self):
        fake = {"ok": True, "results": [
            {"id": "github", "label": "GitHub 官方", "ok": True, "ms": 12, "error": ""}
        ], "recommended": "github"}
        with patch.object(A.meta_git, "probe_mirrors", return_value=fake) as probe:
            r = self.call("/api/meta/sync/probe", {})
        self.assertTrue(r["ok"])
        self.assertEqual(r["recommended"], "github")
        self.assertEqual(probe.call_args.kwargs.get("timeout"), 6)
        with patch.object(A.meta_git, "probe_mirrors", return_value=fake):
            r2 = self.call("/api/onboarding/probe-mirror", {})
        self.assertEqual(r2["recommended"], "github")

    def test_meta_sync_status_route_reports_embedded_git_base(self):
        with tempfile.TemporaryDirectory() as td:
            base_root = Path(td) / "meta_git"
            (base_root / "base.git").mkdir(parents=True)
            (base_root / "BASE_COMMIT").write_text("b" * 40, encoding="utf-8")
            with patch.object(A.meta_git, "BASE_ROOT", str(base_root)), \
                 patch.object(A.meta_git, "OFFICIAL_ROOT", str(Path(td) / "official")):
                r = self.call("/api/meta/sync")
                self.assertTrue(r["ok"])
                self.assertTrue(r["has_git_base"])
                self.assertNotIn("repo", r.get("settings") or {})
                self.assertNotIn("token", r.get("settings") or {})
            with patch.object(A.meta_git, "BASE_ROOT", str(Path(td) / "missing")), \
                 patch.object(A.meta_git, "OFFICIAL_ROOT", str(Path(td) / "official")):
                self.assertFalse(self.call("/api/meta/sync")["has_git_base"])

    def test_config_patch_ignores_meta_dir_and_removes_legacy_options(self):
        Path(A.C.CFG_PATH).write_text(json.dumps({
            "tmdb": {"api_key": "legacy-tmdb"},
            "omdb": {"api_key": "legacy-omdb"},
            "bangumi": {"token": "legacy-bgm"},
        }), encoding="utf-8")
        self.assertTrue(self.call("/api/config", {
            "meta_dir": "/tmp/custom-meta",
            "engine": {"favorite_download_mode": "all", "interval_minutes": 60,
                       "schedule_mode": "daily", "daily_time": "22:45",
                       "timezone": "Asia/Shanghai", "last_daily": "2026-12-20"},
            "tmdb": {"api_key": "new-tmdb"},
            "omdb": {"api_key": "new-omdb"},
            "bangumi": {"token": "new-bgm"},
        })["ok"])
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg["meta_dir"], A.C.DEFAULTS["meta_dir"])
        self.assertEqual(cfg["engine"]["interval_minutes"], 60)
        self.assertEqual(cfg["engine"]["schedule_mode"], "daily")
        self.assertEqual(cfg["engine"]["daily_time"], "22:45")
        self.assertNotIn("favorite_download_mode", cfg["engine"])
        for key in ("tmdb", "omdb", "bangumi"):
            self.assertNotIn(key, cfg)

    def test_jellyfin_refresh_config_validation_and_defaults(self):
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg.get("jellyfin_refresh"), {"enabled": True, "time": "02:00"})
        for invalid in ({"enabled": "yes"}, {"enabled": 1},
                        {"time": "2:00"}, {"time": "24:00"}, {"time": ""}):
            r = self.call("/api/config", {"jellyfin_refresh": invalid})
            self.assertFalse(r["ok"], invalid)
        r = self.call("/api/config", {"jellyfin_refresh": {"enabled": False, "time": "03:15"}})
        self.assertTrue(r["ok"])
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg.get("jellyfin_refresh"), {"enabled": False, "time": "03:15"})
        r = self.call("/api/config", {"jellyfin_refresh": {"enabled": True, "time": "02:00"}})
        self.assertTrue(r["ok"])
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg.get("jellyfin_refresh"), {"enabled": True, "time": "02:00"})

    def test_configuration_and_validation(self):
        self.assertTrue(self.call("/api/config", {"stream_mode": "direct"})["ok"])
        self.assertEqual(self.call("/api/state")["config"]["stream_mode"], "direct")
        self.assertFalse(self.call("/api/config", {"stream_mode": "bad"})["ok"])
        self.assertEqual(self.call("/api/state")["config"]["stream_mode"], "direct")
        self.assertEqual(self.call("/api/no-such-route")["http"], 404)
        self.assertFalse(self.call("/api/fs?path=/etc")["ok"])
        self.assertFalse(self.call("/api/video-target", {"mode": "local"})["ok"])

    def test_timing_settings_validation(self):
        r=self.call("/api/config", {"timing":{"network_seconds":45,
                                              "pending_retry_seconds":240,
                                              "segment_delay_seconds":15,
                                              "placeholder_wait_seconds":20},
                     "engine":{"enabled": True, "interval_minutes": 30,
                               "schedule_mode": "daily", "daily_time": "22:45",
                               "timezone": "Asia/Shanghai",
                               "follow_history_threshold": 20}})
        self.assertTrue(r["ok"])
        cfg = self.call("/api/state")["config"]
        self.assertEqual(cfg["timing"]["network_seconds"], 45)
        self.assertEqual(cfg["timing"]["pending_retry_seconds"], 240)
        self.assertEqual(cfg["timing"]["segment_delay_seconds"], 15)
        self.assertEqual(cfg["timing"]["placeholder_wait_seconds"], 20)
        self.assertEqual(cfg["engine"], {"enabled": True, "interval_minutes": 30,
                                         "schedule_mode": "daily", "daily_time": "22:45",
                                         "timezone": "Asia/Shanghai",
                                         "follow_history_threshold": 20,
                                         "last_daily": ""})
        self.assertFalse(self.call("/api/config", {"timing":{"network_seconds":0}})["ok"])
        self.assertFalse(self.call("/api/config", {"timing":{"scheduler_poll_seconds":10}})["ok"])
        for key, bad in (("pending_retry_seconds", 4),
                         ("segment_delay_seconds", -1),
                         ("placeholder_wait_seconds", 121)):
            self.assertFalse(self.call("/api/config", {"timing": {key: bad}})["ok"])
        self.assertFalse(self.call("/api/config", {"engine":{"follow_history_threshold": 0}})["ok"])
        for invalid in ({"daily_time": "25:00"}, {"timezone": "Invalid/Zone"},
                        {"interval_minutes": 0}, {"schedule_mode": "bad"}):
            self.assertFalse(self.call("/api/config", {"engine": invalid})["ok"])

    def test_mount_lifecycle(self):
        r = self.call("/api/mount/add", {"type": "115", "name": "测试", "cookies": "test"})
        self.assertTrue(r["ok"])
        mid = r["mount"]["id"]
        self.assertFalse(self.call("/api/mount/update", {"id": mid, "name": "a/b"})["ok"])
        self.assertTrue(self.call("/api/mount/update", {"id": mid, "name": "新名称"})["ok"])
        with patch.object(A.M, "test_conn", return_value={"ok": True}):
            self.assertTrue(self.call("/api/mount/test", {"id": mid})["ok"])
        self.assertFalse(self.call("/api/mount/remove", {"id": "lazycat"})["ok"])
        self.assertTrue(self.call("/api/mount/remove", {"id": mid})["ok"])
        self.assertFalse(any(m["id"] == mid for m in self.call("/api/mounts")["mounts"]))

    def test_mount_add_preserves_concurrent_config_change(self):
        orig_add = A.M.add

        def add_and_patch(cfg, body):
            r = orig_add(cfg, body)
            A.C.patch({"public_base": "http://concurrent.example"})
            return r

        with patch.object(A.M, "add", side_effect=add_and_patch):
            r = self.call("/api/mount/add", {"type": "115", "name": "并发挂载",
                                             "cookies": "test"})
        self.assertTrue(r["ok"], r)
        cfg = A.C.load()
        self.assertIn("并发挂载", [m.get("name") for m in cfg.get("mounts") or []])
        self.assertEqual(cfg.get("public_base"), "http://concurrent.example")

    def test_follow_lifecycle(self):
        self.assertFalse(self.call("/api/follow/start", {})["ok"])
        with patch.object(A.follow_ops, "follow_preflight", return_value=""), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}):
            self.assertTrue(self.call("/api/follow/start", {"id": "test", "name": "测试", "channels": ["mikan"]})["ok"])
        self.assertTrue(self.call("/api/follow/update", {"id": "test", "interval_minutes": 30, "channels": ["dmhy"]})["ok"])
        self.assertTrue(self.call("/api/follow/channel/add", {"id": "test", "channel": "nyaa"})["ok"])
        item = self.call("/api/follow")["follow"][0]
        self.assertEqual(item["channels"], ["dmhy", "nyaa"])
        self.assertEqual(item["interval_minutes"], 30)
        self.assertTrue(self.call("/api/follow/remove", {"id": "test"})["ok"])
        self.assertFalse(self.call("/api/follow/update", {"id": "missing"})["ok"])

    def test_notifications(self):
        with patch.object(A.notify, "_send_external", return_value={}):
            self.assertTrue(self.call("/api/notifications/test", {})["ok"])
        self.assertEqual(self.call("/api/notifications")["unread"], 1)
        self.assertTrue(self.call("/api/notifications/read", {"all": True})["ok"])
        self.assertEqual(self.call("/api/notifications")["unread"], 0)
        with patch.object(A.notify, "_send_external", return_value={"bark": "failed"}):
            result = self.call("/api/notifications/test", {})
        self.assertFalse(result["ok"])
        self.assertEqual(result["delivery"], {"bark": False})

    def test_jellyfin_user_and_scan_routes(self):
        A.C.patch({"jellyfin": {"url": "http://test", "api_key": "test"}})
        with patch.object(A.jelly, "create_user", return_value={"ok": True, "user": {"name": "test"}}), patch.object(A.jelly, "delete_user", return_value={"ok": True}), patch.object(A.jelly, "refresh_all", return_value={"ok": True}), patch.object(A.jelly, "task_by_key", return_value={"Id": "task", "Name": "scan"}), patch.object(A.jelly, "run_task", return_value={"ok": True}):
            self.assertTrue(self.call("/api/jellyfin/users/create", {"name": "test", "password": "test"})["ok"])
            self.assertTrue(self.call("/api/jellyfin/users/delete", {"id": "test"})["ok"])
            self.assertTrue(self.call("/api/jellyfin/refresh", {})["ok"])
            self.assertTrue(self.call("/api/jellyfin/segments/scan", {})["ok"])

    def test_login_qr_and_invalid_inputs(self):
        with patch.object(A.v115, "qr_start", return_value={"uid": "u", "time": 1, "sign": "s"}), patch.object(A.quark_offline, "web_qr_start", return_value={"token": "q", "query_token": "q", "url": "test", "qr_data": "test", "qr_png": "png"}), patch.object(A.vbili, "qr_start", return_value={"url": "test"}):
            self.assertTrue(self.call("/api/115/qr", {})["ok"])
            self.assertTrue(self.call("/api/quark/qr", {})["ok"])
            self.assertTrue(self.call("/api/bili/qr", {})["ok"])
        for path in ("/api/season/add", "/api/season/remove", "/api/meta/refresh_quarter"):
            with self.subTest(path=path):
                self.assertEqual(self.call(path, {}), {"http": 404})
        for path in ("/api/season/status", "/api/tmdb/test"):
            with self.subTest(path=path):
                self.assertEqual(self.call(path), {"http": 404})
        for path, body in [("/api/meta/refresh_work", {}), ("/api/mount/add", {"type": "bad"})]:
            with self.subTest(path=path):
                self.assertFalse(self.call(path, body)["ok"])



    def test_channels_cache_hit_survives_second_open(self):
        import time
        works = A.library.catalog() or []
        self.assertTrue(works)
        wid = str(works[0].get("id"))
        old = dict(A._CHANNEL_CACHE)
        A._CHANNEL_CACHE.clear()
        A._CHANNEL_CACHE[wid + "@bili0"] = (time.time(), [{
            "id": "mikan_cn", "name": "蜜柑计划", "available": True,
            "recommended": True, "score": 100, "groups": [],
        }])
        try:
            first = self.call("/api/channels?id=" + wid)
            second = self.call("/api/channels?id=" + wid)
        finally:
            A._CHANNEL_CACHE.clear()
            A._CHANNEL_CACHE.update(old)
        self.assertTrue(first.get("ok"), first)
        self.assertTrue(second.get("ok"), second)
        self.assertTrue(second.get("channels"))

    def test_assistant_disconnect_notices_use_safe_callback_sender(self):
        A.C.patch({"assistant": {"key": "old-key", "endpoint": "https://cat.example/hook"}})
        with patch.object(A.AST, "send_callback", return_value=200) as send:
            self.assertTrue(self.call("/api/assistant/disconnect")["ok"])
            st, _ct, _body = self.raw_get("/api/assistant/disconnect")
            self.assertEqual(st, 200)
        self.assertEqual(send.call_count, 2)
        for args in (c.args for c in send.call_args_list):
            self.assertEqual(args[0], "https://cat.example/hook")
            self.assertEqual(args[1]["event"], "assistant_disconnected")
        # 安全发送失败不影响断开本身
        A.C.patch({"assistant": {"key": "old-key", "endpoint": "https://cat.example/hook"}})
        with patch.object(A.AST, "send_callback", side_effect=ValueError("blocked")):
            self.assertTrue(self.call("/api/assistant/disconnect")["ok"])

    def test_mcp_public_path_requires_app_key_not_identity_headers(self):
        """c_7jyczp：/mcp 豁免 SSO 后仍须应用层 key 鉴权；身份 Header 被清空不等于已登录。"""
        key = "mcp-key-" + secrets.token_hex(4)
        A.C.patch({"assistant": {"key": key, "connection": {"connected": False, "disconnected": False}}})
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        identity_headers = {"X-HC-User-ID": "admin-uid", "X-HC-User-Role": "ADMIN",
                            "X-HC-USER-TICKET": "delegated-ticket"}
        ok = self.call("/mcp?view=default&key=" + key, rpc)
        self.assertIn("result", ok)
        for path in ("/mcp?view=default", "/mcp?view=default&key=wrong-key"):
            with self.subTest(path=path):
                bad = self.call(path, rpc, headers=identity_headers)
                self.assertEqual(bad.get("error", {}).get("code"), -32001)
                self.assertIn("key", bad["error"]["message"])
        tool_rpc = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "anifin_community_read", "arguments": {"path": "README.md"}}}
        denied = self.call("/mcp?view=default&key=wrong-key", tool_rpc, headers=identity_headers)
        self.assertEqual(denied.get("error", {}).get("code"), -32001)
        # 断开连接轮换 key 后旧 key 失效
        A.C.patch({"assistant": {"key": secrets.token_hex(8),
                                 "connection": {"disconnected": True}}})
        stale = self.call("/mcp?view=default&key=" + key, rpc, headers=identity_headers)
        self.assertEqual(stale.get("error", {}).get("code"), -32001)
        # 未生成 key 时拒绝所有 /mcp 请求
        A.C.patch({"assistant": {"key": ""}})
        unconfigured = self.call("/mcp?view=default", rpc, headers=identity_headers)
        self.assertEqual(unconfigured.get("error", {}).get("code"), -32001)
        self.assertIn("尚未生成连接 key", unconfigured["error"]["message"])

    def test_skill_and_status_exemptions_do_not_grant_mcp_or_admin_access(self):
        """c_l520nv：/skill、/api/assistant/status 豁免 SSO 后只提供只读技能与状态通告，不能绕过 /mcp key 或改配置。"""
        key = "mcp-key-" + secrets.token_hex(4)
        A.C.patch({"assistant": {"key": key, "connection": {"connected": False, "disconnected": False}}})
        cleared_identity = {"X-HC-User-ID": "", "X-HC-USER-TICKET": ""}
        forged_identity = {"X-HC-User-ID": "admin-uid", "X-HC-User-Role": "ADMIN",
                           "X-HC-USER-TICKET": "delegated-ticket"}

        code, ctype, body = self.raw_get("/skill")
        self.assertEqual(code, 200)
        self.assertIn("text/markdown", ctype)
        self.assertIn(b"/api/assistant/status", body)
        self.assertIn(b"GET <public_base>/skill", body)

        # 平台导出 skill 不存在 /skills HTTP 入口，避免误豁免放大文件读取面
        self.assertEqual(self.raw_get("/skills")[0], 404)
        self.assertEqual(self.raw_get("/skills/anifin/SKILL.md")[0], 404)

        status = self.call("/api/assistant/status", headers=cleared_identity)
        self.assertTrue(status["ok"])
        self.assertIn("status", status)
        self.assertNotIn("key", status)

        reported = self.call("/api/assistant/status", {"state": "online", "client": "test-agent"},
                             headers=cleared_identity)
        self.assertTrue(reported["ok"])
        self.assertEqual(reported["status"]["client_report"]["state"], "online")

        # 状态通告与伪造身份 Header 都不能替换连接 key 或执行 MCP 工具
        self.assertEqual(A.C.load()["assistant"]["key"], key)
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "anifin_status", "arguments": {}}}
        denied = self.call("/mcp?view=default", rpc, headers=forged_identity)
        self.assertEqual(denied.get("error", {}).get("code"), -32001)
        allowed = self.call("/mcp?view=default&key=" + key, rpc, headers=cleared_identity)
        self.assertIn("result", allowed)

if __name__ == "__main__":
    unittest.main()
