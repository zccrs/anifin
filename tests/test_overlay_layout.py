import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "deploy"))
import meta_layout as ml
import overlay_supervisor as supervisor
import seasons


class OverlayLayoutTest(unittest.TestCase):
    def test_unmounted_view_is_never_seeded(self):
        with tempfile.TemporaryDirectory() as tmp:
            lower, view = Path(tmp) / "lower", Path(tmp) / "view"
            lower.mkdir()
            (lower / "catalog.json.gz").touch()
            with patch.dict(os.environ, {"ANIFIN_OVERLAY_REQUIRED": "1"}), \
                 patch.object(ml, "BUILTIN_ROOT", str(lower)), \
                 patch.object(ml, "META_ROOT", str(view)):
                result = ml.ensure_layout({"meta_dir": tmp + "/user"})
            self.assertIn("meta_error", result)
            self.assertFalse(view.exists())
            self.assertEqual(list(lower.iterdir()), [lower / "catalog.json.gz"])

    def test_managed_path_rejects_overlaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(ml, "META_ROOT", tmp + "/view"), \
                 patch.object(ml, "BUILTIN_ROOT", tmp + "/lower"):
                self.assertTrue(ml.is_managed_path(tmp + "/view/动漫"))
                self.assertTrue(ml.is_managed_path(tmp + "/lower"))
                self.assertTrue(ml.is_managed_path(tmp))
                self.assertFalse(ml.is_managed_path(tmp + "/user"))

    def test_mount_failure_unbinds_lower(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp) / n for n in ("lower", "upper", "work", "view")]
            paths[0].mkdir()
            with patch.object(supervisor, "_layer_sources",
                              return_value=[("base", str(paths[0]))]), \
                 patch.object(supervisor, "mount", side_effect=[None, None, OSError("failed")]), \
                 patch.object(supervisor, "unmount") as unmount:
                with self.assertRaises(OSError):
                    supervisor.mount_overlay(*paths, local=str(Path(tmp) / "local"))
            self.assertEqual(unmount.call_count, 1)
            self.assertIn("lower-layers", str(unmount.call_args.args[0]))

    def test_quarter_add_keeps_existing_and_adds_new(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = Path(tmp) / "动漫/2024年-冬季番"
            (q / "Existing (2024)").mkdir(parents=True)
            (q / "Existing (2024)/tvshow.nfo").write_text("user data")
            items = [{"name": "Existing"}, {"name": "New"}]
            with patch.object(seasons, "META_ROOT", tmp), \
                 patch.object(ml, "USER_LAYER_ROOT", tmp), \
                 patch.object(ml, "LOCAL_ROOT", tmp), \
                 patch.object(seasons.bgm, "season_subjects", return_value=items), \
                 patch.object(seasons, "_grab", return_value=True):
                result = seasons.add_quarter("", 2024, "冬季番", log=lambda _: None)
            self.assertEqual(result["created"], 1)
            self.assertEqual((q / "Existing (2024)/tvshow.nfo").read_text(), "user data")
            self.assertTrue((q / "New (2024)/tvshow.nfo").is_file())


if __name__ == "__main__":
    unittest.main()
