"""视频存储虚拟路径与网盘任务。"""
import lazy_drive as drive
import mounts
import quark_offline
import v115
import vquark
import os
import re
import time
import videolayout as layout

ROOT = "/懒猫网盘"


def resolve_target(cfg, target):
    """动态解析存储目标：挂载被删/重挂后 mount_id 会变，按 virtual 路径首段的名字找回。"""
    if not isinstance(target, dict) or not target:
        return target
    if not target.get("mount_id"):
        return target
    old = mounts.find(cfg, target.get("mount_id"))
    if old:
        return target
    virtual = str(target.get("virtual") or "").strip()
    if not virtual.startswith("/"):
        return target
    parts = [p for p in virtual.split("/") if p]
    if len(parts) < 2:
        return target
    name = parts[0]
    typ = target.get("type") or ""
    cands = [m for m in cfg.get("mounts") or []
             if m.get("name") == name and (not typ or m.get("type") == typ)]
    if not cands:
        cands = [m for m in cfg.get("mounts") or [] if m.get("name") == name]
    if not cands:
        return target
    m = cands[0]
    out = dict(target)
    out["mount_id"] = m["id"]
    out["type"] = m.get("type") or typ
    # 重新沿虚拟路径解析 cid，避免重新挂载后账号根目录变化。
    parent = str(m.get("root") or "0")
    try:
        for part in parts[1:]:
            child = next((x for x in mounts.list_children(m, parent) if x["name"] == part), None)
            if not child:
                break
            parent = str(child["id"])
        else:
            if parent.isdigit():
                out["cid"] = parent
    except Exception:
        pass
    return out


def rebind_targets(cfg):
    """把配置中失效的 mount_id 重新绑定到当前同名挂载，返回是否有修改。"""
    changed = False
    for key in ("video_target", "video_fallback_target"):
        old = cfg.get(key)
        if not isinstance(old, dict) or not old:
            continue
        new = resolve_target(cfg, old)
        if new != old:
            cfg[key] = new
            changed = True
    for task in cfg.get("tasks") or []:
        dest = task.get("cloud_destination")
        if isinstance(dest, dict) and dest:
            new = resolve_target(cfg, dest)
            if new != dest:
                task["cloud_destination"] = new
                changed = True
    return changed


def _target_error_one(cfg, dest, live=False):
    """Check the selected destination before creating metadata or submitting tasks."""
    if not isinstance(dest, dict) or not dest:
        return "请先在设置中选择视频存储目录"
    dest = resolve_target(cfg, dest)
    try:
        if dest.get("mount_id"):
            mid = dest["mount_id"]
            typ = dest.get("type") or mount_type(cfg, mid)
            if typ == "quark":
                if not str(dest.get("cid") or "").isdigit():
                    return "夸克视频目录无效，请重新选择"
                if not quark_cookie(cfg, mid):
                    return _quark_cookie_error(cfg, mid)
                return ""
            if not str(dest.get("cid") or "").isdigit():
                return "115 视频目录无效，请重新选择"
            if not cookies(cfg, mid):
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
    # 挂载未单独保存网页 Cookie 时沿用全局网页登录（旧版 TV 令牌挂载借此恢复离线）。
    if global_account.get("cookies"):
        return global_account.get("cookies") or ""
    return ""


def _quark_account_view(cfg, mid=None):
    cfg = cfg or {}
    account = dict((cfg.get("storage") or {}).get("quark") or {})
    if mid:
        try:
            m = mounts.find(cfg, mid) or {}
        except Exception:                           # noqa: BLE001
            m = {}
        for k in ("cookies", "access_token", "refresh_token", "device_id"):
            if m.get(k) and m.get(k) != "***已配置***":
                account[k] = m[k]
    return account


def _quark_cookie_error(cfg, mid=None):
    try:
        quark_offline.require_cookie("", _quark_account_view(cfg, mid))
    except ValueError as exc:
        return str(exc)
    return quark_offline.NO_COOKIE_ERROR


