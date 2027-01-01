"""显式分季身份字段：API/列表/详情输出，快速切季按 series_id，不做标题猜测。"""
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import library
import main as A


class SeriesFieldsLibraryTests(unittest.TestCase):
    def test_work_quarter_uses_directory_and_ignores_episode_air_dates(self):
        work = {
            "path": "动漫/2026年-春季番/冰之城墙 第一季 (2026)",
            "quarters": ["2026年-春季番", "2026年-夏季番"],
            "seasons": [{"season": 1, "episodes": [{"ep": 14, "aired": "2026-07-02"}]}],
        }
        self.assertEqual(library.work_quarters(work), ["2026年-春季番"])

    def test_explicit_fields_pass_through_and_do_not_guess_from_title(self):
        work = {
            "title": "测试作品 第二季",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
            "series_id": "tmdb:283428",
            "season_number": 2,
            "season_label": "第二季",
        }
        self.assertEqual(library.series_fields(work),
                         {"series_id": "tmdb:283428", "season_number": 2, "season_label": "第二季"})

        guessed = {"title": "测试作品 第二季", "seasons": [{"season": 1, "episodes": []}]}
        self.assertEqual(library.series_fields(guessed),
                         {"series_id": "", "season_number": 1, "season_label": ""})

    def test_aliases_and_multi_season_has_no_work_level_season_number(self):
        alias_work = {"seriesId": "sid", "seasonNumber": "3", "seasonLabel": "S3"}
        self.assertEqual(library.series_fields(alias_work),
                         {"series_id": "sid", "season_number": 3, "season_label": "S3"})
        multi = {"title": "冰之城墙", "seasons": [
            {"season": 1, "episodes": [{"ep": 1}]},
            {"season": 2, "episodes": [{"ep": 1}]},
        ]}
        self.assertEqual(library.series_fields(multi)["season_number"], 0)

    def test_attach_season_meta_keeps_series_fields_and_episode_counts(self):
        work = {
            "id": "w1",
            "title": "测试作品 第二季",
            "series_id": "sid-1",
            "season_number": 2,
            "season_label": "第二季",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}, {"ep": 2}]}],
        }
        library.attach_season_meta(work)
        self.assertEqual((work["series_id"], work["season_number"], work["season_label"]),
                         ("sid-1", 2, "第二季"))
        self.assertEqual(work["season_meta"][0]["episodes"], 2)
        self.assertEqual(work["season_meta"][0]["series_id"], "sid-1")
        self.assertEqual(work["season_meta"][0]["season_number"], 2)
        self.assertEqual(work["season_meta"][0]["season_label"], "第二季")

    def test_scan_work_reads_series_fields_from_tvshow_nfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = "动漫/2026年-冬季番/测试作品 第二季 (2026)"
            root = Path(tmp) / rel
            sdir = root / "Season 01"
            sdir.mkdir(parents=True)
            (root / "tvshow.nfo").write_text(
                "<tvshow><title>测试作品 第二季</title>"
                "<series_id>tmdb:999</series_id>"
                "<season_number>2</season_number>"
                "<season_label>第二季</season_label></tvshow>", encoding="utf-8")
            (sdir / "E01.strm").write_text("http://example.invalid/v/115/1/file.mp4", encoding="utf-8")
            w = library._scan_work(str(root), rel)
            self.assertEqual(w["series_id"], "tmdb:999")
            self.assertEqual(w["season_number"], 2)
            self.assertEqual(w["season_label"], "第二季")
            self.assertEqual(w["episodes"], 1)
            self.assertEqual(w["seasons"][0]["season"], 1)

    def test_enrich_work_copies_series_fields_from_catalog_without_losing_episodes(self):
        rel = "动漫/2026年-冬季番/测试作品 第二季 (2026)"
        catalog_work = {
            "id": "cat1", "path": rel, "title": "测试作品 第二季",
            "series_id": "series-x", "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 1, "episodes": [
                {"ep": 1, "name": "第1集"}, {"ep": 2, "name": "第2集"},
                {"ep": 3, "name": "第3集"}]}],
        }
        local = {
            "id": "cat1", "path": rel, "title": "测试作品 第二季",
            "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "第1集", "file": "E01.strm"}]}],
            "episodes": 1,
        }
        with patch.object(library, "_catalog_index", return_value=({rel: catalog_work}, {"cat1": catalog_work})):
            out = library._enrich_work(local)
        self.assertEqual((out["series_id"], out["season_number"], out["season_label"]),
                         ("series-x", 2, "第二季"))
        self.assertEqual(out["episodes"], 3)
        self.assertEqual(len(out["seasons"][0]["episodes"]), 3)
        self.assertEqual(out["seasons"][0]["episodes"][0]["file"], "E01.strm")


