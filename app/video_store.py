"""视频存储虚拟路径与网盘任务。"""
import lazy_drive as drive
import mounts
import quark_offline
import v115
import vquark
import os
import re
import videolayout as layout

ROOT = "/懒猫网盘"


def _target_error_one(cfg, dest, live=False):
    """Check the selected destination before creating metadata or submitting tasks."""
    if not isinstance(dest, dict) or not dest:
        return "请先在设置中选择视频存储目录"
    try:
        if dest.get("mount_id"):
            if not str(dest.get("cid") or "").isdigit():
                return "115 视频目录无效，请重新选择"
            if not cookies(cfg, dest["mount_id"]):
                return "115 网盘未登录，请重新登录"
        else:
            uid = dest.get("uid")
            if not uid or not dest.get("path") or not dest.get("source"):
                return "本地视频目录配置不完整，请重新选择"
            lazy = drive
            lazy.resolve(uid, dest["path"])
            lazy.resolve(uid, dest["source"])
            auth = lazy.ticket(uid)
            if not auth:
                return "懒猫下载器授权已失效，请重新保存视频存储目录"
            if live:
                lazy.check(auth)
    except (ValueError, OSError, KeyError, TypeError, RuntimeError) as exc:
        return "视频目录不可用，请重新选择：" + str(exc)[:100]
    return ""


def target_error(cfg, live=False):
    targets = [cfg.get("video_target"), cfg.get("video_fallback_target")]
    errors = []
    for target in targets:
        if not isinstance(target, dict) or not target:
            continue
        error = _target_error_one(cfg, target, live)
        if not error:
            return ""
        errors.append(error)
    return errors[0] if errors else "请先在设置中选择视频存储目录"

def mount_type(cfg, mid):
    m = mounts.find(cfg or {}, mid)
    return (m or {}).get("type") or ""


def quark_cookie(cfg, mid=None):
    """Return the web Cookie for a quark mount (or global account)."""
    cfg = cfg or {}
    storage = cfg.get("storage") or {}
    if not mid:
        return (storage.get("quark") or {}).get("cookies") or ""
    m = mounts.find(cfg, mid)
    if not m or m.get("type") != "quark":
        raise ValueError("夸克挂载不存在")
    global_account = storage.get("quark") or {}
    own = m.get("cookies")
    if own and own != "***已配置***":
        return own
    if mounts.quark_uses_global(m, global_account) and global_account.get("cookies"):
        return global_account.get("cookies") or ""
    filled = mounts._fill(m)
    return filled.get("cookies") or ""


def _video_names_match(names, movie, season, episode):
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in layout.VIDEO_EXTS or re.search(
                r"(?i)(?:^|[ ._-])(sample|trailer|preview)(?:$|[ ._-])", stem):
            continue
        if movie:
            return True
        match = re.search(r"(?i)S(\d+)E(\d+)", stem)
        if match and int(match[1]) == int(season or 1) and int(match[2]) == int(episode or 1):
            return True
    return False


def _has_video_one(cfg, target, work, season=None, episode=None):
    """Check one storage target for a matching video."""
    expected = layout.target_path({"video_dir": "/virtual"}, work, season, episode)
    relative = os.path.relpath(os.path.dirname(expected), "/virtual").split(os.sep)
    movie = layout._category(work) == "电影"
    if target.get("mount_id"):
        typ = target.get("type") or mount_type(cfg, target["mount_id"])
        cid = target["cid"]
        if typ == "quark":
            cookie = quark_cookie(cfg, target["mount_id"])
            if not cookie:
                raise ValueError("夸克挂载未登录网页 Cookie")
            for part in relative:
                children = quark_offline.list_dir(cookie, str(cid)).get("files") or []
                child = next((x for x in children if x.get("name") == part and x.get("is_dir")), None)
                if not child:
                    return False
                cid = str(child.get("fid") or "")
                if not cid:
                    raise ValueError("夸克目录信息无效")
            names = [x.get("name", "") for x in
                     (quark_offline.list_dir(cookie, str(cid)).get("files") or [])
                     if not x.get("is_dir")]
            return _video_names_match(names, movie, season, episode)
        cookie = cookies(cfg, target["mount_id"])
        for part in relative:
            children = v115.list_dir(cookie, cid)
            child = next((x for x in children if x.get("n") == part and not x.get("fid")), None)
            if not child:
                return False
            cid = str(child.get("cid") or "")
            if not cid:
                raise ValueError("115 目录信息无效")
        names = [x.get("n", "") for x in v115.list_dir(cookie, cid) if x.get("fid")]
        return _video_names_match(names, movie, season, episode)
    root = drive.resolve(target["uid"], target["path"])
    folder = root.joinpath(*relative)
    # resolve rejects symlinks in every path component.
    folder = drive.resolve(target["uid"], "/" + "/".join(
        [p for p in target["path"].split("/") if p] + relative), directory=False)
    if not folder.exists():
        return False
    names = [p.name for p in folder.iterdir() if p.is_file() and not p.is_symlink()]
    return _video_names_match(names, movie, season, episode)


