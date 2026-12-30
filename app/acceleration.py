"""可选的本地下载停滞回退。每个挂载只尝试一次，限定到任务独享的云端目录。"""
import timing
import os
import time
from pathlib import Path
from ipaddress import ip_address
from urllib.parse import urlsplit

import lazy_drive as drive
import proxy
import v115
import video_store


def accounts(cfg):
    default = (cfg.get("storage", {}).get("115") or {}).get("cookies")
    result = {}
    if default:
        result["default"] = ("115 默认账号", default, "0")
    for mount in cfg.get("mounts") or []:
        if mount.get("type") == "115" and (mount.get("cookies") or default):
            result[mount["id"]] = (mount["name"], mount.get("cookies") or default, mount.get("root") or "0")
    # Prefer a saved selection, then a named mount over the login alias.
    order = (cfg.get("acceleration") or {}).get("order") or []
    unique = {}
    for key in [*order, *reversed(result)]:
        if key in result:
            unique.setdefault(v115.account_id(result[key][1]), key)
    return {key: value for key, value in result.items() if key in unique.values()}


def _temp_parent(cfg, client, mid, default_parent, cookies=""):
    target = cfg.get("video_target") or {}
    if not isinstance(target, dict) or not target.get("cid"):
        return str(default_parent or "0")
    try:
        target = video_store.resolve_target(cfg, target)
        if target.get("mount_id") not in (mid, "default", None, ""):
            return str(default_parent or "0")
        return video_store.ensure_115_temp_root(client, target.get("cid"), cookies=cookies)
    except Exception:
        return str(default_parent or "0")


def options(cfg, body):
    if not body.get("enabled"):
        return None
    order = body.get("order")
    minutes = body.get("minutes")
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("停滞时间应为 1 至 1440 分钟")
    if not isinstance(order, list) or not order or any(not isinstance(x, str) or x not in accounts(cfg) for x in order):
        raise ValueError("请先登录并选择支持离线下载的网盘")
    return {"enabled": True, "minutes": minutes, "order": list(dict.fromkeys(order))}


def _files(cookies, cid, depth=0):
    if depth > 6:
        raise ValueError("网盘任务目录层级过深")
    for item in v115.list_dir(cookies, cid):
        name = item.get("n") or ""
        if item.get("fid"):
            if name.lower().endswith(drive.VIDEO) and Path(name).name == name:
                yield item
        elif item.get("cid"):
            yield from _files(cookies, str(item["cid"]), depth + 1)


def _fetch(cookies, item, target, tid, task=None):
    name = item["n"]
    dst = drive.destination_file(target, name, task)
    dst.parent.mkdir(parents=True, exist_ok=True)
    size = int(item.get("s") or 0)
    if not size:
        raise ValueError("网盘文件大小未知")
    if dst.exists():
        raise ValueError("加速目标文件已存在")
    response, _ = proxy.open_stream(cookies, str(item.get("pc") or item["fid"]))
    with response, dst.open("xb") as out:
        try:
            deadline = time.monotonic() + timing.seconds("transfer_seconds")
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                if time.monotonic() > deadline or out.tell() + len(chunk) > size:
                    raise ValueError("下载超时或文件过大")
                out.write(chunk)
            if out.tell() != size:
                raise ValueError("网盘视频不完整")
            out.flush()
            os.fsync(out.fileno())
        except Exception:
            dst.unlink(missing_ok=True)
            raise
    key = os.urandom(24).hex()
    drive.save_private(key, [target["uid"], str(dst.relative_to(drive.ROOT / target["uid"]))])
    return dst.name if task and task.get("layout") else name, key


