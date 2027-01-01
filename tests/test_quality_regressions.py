"""质量门禁历史回归用例（bug -> test 对照见 docs/bug-regression-matrix.md）。

本文件只覆盖在 git log / Done 卡里已修复、但缺少独立提交级回归断言、
且仍可本地 mock 验证的历史 bug。外部依赖全部 mock，不访问网络。
"""
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import engine
import follow_ops
import jf_libraries
import meta_fuse
import placeholder
import video_manager
import video_store


class MetaFuseServeRegressionTests(unittest.TestCase):
    def test_serve_allows_other_readers_for_overlay_lower(self):
        """Regression for d676634: OverlayFS lower FUSE must mount with allow_other=True."""
        calls = {}

        class FakeFuse:
            def __init__(self, *args, **kwargs):
                calls["args"] = args
                calls["kwargs"] = kwargs

        class FakeOps:
            pass

        fake_fuse_mod = types.ModuleType("fuse")
        fake_fuse_mod.FUSE = FakeFuse
        fake_fuse_mod.Operations = FakeOps

        class FakeFS:
            def __init__(self, *args, **kwargs):
                self.closed = False
                self.read_only = True

            def close_all(self):
                self.closed = True

        with patch.dict(sys.modules, {"fuse": fake_fuse_mod}), \
             patch.object(meta_fuse, "ImageFilesystem", FakeFS):
            meta_fuse.serve("/tmp/mnt", "/tmp/root")

        self.assertTrue(calls["kwargs"].get("allow_other"))
        self.assertTrue(calls["kwargs"].get("ro"))
        self.assertEqual(calls["kwargs"].get("fsname"), "anifin-meta")


class EngineCloudCacheRegressionTests(unittest.TestCase):
    def test_clear_cloud_list_cache_before_follow_precheck(self):
        """Regression for 3c3a900: clear cloud listing cache after completion, before follow precheck."""
        events = []

        class FakeVM:
            def __init__(self, cfg, log=None):
                pass

            def process_cloud_tasks(self, *a, **k):
                return [], []

            def process_direct_tasks(self, *a, **k):
                return []

            def process_local_tasks(self, *a, **k):
                return [], []

            def process_legacy_tasks(self, *a, **k):
                return []

            def clear_cloud_list_cache(self):
                events.append("clear")

            def record_history(self, hist, entry):
                pass

        cfg = {
            "tasks": [],
            "history": [],
            "follow": [{"id": "w1", "name": "作品", "channels": ["mikan"], "last_check": 0}],
            "engine": {"interval_minutes": 60},
        }
        with patch.object(video_manager, "VideoManager", FakeVM), \
             patch.object(video_store, "rebind_targets"), \
             patch.object(video_store, "sweep_cloud_temp_if_due"), \
             patch.object(video_store, "target_error", return_value=""), \
             patch.object(engine, "cleanup_stale_tmp"), \
             patch.object(engine.TS, "load"), \
             patch.object(engine.TS, "cleanup"), \
             patch.object(engine, "_have_by_season",
                          side_effect=lambda *a, **k: (events.append("precheck") or ({}, None))):
            res = engine.run(cfg, log=lambda *a, **k: None, force=True)

        self.assertTrue(res.get("ok"), res)
        self.assertEqual(events[:2], ["clear", "precheck"])