def _require_quark_cookie(cfg, mid=None):
    cookie = quark_cookie(cfg, mid)
    if cookie:
        return cookie
    quark_offline.require_cookie("", _quark_account_view(cfg, mid))
    return ""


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
    target = resolve_target(cfg, target)
    expected = layout.target_path({"video_dir": "/virtual"}, work, season, episode)
    relative = os.path.relpath(os.path.dirname(expected), "/virtual").split(os.sep)
    movie = layout._category(work) == "电影"
    if target.get("mount_id"):
        typ = target.get("type") or mount_type(cfg, target["mount_id"])
        cid = target["cid"]
        if typ == "quark":
            cookie = _require_quark_cookie(cfg, target["mount_id"])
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


def find_existing_video(cfg, target, work, season=None, episode=None):
    """已存在目标目录的视频时，返回 115 文件信息以便补写真实 .strm。"""
    target = resolve_target(cfg, target)
    if not isinstance(target, dict) or not target.get("mount_id"):
        return None
    typ = target.get("type") or mount_type(cfg, target["mount_id"])
    if typ != "115":
        return None
    expected = layout.target_path({"video_dir": "/virtual"}, work, season, episode)
    relative = os.path.relpath(os.path.dirname(expected), "/virtual").split(os.sep)
    movie = layout._category(work) == "电影"
    cookie = cookies(cfg, target["mount_id"])
    cid = str(target.get("cid") or "")
    for part in relative:
        children = v115.list_dir(cookie, cid)
        child = next((x for x in children if x.get("n") == part and not x.get("fid")), None)
        if not child:
            return None
        cid = str(child.get("cid") or "")
        if not cid:
            return None
    for x in v115.list_dir(cookie, cid):
        if not x.get("fid"):
            continue
        name = str(x.get("n") or "")
        if _video_names_match([name], movie, season, episode):
            return {"name": name, "fid": str(x.get("fid") or ""),
                    "pc": str(x.get("pc") or x.get("pickcode") or ""),
                    "size": int(x.get("s") or x.get("size") or x.get("file_size") or 0),
                    "mount_id": str(target.get("mount_id") or ""), "provider": "115"}
    return None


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


TEMP_ROOT_NAME = "Anifin临时下载"


def ensure_115_temp_root(client, root_cid):
    """Return (create if needed) the dedicated temp directory under a video root."""
    root_cid = str(root_cid or "")
    if not root_cid.isdigit():
        raise ValueError("视频存储目录无效")
    d = client.fs_dir_getid2({"path": TEMP_ROOT_NAME, "parent_id": root_cid,
                              "is_create": 1}) or {}
    data = d.get("data") or {}
    if isinstance(data, list):
        data = data[0] if data else {}
    fid = str(data.get("file_id") or data.get("cid") or "")
    if not fid.isdigit() or fid == "0":
        raise ValueError("无法创建视频临时目录")
    return fid