class SeriesFieldsApiPayloadTests(unittest.TestCase):
    def test_library_light_work_exposes_series_fields(self):
        work = {
            "id": "w1", "title": "测试作品 第二季", "year": "2026",
            "series_id": "sid", "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
            "episodes": 1, "path": "动漫/2026年-冬季番/测试作品 第二季 (2026)",
            "quarters": ["2026年-冬季番", "2026年-春季番"],
        }
        light = A._library_light_work(work)
        self.assertEqual((light["series_id"], light["season_number"], light["season_label"]),
                         ("sid", 2, "第二季"))
        self.assertEqual(light["episodes"], 1)
        self.assertEqual(light["quarters"], ["2026年-冬季番"])

    def test_follow_timeline_work_resolves_poster_from_metadata_view(self):
        with tempfile.TemporaryDirectory() as td:
            rel = "动漫/2026年-秋季番/测试作品 第二季 (2026)"
            root = Path(td) / rel
            root.mkdir(parents=True)
            (root / "poster.jpg").write_bytes(b"poster-bytes")
            work = {
                "id": "abcdef123456", "title": "测试作品 第二季", "year": "2026", "path": rel,
                "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-10-01"}]}],
            }
            cfg = {"meta_dir": td, "follow": [{"id": "abcdef123456", "name": "测试作品 第二季",
                                               "added": 0, "channels": ["mikan"]}]}
            with patch.object(A.library, "get", return_value=work), \
                 patch.object(A.library, "catalog_entry", return_value=None):
                payload = A._follow_timeline_payload(cfg)
        ew = payload["entries"][0]["work"]
        self.assertTrue(ew["has_poster"])
        self.assertEqual(ew["poster"], "poster.jpg")
        self.assertTrue(ew["poster_v"])
        self.assertFalse(ew["poster_cache"])

    def test_follow_timeline_work_exposes_series_fields_and_counts(self):
        work = {
            "id": "w1", "title": "测试作品 第二季", "year": "2026", "path": "动漫/2026年-冬季番/测试作品",
            "series_id": "sid", "season_number": 2, "season_label": "第二季",
            "seasons": [{"season": 1, "episodes": [{"ep": 1, "aired": "2026-01-05"}]}],
        }
        cfg = {"meta_dir": "/tmp", "follow": [{"id": "w1", "name": "测试作品 第二季", "added": 0,
                                               "channels": ["mikan"]}]}
        with patch.object(A.library, "get", return_value=work):
            payload = A._follow_timeline_payload(cfg)
        ew = payload["entries"][0]["work"]
        self.assertEqual((ew["series_id"], ew["season_number"], ew["season_label"]),
                         ("sid", 2, "第二季"))
        self.assertEqual(ew["episodes"], 1)
        self.assertEqual(ew["season_episode_counts"], {"1": 1})

    def test_canonical_season_work_helper_is_removed(self):
        self.assertFalse(hasattr(A, "_canonical_season_work"))


class FollowStartSingleSeasonApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.patch_cfg = patch.object(A.C, "CFG_PATH", cls.tmp.name + "/config.json")
        cls.patch_cfg.start()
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
        cls.patch_cfg.stop()
        if not cls.ready:
            A._LAYOUT_READY.clear()
        cls.tmp.cleanup()

    def call(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
            headers={"Content-Type": "application/json"} if data else {})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)

    def setUp(self):
        Path(A.C.CFG_PATH).unlink(missing_ok=True)
        A.C.load()

    def test_follow_start_keeps_split_season_work_id_instead_of_merging_by_title(self):
        work = {
            "id": "season2-id", "title": "测试作品 第二季",
            "series_id": "sid", "season_number": 2, "season_label": "第二季",
            "path": "动漫/2026年-冬季番/测试作品 第二季 (2026)",
            "seasons": [{"season": 2, "episodes": [{"ep": 1}]}],
        }
        sibling = {"id": "season1-id", "title": "测试作品", "seasons": [
            {"season": 1, "episodes": [{"ep": 1}]}, {"season": 2, "episodes": [{"ep": 1}]}]}
        with patch.object(A.follow_ops, "follow_preflight", return_value=""), \
             patch.object(A.library, "get", return_value=work), \
             patch.object(A.library, "merged", return_value=([sibling, work], False)), \
             patch.object(A.follow_ops, "start_follow", return_value={"ok": True}) as start, \
             patch.object(A.engine, "follow_baseline_ep", return_value=0), \
             patch.object(A, "_default_follow_source_group", return_value="Group"), \
             patch.object(A.follow_ops, "sync_follow_to_jellyfin", return_value=None):
            r = self.call("/api/follow/start", {"id": "season2-id", "name": "测试作品 第二季",
                                                "channels": ["mikan"]})
        self.assertTrue(r["ok"])
        self.assertEqual(start.call_args.args[1], "season2-id")
        rec = r["follow"][0]
        self.assertEqual(rec["id"], "season2-id")
        self.assertEqual(rec["seasons"], [2])
        self.assertEqual(rec["source_groups"]["2"], "Group")


