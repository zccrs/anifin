import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import lazy_drive as drive
import engine


class DriveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for var, path in [("ROOT", "users"), ("PRIVATE", "private")]:
            ctx = patch.object(drive, var, self.root / path)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.home = drive.ROOT / "alice"
        (self.home / "下载").mkdir(parents=True)
        (self.home / "电影").mkdir()
        self.headers = {"X-HC-User-ID":"alice", "X-HC-User-Role":"ADMIN", "X-HC-USER-TICKET":"test"}
        self.body = {"path":"/电影", "mode":"local"}

    def test_no_identity_or_downloader(self):
        with self.assertRaises(ValueError):
            drive.configure({}, self.body)
        with patch.object(drive, "rpc", return_value={"tools": []}), self.assertRaises(ValueError):
            drive.configure(self.headers, self.body)
        self.assertFalse(drive.PRIVATE.exists())

    def test_boundaries(self):
        (self.home / "outside").symlink_to(self.root)
        for path in ("../bob", "/outside", "/电影/../../bob"):
            with self.assertRaises(ValueError):
                drive.resolve("alice", path)
        self.assertEqual(len(drive.children("alice", "/")), 2)

    def test_local_job(self):
        with patch.object(drive, "check"):
            target = drive.configure(self.headers, self.body)
        cfg = {"video_target":target, "meta_dir":str(self.root / "meta"), "public_base":"http://test"}
        task = {"id":"a"*32, "status":"completed", "files":["sample.mp4"], "progress":100}
        with patch.object(engine.library, "scan", return_value=[]), patch.object(drive, "call", return_value=task), patch("notify.push"):
            r = engine.add_video_download(cfg, {"title":"Demo","url":"https://example.org/sample.mp4"})
            self.assertTrue(r["ok"])
            (self.home / "下载/sample.mp4").write_bytes(b"test")
            (self.home / "电影/sample.mp4").write_bytes(b"keep")
            self.assertEqual(engine.run(cfg)["done"], 0)
            self.assertEqual((self.home / "电影/sample.mp4").read_bytes(), b"keep")
            (self.home / "电影/sample.mp4").unlink()
            self.assertEqual(engine.run(cfg)["done"], 1)
            self.assertEqual((self.home / "电影/sample.mp4").read_bytes(), b"test")
            self.assertIn("/v/local/", Path(cfg["history"][0]["strm"]).read_text())
            self.assertFalse(cfg["tasks"])