class FollowLocalRefreshRegressionTests(unittest.TestCase):
    def test_notify_follow_local_refresh_uses_catalog_without_library_get(self):
        """Regression for 9f43695 (v2.1.31): follow local refresh uses catalog/rel hint, not library.get."""
        import jf_refresh

        catalog_work = {"id": "w2", "path": "动漫/2026年-春季番/作品 (2026)"}
        with patch.object(follow_ops.library, "get", side_effect=AssertionError("must not call library.get")), \
             patch.object(follow_ops.library, "catalog_entry", return_value=catalog_work), \
             patch.object(jf_libraries, "projected_user_rel", side_effect=lambda rel: rel), \
             patch.object(jf_refresh, "notify_path", return_value=True) as notify_path, \
             patch.object(jf_refresh, "flush_now") as flush_now:
            ok_removed = follow_ops.notify_follow_removed(
                "w2", rel="动漫/2026年-春季番/已移除 (2026)")
            ok_follow = follow_ops._notify_follow_work("w2")

        self.assertTrue(ok_removed)
        self.assertTrue(ok_follow)
        self.assertEqual(notify_path.call_count, 2)
        self.assertTrue(notify_path.call_args_list[0].args[0].endswith("已移除 (2026)"))
        self.assertTrue(notify_path.call_args_list[1].args[0].endswith("作品 (2026)"))
        self.assertEqual(flush_now.call_count, 2)


class PlaceholderRangeRegressionTests(unittest.TestCase):
    def test_serve_ignores_non_string_range_header(self):
        """Regression for ccaeae7 (v2.1.26): non-string/mocked Range header must not crash serve()."""
        key = "abcdef123456:1:1"
        cfg_state = {"playback_errors": {key: {"error": "stale", "at": 1}}}
        handler = Mock(command="GET")
        handler.headers = Mock()
        handler.headers.get.return_value = Mock()

        def apply_patch(values):
            cfg_state.update(values)
            return values

        work = {"id": "abcdef123456", "title": "Fixture", "seasons": []}
        with patch.object(placeholder.C, "load", side_effect=lambda: dict(cfg_state)), \
             patch.object(placeholder.C, "patch", side_effect=apply_patch), \
             patch.object(placeholder.library, "catalog_entry", return_value=work), \
             patch.object(placeholder, "_find_real_url", return_value="http://x/real"):
            placeholder.serve(handler, "/v/placeholder/abcdef123456/S01E01")

        handler.send_response.assert_called_once_with(302)
        handler.send_header.assert_any_call("Location", "http://x/real")
        self.assertNotIn(key, cfg_state.get("playback_errors") or {})


class JellyfinOrderViewsRegressionTests(unittest.TestCase):
    def test_order_views_sorts_categories_then_quarters_newest_first(self):
        """Regression for ee905fa: canonical category/quarter ordering with VirtualFolders fallback."""
        calls = []

        def fake_req(url, token, method="GET", body=None, timeout=None):
            calls.append((url, method, body))
            if url.endswith("/Library/VirtualFolders"):
                return 200, [
                    {"Name": "动漫", "ItemId": "id_anime"},
                    {"Name": "电视剧", "ItemId": "id_tv"},
                    {"Name": "电影", "ItemId": "id_movie"},
                    {"Name": "2025年-一月", "ItemId": "id_q1"},
                    {"Name": "2024年-十月", "ItemId": "id_q4old"},
                    {"Name": "2025年-十月", "ItemId": "id_q4new"},
                    {"Name": "自定义库", "ItemId": "id_custom"},
                ]
            if url.endswith("/Users"):
                return 200, [{"Id": "u1", "Name": "u"}]
            if url.endswith("/Users/u1/Views"):
                return 200, {"Items": [{"Name": "动漫", "Id": "id_anime"}]}
            if url.endswith("/Users/u1"):
                return 200, {"Configuration": {"OrderedViews": ["id_old"]}}
            if url.endswith("/Users/u1/Configuration") and method == "POST":
                return 204, {}
            raise AssertionError("unexpected request: " + url)

        with patch.object(jf_libraries.jelly, "_req", side_effect=fake_req):
            res = jf_libraries.order_views("http://jf", "key", [])

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["updated"], 1)
        posted = [b for u, m, b in calls if u.endswith("/Users/u1/Configuration") and m == "POST"]
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["OrderedViews"], [
            "id_anime", "id_tv", "id_movie",
            "id_q4new", "id_q1", "id_q4old",
            "id_custom", "id_old",
        ])


if __name__ == "__main__":
    unittest.main()
