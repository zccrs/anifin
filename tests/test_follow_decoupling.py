"""追番与 Jellyfin Favorite 解耦，追番成员只投影到用户库目录。"""
import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import follow_ops
import jf_libraries
import jfproxy
import config
import library


class FollowDecouplingTests(unittest.TestCase):
    def test_favorite_reconciliation_and_hooks_are_noops(self):
        with patch.object(follow_ops.jelly, "_req") as req:
            self.assertTrue(follow_ops.sync_all_jellyfin_favorites(force=True)["ignored"])
            self.assertTrue(follow_ops.follow_from_jellyfin("a" * 32, "b" * 32)["ignored"])
            self.assertTrue(follow_ops.unfollow_from_jellyfin("a" * 32, "b" * 32)["ignored"])
            self.assertTrue(follow_ops.favorite_on_jellyfin("work")["disabled"])
            self.assertTrue(follow_ops.unfavorite_from_jellyfin("work")["disabled"])
            self.assertTrue(follow_ops.sync_follow_to_jellyfin("work")["disabled"])
            req.assert_not_called()

    def test_jfproxy_does_not_intercept_favorite_requests(self):
        self.assertIsNone(jfproxy._favorite_event(
            "/Users/" + "b" * 32 + "/FavoriteItems/" + "a" * 32, "POST"))
        self.assertIsNone(jfproxy._favorite_event(
            "/Users/" + "b" * 32 + "/FavoriteItems/" + "a" * 32, "DELETE"))

    def test_user_library_projection_uses_application_follow_records(self):
        rows = [{"id": "followed", "path": "动漫/2026年-冬季番/作品 (2026)"}]
        with patch.object(config, "load", return_value={"follow": rows}), \
             patch.object(library, "catalog_entry") as catalog, \
             patch.object(library, "get") as get:
            self.assertEqual(jf_libraries._followed_paths(), {rows[0]["path"]})
            catalog.assert_not_called()
            get.assert_not_called()

    def test_follow_without_path_resolves_from_catalog(self):
        work = {"id": "followed", "path": "电视剧/作品"}
        with patch.object(config, "load", return_value={"follow": [{"id": "followed"}]}), \
             patch.object(library, "catalog_entry", return_value=work):
            self.assertEqual(jf_libraries._followed_paths(), {work["path"]})

    def test_follow_membership_adds_and_removes_user_library_projection(self):
        work = {"id": "followed", "path": "动漫/2026年-冬季番/作品 (2026)"}
        cfg = {"follow": [], "jellyfin": {}, "meta_dir": "/meta"}
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(config, "load", side_effect=lambda: cfg), \
             patch.object(library, "catalog_entry", return_value=work), \
             patch.object(jf_libraries, "USER_LIBRARY_ROOT", str(Path(temp) / "user-library")), \
             patch.object(jf_libraries, "USER_LIB_MANIFEST", str(Path(temp) / "overlay" / "user-mounts.json")), \
             patch.object(jf_libraries, "_build_series_map", return_value={"version": 1, "series": [], "hide": []}), \
             patch.object(jf_libraries, "_build_quarter_series_map", return_value={"version": 1, "series": []}):
            cfg["follow"] = [{"id": "followed"}]
            self.assertTrue(follow_ops.refresh_user_library())
            manifest = Path(jf_libraries.USER_LIB_MANIFEST)
            self.assertEqual(json.loads(manifest.read_text()), [work["path"]])
            cfg["follow"] = []
            self.assertTrue(follow_ops.refresh_user_library())
            self.assertEqual(json.loads(manifest.read_text()), [])


if __name__ == "__main__":
    unittest.main()
