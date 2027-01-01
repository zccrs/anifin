#!/usr/bin/env python3
"""Run the local Anifin -> fake downloader MCP -> .strm playback path.

This is an offline probe. The MCP endpoint and media source bind only to
127.0.0.1; the supplied video is served from disk and no production service or
external network is contacted.
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import io
import json
import shutil
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from functools import partial
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
DEFAULT_VIDEO = REPO / "tests" / "fixtures" / "handshake.webm"
sys.path.insert(0, str(REPO / "app"))

import download_manager
import engine
import events
import lazy_drive
import video_events

LOCAL_TICKET = "local-probe-ticket-only"
TASK_ID = "9f" * 16
WORK = {
    "title": "懒猫下载器本地验证",
    "library": "动漫",
    "year": "2027",
    "path": "动漫/2027年-冬季番/懒猫下载器本地验证 (2027)",
    "seasons": [{"season": 1, "episodes": [{"ep": 1}]}],
}
WORK["id"] = hashlib.sha1(WORK["path"].encode("utf-8")).hexdigest()[:12]


class QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        return


class LocalDownloader:
    """Small JSON-RPC HTTP server implementing only the downloader MCP tools."""

    def __init__(self, source_dir: Path, ticket: str):
        self.source_dir = source_dir
        self.ticket = ticket
        self.requests: list[dict] = []
        self.authorized_requests = 0
        self.poll_count = 0
        self.video_name = ""
        self.video_size = 0
        state = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def _send(self, status, body):
                payload = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                if self.path != "/api/mcp":
                    return self._send(404, {"error": "unexpected path"})
                authorized = self.headers.get("X-HC-USER-TICKET") == state.ticket
                if authorized:
                    state.authorized_requests += 1
                request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                method = request.get("method")
                params = request.get("params") or {}
                tool = params.get("name") if method == "tools/call" else ""
                state.requests.append({"method": method, "tool": tool, "authorized": authorized})
                if not authorized:
                    return self._send(401, {"error": "local probe ticket rejected"})

                if method == "tools/list":
                    result = {"tools": [{"name": name} for name in (
                        "create_download_task", "get_download_task", "list_download_tasks")]}
                elif method != "tools/call":
                    result = {"isError": True, "content": [{"text": "unknown method"}]}
                elif tool == "list_download_tasks":
                    result = {"structuredContent": {"tasks": []}}
                elif tool == "create_download_task":
                    try:
                        video_url = str((params.get("arguments") or {}).get("url") or "")
                        parsed = urllib.parse.urlsplit(video_url)
                        if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
                            raise ValueError("probe only accepts loopback media URLs")
                        name = Path(parsed.path).name
                        if not name.lower().endswith(lazy_drive.VIDEO):
                            raise ValueError("not a supported video file")
                        destination = state.source_dir / name
                        local_opener = urllib.request.build_opener(
                            urllib.request.ProxyHandler({}))
                        with local_opener.open(video_url, timeout=5) as response, \
                                destination.open("xb") as output:
                            shutil.copyfileobj(response, output, 64 * 1024)
                        state.video_name = name
                        state.video_size = destination.stat().st_size
                        result = {"structuredContent": {"id": TASK_ID}}
                    except Exception as exc:  # surface a protocol error to the caller
                        result = {"isError": True, "content": [{"text": str(exc)}]}
                elif tool == "get_download_task":
                    args = params.get("arguments") or {}
                    if args.get("id") != TASK_ID:
                        result = {"isError": True, "content": [{"text": "unknown task"}]}
                    else:
                        states = (("waiting", 0), ("downloading", 50), ("completed", 100))
                        status, progress = states[min(state.poll_count, len(states) - 1)]
                        state.poll_count += 1
                        result = {"structuredContent": {
                            "id": TASK_ID,
                            "status": status,
                            "progress": progress,
                            "downloaded_bytes": state.video_size * progress // 100,
                            "files": [state.video_name] if status == "completed" else [],
                        }}
                else:
                    result = {"isError": True, "content": [{"text": "unknown tool"}]}
                self._send(200, {"jsonrpc": "2.0", "id": request.get("id"), "result": result})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class StreamCapture:
    def __init__(self):
        self.headers = {}
        self.response_headers = {}
        self.status = 0
        self.command = "GET"
        self.wfile = io.BytesIO()

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.response_headers[name] = value

    def end_headers(self):
        pass

    def send_error(self, status):
        self.status = status


def run_probe(video_path: Path = DEFAULT_VIDEO) -> dict:
    video_path = Path(video_path).resolve()
    if not video_path.is_file() or video_path.suffix.lower() not in lazy_drive.VIDEO:
        raise ValueError("video must be a local file with a supported video extension")
    if video_path.stat().st_size <= 0 or video_path.stat().st_size > 5_000_000:
        raise ValueError("video must be between 1 byte and 5 MB")

    with tempfile.TemporaryDirectory(prefix="anifin-local-downloader-") as temporary:
        root = Path(temporary)
        uid = "local-probe-user"
        user_root = root / "users" / uid
        source_dir = user_root / "下载"
        target_root = user_root / "视频"
        meta_root = root / "meta"
        source_dir.mkdir(parents=True)
        target_root.mkdir(parents=True)
        meta_root.mkdir()
        metadata_work = meta_root / WORK["path"]
        metadata_work.mkdir(parents=True)
        (metadata_work / "tvshow.nfo").write_text(
            f"<tvshow><title>{WORK['title']}</title></tvshow>", encoding="utf-8")

        media_dir = root / "media"
        media_dir.mkdir()
        served_video = media_dir / video_path.name
        shutil.copyfile(video_path, served_video)
        media_server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), partial(QuietStaticHandler, directory=str(media_dir)))
        media_thread = threading.Thread(target=media_server.serve_forever, daemon=True)
        media_thread.start()
        downloader = LocalDownloader(source_dir, LOCAL_TICKET)
        unsubscribe = events.subscribe("file.landed", lambda event: landed.append(event))
        landed = []
        version_before = video_events.version()
        try:
            with (
                patch.object(lazy_drive, "ROOT", root / "users"),
                patch.object(lazy_drive, "PRIVATE", root / "private"),
                patch.object(lazy_drive, "HOST", "127.0.0.1"),
                patch.object(lazy_drive, "MCP_PORT", downloader.port),
                patch.object(engine, "_log", lambda *_args: None),
            ):
                headers = {
                    "X-HC-User-ID": uid,
                    "X-HC-User-Role": "ADMIN",
                    "X-HC-USER-TICKET": LOCAL_TICKET,
                }
                target = lazy_drive.configure(
                    headers, {"mode": "local", "source": "/下载", "path": "/视频"})
                media_url = (f"http://127.0.0.1:{media_server.server_address[1]}/"
                             f"{urllib.parse.quote(video_path.name)}")
                task = lazy_drive.submit(target, media_url)
                task.update({
                    "work": WORK["id"], "title": WORK["title"],
                    "rel": WORK["path"], "library": WORK["library"],
                    "season": 1, "ep": 1, "layout": WORK,
                    "source_url": media_url, "size": video_path.stat().st_size,
                })
                config = {
                    "meta_dir": str(meta_root),
                    "public_base": "http://local-probe.invalid",
                    "video_dir": str(target_root),
                    "follow": [], "tasks": [task], "history": [],
                    "video_target": target,
                }
                result = {"done": 0, "failed": 0}
                history = config["history"]
                local_tasks = [task]
                statuses = []
                progress = []
                notifications = []
                with (
                    patch.object(download_manager.C, "load", lambda: {"notifications": []}),
                    patch.object(download_manager.notify, "push",
                                 lambda *a, **kw: notifications.append((a, kw))),
                ):
                    while local_tasks and len(statuses) < 5:
                        local_tasks, cloud_requeued = download_manager.process_local_tasks(
                            config, local_tasks, str(meta_root), result,
                            lambda entry: download_manager.record_history(history, entry),
                            log=lambda *_args: None)
                        if cloud_requeued:
                            raise AssertionError("local task unexpectedly fell back to cloud")
                        statuses.append(task.get("status"))
                        progress.append(task.get("progress"))

                if local_tasks:
                    raise AssertionError("task did not leave the local queue")
                if result != {"done": 1, "failed": 0}:
                    raise AssertionError(f"unexpected completion counters: {result}")
                if len(history) != 1 or history[0].get("status") != "done":
                    raise AssertionError(f"completion was not recorded: {history}")
                if history[0].get("download_type") != "local" or not history[0].get("strm"):
                    raise AssertionError("history is missing local strm details")
                if len(notifications) != 1 or notifications[0][1].get("kind") != "download":
                    raise AssertionError("completion notification callback did not run")

                strm_path = Path(history[0]["strm"])
                strm_url = strm_path.read_text(encoding="utf-8").strip()
                parsed_strm = urllib.parse.urlsplit(strm_url)
                segments = parsed_strm.path.split("/")
                if len(segments) < 5 or segments[1:3] != ["v", "local"]:
                    raise AssertionError(f"not a local playback URL: {strm_url}")
                key = segments[3]
                capture = StreamCapture()
                lazy_drive.stream(capture, key)
                streamed = capture.wfile.getvalue()
                expected = video_path.read_bytes()
                if capture.status != 200 or streamed != expected:
                    raise AssertionError("local playback route did not return the downloaded video")
                destination_files = list(target_root.rglob("*." + video_path.suffix.lstrip(".")))
                source_file = source_dir / video_path.name
                if len(destination_files) != 1 or source_file.exists():
                    raise AssertionError("normalization or finish_transfer did not land/clean the file")
                if downloader.authorized_requests != len(downloader.requests):
                    raise AssertionError("one or more MCP calls missed the local test ticket")
                if [request["tool"] for request in downloader.requests if request["tool"]]:
                    tools_called = [request["tool"] for request in downloader.requests if request["tool"]]
                else:
                    tools_called = []
                if tools_called.count("list_download_tasks") != 1 or \
                        tools_called.count("create_download_task") != 1 or \
                        tools_called.count("get_download_task") != 3:
                    raise AssertionError(f"unexpected MCP calls: {tools_called}")
                if len(landed) != 1 or landed[0].get("provider") != "local":
                    raise AssertionError(f"file.landed callback missing: {landed}")
                if video_events.version() <= version_before:
                    raise AssertionError("playback-ready callback did not advance")

                return {
                    "mode": "local-mcp-simulation",
                    "external_network_used": False,
                    "video": {
                        "name": video_path.name,
                        "bytes": len(expected),
                        "sha1": hashlib.sha1(expected).hexdigest(),
                        "source_url": media_url,
                    },
                    "mcp": {
                        "host": "127.0.0.1",
                        "requests": downloader.requests,
                        "all_requests_authorized": True,
                    },
                    "task": {
                        "id": task["downloader_id"],
                        "status_sequence": statuses,
                        "progress_sequence": progress,
                        "done": result["done"],
                        "failed": result["failed"],
                    },
                    "file": {
                        "relative_path": str(destination_files[0].relative_to(user_root)),
                        "source_removed_by_finish_transfer": not source_file.exists(),
                        "sha1_matches": hashlib.sha1(destination_files[0].read_bytes()).hexdigest()
                        == hashlib.sha1(expected).hexdigest(),
                    },
                    "strm": {
                        "relative_path": str(strm_path.relative_to(meta_root)),
                        "playback_url_provider": "local",
                        "stream_status": capture.status,
                        "streamed_bytes": len(streamed),
                        "stream_matches_video": streamed == expected,
                    },
                    "callbacks": {
                        "history_status": history[0]["status"],
                        "history_download_type": history[0]["download_type"],
                        "notification_count": len(notifications),
                        "file_landed_count": len(landed),
                        "playback_ready_advanced": video_events.version() > version_before,
                    },
                }
        finally:
            unsubscribe()
            downloader.close()
            media_server.shutdown()
            media_server.server_close()
            media_thread.join(timeout=2)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--video", type=Path, default=DEFAULT_VIDEO,
                        help="local video file to serve to the fake downloader (default: public-domain fixture)")
    args = parser.parse_args(argv)
    print(json.dumps(run_probe(args.video), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
