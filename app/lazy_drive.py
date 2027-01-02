"""懒猫网盘与下载器。只通过平台委托入口访问当前用户的下载器。"""
import timing
import http.client
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path("/lzcapp/run/mnt/home")
PRIVATE = Path("/data/.anifin-downloader")
HOST = "app.cloud.lazycat.app.downloader.lzcx"
MCP_PORT = 80
MOUNT = {"id": "lazycat", "name": "懒猫网盘", "type": "local", "root": "/", "fixed": True}
VIDEO = (".mp4", ".mkv", ".avi", ".mov", ".ts", ".m2ts", ".flv", ".wmv", ".webm", ".m4v")


def resolve(uid, path, directory=True):
    if not uid or uid in (".", "..") or "/" in uid or "\\" in uid:
        raise ValueError("请通过懒猫登录后访问网盘")
    root = ROOT / uid
    if root.is_symlink() or not root.is_dir():
        raise ValueError("无法访问懒猫网盘，请检查文稿目录授权")
    p = root
    for part in str(path).strip("/").split("/"):
        if not part:
            continue
        if part in (".", "..") or "\\" in part or "\0" in part:
            raise ValueError("无效网盘路径")
        p = p / part
        if p.is_symlink():
            raise ValueError("不支持软链接目录")
    if directory and not p.is_dir():
        raise ValueError("网盘目录不存在或无法访问")
    return p


def children(uid, path):
    return [{"id": "/" + str(p.relative_to(ROOT / uid)), "name": p.name}
            for p in sorted(resolve(uid, path).iterdir())
            if not p.name.startswith(".") and not p.is_symlink() and p.is_dir()]


def save_private(name, obj):
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=PRIVATE, delete=False) as f:
        json.dump(obj, f)
    os.replace(f.name, PRIVATE / name)


def ticket(uid):
    try:
        return json.loads((PRIVATE / ("ticket-" + uid)).read_text())
    except FileNotFoundError:
        return ""


def rpc(auth, method, params):
    if not auth:
        raise ValueError("未获得懒猫下载器访问授权，请重新打开 Anifin 并检查应用间访问权限")
    conn = http.client.HTTPConnection(HOST, port=MCP_PORT,
                                      timeout=timing.seconds("network_seconds"))
    try:
        conn.request("POST", "/api/mcp", json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)),
                     {"X-HC-USER-TICKET": auth, "Content-Type": "application/json",
                      "Accept": "application/json, text/event-stream"})
        resp = conn.getresponse()
        if resp.status in (401, 403):
            raise ValueError("懒猫下载器授权失效，请重新打开 Anifin 并检查应用间访问权限")
        if resp.status != 200:
            raise ValueError("懒猫下载器不可用，请检查是否已安装并启动（HTTP %d）" % resp.status)
        data = json.loads(resp.read(2**21))
    except (OSError, http.client.HTTPException, json.JSONDecodeError):
        raise ValueError("无法连接懒猫下载器，请检查安装、运行状态和授权") from None
    finally:
        conn.close()
    result = data.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        raise ValueError("懒猫下载器拒绝请求，请检查任务或权限")
    return result


def call(auth, name, **args):
    r = rpc(auth, "tools/call", {"name": name, "arguments": args})
    data = r.get("structuredContent")
    if not isinstance(data, dict):
        raise ValueError("懒猫下载器返回格式不兼容")
    return data


def check(auth):
    names = {t["name"] for t in rpc(auth, "tools/list", {}).get("tools", [])}
    if not {"create_download_task", "get_download_task", "list_download_tasks"} <= names:
        raise ValueError("请升级懒猫下载器，当前版本缺少任务接口")
    call(auth, "list_download_tasks", limit=1)


def configure(headers, body):
    uid = headers.get("X-HC-User-ID", "")
    if headers.get("X-HC-User-Role") != "ADMIN" or not uid:
        raise ValueError("请使用懒猫管理员账号设置共享媒体库的视频目录")
    if body.get("mode") == "115":
        return {}
    if body.get("mode") != "local" or not isinstance(body.get("path"), str) or not body["path"].startswith("/"):
        raise ValueError("请选择本地视频目录")
    auth = headers.get("X-HC-USER-TICKET")
    check(auth)
    src = body.get("source") or "/下载"
    dst = body.get("path") or "/"
    if not isinstance(src, str) or not src.startswith("/"):
        raise ValueError("下载器保存目录必须以 / 开头")
    resolve(uid, src)
    target = resolve(uid, dst)
    with tempfile.NamedTemporaryFile(dir=target):
        pass
    save_private("ticket-" + uid, auth)
    return dict(uid=uid, source=src, path=dst)


