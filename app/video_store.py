"""视频存储虚拟路径与网盘任务。"""
import lazy_drive as drive
import mounts
import quark_offline
import cloud_gate
import v115
import vquark
import os
import re
import threading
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
    import video_manager
    return video_manager._video_names_match(names, movie, season, episode)


def _has_video_one(cfg, target, work, season=None, episode=None):
    """兼容旧接口：委托统一 VideoManager 检查单个存储目标。"""
    import video_manager
    return video_manager.VideoManager(cfg).has_video(work, season, episode, target=target)


def find_existing_video(cfg, target, work, season=None, episode=None):
    """兼容旧接口：委托统一 VideoManager 查找 115 已存在视频。"""
    import video_manager
    return video_manager.VideoManager(cfg).find_existing_video(target, work, season, episode)


def has_video(cfg, work, season=None, episode=None, target=None):
    """兼容旧接口：委托统一 VideoManager 判断目标存储是否已有有效视频。"""
    import video_manager
    return video_manager.VideoManager(cfg).has_video(work, season, episode, target=target)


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
        url = vquark.download_url_cached(token, device, fid)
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
        url = vquark.download_url_cached(token, device, fid)
    return url, token, device


class CloudTaskFailed(ValueError):
    """115 已明确报告任务失败。"""


def offline_rows(client, page_size=100, cookies=""):
    rows = []
    for page in range(1, 101):
        response = v115.call(cookies, client, "clouddownload_task_list",
                             {"page": page, "page_size": page_size})
        batch = response.get("tasks") or []
        if not batch:
            break
        rows.extend(batch)
        pages = int(response.get("page_count") or 0)
        if (pages and page >= pages) or (not pages and len(batch) < page_size):
            break
    return rows


TEMP_ROOT_NAME = "Anifin临时下载"


def ensure_115_temp_root(client, root_cid, cookies=""):
    """Return (create if needed) the dedicated temp directory under a video root."""
    root_cid = str(root_cid or "")
    if not root_cid.isdigit():
        raise ValueError("视频存储目录无效")
    d = v115.call(cookies, client, "fs_dir_getid2",
                  {"path": TEMP_ROOT_NAME, "parent_id": root_cid,
                   "is_create": 1}) or {}
    data = d.get("data") or {}
    if isinstance(data, list):
        data = data[0] if data else {}
    fid = str(data.get("file_id") or data.get("cid") or "")
    if not fid.isdigit() or fid == "0":
        raise ValueError("无法创建视频临时目录")
    return fid


def _infohash_from_url(url):
    m = re.search(r"xt=urn:btih:([0-9A-Za-z]+)", str(url or ""))
    return m.group(1).lower() if m else ""


def _submit_115_delete_task(cookie, client, info_hash):
    h = str(info_hash or "").strip().lower()
    if not h:
        return False
    try:
        r = v115.call(cookie, client, "clouddownload_task_del", h)
        return not (isinstance(r, dict) and r.get("state") is False)
    except Exception:
        return False