def _submit_115(cfg, dest, url):
    client = v115.client(cookies(cfg, dest["mount_id"]))
    import secrets
    temp_root = ensure_115_temp_root(client, dest.get("cid"))
    made = client.fs_mkdir("Anifin-" + secrets.token_hex(8), pid=temp_root)
    cid = str(made.get("cid") or "")
    if not made.get("state") or not cid.isdigit() or cid == "0":
        raise ValueError("无法创建任务目录")
    r = client.clouddownload_task_add_url({"url":url, "wp_path_id":cid})
    if not r.get("state"):
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        errcode = r.get("errcode") or data.get("errcode")
        msg = str(r.get("error_msg") or data.get("error_msg") or "")
        ih = str(data.get("info_hash") or r.get("info_hash") or "").lower()
        if errcode == 10008 or "任务已存在" in msg:
            # 115 已有同一 info_hash 的离线任务：若已完成，直接复用它的临时目录，
            # 由收尾流程列出文件并归位；不再报“未接受离线任务”。
            try:
                row = next((x for x in offline_rows(client)
                            if ih and str(x.get("info_hash") or "").lower() == ih), None)
            except Exception:
                row = None
            row_cid = str((row or {}).get("wp_path_id") or "")
            try:
                client.fs_delete(cid)
            except Exception:
                pass
            if row and (not row_cid or row_cid == "0") and row.get("file_id"):
                # 115 的“任务已存在”记录可能没有 wp_path_id，但带已完成文件 ID/提取码
                return {"cloud_destination": dict(dest, task_cid=row_cid),
                        "cloud_hash": str(row.get("info_hash") or ih), "reused_existing": True}
            if row and row_cid.isdigit() and row_cid != "0":
                if str(row.get("status")) == "-1":
                    # 旧的失败任务：删除旧任务后重试一次
                    try:
                        client.clouddownload_task_del(ih)
                    except Exception:
                        pass
                    made2 = client.fs_mkdir("Anifin-" + secrets.token_hex(8), pid=temp_root)
                    cid2 = str(made2.get("cid") or "")
                    if made2.get("state") and cid2.isdigit() and cid2 != "0":
                        r2 = client.clouddownload_task_add_url({"url":url, "wp_path_id":cid2})
                        if r2.get("state"):
                            return {"cloud_destination":dict(dest, task_cid=cid2,
                                                             temp_root_cid=temp_root),
                                    "cloud_hash": r2.get("info_hash") or ih, "reused_existing": True}
                        try:
                            client.fs_delete(cid2)
                        except Exception:
                            pass
                else:
                    return {"cloud_destination":dict(dest, task_cid=row_cid),
                            "cloud_hash": str(row.get("info_hash") or ih), "reused_existing": True}
        try:
            client.fs_delete(cid)
        except Exception:
            pass
        raise ValueError("115 未接受离线任务：" + (msg or str(r)[:160]))
    return {"cloud_destination":dict(dest, task_cid=cid, temp_root_cid=temp_root),
            "cloud_hash":r.get("info_hash") or ""}


def _submit_quark(cfg, dest, url):
    cookie = _require_quark_cookie(cfg, dest.get("mount_id"))
    root = str(dest.get("cid") or "0").strip()
    if not root:
        raise ValueError("夸克视频目录无效")
    import secrets
    temp_root = quark_offline.ensure_dir(cookie, root, TEMP_ROOT_NAME)
    pdir = quark_offline.mkdir(cookie, temp_root, "Anifin-" + secrets.token_hex(8))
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
                 task_pdir_fid=pdir, temp_root_fid=temp_root,
                 submit_dir_fid=str(result.get("dir_fid") or ""),
                 submit_fid=str(result.get("fid") or ""))
    return {"cloud_destination": saved, "cloud_hash": "",
            "progress": 0, "progress_text": "已提交夸克离线下载"}


def submit(cfg, dest, url):
    dest = resolve_target(cfg, dest)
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
        detail = str(row.get("status_text") or "").strip()
        raise CloudTaskFailed("115 离线任务失败" + (("：" + detail) if detail else ""))
    if not row or str(row.get("status")) != "2":
        return None
    task["progress"] = 99
    task["progress_text"] = "115 离线已完成，等待定位视频"
    client = v115.client(cookies(cfg, dest["mount_id"]))
    task_cid = str(dest.get("task_cid") or "")
    if (not task_cid or task_cid == "0") and row.get("file_id"):
        detail = client.fs_file(str(row["file_id"])).get("data") or {}
        if isinstance(detail, list):
            detail = detail[0] if detail else {}
        if str(detail.get("fc")) == "0":
            files = _list_115_files(client, str(row["file_id"]))
        elif detail.get("fid") or str(detail.get("fc")) == "1":
            files = [{"fid": str(detail.get("fid") or row["file_id"]),
                      "pc": str(detail.get("pc") or row.get("pick_code") or ""),
                      "n": str(detail.get("n") or row.get("name") or "")}]
        else:
            files = []
    else:
        files = _list_115_files(client, task_cid)
    if not files:
        now = time.time()
        task.setdefault("_115_ready_since", now)
        if now - float(task["_115_ready_since"]) >= 1800:
            raise CloudTaskFailed("115 离线任务已完成，但 30 分钟内未在下载目录找到匹配视频（可能文件被移动/删除或文件名无法识别）")
    return files or None


