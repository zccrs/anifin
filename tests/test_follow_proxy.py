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

    def test_playback_start_item_detection(self):
        iid = "c" * 32
        self.assertEqual(
            jfproxy._playback_start_item(f"/jellyfin/Items/{iid}/PlaybackInfo", "POST"),
            iid,
        )
        self.assertEqual(
            jfproxy._playback_start_item(f"/jellyfin/Videos/{iid}/PlaybackInfo", "GET"),
            iid,
        )
        self.assertEqual(
            jfproxy._playback_start_item(f"/jellyfin/Videos/{iid}/stream", "GET"), "")
        body = ('{"ItemId":"%s"}' % iid).encode()
        self.assertEqual(
            jfproxy._playback_start_item("/jellyfin/Sessions/Playing", "POST", body),
            iid,
        )
        self.assertEqual(
            jfproxy._playback_start_item(
                "/jellyfin/Sessions/Playing/Progress", "POST", body), "")
        self.assertEqual(
            jfproxy._playback_start_item(
                "/jellyfin/Sessions/Playing/Stopped", "POST", body), "")
        self.assertEqual(
            jfproxy._playback_start_item(
                "/jellyfin/Sessions/Playing", "POST", b'{"ItemId":"bad"}'), "")

    def test_proxy_routes(self):
        uid, iid = "a" * 32, "b" * 32
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/Users/{uid}/FavoriteItems/{iid}", "POST"), (iid, uid, "POST"))
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}?userId={uid}", "POST"), (iid, uid, "POST"))
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}", "POST"), (iid, "", "POST"))
        self.assertEqual(jfproxy._favorite_event(f"/jellyfin/UserFavoriteItems/{iid}", "DELETE"), (iid, "", "DELETE"))
        self.assertIsNone(jfproxy._favorite_event(f"/jellyfin/Items/{iid}", "POST"))

    def test_follow_references_meta_without_copying(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            meta, user = base / "meta", base / "user"
            rel = "动漫/2024/作品"
            source = meta / rel
            source.mkdir(parents=True)
            (source / "tvshow.nfo").write_text("<tvshow/>")
            (source / "cover.jpg").write_bytes(b"poster")
            (source / "video.strm").write_text("url")
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel, "title": "作品"}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id")
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            self.assertTrue(result.get("symlinked"))
            dest = user / rel
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.resolve(), source.resolve())
            self.assertEqual((dest / "cover.jpg").read_bytes(), b"poster")
            self.assertFalse((dest / "tvshow.nfo").is_symlink())

    def test_existing_overlay_reference_is_reused(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            meta, user = base / "meta", base / "user"
            rel = "动漫/2024/作品"
            (meta / rel).mkdir(parents=True)
            (user / rel).mkdir(parents=True)
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel, "title": "作品"}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id")
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            self.assertTrue(result.get("referenced"))

    def test_follow_reference_does_not_copy_broken_links(self):
        with tempfile.TemporaryDirectory() as d:
            meta, user = Path(d) / "meta", Path(d) / "user"
            rel = "动漫/季度/作品"
            (meta / rel).mkdir(parents=True)
            (meta / rel / "broken").symlink_to(Path(d) / "missing")
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel}), \
                 patch.object(F.library, "invalidate"):
                result = F.ensure_meta_reference(str(user), "id")
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            self.assertTrue((user / rel).is_symlink())
            self.assertEqual([p.name for p in (user / rel).iterdir()], ["broken"])

    def test_conflict_not_notified_because_no_copy(self):
        with tempfile.TemporaryDirectory() as d:
            meta, user = Path(d) / "meta", Path(d) / "user"
            rel = "电影/2024/作品"
            (meta / rel).mkdir(parents=True)
            (user / rel).mkdir(parents=True)
            with patch.object(F.ML, "META_ROOT", str(meta)), \
                 patch.object(F.library, "get", return_value={"path": rel, "title": "作品"}), \
                 patch.object(F.library, "invalidate"), \
                 patch.object(F.notify, "push") as notify:
                result = F.ensure_meta_reference(str(user), "id", follow_existing=[])
            self.assertTrue(result["ok"])
            self.assertFalse(result["copied"])
            notify.assert_not_called()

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
             patch.object(F, "_cleanup_duplicate_favorites", return_value=[]) as cleanup, \
             patch.object(F.time, "sleep"), patch.object(F.jelly, "favorite", return_value=True) as favorite:
            result = F.jf_sync_after_follow("/data/user_meta", "动漫/x", "title", user_id="uid", original_id="old")
        self.assertTrue(result["ok"])
        self.assertEqual([c.args[-1] for c in favorite.call_args_list], ["new", "old"])
        self.assertEqual([c.kwargs["on"] for c in favorite.call_args_list], [True, False])
        self.assertEqual(cleanup.call_args.args[5], "new")

    def test_cleanup_duplicate_favorites_removes_quarter_and_meta_copies(self):
        items = [
            {"Id": "keep", "Name": "作品", "Path": "/media/anif/user-library/动漫/作品 (2026)"},
            {"Id": "qdup", "Name": "作品",
             "Path": "/media/anif/quarter-library/动漫/2026年-秋季番/作品 (2026)"},
            {"Id": "mdup", "Name": "作品",
             "Path": "/media/anif/meta-view/动漫/2026年-秋季番/作品 (2026)"},
            {"Id": "other", "Name": "别的",
             "Path": "/media/anif/quarter-library/动漫/2026年-冬季番/别的 (2026)"},
        ]
        with patch.object(F.jelly, "_req", return_value=(200, {"Items": items})), \
             patch.object(F.jelly, "favorite", return_value=True) as fav:
            removed = F._cleanup_duplicate_favorites(
                "url", "key", "kt", "动漫/2026年-秋季番/作品 (2026)", "作品", keep_id="keep")
        self.assertEqual([r["item"] for r in removed], ["qdup", "mdup"])
        self.assertEqual([c.args[3] for c in fav.call_args_list], ["qdup", "mdup"])
        self.assertTrue(all(c.kwargs["on"] is False for c in fav.call_args_list))

    def test_jellyfin_event_registers_only_meta(self):
        cfg = {"jellyfin": {"url": "url", "api_key": "key", "user_id": "uid"}, "meta_dir": "/unused", "follow": []}
        item = {"Path": "/media/anif/meta-view/动漫/季度/作品", "Type": "Series"}
        with patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "scan", return_value=[{"id": "id", "path": "动漫/季度/作品", "title": "作品"}]), \
             patch.object(F.os.path, "isdir", return_value=False), \
             patch.object(F, "_work_has_placeholder", return_value=True), \
             patch.object(F, "_favorite_works", return_value={}), \
             patch.object(F, "ensure_meta_reference", return_value={"ok": True}) as start, \
             patch.object(F.threading, "Thread") as thread, \
             patch.object(F.C, "patch") as save:
            self.assertTrue(F.follow_from_jellyfin("item", "uid")["ok"])
            start.assert_called_once_with("/unused", "id", title="作品", follow_existing=[])
            self.assertTrue(any(call.args[0].get("jf_follow_pending", [{}])[0].get("user") == "uid" for call in save.call_args_list))
            thread.return_value.start.assert_called_once()

    def test_jellyfin_favorite_without_placeholder_still_follows(self):
        cfg = {"jellyfin": {"url": "url", "api_key": "key", "user_id": "uid"}, "meta_dir": "/unused", "follow": []}
        item = {"Path": "/media/anif/meta-view/动漫/季度/作品", "Type": "Series"}
        with patch.object(F.C, "load", return_value=cfg), \
             patch.object(F.jelly, "_req", return_value=(200, item)), \
             patch.object(F.library, "scan", return_value=[{"id": "id", "path": "动漫/季度/作品", "title": "作品"}]), \
             patch.object(F, "_favorite_works", return_value={}), \
             patch.object(F, "ensure_meta_reference", return_value={"ok": True, "copied": True}), \
             patch.object(F.threading, "Thread") as thread, \
             patch.object(F.C, "patch") as save, patch("os.path.isdir", return_value=False):
            result = F.follow_from_jellyfin("item", "uid")
        self.assertTrue(result.get("ok"))
        self.assertTrue(save.call_count >= 1)
        thread.return_value.start.assert_called_once()

    def test_jf_rel_path_supports_meta_view_and_legacy(self):
        self.assertEqual(F._jf_rel_path("/media/anif/meta-view/动漫/季度/作品"), "动漫/季度/作品")
        self.assertEqual(F._jf_rel_path("/media/anif/meta/动漫/季度/作品"), "动漫/季度/作品")
        self.assertEqual(F._jf_rel_path("/media/anif/user_meta/动漫/季度/作品"), "动漫/季度/作品")


if __name__ == "__main__":
    unittest.main()
