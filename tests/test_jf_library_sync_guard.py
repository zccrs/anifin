"""Library sync must not delete quarter libraries while metadata is still mounting."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import jf_libraries
import meta_layout as ML


class JfLibrarySyncGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.meta = self.base / "meta-view"
        self.user_lib = self.base / "user-library"
        self.quarter_lib = self.base / "quarter-library"
        self.overlay = self.base / "overlay"
        for p in (self.meta / "动漫", self.user_lib / "动漫",
                  self.quarter_lib / "动漫", self.overlay):
            p.mkdir(parents=True)
        self.patches = [
            patch.object(ML, "META_ROOT", str(self.meta)),
            patch.object(ML, "DEFAULT_USER_ROOT", str(self.meta)),
            patch.object(ML, "USER_LAYER_ROOT", str(self.base / "upper")),
            patch.object(jf_libraries, "USER_LIBRARY_ROOT", str(self.user_lib)),
            patch.object(jf_libraries, "QUARTER_LIBRARY_ROOT", str(self.quarter_lib)),
            patch.object(jf_libraries, "USER_LIB_MANIFEST",
                         str(self.overlay / "user-mounts.json")),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def _empty_quarter(self, quarter="2026年-秋季番"):
        path = self.meta / "动漫" / quarter
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_sync_skips_when_mount_marker_missing_or_empty(self):
        quarter_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        libs = [
            {"Name": "动漫", "Locations": ["/media/anif/user-library/动漫"]},
            {"Name": "2026年-十月", "Locations": [quarter_view]},
        ]
        marker = self.base / "mounted_version"
        for value in (None, ""):
            marker.unlink(missing_ok=True)
            if value is not None:
                marker.write_text(value, encoding="utf-8")
            calls = []

            def fake_req(url, token, method="GET", body=None, timeout=None):
                calls.append((url, method, body))
                if url.endswith("/Library/VirtualFolders"):
                    return 200, libs
                return 200, {}

            with self.subTest(marker=value), \
                 patch.object(ML, "is_fuse_view_path", return_value=True), \
                 patch.object(ML, "MOUNT_MARKER", str(marker)), \
                 patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
                 patch.object(jf_libraries, "_prepare_user_library") as prepare, \
                 patch.object(jf_libraries.jelly, "book_library") as book, \
                 patch.object(jf_libraries.jelly, "delete_library") as delete, \
                 patch.object(jf_libraries.jelly, "refresh_all") as refresh:
                result = jf_libraries.sync(
                    "http://jf", "key", str(self.meta), log=lambda *_: None)
            self.assertFalse(result["ok"])
            self.assertTrue(result["skipped"])
            self.assertEqual(result["reason"], "meta_quarters_not_ready")
            self.assertEqual([c[1] for c in calls], ["GET"])
            prepare.assert_not_called()
            book.assert_not_called()
            delete.assert_not_called()
            refresh.assert_not_called()

    def test_sync_preserves_quarters_when_plan_has_no_quarter_names(self):
        quarter_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        libs = [{"Name": "2026年-十月", "Locations": [quarter_view]}]
        (self.meta / "动漫" / "2026年-秋季番").mkdir()
        calls = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            calls.append((url, method, body))
            return 200, libs

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library"), \
             patch.object(jf_libraries, "plan", return_value=[
                 ("动漫", ["/media/anif/user-library/动漫"], "tvshows")]), \
             patch.object(jf_libraries.jelly, "delete_library") as delete:
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(result.get("reason"), "meta_quarters_not_ready")
        self.assertEqual([c[1] for c in calls], ["GET"])
        delete.assert_not_called()

    def test_sync_still_removes_obsolete_quarter_when_meta_is_ready(self):
        self._empty_quarter("2026年-秋季番")
        (self.user_lib / "动漫" / "作品 (2026)").mkdir()
        quarter_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        libs = [
            {"Name": "动漫", "Locations": ["/media/anif/user-library/动漫"],
             "ItemId": "u1",
             "LibraryOptions": {"EnableAutomaticSeriesGrouping": False}},
            {"Name": "2026年-十月", "Locations": [quarter_view]},
            {"Name": "2026年-十月2", "Locations": [quarter_view]},
        ]
        deleted = []
        refreshed = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        def fake_delete(url, token, name, refresh=False):
            deleted.append(name)
            return {"ok": True, "code": 204}

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library"), \
             patch.object(jf_libraries.jelly, "book_library",
                          return_value={"ok": True}), \
             patch.object(jf_libraries.jelly, "delete_library",
                          side_effect=fake_delete), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          side_effect=lambda *a, **k: refreshed.append(True)), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        self.assertEqual(deleted, ["2026年-十月2"])
        self.assertEqual(refreshed, [True])

    def test_sync_uses_short_timeout_when_creating_quarter_library(self):
        self._empty_quarter("2026年-秋季番")
        (self.user_lib / "动漫" / "作品 (2026)").mkdir()
        libs = [
            {"Name": "动漫", "Locations": ["/media/anif/user-library/动漫"],
             "ItemId": "u1",
             "LibraryOptions": {"EnableAutomaticSeriesGrouping": False}},
        ]
        posts = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            if method == "POST" and "/Library/VirtualFolders?" in url:
                posts.append((url, timeout))
                return 204, ""
            return 200, {}

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library"), \
             patch.object(jf_libraries.jelly, "book_library",
                          return_value={"ok": True}), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          return_value={"ok": True}), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        self.assertEqual(len(posts), 1)
        self.assertIn("2026%E5%B9%B4-%E5%8D%81%E6%9C%88", posts[0][0])
        self.assertEqual(posts[0][1], jf_libraries._QUARTER_CREATE_TIMEOUT)

    def test_partial_visible_quarters_preserves_invisible_library_and_map(self):
        self._empty_quarter("2026年-秋季番")
        (self.user_lib / "动漫" / "作品 (2026)").mkdir()
        autumn_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        summer_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-夏季番"))
        libs = [
            {"Name": "2026年-十月", "Locations": [autumn_view]},
            {"Name": "2026年-七月", "Locations": [summer_view]},
        ]
        quarter_map = self.overlay / "quarter-series.json"
        quarter_map.write_text('{"sentinel": true}', encoding="utf-8")
        deleted = []
        booked = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            booked.append(name)
            return {"ok": True}

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library",
                          wraps=jf_libraries._prepare_user_library) as prepare, \
             patch.object(jf_libraries.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf_libraries.jelly, "disable_automatic_series_grouping",
                          return_value={"ok": True, "changed": False}), \
             patch.object(jf_libraries.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          return_value={"ok": True}), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        prepare.assert_called_once()
        self.assertIs(prepare.call_args.kwargs.get("update_quarter"), False)
        self.assertIn("动漫", booked)
        self.assertEqual(deleted, [])
        self.assertEqual(quarter_map.read_text(encoding="utf-8"), '{"sentinel": true}')

    def test_legitimately_empty_meta_runs_user_sync_and_quarter_cleanup(self):
        (self.user_lib / "动漫" / "作品 (2026)").mkdir()
        quarter_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        libs = [{"Name": "2026年-十月", "Locations": [quarter_view]}]
        deleted = []
        booked = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            booked.append(name)
            return {"ok": True}

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library") as prepare, \
             patch.object(jf_libraries.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf_libraries.jelly, "disable_automatic_series_grouping",
                          return_value={"ok": True, "changed": False}), \
             patch.object(jf_libraries.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          return_value={"ok": True}), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        prepare.assert_called_once()
        self.assertIn("动漫", booked)
        self.assertEqual(deleted, ["2026年-十月"])

    def test_missing_meta_anime_root_with_marker_preserves_quarters_and_map(self):
        (self.meta / "动漫").rmdir()
        autumn_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        summer_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-夏季番"))
        libs = [
            {"Name": "2026年-十月", "Locations": [autumn_view]},
            {"Name": "2026年-七月", "Locations": [summer_view]},
        ]
        quarter_map = self.overlay / "quarter-series.json"
        quarter_map.write_text('{"sentinel": true}', encoding="utf-8")
        marker = self.base / "mounted_version"
        marker.write_text("official", encoding="utf-8")
        deleted = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        with patch.object(ML, "is_fuse_view_path", return_value=True), \
             patch.object(ML, "MOUNT_MARKER", str(marker)), \
             patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries.jelly, "delete_library",
                          side_effect=lambda *a, **k: deleted.append(a[2])):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(deleted, [])
        self.assertEqual(quarter_map.read_text(encoding="utf-8"), '{"sentinel": true}')

    def test_fuse_marker_present_with_empty_quarter_runs_sync(self):
        self._empty_quarter("2026年-秋季番")
        (self.user_lib / "动漫" / "作品 (2026)").mkdir()
        autumn_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        libs = [
            {"Name": "2026年-十月", "Locations": [autumn_view]},
            {"Name": "2026年-十月2", "Locations": [autumn_view]},
        ]
        marker = self.base / "mounted_version"
        marker.write_text("official", encoding="utf-8")
        deleted = []
        booked = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            booked.append(name)
            return {"ok": True}

        with patch.object(ML, "is_fuse_view_path", return_value=True), \
             patch.object(ML, "MOUNT_MARKER", str(marker)), \
             patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library") as prepare, \
             patch.object(jf_libraries.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf_libraries.jelly, "disable_automatic_series_grouping",
                          return_value={"ok": True, "changed": False}), \
             patch.object(jf_libraries.jelly, "delete_library",
                          side_effect=lambda *a, **k: (deleted.append(a[2]) or {"ok": True})), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          return_value={"ok": True}), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        prepare.assert_called_once()
        self.assertIs(prepare.call_args.kwargs.get("update_quarter"), True)
        self.assertIn("动漫", booked)
        self.assertEqual(deleted, ["2026年-十月2"])

    def test_unready_mount_marker_does_not_overwrite_quarter_series_map(self):
        self._empty_quarter("2026年-秋季番")
        quarter_view = ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / "2026年-秋季番"))
        libs = [{"Name": "2026年-十月", "Locations": [quarter_view]}]
        quarter_map = self.overlay / "quarter-series.json"
        quarter_map.write_text('{"sentinel": true}', encoding="utf-8")
        marker = self.base / "mounted_version"
        deleted = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        with patch.object(ML, "is_fuse_view_path", return_value=True), \
             patch.object(ML, "MOUNT_MARKER", str(marker)), \
             patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries.jelly, "delete_library",
                          side_effect=lambda *a, **k: deleted.append(a[2])):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result.get("skipped"))
        self.assertEqual(deleted, [])
        self.assertEqual(quarter_map.read_text(encoding="utf-8"), '{"sentinel": true}')

    def test_library_timeout_honors_cloud_seconds_above_300(self):
        self._empty_quarter("2026年-秋季番")
        (self.user_lib / "动漫" / "作品 (2026)").mkdir()
        libs = []
        book_calls = []
        posts = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            if method == "POST" and "/Library/VirtualFolders?" in url:
                posts.append(timeout)
                return 204, ""
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            book_calls.append((name, timeout))
            return {"ok": True}

        with patch.object(jf_libraries.timing, "seconds", return_value=600), \
             patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library"), \
             patch.object(jf_libraries.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf_libraries.jelly, "disable_automatic_series_grouping",
                          return_value={"ok": True, "changed": False}), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          return_value={"ok": True}), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        self.assertEqual(posts, [jf_libraries._QUARTER_CREATE_TIMEOUT])
        self.assertIn(("动漫", 600), book_calls)

    def test_collection_migration_timeout_does_not_block_later_quarters_and_resumes(self):
        quarters = {
            "2026年-秋季番": "2026年-十月",
            "2026年-夏季番": "2026年-七月",
        }
        for quarter in quarters:
            self._empty_quarter(quarter)
        initial = []
        for folder, name in quarters.items():
            initial.append({
                "Name": name,
                "Locations": [ML.jf_visible_path(
                    str(self.quarter_lib / "动漫" / folder))],
                "CollectionType": "tvshows",
            })
        libs = list(initial)
        posts = []
        deleted = []
        fail_first_create = {"pending": True}
        refresh_calls = []
        logs = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders") and method == "GET":
                return 200, list(libs)
            if url.startswith("http://jf/Library/VirtualFolders?") and method == "DELETE":
                from urllib.parse import parse_qs, urlparse
                name = parse_qs(urlparse(url).query)["name"][0]
                deleted.append(name)
                libs[:] = [lib for lib in libs if lib["Name"] != name]
                return 204, ""
            if url.startswith("http://jf/Library/VirtualFolders?") and method == "POST":
                from urllib.parse import parse_qs, urlparse
                params = parse_qs(urlparse(url).query)
                name = params["name"][0]
                posts.append((name, params.get("refreshLibrary"), timeout))
                if name == "2026年-十月" and fail_first_create["pending"]:
                    fail_first_create["pending"] = False
                    raise TimeoutError("fake Jellyfin scan/request timeout")
                libs.append({"Name": name, "Locations": params.get("paths", []),
                             "CollectionType": params["collectionType"][0]})
                return 204, ""
            return 200, {}

        desired = [(name, [ML.jf_visible_path(
            str(self.quarter_lib / "动漫" / folder))], "mixed")
                   for folder, name in quarters.items()]

        def run_sync():
            return jf_libraries.sync("http://jf", "key", str(self.meta), log=logs.append)

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library"), \
             patch.object(jf_libraries, "plan", return_value=desired), \
             patch.object(jf_libraries.jelly, "refresh_all",
                          side_effect=lambda *args: (refresh_calls.append(True) or {"ok": True})), \
             patch.object(jf_libraries, "order_views", return_value={"ok": True}):
            first = run_sync()
            self.assertFalse(first["ok"])
            self.assertEqual([lib["Name"] for lib in libs], ["2026年-七月"])
            self.assertIn("继续处理其余库", " ".join(logs))

            second = run_sync()

        self.assertTrue(second["ok"])
        self.assertEqual({lib["Name"] for lib in libs}, {"2026年-十月", "2026年-七月"})
        self.assertTrue(all(lib["CollectionType"] == "mixed" for lib in libs))
        self.assertEqual([name for name, _, _ in posts],
                         ["2026年-十月", "2026年-七月", "2026年-十月"])
        self.assertTrue(all(refresh == ["false"] for _, refresh, _ in posts))
        self.assertTrue(all(timeout == jf_libraries._QUARTER_CREATE_TIMEOUT
                            for _, _, timeout in posts))
        self.assertEqual(len(refresh_calls), 2)

    def test_existing_quarter_path_update_uses_long_timeout(self):
        self._empty_quarter("2026年-秋季番")
        old_view = ML.jf_visible_path(
            str(self.meta / "动漫" / "2026年-秋季番"))
        libs = [{"Name": "2026年-十月", "Locations": [old_view]}]
        book_calls = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            if url.endswith("/Library/VirtualFolders"):
                return 200, libs
            return 200, {}

        def fake_book(url, token, name, paths, kind, owned_root=None, timeout=None):
            book_calls.append((name, timeout))
            return {"ok": True}

        with patch.object(jf_libraries.timing, "seconds", return_value=600), \
             patch.object(jf_libraries.jelly, "_req", side_effect=fake_req), \
             patch.object(jf_libraries, "_followed_paths", return_value=set()), \
             patch.object(jf_libraries, "_prepare_user_library"), \
             patch.object(jf_libraries.jelly, "book_library", side_effect=fake_book), \
             patch.object(jf_libraries.jelly, "delete_library") as delete, \
             patch.object(jf_libraries.jelly, "refresh_all",
                          return_value={"ok": True}), \
             patch.object(jf_libraries, "order_views",
                          return_value={"ok": True}):
            result = jf_libraries.sync(
                "http://jf", "key", str(self.meta), log=lambda *_: None)
        self.assertTrue(result["ok"])
        self.assertEqual(book_calls, [("2026年-十月", 600)])
        delete.assert_not_called()

    def test_sync_serializes_concurrent_runs(self):
        active = 0
        peak = 0
        guard = threading.Lock()

        def fake_locked(url, key, user_root, log=print):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.08)
            with guard:
                active -= 1
            return {"ok": True, "names": []}

        with patch.object(jf_libraries, "_sync_locked", side_effect=fake_locked):
            threads = [threading.Thread(target=jf_libraries.sync,
                                        args=("http://jf", "key", str(self.meta)))
                       for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(2)
        self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
