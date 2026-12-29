"""Jellyfin local refresh: debounced /Library/Media/Updated batches."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import jf_libraries
import jf_refresh
import jelly
import meta_layout as ML


class JellyMediaUpdatedTest(unittest.TestCase):
    def test_media_updated_posts_paths_without_full_refresh(self):
        with patch.object(jelly, "_req", return_value=(204, None)) as req:
            result = jelly.media_updated(
                "http://jf.test/", "key",
                [{"Path": "/media/anif/user-library/动漫/x", "UpdateType": "Created"}])
        self.assertTrue(result["ok"])
        self.assertEqual(result["count"], 1)
        call = req.call_args
        self.assertEqual(call.args[0], "http://jf.test/Library/Media/Updated")
        self.assertEqual(call.kwargs["method"], "POST")
        self.assertEqual(call.kwargs["body"], {
            "Updates": [{"Path": "/media/anif/user-library/动漫/x",
                         "UpdateType": "Created"}]})

    def test_media_updated_skips_empty(self):
        with patch.object(jelly, "_req") as req:
            self.assertEqual(jelly.media_updated("http://jf", "k", [])["count"], 0)
        req.assert_not_called()


class JellyLocalRefreshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.upper = self.base / "upper"
        self.meta = self.base / "meta-view"
        self.user_lib = self.base / "user-library"
        self.quarter_lib = self.base / "quarter-library"
        self.overlay = self.base / "overlay"
        for p in (self.upper, self.meta, self.user_lib, self.quarter_lib, self.overlay):
            p.mkdir(parents=True)
        self.work = "动漫/2026年-秋季番/作品 (2026)"
        self.season1 = self.upper / self.work / "Season 01"
        self.season2 = self.upper / self.work / "Season 02"
        self.season1.mkdir(parents=True)
        self.season2.mkdir(parents=True)
        self.strm1 = self.season1 / "作品 - S01E01.strm"
        self.strm1.write_text("http://real/1", encoding="utf-8")
        self.strm2 = self.season2 / "作品 - S02E01.strm"
        self.strm2.write_text("http://real/2", encoding="utf-8")

        self.user_dir = self.user_lib / "动漫/作品 (2026) {tmdb-1}"
        self.q_dir = self.quarter_lib / "动漫/2026年-秋季番/作品 (2026) {tmdb-1}"
        (self.user_dir / "Season 01").mkdir(parents=True)
        (self.user_dir / "Season 02").mkdir(parents=True)
        (self.q_dir / "Season 01").mkdir(parents=True)
        (self.q_dir / "Season 02").mkdir(parents=True)
        self.user_map = self.overlay / "user-series.json"
        self.quarter_map = self.overlay / "quarter-series.json"
        row = {
            "dir": "动漫/作品 (2026) {tmdb-1}",
            "root_path": self.work,
            "hide_paths": [self.work],
            "seasons": {"Season 01": self.work + "/Season 01",
                        "Season 02": self.work + "/Season 02"},
        }
        self.user_map.write_text(json.dumps({"version": 1, "series": [row],
                                             "hide": [self.work]}), encoding="utf-8")
        qrow = dict(row, dir="动漫/2026年-秋季番/作品 (2026) {tmdb-1}")
        self.quarter_map.write_text(json.dumps({"version": 1, "view": "quarter",
                                                "series": [qrow],
                                                "hide": [self.work]}), encoding="utf-8")
        self.patches = [
            patch.object(ML, "USER_LAYER_ROOT", str(self.upper)),
            patch.object(ML, "META_ROOT", str(self.meta)),
            patch.object(ML, "DEFAULT_USER_ROOT", str(self.meta)),
            patch.object(jf_libraries, "USER_LIBRARY_ROOT", str(self.user_lib)),
            patch.object(jf_libraries, "QUARTER_LIBRARY_ROOT", str(self.quarter_lib)),
            patch.object(jf_libraries, "USER_LIB_MANIFEST", str(self.overlay / "user-mounts.json")),
            patch.object(jf_libraries, "_quarter_series_file", return_value=str(self.quarter_map)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        jf_refresh.reset()
        self.addCleanup(jf_refresh.reset)
        self.cfg = {"meta_dir": str(self.meta),
                    "jellyfin": {"url": "http://jf.test", "api_key": "k"}}

    def test_notify_maps_upper_change_to_user_and_quarter_library_dirs(self):
        sent = []

        def fake_updated(url, key, updates, update_type="Modified"):
            sent.extend(updates)
            return {"ok": True, "code": 204, "count": len(updates)}

        with patch.object(jf_refresh.C, "load", return_value=self.cfg), \
             patch.object(jelly, "media_updated", side_effect=fake_updated):
            self.assertTrue(jf_refresh.notify_path(self.strm1, reason="strm", delay=60))
            result = jf_refresh.flush_now("test")
        self.assertTrue(result["ok"])
        self.assertEqual(result["sent"], 2)
        paths = {u["Path"] for u in sent}
        self.assertEqual(paths, {
            ML.jf_visible_path(self.user_dir / "Season 01"),
            ML.jf_visible_path(self.q_dir / "Season 01"),
        })

    def test_debounce_coalesces_same_season_and_separates_changed_seasons(self):
        sent = []

        def fake_updated(url, key, updates, update_type="Modified"):
            sent.append(list(updates))
            return {"ok": True, "code": 204, "count": len(updates)}

        with patch.object(jf_refresh.C, "load", return_value=self.cfg), \
             patch.object(jelly, "media_updated", side_effect=fake_updated):
            jf_refresh.notify_paths([self.strm1, self.season1 / "作品 - S01E01.nfo"],
                                    reason="batch", delay=60)
            self.assertEqual(jf_refresh.pending_count(), 2)
            jf_refresh.notify_path(self.strm2, reason="batch", delay=60)
            result = jf_refresh.flush_now("test")
        self.assertTrue(result["ok"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(result["sent"], 4)
        paths = {u["Path"] for u in sent[0]}
        self.assertIn(ML.jf_visible_path(self.user_dir / "Season 01"), paths)
        self.assertIn(ML.jf_visible_path(self.user_dir / "Season 02"), paths)
        self.assertIn(ML.jf_visible_path(self.q_dir / "Season 01"), paths)
        self.assertIn(ML.jf_visible_path(self.q_dir / "Season 02"), paths)

    def test_ignores_temp_files_and_unmanaged_paths(self):
        with patch.object(jf_refresh.C, "load", return_value=self.cfg):
            self.assertFalse(jf_refresh.notify_path(
                self.season1 / "作品 - S01E01.strm.tmp-writing", delay=60))
            self.assertFalse(jf_refresh.notify_path(
                self.season1 / "S01E01.sources.json", delay=60))
            self.assertFalse(jf_refresh.notify_path(
                self.base / "elsewhere/file.strm", delay=60))
            self.assertEqual(jf_refresh.pending_count(), 0)
            self.assertTrue(jf_refresh.flush_now("test")["skipped"])

    def test_flush_without_jellyfin_config_is_skipped(self):
        with patch.object(jf_refresh.C, "load", return_value={"meta_dir": str(self.meta)}):
            self.assertTrue(jf_refresh.notify_path(self.strm1, delay=60))
            result = jf_refresh.flush_now("test")
        self.assertFalse(result["ok"])
        self.assertTrue(result.get("skipped"))
        self.assertEqual(jf_refresh.pending_count(), 0)


if __name__ == "__main__":
    unittest.main()