def _completed_quark(cfg, task):
    dest = task["cloud_destination"]
    cookie = _require_quark_cookie(cfg, dest.get("mount_id"))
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
        pct = 99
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
        now = time.time()
        task.setdefault("_quark_ready_since", now)
        if now - float(task["_quark_ready_since"]) >= 1800:
            raise CloudTaskFailed("夸克离线完成后 30 分钟仍未找到视频文件")
        return None
    task["progress_text"] = "夸克离线已完成，等待视频可播放"
    return [{"fid": item["fid"], "n": item.get("name", ""), "s": item.get("size", 0),
             "path": item.get("path", "")} for item in items]


def completed(cfg, task):
    if task.get("_staged_items"):
        return task["_staged_items"]
    dest = resolve_target(cfg, task.get("cloud_destination") or {})
    task["cloud_destination"] = dest
    typ = dest.get("type") or mount_type(cfg, dest.get("mount_id"))
    if typ == "quark":
        return _completed_quark(cfg, task)
    return _completed_115(cfg, task)


_V115_CACHE = {}
_V115_CACHE_TTL = 15.0


def _kids115(cookie, mount_id, cid, fresh=False):
    """带短缓存与失败兜底的 115 目录列表，避免连续任务触发 405 限流。"""
    key = (str(mount_id or ""), str(cid))
    now = time.time()
    hit = _V115_CACHE.get(key)
    if not fresh and hit and now - hit[0] < _V115_CACHE_TTL:
        return list(hit[1])
    kids = v115.list_dir(cookie, str(cid))
    _V115_CACHE[key] = (now, list(kids))
    return list(kids)


def _forget115(mount_id, cid):
    _V115_CACHE.pop((str(mount_id or ""), str(cid)), None)


def _search115(client, cid=None, term=".", limit=100):
    payload = {"search_value": str(term or "."), "limit": int(limit)}
    if cid is not None:
        payload["cid"] = str(cid)
    r = client.fs_search(payload)
    data = (r or {}).get("data") or (r or {}).get("list") or []
    return [x for x in data if isinstance(x, dict)]


def _list_115_files(client, cid):
    """用可用的搜索接口列目录内的视频文件（fs_files 被限流 405 时也不受影响）。"""
    rows = _search115(client, cid=cid, term=".", limit=1000)
    out = []
    seen = set()
    for x in rows:
        # fs_search also returns directories. A directory may itself be named
        # "something.mkv" and have a pickcode, but cannot be played.
        fid = str(x.get("fid") or "")
        # 115 目录项同样可能带 cid/pc 且名字以 .mkv 结尾；缺失 fc 时按目录处理，不能当视频。
        if not fid or str(x.get("fc", "0")) == "0":
            continue
        n = str(x.get("n") or "")
        if not n or "/" in n or not n.lower().endswith(tuple(layout.VIDEO_EXTS)):
            continue
        key = fid
        if key in seen:
            continue
        seen.add(key)
        item = dict(x)
        item["fid"] = fid
        out.append(item)
    return out


def ensure_115_ready(task, cookie, file_ids):
    """A completed offline task is not proof that its files can be streamed."""
    import proxy
    return _ensure_cloud_ready(task, "115", "115", file_ids,
                               lambda fid: proxy.open_stream(cookie, fid, "bytes=0-0", timeout=10))


def ensure_quark_ready(task, cfg, mount_id, file_ids):
    import proxy
    return _ensure_cloud_ready(task, "夸克", "quark", file_ids,
                               lambda fid: proxy.open_stream_quark(
                                   cfg, str(mount_id) + "~" + fid, "bytes=0-0", timeout=10))