def has_video(cfg, work, season=None, episode=None, target=None):
    """Check primary and backup storage targets before downloading a duplicate."""
    targets = [target] if target is not None else [cfg.get("video_target"), cfg.get("video_fallback_target")]
    last_error = None
    for item in targets:
        if not isinstance(item, dict) or not item:
            continue
        try:
            if _has_video_one(cfg, item, work, season, episode):
                return True
        except (ValueError, OSError, RuntimeError) as exc:
            last_error = exc
            if target is not None:
                raise
    if target is not None and last_error is not None:
        raise last_error
    return False


def tree(cfg, headers, path):
    if path == "/":
        return [{"name": ROOT[1:], "path": ROOT}] + [
            {"name": m["name"], "path": "/" + m["name"]} for m in cfg.get("mounts") or []]
    parts = path.strip("/").split("/")
    if any(p in ("", ".", "..") or "\\" in p for p in parts):
        raise ValueError("无效虚拟路径")
    if parts[0] == ROOT[1:]:
        rel = "/" + "/".join(parts[1:])
        return [{"name": x["name"], "path": ROOT + x["id"]} for x in
                drive.children(headers.get("X-HC-User-ID"), rel)]
    m = next((m for m in cfg.get("mounts") or [] if m["name"] == parts[0]), None)
    if not m:
        raise ValueError("挂载不存在")
    parent = m.get("root") or "0"
    for part in parts[1:]:
        child = next((x for x in mounts.list_children(m, parent) if x["name"] == part), None)
        if not child:
            raise ValueError("目录不存在")
        parent = child["id"]
    return [{"name": x["name"], "path": path + "/" + x["name"]}
            for x in mounts.list_children(m, parent)]


def target(cfg, headers, path):
    if not path or not path.startswith("/") or path.endswith("/") or "//" in path:
        raise ValueError("请选择虚拟目录")
    parts = path[1:].split("/")
    if any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts):
        raise ValueError("无效目录")
    if parts[0] == ROOT[1:]:
        return drive.configure(headers, {"mode":"local", "path":"/" + "/".join(parts[1:])})
    m = next((m for m in cfg.get("mounts") or [] if m["name"] == parts[0]), None)
    if not m:
        raise ValueError("挂载不存在")
    if m["type"] not in ("115", "quark"):
        raise ValueError("此网盘暂不支持离线写入")
    parent = m.get("root") or "0"
    for part in parts[1:]:
        child = next((x for x in mounts.list_children(m, parent) if x["name"] == part), None)
        if not child:
            raise ValueError("目录不存在")
        parent = child["id"]
    if headers.get("X-HC-User-Role") != "ADMIN":
        raise ValueError("仅管理员可设置视频目录")
    return {"mode": "mount", "type": m["type"], "mount_id": m["id"],
            "cid": str(parent), "virtual": path}


def cookies(cfg, mid):
    m = mounts.find(cfg, mid)
    if not m or m["type"] != "115":
        raise ValueError("115 挂载不存在")
    return mounts._fill(m)["cookies"]


def quark_account(cfg, mid=None):
    if not mid:
        return (cfg.get("storage") or {}).get("quark") or {}
    m = mounts.find(cfg, mid)
    if not m or m.get("type") != "quark":
        raise ValueError("夸克挂载不存在")
    global_account = (cfg.get("storage") or {}).get("quark") or {}
    if not mounts.quark_uses_global(m, global_account):
        return m
    return global_account


