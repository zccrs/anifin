import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import jf_libraries as jf
import library
import meta_layout


class UserLibraryLinksTests(unittest.TestCase):
    def test_resolve_work_without_full_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = "动漫/2024年-冬季番/作品"
            work = Path(tmp) / rel
            work.mkdir(parents=True)
            (work / "tvshow.nfo").write_text("<tvshow/>")
            with patch.object(meta_layout, "META_ROOT", tmp), \
                 patch.object(library, "_catalog_index", return_value=({}, {})), \
                 patch.object(library, "_scan_work", return_value={"id": "x", "path": rel}):
                self.assertEqual(library.work_at_path(rel)["id"], "x")
                self.assertIsNone(library.work_at_path("../secret"))

    def test_user_library_is_published_as_fuse_path_map_not_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "动漫/2024年-冬季番/作品"
            view = root / "view"
            manifest = root / "user-mounts.json"
            with patch.object(jf, "USER_LIBRARY_ROOT", str(view)), \
                 patch.object(jf, "USER_LIB_MANIFEST", str(manifest)):
                jf._prepare_user_library([rel, "../bad"])
                self.assertEqual(json.loads(manifest.read_text()), [rel])
                self.assertTrue(view.is_dir())
                self.assertEqual(list(view.iterdir()), [])
                self.assertTrue(jf.sync_user_work(rel))
                self.assertFalse(any(p.is_symlink() for p in view.rglob("*")))

    def test_invalid_path_is_rejected_for_projection(self):
        self.assertFalse(jf.sync_user_work("../outside"))