class ExtraSeasonRegressionTests(unittest.TestCase):
    def test_split_work_ignores_legacy_extra_season_from_user_layer(self):
        catalog = {
            "id": "w-season1", "title": "冰之城墙 第一季",
            "path": "动漫/2026年-春季番/冰之城墙 第一季 (2026)",
            "series_id": "tmdb:283428", "season_number": 1, "season_label": "第一季",
            "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "界线与高墙"},
                                                 {"ep": 2, "name": "锁匠"}]}],
        }
        local = {
            "id": "w-season1", "path": catalog["path"],
            "seasons": [
                {"season": 1, "episodes": [{"ep": 1, "file": "Season 01/冰之城墙 - S01E01.strm"}]},
                {"season": 2, "episodes": [{"ep": 1, "name": "冰之城墙 - S02E01 - SweetSub&LoliHouse 10bit"}]},
            ],
        }
        with patch.object(library, "_catalog_index", return_value=({}, {"w-season1": catalog})), \
             patch.object(library, "work_quarters", return_value=[]):
            out = library._enrich_work(local)
        self.assertEqual([s["season"] for s in out["seasons"]], [1])
        self.assertEqual(out["seasons"][0]["episodes"][0]["name"], "界线与高墙")
        self.assertEqual(out["seasons"][0]["episodes"][0]["file"], "Season 01/冰之城墙 - S01E01.strm")
        self.assertEqual(out["episodes"], 2)

    def test_normal_work_still_keeps_extra_local_episodes(self):
        catalog = {
            "id": "w-normal", "title": "普通作品",
            "path": "动漫/2025年-冬季番/普通作品 (2025)",
            "seasons": [{"season": 1, "episodes": [{"ep": 1, "name": "一"}]}],
        }
        local = {"id": "w-normal", "path": catalog["path"], "seasons": [
            {"season": 1, "episodes": [{"ep": 2, "name": "本地二"}]},
        ]}
        with patch.object(library, "_catalog_index", return_value=({}, {"w-normal": catalog})), \
             patch.object(library, "work_quarters", return_value=[]):
            out = library._enrich_work(local)
        self.assertEqual([e["name"] for e in out["seasons"][0]["episodes"]], ["一", "本地二"])


class FrontendSeriesIdentityTests(unittest.TestCase):
    def test_app_uses_explicit_fields_without_title_guessing_helpers(self):
        src = (ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
        self.assertNotIn("franchiseKey", src)
        self.assertIsNone(re.search(r"\bfranchiseBase\b", src))
        self.assertIsNone(re.search(r"\bsiblingsOf\b", src))
        self.assertNotIn("detailSibs", src)
        self.assertNotIn("parseSeasonNumber", src)
        self.assertIn("seriesSiblingsOf", src)
        for key in ("series_id", "season_number"):
            self.assertIn(key, src)
        self.assertNotIn("season_label", src)
        # 追加历史季只追当前单季作品，不再循环追同系列其他季
        self.assertIn("补全本季视频", src)
        self.assertNotIn("含同系列", src)

    def test_built_web_bundle_contains_explicit_series_fields(self):
        root = ROOT / "app" / "static_web"
        html = (root / "index.html").read_text(encoding="utf-8")
        refs = re.findall(r'(?:src|href)="(\./assets/[^"]+)"', html)
        blob = ""
        for ref in refs:
            fp = root / ref[2:]
            if fp.is_file():
                blob += fp.read_text(encoding="utf-8", errors="ignore")
        for key in ("series_id", "season_number"):
            self.assertIn(key, blob)
        self.assertNotIn("season_label", blob)


if __name__ == "__main__":
    unittest.main()