def _submit_115(cfg, dest, url):
    cookie = cookies(cfg, dest["mount_id"])
    client = v115.client(cookie)
    import secrets
    temp_root = ensure_115_temp_root(client, dest.get("cid"), cookies=cookie)

    def _add_new_task():
        made = v115.call(cookie, client, "fs_mkdir",
                         "Anifin-" + secrets.token_hex(6), pid=temp_root)
        cid = str(made.get("cid") or "")
        if not made.get("state") or not cid.isdigit() or cid == "0":
            raise ValueError("无法创建任务目录")
        try:
            response = v115.call(cookie, client, "clouddownload_task_add_url",
                                 {"url": url, "wp_path_id": cid})
        except Exception:
            _safe_delete_115(cookie, client, cid)
            raise
        return response, cid

    r, cid = _add_new_task()
    if not r.get("state"):
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        errcode = r.get("errcode") or data.get("errcode")
        msg = str(r.get("error_msg") or data.get("error_msg") or "")
        ih = str(data.get("info_hash") or r.get("info_hash") or _infohash_from_url(url) or "").lower()
        if errcode == 10008 or "任务已存在" in msg:
            # 115 已有同一 info_hash 的离线任务：只在旧任务的临时目录仍有可读文件时复用，
            # 否则（任务完成后文件已被整理走、临时目录已清空）会陷入永远找不到视频再回退备用盘。
            try:
                row = next((x for x in offline_rows(client, cookies=cookie)
                            if ih and str(x.get("info_hash") or "").lower() == ih), None)
            except Exception:
                row = None
            row_cid = str((row or {}).get("wp_path_id") or "")
            row_fid = str((row or {}).get("file_id") or "")
            row_hash = str((row or {}).get("info_hash") or "").lower()
            try:
                v115.call(cookie, client, "fs_delete", cid)
            except Exception:
                pass
            if row and (not row_cid or row_cid == "0") and row_fid:
                # 115 的“任务已存在”记录可能没有 wp_path_id，但带已完成文件 ID/提取码，
                # 完成阶段按 info_hash / file_id 定位，不再依赖空的 task_cid 干等超时。
                if str(row.get("status")) == "-1":
                    _submit_115_delete_task(cookie, client, row_hash or ih)
                    r2, cid2 = _add_new_task()
                    if r2.get("state"):
                        return {"cloud_destination": dict(dest, task_cid=cid2, temp_root_cid=temp_root),
                                "cloud_hash": r2.get("info_hash") or ih}
                    try:
                        v115.call(cookie, client, "fs_delete", cid2)
                    except Exception:
                        pass
                    raise ValueError("115 旧的复用离线任务失败，重新提交失败：" + msg[:100])
                return {"cloud_destination": dict(dest, task_cid=row_cid, cloud_file_id=row_fid),
                        "cloud_hash": row_hash or ih, "reused_existing": True}
            if row and row_cid.isdigit() and row_cid != "0":
                status = str(row.get("status"))
                if status == "-1":
                    # 旧的失败任务：删除旧任务后重试一次。
                    _submit_115_delete_task(cookie, client, row_hash or ih)
                    _safe_delete_115(cookie, client, row_cid)
                    r2, cid2 = _add_new_task()
                    if r2.get("state"):
                        return {"cloud_destination": dict(dest, task_cid=cid2, temp_root_cid=temp_root),
                                "cloud_hash": r2.get("info_hash") or ih}
                    try:
                        v115.call(cookie, client, "fs_delete", cid2)
                    except Exception:
                        pass
                elif status == "2":
                    try:
                        existing_files = _list_115_files(client, row_cid, cookies=cookie)
                    except Exception:
                        # 列目录暂时失败时仍交给完成阶段重试，不贸然删任务重下。
                        existing_files = None
                    if existing_files is None or existing_files:
                        return {"cloud_destination": dict(dest, task_cid=row_cid,
                                                          cloud_file_id=row_fid or None),
                                "cloud_hash": row_hash or ih, "reused_existing": True}
                    # 旧任务已完成但临时目录为空（通常文件已被 move/rename 整理到标准目录）。
                    # 清掉旧任务记录并重新提交；不能复用这个空目录等 30 分钟超时后静默回退。
                    old_hash = ih or row_hash
                    if not old_hash:
                        raise ValueError("115 已有完成的离线任务但临时目录为空，且无法确定 info_hash 重试")
                    try:
                        deleted = v115.call(cookie, client, "clouddownload_task_del", old_hash)
                        if isinstance(deleted, dict) and deleted.get("state") is False:
                            raise ValueError(str(deleted.get("error_msg") or "删除旧离线任务失败"))
                    except Exception as exc:
                        raise ValueError("115 已有完成的离线任务但临时目录为空，清理旧任务失败：" + str(exc)[:100])
                    _safe_delete_115(cookie, client, row_cid)
                    r2, cid2 = _add_new_task()
                    if r2.get("state"):
                        return {"cloud_destination": dict(dest, task_cid=cid2, temp_root_cid=temp_root),
                                "cloud_hash": r2.get("info_hash") or old_hash}
                    try:
                        v115.call(cookie, client, "fs_delete", cid2)
                    except Exception:
                        pass
                    raise ValueError("115 已有完成的离线任务但临时目录为空，重新提交失败：" + msg[:100])
                else:
                    return {"cloud_destination": dict(dest, task_cid=row_cid,
                                                      cloud_file_id=row_fid or None),
                            "cloud_hash": row_hash or ih, "reused_existing": True}
            # 没有 wp_path_id 也没有 file_id：无法定位旧任务目录，删旧任务重提。
            old_hash = (row_hash or ih)
            if old_hash:
                _submit_115_delete_task(cookie, client, old_hash)
            _safe_delete_115(cookie, client, row_cid)
            r2, cid2 = _add_new_task()
            if r2.get("state"):
                return {"cloud_destination": dict(dest, task_cid=cid2, temp_root_cid=temp_root),
                        "cloud_hash": r2.get("info_hash") or old_hash}
            try:
                v115.call(cookie, client, "fs_delete", cid2)
            except Exception:
                pass
            raise ValueError("115 已有离线任务但缺少 wp_path_id，删除旧任务后重新提交失败：" + msg[:100])
        try:
            v115.call(cookie, client, "fs_delete", cid)
        except Exception:
            pass
        raise ValueError("115 未接受离线任务：" + (msg or str(r)[:160]))
    return {"cloud_destination": dict(dest, task_cid=cid, temp_root_cid=temp_root),
            "cloud_hash": r.get("info_hash") or ""}