def _ensure_cloud_ready(task, label, key, file_ids, open_stream):
    import video_events
    now = time.time()
    checked_at = "_" + key + "_check_at"
    ready_since = "_" + key + "_ready_since"
    task["progress"] = 99
    task["progress_text"] = label + " 离线已完成，等待视频可播放"
    interval = 2 if video_events.requested(task) else 15
    if now - float(task.get(checked_at) or 0) < interval:
        return False
    task[checked_at] = now
    try:
        for fid in file_ids:
            response, _ = open_stream(str(fid))
            try:
                if not response.read(1):
                    raise ValueError("视频流为空")
            finally:
                response.close()
    except Exception as exc:
        task.setdefault(ready_since, now)
        task["error"] = label + " 视频暂不可播放：" + type(exc).__name__
        if now - float(task[ready_since]) >= 1800:
            raise CloudTaskFailed(label + " 离线完成后 30 分钟仍无法读取视频")
        return False
    task.pop(checked_at, None)
    task.pop(ready_since, None)
    task.pop("error", None)
    task["progress"] = 100
    task["progress_text"] = label + " 视频已验证可播放"
    return bool(file_ids)


def recover_115_directory(cfg, mount_id, identifier):
    """Resolve old STRM URLs that accidentally contain a directory pickcode."""
    cookie = cookies(cfg, mount_id)
    client = v115.client(cookie)
    for h in reversed(cfg.get("history") or []):
        dest = h.get("cloud_destination") or {}
        cid = str(dest.get("task_cid") or "")
        if dest.get("mount_id") != mount_id or not cid or cid == "0":
            continue
        rows = _search115(client, cid=cid, term=".", limit=1000)
        folder = next((x for x in rows if not x.get("fid") and
                       str(identifier) in (str(x.get("cid") or ""), str(x.get("pc") or ""))), None)
        if not folder:
            continue
        files = _list_115_files(client, cid)
        # A pack may contain multiple episodes; never guess which to play.
        if len(files) == 1:
            return str(files[0].get("pc") or files[0]["fid"])
    return ""


def cleanup_cloud_temp(cfg, task):
    """Delete a completed cloud task's temporary folder when it is empty."""
    dest = task.get("cloud_destination") or {}
    typ = dest.get("type") or mount_type(cfg, dest.get("mount_id") or "")
    if typ == "quark":
        pdir = str(dest.get("task_pdir_fid") or "")
        if not pdir:
            return False
        try:
            cookie = quark_cookie(cfg, dest.get("mount_id"))
            if not cookie:
                return False
            # The task folder only holds downloaded videos (already moved out
            # by normalize); remove it from the dedicated temp tree.
            return quark_offline.delete_items(cookie, [pdir])
        except Exception:
            return False
    if typ != "115":
        return False
    cid = str(dest.get("task_cid") or "")
    if not cid.isdigit() or cid == "0":
        return False
    try:
        client = v115.client(cookies(cfg, dest.get("mount_id")))
        if _list_115_files(client, cid):
            return False
        detail = client.fs_file(cid).get("data") or {}
        if isinstance(detail, list):
            detail = detail[0] if detail else {}
        fc = detail.get("fc")
        if fc is not None and str(fc) != "0":
            return False
        r = client.fs_delete(cid)
        return not (isinstance(r, dict) and r.get("state") is False)
    except Exception:
        return False


def organize_115_items(cfg, task, work, items, log=None):
    """Normalize all files or raise so the task can be retried."""
    import cloud_layout
    return cloud_layout.normalize_cloud(cfg, task, work, items, "115")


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
            cookie = _require_quark_cookie(cfg, m["id"])
            quark_offline.mkdir(cookie, str(parent), name)
        else:
            result = v115.client(mounts._fill(m).get("cookies", "")).fs_mkdir(name, pid=parent)
            if not result.get("state"):
                raise ValueError("115 创建目录失败")
    return path + "/" + name


def _existing_video_virtual_base(cfg, target):
    virtual = str(target.get("virtual") or "").strip()
    if virtual:
        return virtual.rstrip("/")
    mid = target.get("mount_id") or ""
    if mid:
        mount = mounts.find(cfg, mid)
        if mount and mount.get("name"):
            return "/" + str(mount["name"]).strip("/")
        return ""
    path = str(target.get("path") or "").strip()
    if path:
        return ROOT + "/" + path.strip("/")
    return ""