_CLOCK_REALTIME_COARSE = 5  # Linux ABI; filesystem inode timestamps use this tick


def _fs_clock_ns():
    """Now on the clock that stamps downloaded files.

    File ctime/mtime are quantized to the kernel coarse tick (1-10 ms), so a
    file the downloader creates right after submit can carry a timestamp
    earlier than a fine-grained ``time.time_ns()`` submission time. Record the
    submission on the same coarse clock so finish_transfer never treats a fresh
    download as older than the task.
    """
    if sys.platform.startswith("linux"):
        try:
            return time.clock_gettime_ns(_CLOCK_REALTIME_COARSE)
        except (AttributeError, OSError):
            pass
    return time.time_ns()


def _source_snapshot(source, started):
    """Identify source files that share the submission coarse tick.

    Files created just before submit can carry the same tick timestamp as
    files created just after, so finish_transfer needs their pre-submit
    identities to avoid deleting an unchanged pre-existing file.
    """
    snapshot = {}
    try:
        entries = list(source.iterdir())
    except OSError:
        return snapshot
    for path in entries:
        if not path.name.lower().endswith(VIDEO):
            continue
        try:
            st = path.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or st.st_ctime_ns < started:
            continue
        snapshot[path.name] = [st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size]
    return snapshot


def submit(target, url):
    uid = target["uid"]
    resolve(uid, target["path"])
    source = resolve(uid, target["source"])
    started = _fs_clock_ns()
    preexisting = _source_snapshot(source, started)
    r = call(ticket(uid), "create_download_task", url=url)
    if not re.fullmatch("[0-9a-f]{32}", r.get("id", "")):
        raise ValueError("下载器未返回有效任务编号")
    return {"downloader_id": r["id"], "destination": dict(target), "submitted_ns": started,
            "preexisting_sources": preexisting}


def destination_file(target, name, task=None, variant=""):
    import videolayout as layout
    uid = target["uid"]
    if task and task.get("layout"):
        root = resolve(uid, target["path"])
        path = layout.target_path({"video_dir": str(root)}, task["layout"],
                                  task.get("season"), task.get("ep"), Path(name).suffix, variant)
        rel = str(Path(path).relative_to(root))
        name = rel
    return resolve(uid, target["path"] + "/" + name, False)


def completed(task, cfg=None):
    if task.get("retrieved"):
        return task["retrieved"]
    target = task["destination"]
    uid = target["uid"]
    tid = task["downloader_id"]
    result = call(ticket(uid), "get_download_task", id=tid)
    if result.get("id") != tid:
        raise ValueError("下载器任务编号不匹配")
    task.update(progress=result.get("progress", 0), status=result.get("status"))
    status = task.get("status")
    task["progress_text"] = {
        "waiting": "懒猫下载器等待下载",
        "downloading": "懒猫下载器下载中",
        "paused": "懒猫下载器已暂停",
        "completed": "懒猫下载器已完成，正在整理视频",
    }.get(status, "懒猫下载器：" + str(status or "查询中"))
    if status in ("failed", "error", "cancelled", "canceled"):
        task["status"] = "error"
        task["error"] = str(result.get("error") or result.get("error_message") or
                            "懒猫下载器任务已失败或取消")[:140]
        return []
    if task["status"] != "completed":
        import acceleration
        return acceleration.attempt(cfg or {}, task, result)
    videos = []
    transfers = []
    files = [n for n in result.get("files") or [] if isinstance(n, str) and n.lower().endswith(VIDEO)]
    task["_normalizing"] = True
    import videolayout as layout
    if not task.get("layout"):
        raise ValueError("缺少作品信息，无法规范化视频目录")
    plan = layout.episode_plan(task["layout"], task, files)
    originals = []
    for name, (season, episode) in zip(files, plan):
        if not isinstance(name, str) or not name.lower().endswith(VIDEO) or name.startswith("/"):
            continue
        src = resolve(uid, target["source"] + "/" + name, False)
        if not src.is_file() or not src.stat().st_size:
            raise ValueError("下载已完成，但未找到视频，请核对下载器保存目录")
        dst = destination_file(target, name, dict(task, season=season, ep=episode))
        if dst.exists() and not src.samefile(dst) and not (dst.is_file() and same_content(src, dst)):
            variant = layout.version_from_title(name)
            tried = 0
            while dst.exists() and not (dst.is_file() and same_content(src, dst)):
                tried += 1
                alt = variant if tried == 1 and variant else (
                    f"{variant} v{tried}" if variant else f"v{tried}")
                dst = destination_file(target, name, dict(task, season=season, ep=episode),
                                       variant=alt)
                if tried > 20:
                    raise ValueError("目标目录存在同名视频文件，未覆盖")
        if dst != src and not (dst.exists() and src.samefile(dst)):
            before = src.stat()
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                if not dst.is_file() or not same_content(src, dst):
                    raise ValueError("目标目录存在同名文件，未覆盖")
            else:
                with src.open("rb") as inp, dst.open("xb") as out:
                    try:
                        shutil.copyfileobj(inp, out, 1024 * 1024)
                        out.flush()
                        os.fsync(out.fileno())
                    except Exception:
                        dst.unlink(missing_ok=True)
                        raise
            if not same_content(src, dst):
                raise ValueError("视频校验失败，下载器原文件已保留")
            transfers.append((src, dst, before))
        key = secrets.token_hex(24)
        save_private(key, [uid, str(dst.relative_to(ROOT / uid))])
        videos.append((dst.name, key))
        originals.append(name)
    task["_original_names"] = originals
    if not videos:
        raise ValueError("任务中没有可识别的视频文件")
    task["_transfers"] = transfers
    task.pop("_normalizing", None)
    return videos


