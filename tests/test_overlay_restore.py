import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "deploy")]
import meta_layout as layout
import overlay_supervisor as supervisor


class RestoreTests(unittest.TestCase):
    def test_rejects_invalid_and_non_whiteout(self):
        with self.assertRaises(ValueError):
            supervisor.restore_quarter_whiteout("/tmp", "../other")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "动漫" / "2024年-冬季番"
            p.mkdir(parents=True)
            with self.assertRaises(ValueError):
                supervisor.restore_quarter_whiteout(td, p.name)
            self.assertTrue(p.is_dir())

    def test_removes_only_whiteout(self):
        info = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(0, 0))
        with patch.object(Path, "lstat", return_value=info), patch.object(Path, "unlink") as unlink:
            supervisor.restore_quarter_whiteout("/tmp/upper", "2024年-冬季番")
            unlink.assert_called_once()

    def test_request_waits_for_supervisor(self):
        with tempfile.TemporaryDirectory() as td:
            info = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(0, 0))
            def respond():
                for _ in range(100):
                    req = list(Path(td).glob("restore-*.request"))
                    if req:
                        req[0].with_suffix(".result").write_text('{"ok":true}')
                        req[0].unlink()
                        return
                    time.sleep(.01)
            t = threading.Thread(target=respond)
            t.start()
            with patch.object(layout, "USER_LAYER_ROOT", td), patch.object(layout, "RELOAD_FILE", td+"/reload"), \
                 patch.object(layout.os, "lstat", return_value=info):
                self.assertTrue(layout.restore_quarter_whiteout("2024年-冬季番", timeout=3))
            t.join()
