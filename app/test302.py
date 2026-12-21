"""Temporary HTTP range test: first chunk is served, later ranges answer 302.

Used to observe how real players behave when a 302 appears after a video stream
has already started.  Only active for /v/test302/... URLs.
"""
import os
import re

FILES_ROOT = "/data/test302"
SOURCE = os.path.join(FILES_ROOT, "source.mp4")
TARGET = os.path.join(FILES_ROOT, "target.mp4")
FIRST_CHUNK = 1024 * 1024


def _range_header(headers):
    raw = str(headers.get("Range") or "").strip()
    m = re.match(r"^bytes=(\d*)-(\d*)$", raw, re.I)
    if not m:
        return None, None
    start = int(m.group(1)) if m.group(1) else None
    end = int(m.group(2)) if m.group(2) else None
    return start, end


def _serve_file(handler, fp, start, end, total):
    length = end - start + 1
    status = 206 if start or end < total - 1 else 200
    handler.send_response(status)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if status == 206:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{total}")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    if str(handler.command or "").upper() == "HEAD":
        return
    try:
        with open(fp, "rb") as fh:
            fh.seek(start)
            remain = length
            while remain > 0:
                chunk = fh.read(min(256 * 1024, remain))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remain -= len(chunk)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass


def serve(handler, path, query=None, redirect_url=None):
    fp = TARGET if path.endswith("/target.mp4") else SOURCE
    if not os.path.isfile(fp):
        handler.send_error(404, "test302 media missing")
        return
    total = os.path.getsize(fp)
    start, end = _range_header(handler.headers)
    method = str(handler.command or "GET").upper()
    if fp == SOURCE and start is not None and start > 0 and method == "GET":
        print(f"[test302] {method} {path} Range={handler.headers.get('Range')} -> 302 target",
              flush=True)
        location = redirect_url("/v/test302/target.mp4") if redirect_url else "/v/test302/target.mp4"
        handler.send_response(302)
        handler.send_header("Location", location)
        handler.send_header("Content-Length", "0")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        return
    if start is None:
        start = 0
    if end is None or end >= total:
        end = total - 1
    if fp == SOURCE:
        # Deliberately only hand out the first 1 MiB so the player must issue
        # another Range request; that next request answers 302.
        end = min(end, FIRST_CHUNK - 1)
    print(f"[test302] {method} {path} Range={handler.headers.get('Range')} -> "
          f"{start}-{end}/{total}", flush=True)
    _serve_file(handler, fp, start, end, total)
