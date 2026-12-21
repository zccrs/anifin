import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import follow_ops as F
import jfproxy


class FollowTests(unittest.TestCase):
    def test_proxy_uses_detected_base(self):
        with patch.object(jfproxy, "_base_path", ""):
            path = "/jellyfin/Users/Me?x=1"
            jfproxy.set_upstream_base("http://jf/")
            self.assertEqual(jfproxy.fwd_path(path), "/Users/Me?x=1")
            jfproxy.set_upstream_base("http://jf/jellyfin/")
            self.assertEqual(jfproxy.fwd_path(path), path)

    def test_proxy_routes(self):
        uid, iid = "a" * 32, "b" * 32
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/Users/{uid}/FavoriteItems/{iid}", "POST"), (iid, uid, "POST"))
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}?userId={uid}", "POST"), (iid, uid, "POST"))
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}", "POST"), (iid, "", "POST"))
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}", "DELETE"), (iid, "", "DELETE"))
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/Items/{iid}", "POST"))

    def test_copy_dereferences_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            meta, user = base / "meta", base / "user"
            rel = "动漫/2024/作品"
            source = meta / rel
            source.mkdir(parents=True)
            (base / "shared").mkdir()
            (base / "shared" / "poster.jpg").write_bytes(b"poster")
            (source / "art").symlink_to(base / "shared", target_is_directory=True)
            (source / "cover.jpg").symlink_to(base / "shared" / "poster.jpg")
            (source / "video.strm").write_text("url")
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel}), \
                 patch.object(F.library, "invalidate"):
                result = F.copy_meta_to_user(str(user), "id")
            self.assertTrue(result["copied"])
            dest = user / rel
            self.assertFalse((dest / "art").is_symlink())
            self.assertFalse((dest / "cover.jpg").is_symlink())
            self.assertEqual((dest / "art" / "poster.jpg").read_bytes(), b"poster")
            self.assertFalse((dest / "video.strm").exists())
            self.assertTrue((source / "cover.jpg").is_symlink())

    def test_failed_copy_leaves_no_partial_work(self):
        with tempfile.TemporaryDirectory() as d:
            meta, user = Path(d) / "meta", Path(d) / "user"
            rel = "动漫/季度/作品"
            (meta / rel).mkdir(parents=True)
            (meta / rel / "broken").symlink_to(Path(d) / "missing")
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel}):
                result = F.copy_meta_to_user(str(user), "id")
            self.assertFalse(result["ok"])
            self.assertFalse((user / rel).exists())
            self.assertEqual(list((user / rel).parent.iterdir()), [])

    def test_conflict_notifies_without_overwriting(self):
        with tempfile.TemporaryDirectory() as d:
            meta, user = Path(d) / "meta", Path(d) / "user"
            rel = "电影/2024/作品"
            (meta / rel).mkdir(parents=True)
            (user / rel).mkdir(parents=True)
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel}), \
                 patch.object(F.notify, "push") as notify:
                result = F.copy_meta_to_user(str(user), "id", follow_existing=[])
            self.assertFalse(result["ok"])
            notify.assert_called_once()

    def test_path_matching_avoids_name_collisions(self):
        items = [{"Id": "wrong", "Path": "/other/作品", "Type": "Series"},
                 {"Id": "meta", "Path": "/media/anif/meta/动漫/季度/作品", "Type": "Series"},
                 {"Id": "user", "Path": "/media/anif/user_meta/动漫/季度/作品", "Type": "Series"}]
        with patch.object(F.jelly, "find_items", return_value=items):
            u, m = F._find_jf_pair("url", "key", "作品", "/data/user_meta/动漫/季度/作品",
                                  "/data/meta/动漫/季度/作品", "uid")
        self.assertEqual((u["Id"], m["Id"]), ("user", "meta"))
        self.assertFalse(F._path_match("/x/work/Season 1", "/x/work", "Series"))

    def test_transfer_only_after_user_item_exists(self):
        user = {"Id": "new"}
        with patch.object(F.C, "load", return_value={"jellyfin": {"url": "url", "api_key": "key"}}), \
             patch.object(F.jelly, "book_library"), \
             patch.object(F.jelly, "refresh_all"), \
             patch.object(F, "_find_jf_pair", side_effect=[(None, {"Id": "old"}), (user, {"Id": "old"})]), \
             patch.object(F.time, "sleep"), patch.object(F.jelly, "favorite", return_value=True) as favorite:
            result = F.jf_sync_after_follow("/data/user_meta", "动漫/x", "title", user_id="uid", original_id="old")
        self.assertTrue(result["ok"])
        self.assertEqual([c.args[-1] for c in favorite.call_args_list], ["new", "old"])
        self.assertEqual([c.kwargs["on"] for c in favorite.call_args_list], [True, False])

    def test_jellyfin_event_registers_only_meta(self):
        cfg = {"jellyfin": {"url": "url", "api_key": "key"}, "meta_dir": "/unused", "follow": []}
        item = {"Path": "/media/anif/meta-view/动漫/季度/作品", "Type": "Series"}
        with patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "scan", return_value=[{"id": "id", "path": "动漫/季度/作品", "title": "作品"}]), \
             patch.object(F.os.path, "isdir", return_value=False), \
             patch.object(F, "_work_has_placeholder", return_value=True), \
             patch.object(F, "copy_meta_to_user", return_value={"ok": True}) as start, \
             patch.object(F.threading, "Thread") as thread, \
             patch.object(F.C, "patch") as save:
            self.assertTrue(F.follow_from_jellyfin("item", "uid")["ok"])
            start.assert_called_once_with("/unused", "id", title="作品", follow_existing=cfg["follow"])
            save.assert_called_once()
            self.assertEqual(save.call_args.args[0]["jf_follow_pending"][0]["user"], "uid")
            thread.return_value.start.assert_called_once()

    def test_jellyfin_favorite_without_placeholder_still_follows(self):
        cfg = {"jellyfin": {"url": "url", "api_key": "key"}, "meta_dir": "/unused", "follow": []}
        item = {"Path": "/media/anif/meta-view/动漫/季度/作品", "Type": "Series"}
        with patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "scan", return_value=[{"id": "id", "path": "动漫/季度/作品", "title": "作品"}]), \
             patch.object(F, "copy_meta_to_user", return_value={"ok": True, "copied": True}), \
             patch.object(F.threading, "Thread") as thread, \
             patch.object(F.C, "patch") as save, patch("os.path.isdir", return_value=False):
            result = F.follow_from_jellyfin("item", "uid")
        self.assertTrue(result.get("ok"))
        save.assert_called_once()
        thread.return_value.start.assert_called_once()

    def test_jf_rel_path_supports_meta_view_and_legacy(self):
        self.assertEqual(F._jf_rel_path("/media/anif/meta-view/动漫/季度/作品"), "动漫/季度/作品")
        self.assertEqual(F._jf_rel_path("/media/anif/meta/动漫/季度/作品"), "动漫/季度/作品")
        self.assertEqual(F._jf_rel_path("/media/anif/user_meta/动漫/季度/作品"), "动漫/季度/作品")


if __name__ == "__main__":
    unittest.main()