def _episode_from_video_name(name, movie=False):
    if not movie:
        m = re.search(r"(?i)S(\d{1,2})E(\d{1,4})", str(name or ""))
        if m:
            try:
                return int(m.group(1)), int(m.group(2))
            except (TypeError, ValueError):
                return None
    return (1, 1) if movie else None


def _add_existing_video(out, key, name, size, virtual):
    if not key or not name:
        return
    try:
        size = int(size or 0)
    except (TypeError, ValueError):
        size = 0
    info = {"name": str(name), "size": size, "path": virtual}
    old = out.get(key)
    if old is None:
        out[key] = dict(info, videos=[dict(info)])
        return
    vids = [dict(v) for v in (old.get("videos") or [])]
    if not vids:
        vids = [{k: old.get(k) for k in ("name", "size", "path")}]
    if not any(v.get("path") == virtual and v.get("name") == info["name"] for v in vids):
        vids.append(dict(info))
    vids.sort(key=lambda v: int(v.get("size") or 0), reverse=True)
    out[key] = dict(vids[0], videos=vids)


def _scan_115_existing_videos(cfg, target, work, out):
    cookie = cookies(cfg, target["mount_id"])
    cid = str(target.get("cid") or "")
    if not cookie or not cid:
        return
    parts = [layout._category(work),
             layout.movie_folder_name(work) if layout._category(work) == "电影"
             else layout.series_folder_name(work)]
    base = _existing_video_virtual_base(cfg, target)
    movie = layout._category(work) == "电影"
    for part in parts:
        children = v115.list_dir(cookie, cid)
        child = next((x for x in children if x.get("n") == part and not x.get("fid")), None)
        if not child:
            return
        cid = str(child.get("cid") or "")
        if not cid:
            return
    if movie:
        season_dirs = [("", 1)]
    else:
        season_dirs = []
        for x in v115.list_dir(cookie, cid):
            m = re.fullmatch(r"Season\s+(\d+)", str(x.get("n") or ""), re.I)
            if m and not x.get("fid") and x.get("cid"):
                season_dirs.append((x.get("n") or "", int(m.group(1))))
    for dirname, sn in season_dirs:
        dcid = cid if movie else str(next((x.get("cid") for x in v115.list_dir(cookie, cid)
                                            if x.get("n") == dirname and not x.get("fid")), "") or "")
        if not dcid:
            continue
        for x in v115.list_dir(cookie, dcid):
            if not x.get("fid"):
                continue
            name = str(x.get("n") or "")
            if not _video_names_match([name], movie, sn, 1) and not movie:
                # _video_names_match requires an episode; just validate extension here
                if os.path.splitext(name)[1].lower() not in layout.VIDEO_EXTS:
                    continue
            parsed = _episode_from_video_name(name, movie)
            if not parsed:
                continue
            key = (sn, parsed[1]) if not movie else (1, 1)
            rel_parts = list(parts) + ([dirname] if (not movie and dirname) else []) + [name]
            rel = "/".join(rel_parts)
            vpath = (base.rstrip("/") + "/" + rel) if base else "/" + rel
            _add_existing_video(out, key, name, x.get("s") or x.get("size") or 0, vpath)