def quark_url(cfg, fid):
    mid, fid = fid.split("~", 1) if "~" in fid else (None, fid)
    account = quark_account(cfg, mid)
    token, device = account.get("access_token") or "", account.get("device_id") or ""
    cookie = account.get("cookies") or ""
    if not token:
        if cookie:
            return quark_offline.download_url(cookie, fid), cookie, ""
        raise ValueError("夸克未登录")
    if not mid or account is not mounts.find(cfg, mid):
        return vquark.download_url(token, device, fid), token, device
    # 独立挂载的令牌只允许用该挂载的刷新令牌更新。
    try:
        url = vquark._tv_download_url_raw(token, device, fid)
    except Exception:
        rt = account.get("refresh_token") or ""
        if not rt:
            raise
        token, rt = vquark.refresh_token(rt, device)
        if not token:
            raise ValueError("夸克挂载令牌刷新失败")
        import config as C
        current = C.load()
        for m in current.get("mounts") or []:
            if m.get("id") == mid and m.get("access_token") == account.get("access_token"):
                m.update(access_token=token, refresh_token=rt)
        C.patch({"mounts": current["mounts"]})
        url = vquark._tv_download_url_raw(token, device, fid)
    return url, token, device


class CloudTaskFailed(ValueError):
    """115 已明确报告任务失败。"""


def offline_rows(client, page_size=100):
    rows = []
    for page in range(1, 101):
        response = client.clouddownload_task_list({"page": page, "page_size": page_size})
        batch = response.get("tasks") or []
        if not batch:
            break
        rows.extend(batch)
        pages = int(response.get("page_count") or 0)
        if (pages and page >= pages) or (not pages and len(batch) < page_size):
            break
    return rows


def _submit_115(cfg, dest, url):
    client = v115.client(cookies(cfg, dest["mount_id"]))
    import secrets
    made = client.fs_mkdir("Anifin-" + secrets.token_hex(8), pid=dest["cid"])
    cid = str(made.get("cid") or "")
    if not made.get("state") or not cid.isdigit() or cid == "0":
        raise ValueError("无法创建任务目录")
    try:
        r = client.clouddownload_task_add_url({"url":url, "wp_path_id":cid})
        if not r.get("state"):
            raise ValueError("115 未接受离线任务")
    except Exception:
        try:
            client.fs_delete(cid)
        except Exception:
            pass
        raise
    return {"cloud_destination":dict(dest, task_cid=cid), "cloud_hash":r.get("info_hash") or ""}


def _submit_quark(cfg, dest, url):
    cookie = quark_cookie(cfg, dest.get("mount_id"))
    if not cookie:
        raise ValueError("夸克挂载未登录网页 Cookie，请重新扫码登录")
    pdir = str(dest.get("cid") or "0")
    parsed = quark_offline.parse_url(cookie, url, title=str(dest.get("title") or ""))
    files = parsed.get("files") or []
    if not files:
        raise ValueError("夸克离线解析未返回可下载文件")
    selected = quark_offline.selected_file_nos(files)
    if not selected:
        raise ValueError("夸克离线解析未返回有效文件编号")
    result = quark_offline.submit(cookie, parsed.get("token") or "", pdir,
                                  title=parsed.get("title") or str(dest.get("title") or ""),
                                  selected_files=selected)
    task_id = str(result.get("task_id") or "")
    if not task_id:
        raise ValueError("夸克离线提交未返回任务编号")
    saved = dict(dest, type="quark", task_id=task_id, parse_fid=pdir,
                 submit_dir_fid=str(result.get("dir_fid") or ""),
                 submit_fid=str(result.get("fid") or ""))
    return {"cloud_destination": saved, "cloud_hash": "",
            "progress": 0, "progress_text": "已提交夸克离线下载"}


def submit(cfg, dest, url):
    typ = dest.get("type") or mount_type(cfg, dest.get("mount_id"))
    if typ == "quark":
        return _submit_quark(cfg, dest, url)
    return _submit_115(cfg, dest, url)


def _completed_115(cfg, task):
    dest = task["cloud_destination"]
    client = v115.client(cookies(cfg, dest["mount_id"]))
    rows = offline_rows(client)
    row = next((r for r in rows if str(r.get("wp_path_id")) == dest["task_cid"] and
                (not task.get("cloud_hash") or r.get("info_hash") == task["cloud_hash"])), None)
    if row:
        try:
            pct = max(0, min(100, int(row.get("percentDone") or 0)))
        except (TypeError, ValueError):
            pct = 0
        task["progress"] = pct
        task["cloud_status"] = str(row.get("status"))
        task["progress_text"] = "115 离线下载 %d%%" % pct
        if row.get("status_text"):
            task["status_text"] = str(row.get("status_text"))[:80]
    if row and str(row.get("status")) == "-1":
        raise CloudTaskFailed("115 离线任务失败")
    if not row or str(row.get("status")) != "2":
        return None
    task["progress"] = 100
    task["progress_text"] = "115 离线下载完成，正在写入播放地址"
    from acceleration import _files
    return list(_files(cookies(cfg, dest["mount_id"]), dest["task_cid"]))


