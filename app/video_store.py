"""视频存储虚拟路径与网盘任务。"""
import lazy_drive as drive
import mounts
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


def _has_video_one(cfg, target, work, season=None, episode=None):
    """Check one storage target for a matching video."""
    expected = layout.target_path({"video_dir": "/virtual"}, work, season, episode)
    relative = os.path.relpath(os.path.dirname(expected), "/virtual").split(os.sep)
    movie = layout._category(work) == "电影"
    if target.get("mount_id"):
        cookie = cookies(cfg, target["mount_id"])
        cid = target["cid"]
        for part in relative:
            children = v115.list_dir(cookie, cid)
            child = next((x for x in children if x.get("n") == part and not x.get("fid")), None)
            if not child:
                return False
            cid = str(child.get("cid") or "")
            if not cid:
                raise ValueError("115 目录信息无效")
        names = [x.get("n", "") for x in v115.list_dir(cookie, cid) if x.get("fid")]
    else:
        root = drive.resolve(target["uid"], target["path"])
        folder = root.joinpath(*relative)
        # resolve rejects symlinks in every path component.
        folder = drive.resolve(target["uid"], "/" + "/".join(
            [p for p in target["path"].split("/") if p] + relative), directory=False)
        if not folder.exists():
            return False
        names = [p.name for p in folder.iterdir() if p.is_file() and not p.is_symlink()]
    for name in names:
        stem, ext = os.path.splitext(name)
        if ext.lower() not in layout.VIDEO_EXTS or re.search(r"(?i)(?:^|[ ._-])(sample|trailer|preview)(?:$|[ ._-])", stem):
            continue
        if movie:
            return True
        match = re.search(r"(?i)S(\d+)E(\d+)", stem)
        if match and int(match[1]) == int(season or 1) and int(match[2]) == int(episode or 1):
            return True
    return False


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
    if m["type"] != "115":
        raise ValueError("此网盘暂不支持离线写入")
    parent = m.get("root") or "0"
    for part in parts[1:]:
        child = next((x for x in mounts.list_children(m, parent) if x["name"] == part), None)
        if not child:
            raise ValueError("目录不存在")
        parent = child["id"]
    if headers.get("X-HC-User-Role") != "ADMIN":
        raise ValueError("仅管理员可设置视频目录")
    return {"mode":"mount", "mount_id":m["id"], "cid":str(parent), "virtual":path}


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
    if not token:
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


def submit(cfg, dest, url):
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


def completed(cfg, task):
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
        m = next((m for m in cfg.get("mounts") or [] if m.get("name") == parts[0]), None)
        if not m or m.get("type") != "115":
            raise ValueError("此挂载不支持创建视频目录")
        parent = m.get("root") or "0"
        for part in parts[1:]:
            child = next((x for x in mounts.list_children(m, parent) if x["name"] == part), None)
            if not child:
                raise ValueError("目录不存在")
            parent = child["id"]
        if any(x["name"] == name for x in mounts.list_children(m, parent)):
            raise ValueError("目录已存在")
        result = v115.client(mounts._fill(m).get("cookies", "")).fs_mkdir(name, pid=parent)
        if not result.get("state"):
            raise ValueError("115 创建目录失败")
    return path + "/" + name