def attempt(cfg, task, result, now=None):
    opt = cfg.get("acceleration") or {}
    if task.get("retrieved"):
        return task["retrieved"]
    if not opt.get("enabled"):
        return []
    state = task.setdefault("accel", {"tried": []})
    now = int(time.time()) if now is None else now
    size = int(result.get("downloaded_bytes") or 0)
    if result.get("status") not in ("waiting", "downloading") or size != state.get("bytes"):
        state.update(since=now, bytes=size)
        return []
    wait = opt["minutes"] * 60
    if now - state["since"] < wait:
        return []
    source = result.get("source") or ""
    if not source.startswith(("magnet:?", "ed2k://", "https://", "http://", "ftp://")):
        return []
    if source.startswith(("http:", "https:", "ftp:")):
        parsed = urlsplit(source)
        host = parsed.hostname or ""
        if parsed.username or "." not in host or host.endswith((".local", ".lzcapp", ".lzcx")):
            return []
        try:
            if not ip_address(host).is_global:
                return []
        except ValueError:
            pass
    available = accounts(cfg)
    active = state.get("active")
    if active and (active not in available or active not in opt["order"]):
        old_cid = str(state.get("cid") or "")
        old_mid = active
        if old_cid.isdigit() and old_cid != "0" and old_mid in available:
            try:
                old_cookie = available[old_mid][1]
                old_client = v115.client(old_cookie)
                v115.call(old_cookie, old_client, "fs_delete", old_cid)
                video_store.forget_temp_dir("115", old_cid)
            except Exception:
                pass
        state.pop("active", None)
        state.pop("cid", None)
        active = None
    for mid in opt["order"]:
        if mid not in available or (not active and mid in state["tried"]) or (active and mid != active):
            continue
        label, cookies, parent = available[mid]
        try:
            if not active:
                state["tried"].append(mid)
            client = v115.client(cookies)
            if not active:
                folder = "Anifin-temp-" + os.urandom(10).hex()
                parent = _temp_parent(cfg, client, mid, parent, cookies=cookies)
                made = v115.call(cookies, client, "fs_mkdir", folder, pid=parent)
                cid = str(made.get("cid") or "")
                if not made.get("state") or not cid.isdigit() or cid == "0":
                    raise ValueError("无法创建临时目录")
                r = v115.call(cookies, client, "clouddownload_task_add_url",
                              {"url":source, "wp_path_id":cid})
                if not r.get("state"):
                    raise ValueError("网盘未接受任务")
                state.update(active=mid, mount_id=mid, cid=cid, folder=folder,
                             last=now, percent=0,
                             cloud_hash=r.get("info_hash") or task.get("hash") or "")
                video_store.remember_temp_dir("115", cid)
                task["accel_message"] = label + " 离线下载中（云端临时目录：" + folder + "）"
                return []
            rows = video_store.offline_rows(client, cookies=cookies)
            row = next((r for r in rows if
                        (state["cloud_hash"] and str(r.get("info_hash") or "").lower() == state["cloud_hash"].lower())
                        or r.get("url") == source or str(r.get("wp_path_id")) == state["cid"]), {})
            percent = float(row.get("percentDone") or 0)
            if percent > state["percent"]:
                state.update(last=now, percent=percent)
            if str(row.get("status")) == "-1" or (now - state["last"] >= wait and percent < 100 and str(row.get("status")) != "2"):
                raise ValueError("网盘离线失败或停滞")
            if percent < 100 and str(row.get("status")) != "2":
                return []
            items = list(_files(cookies, state["cid"]))
            if not items:
                if now - state["last"] >= wait:
                    raise ValueError("临时目录中未找到视频")
                return []
            videos = [_fetch(cookies, item, task["destination"], task["downloader_id"],
                             task if len(items) == 1 else None) for item in items]
            cleaned = False
            try:
                cid = str(state.get("cid") or "")
                if cid.isdigit() and cid != "0":
                    v115.call(cookies, client, "fs_delete", cid)
                    video_store.forget_temp_dir("115", cid)
                    state.pop("cid", None)
                    cleaned = True
            except Exception as exc:
                task["accel_cleanup_error"] = str(exc)[:120]
            task["retrieved"] = videos
            task["accel_message"] = (label + " 已取回本地，云端临时目录 " + state["folder"] +
                                     (" 已清理" if cleaned else " 需手动清理"))
            try:
                drive.call(drive.ticket(task["destination"]["uid"]), "control_download_tasks",
                           ids=[task["downloader_id"]], action="pause")
            except Exception:
                task["accel_message"] += "，请检查原下载任务"
            task["status"] = "completed"
            return videos
        except Exception:
            temp_cid = str(locals().get("cid") or state.get("cid") or "")
            client_obj = locals().get("client")
            if client_obj is not None and temp_cid.isdigit() and temp_cid != "0":
                try:
                    v115.call(cookies, client_obj, "fs_delete", temp_cid)
                    video_store.forget_temp_dir("115", temp_cid)
                except Exception:
                    pass
            state.pop("active", None)
            state.pop("cid", None)
            active = None
            task["accel_message"] = label + " 加速失败"
    task["accel_message"] = "所选网盘均未完成，继续本地下载"
    return []
