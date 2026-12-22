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

    def test_live_links_and_user_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rel = "动漫/2024年-冬季番/作品"
            src, upper, view = (root / name / rel for name in ("meta", "upper", "view"))
            src.mkdir(parents=True)
            (src / "tvshow.nfo").write_text("v1")
            with patch.object(meta_layout, "META_ROOT", str(root / "meta")), \
                 patch.object(jf, "USER_LIBRARY_ROOT", str(root / "view")), \
                 patch.object(jf, "USER_LIBRARY_UPPER", str(root / "upper")):
                jf._prepare_user_library([rel, "../bad"])
                link = view / "tvshow.nfo"
                self.assertTrue(link.is_symlink())
                (src / "tvshow.nfo").write_text("v2")
                self.assertEqual(link.read_text(), "v2")
                upper.mkdir(parents=True)
                (upper / "tvshow.nfo").write_text("user")
                (upper / "episode.strm").write_text("url")
                jf.sync_user_work(rel)
                (src / "tvshow.nfo").write_text("v3")
                self.assertEqual(link.read_text(), "user")
                self.assertTrue((view / "episode.strm").is_symlink())
                (src / "poster.jpg").write_text("image")
                jf.sync_user_work(rel)
                self.assertTrue((view / "poster.jpg").is_symlink())
                jf._prepare_user_library([])
                self.assertFalse(link.is_symlink())
                self.assertEqual((upper / "tvshow.nfo").read_text(), "user")
