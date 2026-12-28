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
    def test_old_local_and_user_library_files_import_once_without_clobbering_upper(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local, old_user, upper, storage = (root / n for n in ("local", "old-user", "upper", "storage"))
            for p in (local, old_user, upper, storage):
                p.mkdir()
            rel = Path("动漫/2024年-冬季番/作品/tvshow.nfo")
            (local / rel).parent.mkdir(parents=True)
            (local / rel).write_text("legacy local")
            (old_user / rel).parent.mkdir(parents=True)
            (old_user / rel).write_text("legacy user")
            current = upper / rel
            current.parent.mkdir(parents=True)
            current.write_text("current upper")
            with patch.dict(os.environ, {
                "ANIFIN_META_LOCAL_ROOT": str(local),
                "ANIFIN_USER_LIBRARY_UPPER_ROOT": str(old_user),
            }):
                supervisor.import_legacy_writable_data(upper, storage)
                self.assertEqual(current.read_text(), "current upper")
                extra = Path("动漫/2024年-冬季番/作品/legacy.txt")
                (local / extra).write_text("legacy")
                supervisor.import_legacy_writable_data(upper, storage)
                self.assertFalse((upper / extra).exists())
            self.assertTrue((storage / ".legacy-metadata-imported").is_file())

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

    def test_manifest_for_sources_prefers_official_before_base(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            official, base = root / "official", root / "base"
            official.mkdir(); base.mkdir()
            (base / "manifest.json").write_text("base", encoding="utf-8")
            (official / "manifest.json").write_text("official", encoding="utf-8")
            self.assertEqual(
                supervisor._manifest_for_sources([("official", official), ("base", base)]),
                str(official / "manifest.json"))
            (official / "manifest.json").unlink()
            self.assertEqual(
                supervisor._manifest_for_sources([("official", official), ("base", base)]),
                str(base / "manifest.json"))

    def test_mount_overlay_fuses_merged_view_without_kernel_overlay(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lower, upper, work, view, local = (root / n for n in ("lower", "upper", "work", "view", "local"))
            lower.mkdir()
            mounts = []
            with patch.object(supervisor, "_mount_fuse_layer") as mount_fuse, \
                 patch.object(supervisor, "mount", side_effect=lambda *a, **kw: mounts.append((a, kw))), \
                 patch.object(supervisor, "unmount"):
                points = supervisor.mount_overlay(str(lower), upper, work, view,
                                                  local=str(local), priority="local", fuse=True)
            self.assertEqual(points, [str(view)])
            self.assertEqual(mount_fuse.call_count, 1)
            self.assertEqual(mounts, [])
            self.assertEqual(mount_fuse.call_args.args[0], str(lower))
            self.assertEqual(mount_fuse.call_args.args[5], [str(lower)])
            self.assertEqual(mount_fuse.call_args.args[6], str(upper))

    def test_fuse_mount_failure_falls_back_to_raw_lowers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lower, upper, work, view, local = (root / n for n in ("lower", "upper", "work", "view", "local"))
            lower.mkdir()
            mounts = []
            with patch.object(supervisor, "_mount_fuse_layer", side_effect=RuntimeError("no fuse")), \
                 patch.object(supervisor, "mount", side_effect=lambda *a, **kw: mounts.append((a, kw))), \
                 patch.object(supervisor, "unmount"):
                with self.assertRaisesRegex(RuntimeError, "no fuse"):
                    supervisor.mount_overlay(str(lower), upper, work, view,
                                             local=str(local), priority="local", fuse=True)


if __name__ == "__main__":
    unittest.main()
