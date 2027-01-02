import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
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
        with patch.object(engine.library, "scan", return_value=[]), patch.object(drive, "check"), patch.object(drive, "call", return_value=task), patch("notify.push"):
            r = engine.add_video_download(cfg, {"title":"Demo","url":"https://example.org/sample.mp4"})
            self.assertTrue(r["ok"])
            (self.home / "下载/sample.mp4").write_bytes(b"test")
            dest = self.home / "电影/电影/Demo/Demo.mp4"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"keep")
            self.assertEqual(engine.run(cfg)["done"], 0)
            self.assertEqual(dest.read_bytes(), b"keep")
            dest.unlink()
            self.assertEqual(engine.run(cfg)["done"], 1)
            self.assertEqual(dest.read_bytes(), b"test")
            self.assertEqual(Path(cfg["history"][0]["name"]).name, "sample.mp4")
            self.assertIn("/v/local/", Path(cfg["history"][0]["strm"]).read_text())
            self.assertFalse(cfg["tasks"])
            self.assertFalse((self.home / "下载/sample.mp4").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "coarse filesystem clock is Linux-specific")
    def test_fresh_source_in_submit_tick_is_removed(self):
        tick = time.clock_gettime_ns(5)
        while time.time_ns() <= tick:
            tick = time.clock_gettime_ns(5)
        target = {"uid": "alice", "source": "/下载", "path": "/电影"}
        # A file created right after submit is stamped with the coarse tick
        # floor, which can be earlier than a fine-grained wall clock reading.
        with patch("time.clock_gettime_ns", return_value=tick), \
                patch.object(drive, "call", return_value={"id": "a" * 32}):
            local = drive.submit(target, "https://example.org/sample.mp4")
        self.assertFalse(local.get("preexisting_sources"))
        stat = SimpleNamespace(st_ctime_ns=tick, st_ino=2, st_dev=1, st_size=4)

        class _File:
            name = "sample.mp4"

            def __init__(self, ctime_ns):
                self.deleted = False
                self._stat = SimpleNamespace(st_ctime_ns=ctime_ns, st_ino=2,
                                             st_dev=1, st_size=4)

            def lstat(self):
                return self._stat

            def stat(self):
                return self._stat

            def is_symlink(self):
                return False

            def is_file(self):
                return True

            def samefile(self, other):
                return False

            def unlink(self):
                self.deleted = True

        src = _File(tick)
        dst = _File(tick)
        task = {"submitted_ns": local["submitted_ns"],
                "preexisting_sources": local.get("preexisting_sources") or {},
                "_transfers": [(src, dst, stat)]}
        drive.finish_transfer(task)
        self.assertTrue(src.deleted)
        self.assertNotIn("warning", task)

    @unittest.skipUnless(sys.platform.startswith("linux"), "coarse filesystem clock is Linux-specific")
    def test_preexisting_source_in_submit_tick_is_kept(self):
        src = self.home / "下载/sample.mp4"
        src.write_bytes(b"test")
        before = src.stat()
        dest = self.home / "电影/电影/Demo/Demo.mp4"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"test")
        target = {"uid": "alice", "source": "/下载", "path": "/电影"}
        # Pre-existing file in the submit tick shares its coarse timestamp.
        with patch("time.clock_gettime_ns", return_value=before.st_ctime_ns), \
                patch.object(drive, "call", return_value={"id": "a" * 32}):
            local = drive.submit(target, "https://example.org/sample.mp4")
        self.assertEqual(local["preexisting_sources"].get("sample.mp4"),
                         [before.st_dev, before.st_ino, before.st_ctime_ns, before.st_size])
        task = {"submitted_ns": local["submitted_ns"],
                "preexisting_sources": local["preexisting_sources"],
                "_transfers": [(src, dest, before)]}
        drive.finish_transfer(task)
        self.assertTrue(src.exists())
        self.assertIn("warning", task)
        self.assertNotIn("preexisting_sources", task)

    @unittest.skipUnless(sys.platform.startswith("linux"), "coarse filesystem clock is Linux-specific")
    def test_overwritten_preexisting_source_is_removed(self):
        src = self.home / "下载/sample.mp4"
        src.write_bytes(b"test")
        dest = self.home / "电影/电影/Demo/Demo.mp4"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"new download")
        target = {"uid": "alice", "source": "/下载", "path": "/电影"}
        with patch("time.clock_gettime_ns", return_value=src.stat().st_ctime_ns), \
                patch.object(drive, "call", return_value={"id": "a" * 32}):
            local = drive.submit(target, "https://example.org/sample.mp4")
        src.write_bytes(b"new download")
        before = src.stat()
        task = {"submitted_ns": local["submitted_ns"],
                "preexisting_sources": local["preexisting_sources"],
                "_transfers": [(src, dest, before)]}
        drive.finish_transfer(task)
        self.assertFalse(src.exists())
        self.assertNotIn("warning", task)

    def test_same_directory_and_unowned_source(self):
        for dest in ["/下载", "/电影"]:
            src = self.home / "下载/task.mp4"
            src.write_bytes(b"test")
            task = dict(destination=dict(uid="alice", source="/下载", path=dest), downloader_id="id",
                        layout={"title": "Demo", "library": "电影"},
                        submitted_ns=src.stat().st_ctime_ns + 100000)
            with patch.object(drive, "call", return_value=dict(id="id",status="completed",files=["task.mp4"])):
                drive.completed(task)
                drive.finish_transfer(task)
                self.assertTrue(src.exists())

    def test_downloader_progress_and_failure_are_authoritative(self):
        task = {"destination": {"uid": "alice"}, "downloader_id": "id"}
        with patch.object(drive, "call", return_value={
                "id": "id", "status": "downloading", "progress": 42}):
            self.assertEqual(drive.completed(task), [])
        self.assertEqual(task["progress"], 42)
        self.assertIn("下载中", task["progress_text"])
        with patch.object(drive, "call", return_value={
                "id": "id", "status": "failed", "error": "network"}):
            self.assertEqual(drive.completed(task), [])
        self.assertEqual(task["status"], "error")
        self.assertEqual(task["error"], "network")

    def test_stall_resets_and_tries_in_order(self):
        import acceleration as a
        from unittest.mock import Mock
        import io
        cfg = {"mounts":[dict(id=k, name=k, type="115", cookies=k) for k in ["one","two"]]}
        cfg["acceleration"] = a.options(cfg, {"enabled":True,"minutes":1,"order":["one","two"]})
        t = {"destination":{"uid":"alice","path":"/电影"},"downloader_id":"a"*32}
        r = {"downloaded_bytes":0, "status":"downloading","source":"https://example.org/movie.mp4"}
        c = Mock()
        c.fs_mkdir.return_value = {"state":True,"cid":"123"}
        c.clouddownload_task_add_url.return_value = {"state":True}
        c.clouddownload_task_list.return_value = {"tasks":[{"wp_path_id":"123","status":2}]}
        with patch.object(a.v115,"client",side_effect=[ValueError(),c,c]) as client, \
             patch.object(a.v115,"list_dir",return_value=[{"fid":3,"pc":"pick","n":"video.mp4","s":4}]), \
             patch.object(a.proxy,"open_stream",return_value=(io.BytesIO(b"abcd"),"ua")), \
             patch.object(drive,"call") as control:
            a.attempt(cfg,t,r,0)
            a.attempt(cfg,t,dict(r,status="paused"),65)
            a.attempt(cfg,t,r,75)
            r["downloaded_bytes"] = 10
            a.attempt(cfg,t,r,100)
            a.attempt(cfg,t,r,159)
            client.assert_not_called()
            a.attempt(cfg,t,r,160)
            self.assertEqual([x.args[0] for x in client.call_args_list],["one","two"])
            self.assertEqual(c.clouddownload_task_add_url.call_args.args[0]["wp_path_id"],"123")
            videos = a.attempt(cfg,t,r,175)
            self.assertEqual(videos[0][0],"video.mp4")
            self.assertEqual(control.call_args.kwargs["action"],"pause")
            self.assertEqual(next((self.home/"电影").iterdir()).read_bytes(),b"abcd")