def _submit_quark(cfg, dest, url):
    cookie = _require_quark_cookie(cfg, dest.get("mount_id"))
    root = str(dest.get("cid") or "0").strip()
    if not root:
        raise ValueError("夸克视频目录无效")
    import secrets
    temp_root = quark_offline.ensure_dir(cookie, root, TEMP_ROOT_NAME)
    pdir = quark_offline.mkdir(cookie, temp_root, "Anifin-" + secrets.token_hex(8))
    try:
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
    except Exception:
        try:
            quark_offline.delete_items(cookie, [pdir])
        except Exception:
            pass
        raise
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
        out = _submit_quark(cfg, dest, url)
    else:
        out = _submit_115(cfg, dest, url)
    saved = (out or {}).get("cloud_destination") or {}
    saved_typ = saved.get("type") or mount_type(cfg, saved.get("mount_id") or "")
    if saved_typ in _PENDING_TEMP_REFS:
        for cid in _dest_ref_ids(saved, _CLOUD_SWEEP_KEYS):
            remember_temp_dir(saved_typ, cid)
    return out


def _completed_115(cfg, task):
    dest = task["cloud_destination"]
    cookie = cookies(cfg, dest["mount_id"])
    client = v115.client(cookie)
    rows = offline_rows(client, cookies=cookie)
    want_cid = str(dest.get("task_cid") or "")
    want_hash = str(task.get("cloud_hash") or "").lower()
    want_file_id = str(dest.get("cloud_file_id") or "")

    def _row_match(r):
        rid = str(r.get("wp_path_id") or "")
        rhash = str(r.get("info_hash") or "").lower()
        rfile = str(r.get("file_id") or "")
        if want_cid and want_cid != "0" and rid == want_cid and (
                not want_hash or not rhash or rhash == want_hash):
            return True
        if want_hash and rhash == want_hash:
            return True
        if want_file_id and rfile == want_file_id:
            return True
        return False

    row = next((r for r in rows if _row_match(r)), None)
    if not row and want_cid in ("", "0"):
        weak = [r for r in rows if str(r.get("wp_path_id") or "") == want_cid]
        if len(weak) == 1:
            row = weak[0]
    if not row and (not want_cid or want_cid == "0") and want_file_id:
        # 旧记录可能已从离线任务列表消失，但已完成文件 ID 仍可直接查询。
        try:
            detail = v115.call(cookie, client, "fs_file", want_file_id).get("data") or {}
            if isinstance(detail, list):
                detail = detail[0] if detail else {}
            if detail and (detail.get("fid") or str(detail.get("fc")) in ("0", "1")):
                row = {"file_id": want_file_id, "status": "2",
                       "info_hash": want_hash, "wp_path_id": want_cid}
        except Exception:
            row = None
    if row and str(row.get("status")) == "-1":
        detail = str(row.get("status_text") or "").strip()
        raise CloudTaskFailed("115 离线任务失败" + (("：" + detail) if detail else ""))
    if row:
        status_text = str(row.get("status_text") or "")
        negative = any(word in status_text for word in (
            "未完成", "无法完成", "不能完成", "没完成",
            "失败", "取消", "中断"))
        completed = False
        try:
            completed = int(float(row.get("status"))) == 2
        except (TypeError, ValueError):
            pass
        if negative:
            completed = False
        elif not completed and status_text and "完成" in status_text:
            completed = True
        try:
            pct = max(0, min(100, int(float(row.get("percentDone") or 0))))
        except (TypeError, ValueError):
            pct = 0
        if completed:
            pct = 100
        elif negative:
            try:
                prev = int(float(task.get("progress") or 0))
            except (TypeError, ValueError):
                prev = 0
            pct = max(0, min(99, prev))
        task["progress"] = pct
        task["cloud_status"] = str(row.get("status"))
        task["progress_text"] = "115 离线下载 %d%%" % pct
        if status_text:
            task["status_text"] = status_text[:80]
    if not row:
        if not want_cid or want_cid == "0":
            raise CloudTaskFailed("115 复用离线任务无法定位 wp_path_id/file_id（任务记录已失效）")
        return None
    if not completed:
        return None
    task["progress"] = 99
    task["progress_text"] = "115 离线已完成，等待定位视频"
    client = v115.client(cookie)
    task_cid = str(dest.get("task_cid") or row.get("wp_path_id") or "")
    if task_cid and task_cid != str(dest.get("task_cid") or ""):
        dest["task_cid"] = task_cid
    if (not task_cid or task_cid == "0") and row.get("file_id"):
        detail = v115.call(cookie, client, "fs_file", str(row["file_id"])).get("data") or {}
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
    if not files and task.get("reused_existing"):
        # 复用的旧离线任务临时目录可能已被整理清空：回读标准目录里是否已有本集真实视频，
        # 有则直接收尾，避免等 30 分钟后再把任务错丢到备用存储。
        try:
            import video_manager
            work = dict(task.get("layout") or {})
            if task.get("work"):
                work.setdefault("id", task.get("work"))
            if task.get("rel"):
                work.setdefault("path", task.get("rel"))
            if task.get("library"):
                work.setdefault("library", task.get("library"))
            hit = video_manager.VideoManager(cfg).find_existing_video(
                dict(dest, type="115"), work, task.get("season"), task.get("ep"),
                task.get("source_title") or task.get("original_name") or task.get("title"))
            if hit:
                files = [{"fid": str(hit.get("fid") or ""),
                          "pc": str(hit.get("pc") or hit.get("fid") or ""),
                          "n": str(hit.get("name") or ""),
                          "s": int(hit.get("size") or 0)}]
        except Exception:
            files = []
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


