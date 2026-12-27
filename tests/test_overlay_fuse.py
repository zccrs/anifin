import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "deploy")]
import overlay_supervisor as supervisor


class OverlayFuseTest(unittest.TestCase):
    def test_fuse_requested_auto_detect_and_env_override(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.dict(os.environ, {"ANIFIN_META_FUSE": "auto"}):
                self.assertFalse(supervisor._fuse_requested(root))
                (root / "manifest.json").write_text("{}", encoding="utf-8")
                self.assertTrue(supervisor._fuse_requested(root))
            for off in ("0", "false", "off"):
                with patch.dict(os.environ, {"ANIFIN_META_FUSE": off}):
                    self.assertFalse(supervisor._fuse_requested(root))
            with patch.dict(os.environ, {"ANIFIN_META_FUSE": "1"}):
                self.assertTrue(supervisor._fuse_requested(root))
        self.assertFalse(supervisor._fuse_usable())

    def test_state_path_for_official_root(self):
        self.assertEqual(supervisor._state_for_official("/data/meta-official/current"),
                         "/data/meta-official/state.json")
        self.assertEqual(supervisor._state_for_official("/var/lib/meta-official"),
                         "/var/lib/meta-official/state.json")
        self.assertEqual(supervisor._state_for_official(""), "")

    def test_manifest_for_sources_prefers_highest_layer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local, base = root / "local", root / "base"
            local.mkdir(); base.mkdir()
            (base / "manifest.json").write_text("base", encoding="utf-8")
            (local / "manifest.json").write_text("local", encoding="utf-8")
            self.assertEqual(
                supervisor._manifest_for_sources([("local", local), ("base", base)]),
                str(local / "manifest.json"))
            (local / "manifest.json").unlink()
            self.assertEqual(
                supervisor._manifest_for_sources([("local", local), ("base", base)]),
                str(base / "manifest.json"))

    def test_mount_overlay_uses_fuse_lowers_without_bind_mounts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lower, upper, work, view, local = (root / n for n in ("lower", "upper", "work", "view", "local"))
            lower.mkdir()
            mounts = []
            with patch.object(supervisor, "_mount_fuse_layer") as mount_fuse, \
                 patch.object(supervisor, "mount", side_effect=lambda *a, **kw: mounts.append((a, kw))), \
                 patch.object(supervisor, "unmount"), \
                 patch.object(supervisor, "_stop_fuse_layer"):
                points = supervisor.mount_overlay(str(lower), upper, work, view,
                                                  local=str(local), priority="local", fuse=True)
            self.assertEqual(mount_fuse.call_count, len(points))
            self.assertEqual(len(points), 2)  # local + base
            self.assertEqual(len(mounts), 1)  # only the overlay mount itself
            self.assertEqual(mounts[0][0][0], "overlay")
            self.assertEqual(mounts[0][0][2], "overlay")
            self.assertIn(f"lowerdir={':'.join(points)}", mounts[0][1]["options"])
            self.assertIn("upperdir=" + str(upper), mounts[0][1]["options"])

    def test_fuse_mount_failure_falls_back_to_raw_lowers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lower, upper, work, view, local = (root / n for n in ("lower", "upper", "work", "view", "local"))
            lower.mkdir()
            mounts = []
            with patch.object(supervisor, "_mount_fuse_layer", side_effect=[None, RuntimeError("no fuse")]), \
                 patch.object(supervisor, "mount", side_effect=lambda *a, **kw: mounts.append((a, kw))), \
                 patch.object(supervisor, "unmount"), \
                 patch.object(supervisor, "_stop_fuse_layer") as stop:
                points = supervisor.mount_overlay(str(lower), upper, work, view,
                                                  local=str(local), priority="local", fuse=True)
            self.assertEqual(len(points), 2)
            # Two bind+remount calls per layer plus one overlay mount.
            self.assertEqual(len(mounts), 5)
            self.assertEqual([m[0][0] for m in mounts[:4]], [str(local), None, str(lower), None])
            self.assertGreaterEqual(stop.call_count, 1)


if __name__ == "__main__":
    unittest.main()