def _scan_quark_existing_videos(cfg, target, work, out):
    cookie = _require_quark_cookie(cfg, target["mount_id"])
    cid = str(target.get("cid") or "")
    if not cookie or not cid:
        return
    movie = layout._category(work) == "电影"
    base = _existing_video_virtual_base(cfg, target)
    parts = [layout._category(work),
             layout.movie_folder_name(work) if movie else layout.series_folder_name(work)]
    for part in parts:
        files = quark_offline.list_dir(cookie, cid).get("files") or []
        child = next((x for x in files if x.get("name") == part and x.get("is_dir")), None)
        if not child:
            return
        cid = str(child.get("fid") or "")
        if not cid:
            return
    if movie:
        for f in quark_offline.list_dir(cookie, cid).get("files") or []:
            if f.get("is_dir"):
                continue
            name = str(f.get("name") or "")
            if os.path.splitext(name)[1].lower() not in layout.VIDEO_EXTS:
                continue
            rel = "/".join(list(parts) + [name])
            vpath = (base.rstrip("/") + "/" + rel) if base else "/" + rel
            _add_existing_video(out, (1, 1), name, f.get("size") or 0, vpath)
        return
    for sd in quark_offline.list_dir(cookie, cid).get("files") or []:
        m = re.fullmatch(r"Season\s+(\d+)", str(sd.get("name") or ""), re.I)
        if not sd.get("is_dir") or not m:
            continue
        sn = int(m.group(1))
        for f in quark_offline.list_dir(cookie, str(sd.get("fid") or "")).get("files") or []:
            if f.get("is_dir"):
                continue
            name = str(f.get("name") or "")
            if os.path.splitext(name)[1].lower() not in layout.VIDEO_EXTS:
                continue
            parsed = _episode_from_video_name(name)
            if not parsed or parsed[0] != sn:
                continue
            rel = "/".join(list(parts) + [str(sd.get("name") or ""), name])
            vpath = (base.rstrip("/") + "/" + rel) if base else "/" + rel
            _add_existing_video(out, (sn, parsed[1]), name, f.get("size") or 0, vpath)


def _scan_local_existing_videos(cfg, target, work, out):
    uid, path = target.get("uid"), str(target.get("path") or "")
    if not uid or not path:
        return
    movie = layout._category(work) == "电影"
    base = _existing_video_virtual_base(cfg, target)
    parts = [layout._category(work),
             layout.movie_folder_name(work) if movie else layout.series_folder_name(work)]
    work_rel = "/" + "/".join([p for p in path.split("/") if p] + parts)
    try:
        folder = drive.resolve(uid, work_rel, directory=True)
    except (ValueError, OSError):
        return
    if movie:
        for p in folder.iterdir():
            if not p.is_file() or p.is_symlink():
                continue
            name = p.name
            if os.path.splitext(name)[1].lower() not in layout.VIDEO_EXTS:
                continue
            vpath = (base.rstrip("/") + "/" + "/".join(parts) + "/" + name) if base else name
            _add_existing_video(out, (1, 1), name, p.stat().st_size, vpath)
        return
    for sd in folder.iterdir():
        m = re.fullmatch(r"Season\s+(\d+)", sd.name, re.I)
        if not sd.is_dir() or sd.is_symlink() or not m:
            continue
        sn = int(m.group(1))
        try:
            files = list(sd.iterdir())
        except OSError:
            continue
        for p in files:
            if not p.is_file() or p.is_symlink():
                continue
            name = p.name
            if os.path.splitext(name)[1].lower() not in layout.VIDEO_EXTS:
                continue
            parsed = _episode_from_video_name(name)
            if not parsed or parsed[0] != sn:
                continue
            vpath = (base.rstrip("/") + "/" + "/".join(parts) + "/" + sd.name + "/" + name) if base else name
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            _add_existing_video(out, (sn, parsed[1]), name, size, vpath)


