import os
import sys
import tempfile
import unittest
import errno
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "deploy")]
import overlay_supervisor as supervisor


class OverlayFuseTest(unittest.TestCase):
    def test_broken_fuse_recovery_stops_remounts_and_restarts_jellyfin(self):
        calls = []
        logs = []
        class FuseProc:
            def __init__(self):
                self.alive = True
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                calls.append("terminate-fuse")
                self.alive = False
                self.returncode = 0

            def wait(self, timeout=None):
                calls.append("wait-fuse")
                return self.returncode

            def kill(self):
                calls.append("kill-fuse")
                self.alive = False
                self.returncode = -9

        fuse_proc = FuseProc()
        with patch.dict(supervisor._FUSE_PROCS, {"/fixture/quarter-library": fuse_proc}, clear=True):
            recovered = supervisor._recover_fuse_mounts(
                ["/fixture/quarter-library: probe failed ([Errno 107] ENOTCONN)"],
                lambda: calls.append("stop-jellyfin"),
                lambda: calls.append("reload-mounts:" + str(fuse_proc.poll())),
                lambda reason: calls.append("start-jellyfin:" + reason),
                logs.append)
            self.assertTrue(recovered)
            self.assertEqual(calls, ["stop-jellyfin", "terminate-fuse", "wait-fuse",
                                     "reload-mounts:0", "start-jellyfin:FUSE mount recovery"])
            self.assertEqual(supervisor._FUSE_PROCS, {})

        calls.clear()
        self.assertIn("ENOTCONN", logs[0])
        self.assertEqual(logs[-1], "[supervisor] FUSE recovery completed")

        calls.clear()
        def fail_reload():
            raise RuntimeError("mount failed")

        with self.assertRaisesRegex(RuntimeError, "mount failed"):
            supervisor._recover_fuse_mounts(
                ["/data/quarter-library: daemon exited (1)"],
                lambda: calls.append("stop-jellyfin"),
                fail_reload,
                lambda reason: calls.append("start-jellyfin"), logs.append)
        self.assertEqual(calls, ["stop-jellyfin"])
        self.assertIn("mount failed", logs[-1])

    def test_exited_jellyfin_is_restarted_with_exit_reason(self):
        calls = []
        logs = []
        restarted = supervisor._restart_jellyfin_after_exit(
            1, lambda reason: calls.append("start:" + reason), lambda: False,
            sleep_fn=lambda seconds: calls.append(f"wait:{seconds}"), log=logs.append)
        self.assertTrue(restarted)
        self.assertEqual(calls, ["wait:2", "start:previous process exited (1)"])
        self.assertIn("Jellyfin exited (1)", logs[0])

        calls.clear()
        restarted = supervisor._restart_jellyfin_after_exit(
            1, lambda reason: calls.append("start"), lambda: True,
            sleep_fn=lambda _seconds: calls.append("wait"), log=logs.append)
        self.assertFalse(restarted)
        self.assertEqual(calls, [])

    def test_fuse_health_check_detects_dead_daemon_and_broken_mount(self):
        with tempfile.TemporaryDirectory() as td:
            mountpoint = Path(td) / "quarter-library"
            mountpoint.mkdir()

            class RunningProc:
                def poll(self):
                    return None

            class ExitedProc:
                def poll(self):
                    return 1

            with patch.dict(supervisor._FUSE_PROCS, {str(mountpoint): RunningProc()}, clear=True), \
                 patch.object(supervisor.os, "scandir",
                              side_effect=OSError(errno.ENOTCONN, "Transport endpoint is not connected")):
                failures = supervisor._fuse_mount_failures()
            self.assertEqual(len(failures), 1)
            self.assertIn("quarter-library", failures[0])
            self.assertIn("Transport endpoint is not connected", failures[0])

            with patch.dict(supervisor._FUSE_PROCS, {str(mountpoint): ExitedProc()}, clear=True):
                failures = supervisor._fuse_mount_failures()
            self.assertEqual(failures, [f"{mountpoint}: daemon exited (1)"])

            for code in (errno.EPERM, errno.ENOENT, errno.EBUSY):
                with patch.dict(supervisor._FUSE_PROCS, {str(mountpoint): RunningProc()}, clear=True), \
                     patch.object(supervisor.os, "scandir", side_effect=OSError(code, "transient")):
                    self.assertEqual(supervisor._fuse_mount_failures(), [])

            for code in (errno.ENOTCONN, errno.EIO, errno.ESTALE):
                with patch.dict(supervisor._FUSE_PROCS, {str(mountpoint): RunningProc()}, clear=True), \
                     patch.object(supervisor.os, "scandir", side_effect=OSError(code, "fuse")):
                    self.assertEqual(len(supervisor._fuse_mount_failures()), 1)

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
                (root / "catalog.json.gz").write_bytes(b"x")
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
        self.assertEqual(supervisor._state_for_official("/data/meta-git/worktree"),
                         "/data/meta-git/state.json")
        self.assertEqual(supervisor._state_for_official("/var/lib/meta-official"),
                         "/var/lib/meta-official/state.json")
        self.assertEqual(supervisor._state_for_official(""), "")

    def test_mount_fuse_layer_uses_state_without_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"; state = root / "state.json"; src.mkdir()
            recorded = {}

            class FakeProc:
                def poll(self):
                    return None

            def fake_popen(cmd, env=None):
                recorded["cmd"] = cmd
                return FakeProc()

            with patch.object(supervisor.subprocess, "Popen", side_effect=fake_popen), \
                 patch.object(supervisor.os.path, "ismount", return_value=True):
                supervisor._mount_fuse_layer(str(src), str(root / "mnt"),
                                             cache_dir=str(root / "cache"),
                                             state_path=str(state))
            cmd = recorded["cmd"]
            self.assertIn("--state", cmd)
            self.assertIn(str(state), cmd)
            self.assertNotIn("--manifest", cmd)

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
            self.assertEqual(mount_fuse.call_args.args[4], [str(lower)])
            self.assertTrue(mount_fuse.call_args.kwargs["read_only"])
            self.assertEqual(mount_fuse.call_args.args[5], str(upper))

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