def _completed_quark(cfg, task):
    dest = task["cloud_destination"]
    cookie = quark_cookie(cfg, dest.get("mount_id"))
    if not cookie:
        raise ValueError("夸克挂载未登录网页 Cookie")
    data = quark_offline.task_status(cookie, dest.get("task_id") or "")
    raw_status = data.get("status")
    try:
        status = int(raw_status)
    except (TypeError, ValueError):
        status = None
    raw_progress = data.get("progress")
    try:
        pct = float(raw_progress)
        if pct > 100:
            pct = pct / 10.0
    except (TypeError, ValueError):
        pct = 0.0
    pct = max(0, min(100, int(pct)))
    if status == 2:
        pct = 100
    task["progress"] = pct
    if status == 3:
        task["progress_text"] = "夸克离线任务失败"
        raise CloudTaskFailed("夸克离线任务失败")
    if status == 4:
        task["progress_text"] = "夸克离线任务已取消"
        raise CloudTaskFailed("夸克离线任务已取消")
    if status == 0:
        task["progress_text"] = "夸克离线排队中"
        return None
    if status == 1:
        task["progress_text"] = "夸克离线下载中 %d%%" % pct
        return None
    if status != 2:
        task["progress_text"] = "夸克离线下载中"
        return None
    items = quark_offline.staged_videos(cookie, dest, data)
    if not items:
        task["progress_text"] = "夸克离线下载完成，等待文件就绪"
        return None
    task["progress"] = 100
    task["progress_text"] = "夸克离线下载完成"
    return [{"fid": item["fid"], "n": item.get("name", ""), "s": item.get("size", 0),
             "path": item.get("path", "")} for item in items]


def completed(cfg, task):
    dest = task.get("cloud_destination") or {}
    typ = dest.get("type") or mount_type(cfg, dest.get("mount_id"))
    if typ == "quark":
        return _completed_quark(cfg, task)
    return _completed_115(cfg, task)


def create_directory(cfg, headers, path, name):
    """Create one directory inside a configured virtual storage mount."""
    if headers.get("X-HC-User-Role") != "ADMIN":
        raise ValueError("仅管理员可创建视频目录")
    name = str(name or "").strip()
    if not name or name in (".", "..") or any(c in name for c in ("/", "\\", "\0")):
        raise ValueError("目录名无效，不能包含路径分隔符")
    if len(name) > 200 or name.startswith("."):
        raise ValueError("目录名不能以点开头或超过 200 字符")
    if not isinstance(path, str) or not path.startswith("/") or path == "/" or path.endswith("/"):
        raise ValueError("请先进入一个存储挂载")
    parts = path[1:].split("/")
    if any(p in ("", ".", "..") or "\\" in p or "\0" in p for p in parts):
        raise ValueError("无效虚拟路径")
    if parts[0] == ROOT[1:]:
        parent = "/" + "/".join(parts[1:])
        uid = headers.get("X-HC-User-ID")
        dest = drive.resolve(uid, parent) / name
        dest.mkdir()  # Never replace an existing entry.
    else:
        m = next((m for m in cfg.get("mounts") or [] if m["name"] == parts[0]), None)
        if not m or m.get("type") not in ("115", "quark"):
            raise ValueError("此挂载不支持创建视频目录")
        parent = m.get("root") or "0"
        for part in parts[1:]:
            child = next((x for x in mounts.list_children(m, parent) if x["name"] == part), None)
            if not child:
                raise ValueError("目录不存在")
            parent = child["id"]
        if any(x["name"] == name for x in mounts.list_children(m, parent)):
            raise ValueError("目录已存在")
        if m["type"] == "quark":
            cookie = quark_cookie(cfg, m["id"])
            if not cookie:
                raise ValueError("夸克挂载未登录网页 Cookie")
            quark_offline.mkdir(cookie, str(parent), name)
        else:
            result = v115.client(mounts._fill(m).get("cookies", "")).fs_mkdir(name, pid=parent)
            if not result.get("state"):
                raise ValueError("115 创建目录失败")
    return path + "/" + name