def _scan_strm_existing_videos(cfg, work, out):
    """从已下载集的 .strm 读取真实播放来源，不实时访问网盘；多版本逐条保留。"""
    import glob
    import meta_layout as ML
    import placeholder as PH
    import urllib.parse as UP
    roots = []
    for r in (getattr(ML, "USER_LAYER_ROOT", ""), getattr(ML, "META_ROOT", ""),
              cfg.get("meta_dir") or ""):
        if not r:
            continue
        cand = os.path.join(str(r), str(work.get("path") or ""))
        if os.path.isdir(cand) and cand not in roots:
            roots.append(cand)
    if not roots:
        return
    target = cfg.get("video_target") or cfg.get("video_fallback_target") or {}
    base = _existing_video_virtual_base(cfg, target) if isinstance(target, dict) else ""
    movie = layout._category(work) == "电影"
    title_dir = layout.movie_folder_name(work) if movie else layout.series_folder_name(work)
    records = []
    for root in roots:
        for fp in glob.glob(os.path.join(root, "Season *", "*.strm")) if not movie else glob.glob(os.path.join(root, "*.strm")):
            try:
                with open(fp, encoding="utf-8") as fh:
                    text = fh.read(4096).strip()
            except OSError:
                continue
            if not text or PH.is_placeholder_url(text):
                continue
            parts = UP.urlsplit(text)
            segs = [UP.unquote(x) for x in parts.path.split("/") if x]
            if len(segs) < 4 or segs[0] != "v" or segs[1] not in ("115", "quark"):
                continue
            name = segs[-1]
            ext = os.path.splitext(name)[1].lower()
            if ext not in layout.VIDEO_EXTS:
                name = os.path.splitext(os.path.basename(fp))[0] + ".mkv"
                ext = ".mkv"
            if movie:
                sn, ep = 1, 1
            else:
                sdm = re.fullmatch(r"Season\s+(\d+)", os.path.basename(os.path.dirname(fp)), re.I)
                sn = int(sdm.group(1)) if sdm else 1
                try:
                    ep = int(PH.episode_from_name(os.path.basename(fp), sn) or 0)
                except Exception:
                    ep = 0
                if not ep:
                    continue
            stem = os.path.splitext(os.path.basename(fp))[0]
            tag = ""
            if not movie:
                vm = re.search(r"(?i)S\d{1,2}E\d{1,4}\s*[-–—]\s*(.+)$", stem)
                tag = vm.group(1).strip(" ._-–—") if vm else ""
            else:
                vm = re.search(r"(?:\s*\(\d{4}\))?\s*[-–—]\s*(.+)$", stem)
                tag = vm.group(1).strip(" ._-–—") if vm else ""
            records.append({"root": root, "fp": fp, "name": name, "ext": ext, "sn": sn,
                            "ep": ep, "tag": tag, "url": text})
    groups = {}
    for rec in records:
        groups.setdefault((rec["sn"], rec["ep"], rec["name"]), []).append(rec)
    for (sn, ep, _name), group in groups.items():
        used = set()
        for rec in group:
            name = rec["name"]
            stem, ext = os.path.splitext(name)
            tag = rec["tag"]
            if len(group) > 1 and tag and tag.lower() not in stem.lower():
                cand = f"{stem} - {tag}{ext}"
            else:
                cand = name
            if cand in used:
                n = 2
                base_cand = f"{stem} - {tag}{ext}" if tag and tag.lower() not in stem.lower() else cand
                stem2, ext2 = os.path.splitext(base_cand)
                while f"{stem2} v{n}{ext2}" in used:
                    n += 1
                cand = f"{stem2} v{n}{ext2}"
            used.add(cand)
            rel = "/".join([layout._category(work), title_dir] + ([] if movie else [f"Season {sn:02d}"]) + [cand])
            vpath = (base.rstrip("/") + "/" + rel) if base else "/" + rel
            _add_existing_video(out, (sn, ep), cand, 0, vpath)


def existing_video_map(cfg, work):
    """Return {(season, ep): {path, name, size}} for videos in configured targets.

    Only the editable storage target virtual structure is returned (for
    example ``/115网盘/小龙猫/视频/动漫/.../Season 01/...mkv``).  Purely
    read-only best effort: a missing/unavailable mount yields an empty map and
    never blocks the detail page.
    """
    out = {}
    if not isinstance(work, dict):
        return out
    try:
        _scan_strm_existing_videos(cfg, work, out)
        if out:
            return out
    except Exception:  # noqa: BLE001
        out = {}
    for target in (cfg.get("video_target"), cfg.get("video_fallback_target")):
        if not isinstance(target, dict) or not target:
            continue
        try:
            target = resolve_target(cfg, target)
            if target.get("mount_id"):
                typ = target.get("type") or mount_type(cfg, target["mount_id"])
                if typ == "quark":
                    _scan_quark_existing_videos(cfg, target, work, out)
                else:
                    _scan_115_existing_videos(cfg, target, work, out)
            else:
                _scan_local_existing_videos(cfg, target, work, out)
        except Exception:  # noqa: BLE001
            continue
    return out