def _kids115(cookie, mount_id, cid, fresh=False):
    """115 directory listing through the shared short cache + limiter."""
    if fresh:
        cloud_gate.invalidate("115", v115._account_key(cookie))
    return list(v115.list_dir(cookie, str(cid)))


def _forget115(mount_id, cid):
    cloud_gate.invalidate("115")


def _search115(client, cid=None, term=".", limit=100, cookies=""):
    payload = {"search_value": str(term or "."), "limit": int(limit)}
    if cid is not None:
        payload["cid"] = str(cid)
    cookies = cookies or getattr(client, "cookies", "")
    account = (v115._account_key(cookies) if cookies else
               getattr(client, "account_key", None) or ("client:" + str(id(client))))
    r = v115.invoke(account, client, "fs_search", payload)
    data = (r or {}).get("data") or (r or {}).get("list") or []
    return [x for x in data if isinstance(x, dict)]


def _list_115_files(client, cid, cookies=""):
    """用可用的搜索接口列目录内的真实视频文件（目录/0 字节不算）。"""
    import video_manager
    rows = _search115(client, cid=cid, term=".", limit=1000, cookies=cookies)
    out = []
    seen = set()
    for x in rows:
        # fs_search also returns directories. A directory may itself be named
        # "something.mkv" and have a pickcode, but cannot be played; 0 字节文件
        # 同样不是有效视频。统一走 VideoManager 的有效性判定。
        n = str(x.get("n") or "")
        if not n or "/" in n:
            continue
        if not video_manager.is_valid_video_entry("115", x):
            continue
        fid = str(x.get("fid") or "")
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
        if str(key) == "quark" and quark_offline.is_auth_expired_error(exc):
            task["error"] = quark_offline.AUTH_EXPIRED_ERROR
            task["progress_text"] = "夸克网页登录已过期，等待重新扫码"
            raise CloudTaskFailed(quark_offline.AUTH_EXPIRED_ERROR) from exc
        task["error"] = label + " 视频暂不可播放：" + (str(exc)[:160] or type(exc).__name__)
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
        rows = _search115(client, cid=cid, term=".", limit=1000, cookies=cookie)
        folder = next((x for x in rows if not x.get("fid") and
                       str(identifier) in (str(x.get("cid") or ""), str(x.get("pc") or ""))), None)
        if not folder:
            continue
        files = _list_115_files(client, cid, cookies=cookie)
        # A pack may contain multiple episodes; never guess which to play.
        if len(files) == 1:
            return str(files[0].get("pc") or files[0]["fid"])
    return ""


