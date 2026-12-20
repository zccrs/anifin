"""视频存储虚拟路径与网盘任务。"""
import lazy_drive as drive
import mounts
import v115
import vquark

ROOT = "/懒猫网盘"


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
    if row and str(row.get("status")) == "-1":
        raise CloudTaskFailed("115 离线任务失败")
    if not row or str(row.get("status")) != "2":
        return None
    from acceleration import _files
    return list(_files(cookies(cfg, dest["mount_id"]), dest["task_cid"]))