def finish_transfer(task):
    """Only remove files belonging to a completed task after every STRM is written."""
    preexisting = task.pop("preexisting_sources", None) or {}
    for src, dst, before in task.pop("_transfers", []):
        try:
            current = src.lstat()
            identity = [before.st_dev, before.st_ino, before.st_ctime_ns, before.st_size]
            if (not task.get("submitted_ns") or before.st_ctime_ns < task["submitted_ns"]
                    or preexisting.get(src.name) == identity
                    or before.st_ino != current.st_ino or before.st_dev != current.st_dev
                    or before.st_ctime_ns != current.st_ctime_ns or dst.is_symlink()
                    or not dst.is_file() or dst.stat().st_size != before.st_size
                    or src.samefile(dst)):
                task["warning"] = "无法确认源文件归属或内容发生变化，已保留下载器原件"
                continue
            src.unlink()
        except OSError:
            task["warning"] = "视频已入库，未能清理下载器原件"


def same_content(a, b):
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as x, b.open("rb") as y:
        while True:
            block = x.read(1024 * 1024)
            if block != y.read(1024 * 1024):
                return False
            if not block:
                return True


def stream(handler, key, trace=None):
    if trace is None:
        return _stream(handler, key, None)
    started = time.perf_counter()
    try:
        return _stream(handler, key, trace)
    finally:
        timing.emit(trace, "local_total", (time.perf_counter() - started) * 1000)


def _stream(handler, key, trace):
    if not re.fullmatch("[0-9a-f]{48}", key):
        return handler.send_error(404)
    open_started = time.perf_counter()
    try:
        uid, name = json.loads((PRIVATE / key).read_text())
        path = resolve(uid, name, False)
        if not path.is_file():
            return handler.send_error(404)
        f = path.open("rb")
    except (ValueError, OSError):
        return handler.send_error(404)
    finally:
        if trace:
            timing.emit(trace, "local_open",
                        (time.perf_counter() - open_started) * 1000)
    with f:
        size = os.fstat(f.fileno()).st_size
        start, end = 0, size - 1
        rng = handler.headers.get("Range")
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng)
            if m and m[1]:
                start = int(m[1])
                if m[2]:
                    end = min(end, int(m[2]))
            elif m and m[2]:
                start = max(0, size - int(m[2]))
            else:
                start = size
            if start > end:
                handler.send_response(416)
                handler.send_header("Content-Range", f"bytes */{size}")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
        handler.send_response(206 if rng else 200)
        if rng:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
        remaining = end - start + 1
        handler.send_header("Content-Length", str(remaining))
        handler.end_headers()
        if handler.command == "HEAD":
            return
        f.seek(start)
        first_started = time.perf_counter()
        first = True
        while remaining:
            chunk = f.read(min(remaining, 256 * 1024))
            if not chunk:
                break
            if first:
                if trace:
                    timing.emit(trace, "local_first_chunk",
                                (time.perf_counter() - first_started) * 1000)
                first = False
            handler.wfile.write(chunk)
            remaining -= len(chunk)