def _115_delete_ok(r):
    """Treat state=True or 115's 'already deleted' as success."""
    if not isinstance(r, dict):
        return True
    if r.get("state") is not False:
        return True
    try:
        errno = int(r.get("errno") or r.get("errcode") or 0)
    except (TypeError, ValueError):
        errno = 0
    if errno == _115_ALREADY_DELETED_ERRNO:
        return True
    return "已删除" in str(r.get("error") or r.get("error_msg") or "")


def _safe_delete_115(cookie, client, cid):
    cid = str(cid or "")
    if not cid.isdigit() or cid == "0":
        return False
    try:
        r = v115.call(cookie, client, "fs_delete", cid)
        return _115_delete_ok(r)
    except Exception:
        return False


_115_ALREADY_DELETED_ERRNO = 231011


def _safe_delete_115_many(cookie, client, cids):
    """Delete 115 dirs one by one.

    Comma-joined ``fs_delete`` calls are unreliable for temp dirs (115 returns
    ``state: False`` / errno 231011 "文件已删除，请勿重复操作" while leaving
    siblings behind), so each id is deleted individually and a failed batch is
    never counted as removed.
    """
    ids = [str(x) for x in (cids or []) if str(x or "").isdigit() and str(x) != "0"]
    removed = 0
    for cid in ids:
        try:
            r = v115.call(cookie, client, "fs_delete", cid)
            if _115_delete_ok(r):
                removed += 1
        except Exception:
            continue
    return removed


_PENDING_TEMP_REFS = {"115": {}, "quark": {}}
_PENDING_TEMP_TTL = 900.0
_TEMP_REFS_LOCK = threading.Lock()
_TERMINAL_TASK_STATUSES = {"failed", "cancelled", "canceled", "done", "completed", "error"}


def remember_temp_dir(typ, cid, now=None):
    """Protect a just-created cloud temp dir until its task is persisted."""
    typ = str(typ or "")
    cid = str(cid or "").strip()
    if typ not in _PENDING_TEMP_REFS or not cid or cid == "0":
        return
    with _TEMP_REFS_LOCK:
        _PENDING_TEMP_REFS[typ][cid] = time.time() if now is None else float(now)


def forget_temp_dir(typ, cid):
    typ = str(typ or "")
    cid = str(cid or "").strip()
    if typ in _PENDING_TEMP_REFS and cid:
        with _TEMP_REFS_LOCK:
            _PENDING_TEMP_REFS[typ].pop(cid, None)


def _pending_temp_refs(typ, now=None):
    now = time.time() if now is None else float(now)
    with _TEMP_REFS_LOCK:
        refs = _PENDING_TEMP_REFS.get(typ) or {}
        for cid in [k for k, ts in refs.items() if now - float(ts or 0) > _PENDING_TEMP_TTL]:
            refs.pop(cid, None)
        return set(refs)


def _task_in_progress(task):
    if not isinstance(task, dict):
        return False
    return str(task.get("status") or "").strip().lower() not in _TERMINAL_TASK_STATUSES


