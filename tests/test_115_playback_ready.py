import sys
import tempfile
import io
import gzip
import re
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import video_store as V
import proxy
import engine
import placeholder


class PlaybackReadyTest(unittest.TestCase):
    def test_finished_episode_replaces_placeholder_and_redirects(self):
        with tempfile.TemporaryDirectory() as root:
            work = {"id": "abcdef123456", "title": "Test", "library": "动漫",
                    "path": "动漫/Test", "seasons": [{"season": 2, "episodes": [{"ep": 3}]}]}
            folder = Path(root) / work["path"] / "Season 02"
            folder.mkdir(parents=True)
            strm = folder / "Test - S02E03.strm"
            strm.write_text("http://example.test/v/placeholder/abcdef123456/S02E03")
            cfg = {"meta_dir": root, "user_meta_host": "http://example.test", "follow": []}
            with patch.object(engine.VL, "ensure_work_dir"), \
                 patch.object(engine.library, "invalidate"), \
                 patch("played_guard.clear_local_path"), \
                 patch.object(placeholder.C, "load", return_value=cfg), \
                 patch.object(placeholder.library, "catalog_entry", return_value=work):
                written = engine._write_strm(cfg, work, "Test", "mount~video", "episode.mkv",
                                             "115", 2, 3)
                self.assertEqual(Path(written), strm)
                self.assertEqual(placeholder._find_real_url(cfg, work, 2, 3),
                                 "http://example.test/v/115/mount~video/episode.mkv")
                handler = Mock(command="GET")
                placeholder.serve(handler, "/v/placeholder/abcdef123456/S02E03")
                handler.send_response.assert_called_once_with(302)
                handler.send_header.assert_any_call("Location", strm.read_text())

    def test_proxy_stream_trace_covers_resolve_and_first_chunk(self):
        response = Mock(status=206, headers={})
        response.read1.side_effect = [b"video", b""]
        handler = Mock(command="GET", headers={}, wfile=io.BytesIO())
        output = io.StringIO()
        with patch.object(proxy.C, "load",
                          return_value={"storage": {"115": {"cookies": "test-cookie"}}}), \
             patch.object(proxy, "open_stream", return_value=(response, "ua")), \
             redirect_stdout(output):
            proxy.handle_request(handler, "115/f1/a.mkv")
        lines = [line for line in output.getvalue().splitlines()
                 if line.startswith("[playback-timing]")]
        stages = set(re.findall(r"stage=([a-z_]+)", "\n".join(lines)))
        self.assertTrue({"config_load", "open_stream", "stream_first_chunk",
                         "proxy_total"}.issubset(stages), stages)

    def test_proxy_hls_playlist_content_type_is_utf8_mpegurl(self):
        response = Mock(status=200, headers={"Content-Type": "text/plain"})
        response.read.return_value = b"#EXTM3U\n"
        handler = Mock(command="GET", headers={}, wfile=io.BytesIO())
        with patch.object(proxy.C, "load",
                          return_value={"storage": {"115": {"cookies": "test"}}}), \
             patch.object(proxy, "open_stream", return_value=(response, "ua")):
            proxy.handle_request(handler, "115/f1/master.m3u8")
        handler.send_header.assert_any_call(
            "Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")

    def test_proxy_hls_playlist_gzip_negotiation(self):
        body = b"#EXTM3U\n#EXT-X-VERSION:3\n"
        response = Mock(status=200, headers={"Content-Type": "text/plain"})
        response.read.return_value = body
        handler = Mock(command="GET", headers={"Accept-Encoding": "gzip"},
                       wfile=io.BytesIO())
        with patch.object(proxy.C, "load",
                          return_value={"storage": {"115": {"cookies": "test"}}}), \
             patch.object(proxy, "open_stream", return_value=(response, "ua")):
            proxy.handle_request(handler, "115/f1/master.m3u8")
        handler.send_header.assert_any_call("Content-Encoding", "gzip")
        handler.send_header.assert_any_call("Vary", "Accept-Encoding")
        self.assertEqual(gzip.decompress(handler.wfile.getvalue()), body)

    def test_proxy_hls_head_matches_gzipped_get_headers(self):
        body = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-ENDLIST\n"
        responses = []
        for command in ("GET", "HEAD"):
            response = Mock(status=200, headers={"Content-Type": "text/plain"})
            response.read.return_value = body
            handler = Mock(command=command,
                           headers={"Accept-Encoding": "gzip"}, wfile=io.BytesIO())
            with patch.object(proxy.C, "load",
                              return_value={"storage": {"115": {"cookies": "test"}}}), \
                 patch.object(proxy, "open_stream", return_value=(response, "ua")):
                proxy.handle_request(handler, "115/f1/master.m3u8")
            headers = {args[0]: args[1] for args, _kwargs
                       in handler.send_header.call_args_list}
            self.assertEqual(headers["Content-Encoding"], "gzip")
            self.assertEqual(headers["Vary"], "Accept-Encoding")
            responses.append((headers, handler.wfile.getvalue()))
        self.assertEqual(responses[0][0]["Content-Length"],
                         responses[1][0]["Content-Length"])
        self.assertEqual(gzip.decompress(responses[0][1]), body)
        self.assertEqual(responses[1][1], b"")

    def test_video_named_folder_is_not_a_file(self):
        rows = [{"cid": "10", "pc": "folder", "fc": 0, "n": "Episode.mkv"},
                {"cid": "10", "fid": "20", "pc": "video", "fc": 1,
                 "n": "Episode.mkv", "s": 500}]
        with patch.object(V, "_search115", return_value=rows):
            files = V._list_115_files(Mock(), "10")
        self.assertEqual([x["fid"] for x in files], ["20"])

    def test_legacy_completion_never_selects_another_episode(self):
        files = [{"fid": "1", "n": "Test - S01E01.mkv", "s": 900},
                 {"fid": "2", "pc": "right", "n": "Test - S01E02.mkv", "s": 100}]
        with patch.object(V.v115, "list_dir", return_value=files):
            result = engine.locate_downloaded("cookie", {"file_id": "10"}, {"season": 1, "ep": 2})
            self.assertEqual(result["fid"], "2")
            self.assertEqual(result["pc"], "right")
            self.assertIsNone(engine.locate_downloaded(
                "cookie", {"file_id": "10"}, {"season": 2, "ep": 2}))

    def test_reused_task_with_directory_lists_children(self):
        client = Mock()
        client.clouddownload_task_list.return_value = {
            "tasks": [{"wp_path_id": "0", "file_id": "10", "status": 2}]}
        client.fs_file.return_value = {"data": {"fc": 0, "cid": "10", "pc": "folder"}}
        task = {"cloud_destination": {"mount_id": "m", "task_cid": "0"}}
        with patch.object(V, "cookies", return_value="cookie"), \
             patch.object(V.v115, "client", return_value=client), \
             patch.object(V, "_list_115_files", return_value=[{"fid": "20"}]) as ls:
            self.assertEqual(V._completed_115({}, task), [{"fid": "20"}])
        ls.assert_called_once_with(client, "10")

    def test_completed_115_reused_existing_passes_requested_variant(self):
        """Regression for 1ecc518 (v2.1.47): reused 115 lookup must pass requested variant."""
        client = Mock()
        client.clouddownload_task_list.return_value = {
            "tasks": [{"wp_path_id": "10", "file_id": "", "status": 2}]}
        task = {
            "reused_existing": True,
            "work": "w1",
            "rel": "动漫/2026年-春季番/Test (2026)",
            "library": "动漫",
            "season": 1,
            "ep": 2,
            "source_title": "[GroupB] Test - 02 [1080p 10bit].mkv",
            "cloud_destination": {"mount_id": "m", "task_cid": "10", "root_cid": "0"},
        }
        fake_hit = {"fid": "99", "pc": "pc99", "name": "Test - S01E02 - GroupB 1080p 10bit.mkv", "size": 1234}
        with patch.object(V, "cookies", return_value="cookie"), \
             patch.object(V.v115, "client", return_value=client), \
             patch.object(V, "_list_115_files", return_value=[]), \
             patch("video_manager.VideoManager.find_existing_video", return_value=fake_hit) as find_ex:
            files = V._completed_115({}, task)
        self.assertEqual(files, [{"fid": "99", "pc": "pc99", "n": fake_hit["name"], "s": 1234}])
        find_ex.assert_called_once()
        args = find_ex.call_args.args
        self.assertEqual(args[2], 1)
        self.assertEqual(args[3], 2)
        self.assertEqual(args[4], "[GroupB] Test - 02 [1080p 10bit].mkv")

    def test_ready_requires_actual_bytes_and_retries(self):
        task = {}
        bad = Mock()
        bad.read.return_value = b""
        good = Mock()
        good.read.return_value = b"x"
        with patch.object(V.time, "time", side_effect=[100, 110, 116]), \
             patch.object(proxy, "open_stream", side_effect=[(bad, ""), (good, "")]):
            self.assertFalse(V.ensure_115_ready(task, "cookie", ["video"]))
            self.assertEqual(task["progress"], 99)
            self.assertFalse(V.ensure_115_ready(task, "cookie", ["video"]))
            self.assertTrue(V.ensure_115_ready(task, "cookie", ["video"]))
        self.assertEqual(task["progress"], 100)
        bad.close.assert_called_once()
        good.close.assert_called_once()

    def test_unplayable_file_times_out(self):
        task = {"_115_ready_since": 100}
        with patch.object(V.time, "time", return_value=1901), \
             patch.object(proxy, "open_stream", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(V.CloudTaskFailed):
                V.ensure_115_ready(task, "cookie", ["video"])

    def test_quark_requires_a_readable_stream(self):
        task = {}
        response = Mock()
        response.read.return_value = b"x"
        with patch.object(proxy, "open_stream_quark", return_value=(response, "")) as stream:
            self.assertTrue(V.ensure_quark_ready(task, {}, "mount", ["video"]))
        stream.assert_called_once_with({}, "mount~video", "bytes=0-0", timeout=10)
        response.close.assert_called_once()
        self.assertEqual(task["progress"], 100)

    def test_recover_only_unambiguous_matching_directory(self):
        rows = [{"cid": "10", "pc": "folder", "fc": 0, "n": "Episode.mkv"}]
        cfg = {"history": [{"cloud_destination": {"mount_id": "m", "task_cid": "10"}}]}
        with patch.object(V, "cookies", return_value="cookie"), \
             patch.object(V.v115, "client"), patch.object(V, "_search115", return_value=rows), \
             patch.object(V, "_list_115_files", return_value=[{"fid": "20", "pc": "video"}]) as ls:
            self.assertEqual(V.recover_115_directory(cfg, "m", "folder"), "video")
            self.assertEqual(V.recover_115_directory(cfg, "m", "other"), "")
            ls.return_value = [{"fid": "20"}, {"fid": "21"}]
            self.assertEqual(V.recover_115_directory(cfg, "m", "folder"), "")

    def test_old_directory_stream_recovers_and_reuses_mapping(self):
        response = Mock(status=206, headers={})
        response.read1.side_effect = [b"video", b"", b"video", b""]
        handler = Mock(command="GET", headers={}, wfile=io.BytesIO())
        with patch.object(proxy.C, "load", return_value={}), \
             patch.object(V, "cookies", return_value="test-cookie"), \
             patch.object(V, "recover_115_directory", return_value="video") as recover, \
             patch.object(proxy, "open_stream", side_effect=[
                 RuntimeError("115 文件上传不完整"), (response, ""), (response, "")]) as stream:
            proxy.handle_request(handler, "115/test-mount~folder/a.mkv")
            proxy.handle_request(handler, "115/test-mount~folder/a.mkv")
        recover.assert_called_once()
        self.assertEqual([call.args[1] for call in stream.call_args_list],
                         ["folder", "video", "video"])


if __name__ == "__main__":
    unittest.main()