class StorageSettingsTest(unittest.TestCase):
    def test_single_segment_mount_names(self):
        import mounts
        self.assertEqual(drive.MOUNT["name"], "懒猫网盘")
        for name in ("/网盘", "电影/动漫", "网盘/", "懒猫网盘", ".", ".."):
            self.assertTrue(mounts.name_error(name))
            self.assertFalse(mounts.add({}, {"type":"115", "name":name, "cookies":"test"})["ok"])
        self.assertFalse(mounts.name_error("电影"))

    def test_filter_defaults_and_saved_preferences(self):
        import config
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "CFG_PATH", tmp + "/settings.json"):
            flags = config.load()["filter"]
            self.assertTrue(flags["filter_kids"] and flags["filter_r18"])
            config.patch({"filter":{"filter_kids":False}})
            self.assertFalse(config.load()["filter"]["filter_kids"])
            self.assertTrue(config.load()["filter"]["filter_r18"])

    def test_mount_login_and_alias(self):
        import acceleration, mounts
        cfg = {"mounts":[dict(id="one", name="电影", type="115")],
               "storage":{"115":{"cookies":"UID=1_A1; CID=old"}}}
        self.assertEqual(list(acceleration.accounts(cfg)), ["one"])
        updated = mounts.login_patch(cfg, "UID=1_A2; CID=new")
        self.assertEqual(updated["mounts"][0]["cookies"], "UID=1_A2; CID=new")
        other = mounts.login_patch(updated, "UID=2_A1")
        self.assertEqual(other["mounts"][0]["cookies"], "UID=1_A2; CID=new")
        self.assertEqual(set(acceleration.accounts(other)), {"default", "one"})

    def test_115_link_headers_and_range(self):
        import proxy
        with patch.object(proxy.v115, "client") as client, patch.object(proxy.urllib.request, "urlopen") as send:
            client.return_value.download_url.return_value = {
                "url": "https://example.org/movie", "headers": {"Cookie":"scoped=test","User-Agent":"signed"}}
            send.return_value.status = 206
            proxy.open_stream("session", "pc", "bytes=1-2")
            request = send.call_args.args[0]
            self.assertEqual(request.get_header("Cookie"), "scoped=test")
            self.assertEqual(request.get_header("User-agent"), "signed")
            self.assertEqual(request.get_header("Range"), "bytes=1-2")
            self.assertNotIn("Cookie", request.headers)

    def test_virtual_video_store(self):
        import video_store as store
        cfg = {"mounts":[{"id":"m1","name":"115网盘","type":"115","root":"42"},
                         {"id":"m2","name":"夸克","type":"quark"}]}
        self.assertEqual([x["path"] for x in store.tree(cfg, {}, "/")],
                         ["/懒猫网盘","/115网盘","/夸克"])
        with patch.object(store.mounts, "list_children", return_value=[{"name":"电影","id":"123"}]):
            dest = store.target(cfg, {"X-HC-User-Role":"ADMIN"}, "/115网盘/电影")
            self.assertEqual(dest["cid"], "123")
        dest = store.target(cfg, {"X-HC-User-Role":"ADMIN"}, "/夸克")
        self.assertEqual((dest["type"], dest["mount_id"], dest["cid"]), ("quark", "m2", "0"))
        with self.assertRaises(ValueError):
            store.target(cfg, {"X-HC-User-Role":"ADMIN"}, "/115网盘/../电影")

    def test_quark_page_size_and_pagination(self):
        import vquark, mounts
        with patch.object(vquark, "_req", return_value={"data":{"files":[]}}) as req:
            vquark._tv_list_dir_raw("token", "device", page_size=200)
            self.assertEqual(req.call_args.kwargs["params"]["page_size"], "100")
            vquark._tv_list_dir_raw("token", "device", page_size=0)
            self.assertEqual(req.call_args.kwargs["params"]["page_size"], "1")
        first = [{"filename":str(i),"fid":str(i),"isdir":1} for i in range(100)]
        with patch.object(mounts.C, "load", return_value={}), patch.object(mounts.vquark, "list_dir", side_effect=[
            {"files":first,"total":101},{"files":[{"filename":"末页","fid":"101","isdir":1}],"total":101}
        ]):
            self.assertEqual(len(mounts.list_children({"type":"quark","access_token":"test"})), 101)