def _cloud_cookie(cfg, typ, mid):
    if typ == "115":
        if mid == "default":
            return ((cfg.get("storage") or {}).get("115") or {}).get("cookies") or ""
        return cookies(cfg, mid)
    if mid == "default":
        return quark_cookie(cfg, None) or ""
    return quark_cookie(cfg, mid) or ""


def _dest_ref_ids(dest, keys):
    out = set()
    for key in keys:
        value = str((dest or {}).get(key) or "").strip()
        if value:
            out.add(value)
    return out


_CLOUD_SWEEP_KEYS = ("task_cid", "task_pdir_fid", "parse_fid", "temp_root_fid",
                     "temp_root_cid", "submit_dir_fid", "submit_fid")
_CLOUD_SWEEP_STATE = {"last": 0.0}
CLOUD_SWEEP_INTERVAL = int(os.environ.get("ANIFIN_CLOUD_SWEEP_INTERVAL", str(30 * 60)))


def _collect_cloud_roots(cfg, tasks=None):
    roots = {}

    def add(dest):
        if not isinstance(dest, dict) or not dest:
            return
        typ = dest.get("type") or mount_type(cfg, dest.get("mount_id") or "")
        if typ not in ("115", "quark"):
            return
        mid = str(dest.get("mount_id") or "default")
        root = str(dest.get("cid") or "")
        if not root:
            return
        troot = str(dest.get("temp_root_cid" if typ == "115" else "temp_root_fid") or "")
        key = (typ, mid, root)
        if troot:
            roots[key] = troot
        else:
            roots.setdefault(key, "")

    for key in ("video_target", "video_fallback_target"):
        add(cfg.get(key))
    for mount in cfg.get("mounts") or []:
        if not isinstance(mount, dict) or mount.get("type") not in ("115", "quark"):
            continue
        mid = str(mount.get("id") or "")
        if mid:
            add({"type": mount["type"], "mount_id": mid,
                 "cid": str(mount.get("root") or "0")})
    storage = cfg.get("storage") or {}
    if (storage.get("115") or {}).get("cookies"):
        add({"type": "115", "mount_id": "default", "cid": "0"})
    if (storage.get("quark") or {}).get("cookies"):
        add({"type": "quark", "mount_id": "default", "cid": "0"})
    for task in list(tasks if tasks is not None else (cfg.get("tasks") or [])) + list(cfg.get("history") or []):
        if isinstance(task, dict) and isinstance(task.get("cloud_destination"), dict):
            add(task["cloud_destination"])
    return roots


