"""Placeholder (fake) streams must never count as watched.

Real media is in a .strm pointing at /v/...; placeholder streams point at
/v/placeholder/....  Jellyfin clients may mark an episode played after opening
a placeholder; this module clears that state (played flag + position) and
keeps it clear while the file is still a placeholder.
"""
import json
import os
import re
import threading
import time
import urllib.parse

import config as C
import jelly
import placeholder

_LOCK = threading.Lock()
_SCHEDULED = {}


def _jf(cfg):
    jf = cfg.get("jellyfin") or {}
    return (str(jf.get("url") or "")).rstrip("/"), str(jf.get("api_key") or "")


def _local_path(path):
    p = str(path or "")
    for prefix in ("/media/anif/", "/media/anif"):
        if p.startswith(prefix):
            rest = p[len(prefix):].lstrip("/")
            return os.path.join("/data", rest) if rest else "/data"
    return p


def is_placeholder_path(path):
    local = _local_path(path)
    if not local.lower().endswith(".strm"):
        return False
    try:
        with open(local, "rb") as fh:
            data = fh.read(4096)
        return placeholder.is_placeholder_url(data.decode("utf-8", "ignore"))
    except OSError:
        return False


def _users(base, token):
    try:
        _, data = jelly._req(base + "/Users", token)
        return [u for u in (data or []) if isinstance(u, dict) and u.get("Id")]
    except Exception:
        return []


def _item_path(base, token, item_id, uid=""):
    uids = [uid] if uid else [str(u.get("Id")) for u in _users(base, token)]
    for u in uids:
        if not u:
            continue
        try:
            it = jelly.item_with_path(base, token, item_id, u)
            if it and it.get("Path"):
                return it
        except Exception:
            continue
    return {}


def _clear_one(base, token, uid, item_id):
    uidq = urllib.parse.quote(str(uid))
    ok = False
    try:
        code, _ = jelly._req(
            f"{base}/UserPlayedItems/{urllib.parse.quote(str(item_id))}?userId={uidq}",
            token, method="DELETE")
        ok = code in (200, 204)
    except Exception:
        pass
    try:
        body = {"Played": False, "PlaybackPositionTicks": 0, "PlayedPercentage": 0.0,
                "PlayCount": 0, "LastPlayedDate": None}
        code, _ = jelly._req(
            f"{base}/UserItems/{urllib.parse.quote(str(item_id))}/UserData?userId={uidq}",
            token, method="POST", body=body)
        ok = ok or code in (200, 204)
    except Exception:
        pass
    return ok


def clear_item_once(item_id, uid="", require_placeholder=True, log=None):
    """Clear played flag/position for one item. Returns list of users cleared."""
    if not item_id:
        return []
    cfg = C.load()
    base, token = _jf(cfg)
    if not (base and token):
        return []
    users = _users(base, token)
    if not users:
        return []
    ids = [str(u.get("Id")) for u in users if u.get("Id")]
    if uid:
        ids = [uid] if uid in ids else ids
    item = _item_path(base, token, item_id, uid or (ids[0] if ids else ""))
    path = (item or {}).get("Path") or ""
    if require_placeholder and not is_placeholder_path(path):
        return []
    done = []
    for u in ids:
        if _clear_one(base, token, u, item_id):
            done.append(u)
    if done and log:
        try:
            log(f"已清除占位分集播放状态 item={item_id} users={len(done)}")
        except Exception:
            pass
    return done


def item_is_placeholder(item_id, uid=""):
    cfg = C.load()
    base, token = _jf(cfg)
    if not (base and token) or not item_id:
        return False
    item = _item_path(base, token, item_id, uid)
    return is_placeholder_path((item or {}).get("Path"))


def schedule_clear(item_id, uid="", log=None):
    """Schedule repeated clears after a playback event (covers the player's stop/report)."""
    if not item_id:
        return
    now = time.time()
    with _LOCK:
        last = _SCHEDULED.get(str(item_id), 0)
        if now - last < 15:
            return
        _SCHEDULED[str(item_id)] = now
    def _run():
        cfg = C.load()
        base, token = _jf(cfg)
        if not (base and token):
            return
        item = _item_path(base, token, item_id, uid)
        if not is_placeholder_path((item or {}).get("Path")):
            return
        for target in (1, 5, 12, 30, 70):
            delay = target - (time.time() - now)
            if delay > 0:
                time.sleep(delay)
            # Re-check placeholder state at every scheduled clear: the item may
            # have been switched to a real .strm while the player was open, and
            # a real completed playback must not lose its played flag.
            clear_item_once(item_id, uid, require_placeholder=True, log=log)
    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        pass


def clean_placeholder_played(cfg=None, log=None):
    """Scan all users' played episodes/movies and clear those still on placeholder strm."""
    cfg = cfg or C.load()
    base, token = _jf(cfg)
    if not (base and token):
        return 0
    count = 0
    for u in _users(base, token):
        uid = str(u.get("Id") or "")
        if not uid:
            continue
        q = urllib.parse.urlencode({
            "Recursive": "true", "IncludeItemTypes": "Episode,Movie", "Fields": "Path",
            "Filters": "IsPlayed", "Limit": 1000, "EnableImages": "false",
            "EnableTotalRecordCount": "false",
        })
        try:
            _, data = jelly._req(f"{base}/Users/{uid}/Items?{q}", token)
        except Exception:
            continue
        for it in (data or {}).get("Items") or []:
            if not is_placeholder_path(it.get("Path") or ""):
                continue
            if _clear_one(base, token, uid, it.get("Id")):
                count += 1
                if log and count <= 5:
                    try:
                        log(f"清除占位视频已播放状态：{it.get('Name') or it.get('Id')}")
                    except Exception:
                        pass
    return count


def clear_local_path(local_path, log=None):
    """After replacing a placeholder with real strm, clear stale played state for that file."""
    local_norm = os.path.normpath(str(local_path or ""))
    if not local_norm:
        return 0
    cfg = C.load()
    base, token = _jf(cfg)
    if not (base and token):
        return 0
    count = 0
    for u in _users(base, token):
        uid = str(u.get("Id") or "")
        if not uid:
            continue
        q = urllib.parse.urlencode({
            "Recursive": "true", "IncludeItemTypes": "Episode,Movie", "Fields": "Path",
            "Filters": "IsPlayed", "Limit": 1000, "EnableImages": "false",
            "EnableTotalRecordCount": "false",
        })
        try:
            _, data = jelly._req(f"{base}/Users/{uid}/Items?{q}", token)
        except Exception:
            continue
        for it in (data or {}).get("Items") or []:
            if os.path.normpath(_local_path(it.get("Path") or "")) != local_norm:
                continue
            if _clear_one(base, token, uid, it.get("Id")):
                count += 1
    if count and log:
        try:
            log(f"下载完成写入正片后清除旧播放状态：{os.path.basename(local_norm)}")
        except Exception:
            pass
    return count


def loop(log=None):
    try:
        n = clean_placeholder_played(log=log)
        if n and log:
            log(f"占位视频播放状态清理完成：{n} 条")
    except Exception as exc:
        if log:
            try:
                log(f"占位视频播放状态清理失败：{str(exc)[:120]}")
            except Exception:
                pass
    while True:
        time.sleep(20)
        try:
            clean_placeholder_played(log=log)
        except Exception:
            pass