def sweep_cloud_temp(cfg, tasks=None, log=None):
    """Delete every Anifin-* temp folder not referenced by an in-progress task.

    Scans both the dedicated ``Anifin临时下载`` root and the configured video
    roots/mount roots (where acceleration or legacy code created ``Anifin-*``
    folders).  There is no age threshold: failed, cancelled, timed-out, empty
    and orphaned folders are removed immediately.
    """
    cfg = cfg or {}
    now = time.time()
    tasks = list(tasks if tasks is not None else (cfg.get("tasks") or []))
    protected = {"115": set(), "quark": set()}
    for typ in protected:
        protected[typ] |= _pending_temp_refs(typ, now)
    for task in tasks:
        if not _task_in_progress(task):
            continue
        dest = task.get("cloud_destination")
        if isinstance(dest, dict):
            typ = dest.get("type") or mount_type(cfg, dest.get("mount_id") or "")
            if typ in protected:
                protected[typ] |= _dest_ref_ids(dest, _CLOUD_SWEEP_KEYS)
        accel = task.get("accel")
        if isinstance(accel, dict):
            cid = str(accel.get("cid") or "").strip()
            if cid:
                protected["115"].add(cid)
    stats = {"115": 0, "quark": 0, "kept": 0, "errors": 0}
    offline_cache = {}
    for (typ, mid, root), known_troot in _collect_cloud_roots(cfg, tasks).items():
        try:
            if typ == "115":
                cookie = _cloud_cookie(cfg, typ, mid)
                if not cookie:
                    continue
                client = v115.client(cookie)
                temp_root = known_troot
                if not temp_root:
                    for entry in v115.list_dir(cookie, root):
                        if str(entry.get("n") or "") == TEMP_ROOT_NAME:
                            temp_root = str(entry.get("cid") or "")
                            break
                if mid not in offline_cache:
                    try:
                        offline_cache[mid] = [
                            str(row.get("wp_path_id") or "")
                            for row in offline_rows(client, cookies=cookie)
                            if str(row.get("wp_path_id") or "")
                            and str(row.get("status")) not in ("-1", "2")
                        ]
                    except Exception:
                        offline_cache[mid] = None
                live_rows = offline_cache[mid]
                if live_rows is None:
                    stats["errors"] += 1
                    continue
                prot = set(protected["115"]) | set(live_rows)
                scan_dirs = []
                if temp_root:
                    scan_dirs.append(temp_root)
                if root and root not in scan_dirs:
                    scan_dirs.append(root)
                doomed = []
                seen = set()
                for parent in scan_dirs:
                    for entry in v115.list_dir(cookie, parent):
                        name = str(entry.get("n") or "")
                        cid = str(entry.get("cid") or "")
                        if not name.startswith("Anifin-") or not cid.isdigit() or cid == "0":
                            continue
                        if cid in (root, temp_root) or cid in seen:
                            continue
                        if cid in prot:
                            stats["kept"] += 1
                            continue
                        seen.add(cid)
                        doomed.append(cid)
                if doomed:
                    stats["115"] += _safe_delete_115_many(cookie, client, doomed)
                    for cid in doomed:
                        forget_temp_dir("115", cid)
            else:
                cookie = _cloud_cookie(cfg, typ, mid)
                if not cookie:
                    continue
                temp_root = known_troot
                if not temp_root:
                    for entry in quark_offline.list_dir(cookie, root).get("files") or []:
                        if entry.get("is_dir") and entry.get("name") == TEMP_ROOT_NAME:
                            temp_root = str(entry.get("fid") or "")
                            break
                scan_dirs = []
                if temp_root:
                    scan_dirs.append(temp_root)
                if root and root not in scan_dirs:
                    scan_dirs.append(root)
                doomed = []
                seen = set()
                for parent in scan_dirs:
                    for entry in quark_offline.list_dir(cookie, parent).get("files") or []:
                        name = str(entry.get("name") or "")
                        fid = str(entry.get("fid") or "")
                        if not entry.get("is_dir") or not name.startswith("Anifin-") or not fid:
                            continue
                        if fid in (root, temp_root) or fid in seen:
                            continue
                        if fid in protected["quark"]:
                            stats["kept"] += 1
                            continue
                        seen.add(fid)
                        doomed.append(fid)
                if doomed and quark_offline.delete_items(cookie, doomed):
                    stats["quark"] += len(doomed)
                    for fid in doomed:
                        forget_temp_dir("quark", fid)
        except Exception as exc:
            stats["errors"] += 1
            if log:
                try:
                    log("清扫网盘临时目录失败：" + str(exc)[:120])
                except Exception:
                    pass
    return stats


def sweep_cloud_temp_if_due(cfg, log=None):
    now = time.time()
    if _CLOUD_SWEEP_STATE["last"] and now - _CLOUD_SWEEP_STATE["last"] < CLOUD_SWEEP_INTERVAL:
        return None
    _CLOUD_SWEEP_STATE["last"] = now
    return sweep_cloud_temp(cfg, log=log)


def cleanup_accel_temp(cfg, task):
    """Delete a stalled-download acceleration folder that a task still tracks."""
    accel = (task or {}).get("accel") if isinstance(task, dict) else None
    if not isinstance(accel, dict):
        return False
    cid = str(accel.get("cid") or "").strip()
    if not cid.isdigit() or cid == "0":
        return False
    mid = str(accel.get("mount_id") or accel.get("active") or "default")
    try:
        cookie = _cloud_cookie(cfg or {}, "115", mid)
        if not cookie:
            return False
        client = v115.client(cookie)
        if not _safe_delete_115(cookie, client, cid):
            return False
        forget_temp_dir("115", cid)
        accel.pop("cid", None)
        return True
    except Exception:
        return False


def cleanup_cloud_temp(cfg, task, force=False):
    """Delete a cloud task's temporary folder.

    ``force`` removes the 115 task folder even when files/subfolders remain
    (terminal failures and post-normalize leftovers); without it the legacy
    empty-only guard is kept.
    """
    dest = task.get("cloud_destination") or {}
    typ = dest.get("type") or mount_type(cfg, dest.get("mount_id") or "")
    if typ == "quark":
        pdir = str(dest.get("task_pdir_fid") or dest.get("parse_fid") or "")
        root = str(dest.get("cid") or "")
        temp_root = str(dest.get("temp_root_fid") or "")
        if not pdir or pdir in (root, temp_root):
            return False
        fids = [pdir]
        parse_fid = str(dest.get("parse_fid") or "")
        if parse_fid and parse_fid not in fids and parse_fid not in (root, temp_root):
            fids.append(parse_fid)
        try:
            cookie = quark_cookie(cfg, dest.get("mount_id"))
            if not cookie:
                return False
            # The task folder only holds downloaded videos (already moved out
            # by normalize); remove it from the dedicated temp tree.
            ok = quark_offline.delete_items(cookie, fids)
            if ok:
                for fid in fids:
                    forget_temp_dir("quark", fid)
            return ok
        except Exception:
            return False
    if typ != "115":
        return False
    cid = str(dest.get("task_cid") or "")
    root = str(dest.get("cid") or "")
    temp_root = str(dest.get("temp_root_cid") or "")
    if not cid.isdigit() or cid == "0" or cid in (root, temp_root):
        return False
    try:
        cookie = cookies(cfg, dest.get("mount_id"))
        client = v115.client(cookie)
        if not force:
            if _list_115_files(client, cid, cookies=cookie):
                return False
            detail = v115.call(cookie, client, "fs_file", cid).get("data") or {}
            if isinstance(detail, list):
                detail = detail[0] if detail else {}
            fc = detail.get("fc")
            if fc is not None and str(fc) != "0":
                return False
        ok = _safe_delete_115(cookie, client, cid)
        if ok:
            forget_temp_dir("115", cid)
        return ok
    except Exception:
        return False


def organize_115_items(cfg, task, work, items, log=None):
    """Normalize all files or raise so the task can be retried."""
    import video_manager
    return video_manager.VideoManager(cfg, log=log).normalize_cloud(
        task, work, items, "115")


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
            cookie = mounts._fill(m).get("cookies", "")
            client = v115.client(cookie)
            result = v115.call(cookie, client, "fs_mkdir", name, pid=parent)
            if not result.get("state"):
                raise ValueError("115 创建目录失败")
    return path + "/" + name


def _existing_video_virtual_base(cfg, target):
    import video_manager
    return video_manager.VideoManager(cfg).target_virtual_base(target)


def _episode_from_video_name(name, movie=False):
    import video_manager
    return video_manager._episode_from_video_name(name, movie)


def _add_existing_video(out, key, name, size, virtual):
    import video_manager
    return video_manager._add_existing_video(out, key, name, size, virtual)


def _scan_115_existing_videos(cfg, target, work, out):
    import video_manager
    vm = video_manager.VideoManager(cfg)
    for rec in vm._iter_115_records(vm.resolve_target(target), work):
        video_manager._add_existing_video(
            out, (rec["season"], rec["episode"]), rec["name"], rec["size"], rec["path"])


def _scan_quark_existing_videos(cfg, target, work, out):
    import video_manager
    vm = video_manager.VideoManager(cfg)
    for rec in vm._iter_quark_records(vm.resolve_target(target), work):
        video_manager._add_existing_video(
            out, (rec["season"], rec["episode"]), rec["name"], rec["size"], rec["path"])


def _scan_local_existing_videos(cfg, target, work, out):
    import video_manager
    vm = video_manager.VideoManager(cfg)
    for rec in vm._iter_local_records(vm.resolve_target(target), work):
        video_manager._add_existing_video(
            out, (rec["season"], rec["episode"]), rec["name"], rec["size"], rec["path"])


def _scan_strm_existing_videos(cfg, work, out):
    import video_manager
    return video_manager.VideoManager(cfg)._scan_strm_existing_videos(work, out)


def existing_video_map(cfg, work):
    """兼容旧接口：委托统一 VideoManager 生成详情页视频映射。"""
    import video_manager
    return video_manager.VideoManager(cfg).existing_video_map(work)
