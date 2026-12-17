"""Jellyfin 极简客户端：连通性测试 / 全库刷新 / 按名刷新"""
import json, urllib.parse, urllib.request


def _req(url, token, method="GET", body=None, timeout=40):
    # Jellyfin 12.x 只认 Authorization: MediaBrowser Token=...（X-Emby-Token 会 401）
    hdr = {"Authorization": 'MediaBrowser Token="%s"' % token,
           "X-Emby-Token": token, "Accept": "application/json"}
    data = None
    if body is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    rq = urllib.request.Request(url, data=data, headers=hdr, method=method)
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode("utf-8", "replace"))


def ping(url, token):
    base = url.rstrip("/")
    try:
        c, d = _req(base + "/System/Info", token)
        return {"ok": True, "server": (d or {}).get("ServerName"), "version": (d or {}).get("Version")}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def libraries(url, token, user_id=""):
    base = url.rstrip("/")
    try:
        if user_id:
            c, d = _req(f"{base}/Users/{user_id}/Views", token)
        else:
            c, d = _req(base + "/Library/VirtualFolders", token)
        return {"ok": True, "items": [{"Name": x.get("Name"), "Id": x.get("Id")} for x in (d or [])]}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def refresh_all(url, token):
    base = url.rstrip("/")
    c, _ = _req(base + "/Library/Refresh", token, method="POST", body={})
    return {"ok": c in (200, 204), "code": c}


# ---------------- 片头片尾（媒体分段） ----------------
def find_series(url, token, title, year=""):
    """按标题在 Jellyfin 里找 Series"""
    base = url.rstrip("/")
    q = urllib.parse.urlencode({"searchTerm": title, "IncludeItemTypes": "Series",
                                "Recursive": "true", "Limit": 5, "Fields": "ProductionYear"})
    c, d = _req(f"{base}/Items?{q}", token)
    items = (d or {}).get("Items") or []
    if not items:
        return None
    for it in items:
        if year and str(it.get("ProductionYear") or "") == str(year):
            return it
    return items[0]


def series_episodes(url, token, series_id):
    base = url.rstrip("/")
    q = urllib.parse.urlencode({"UserId": "", "Fields": "Path"})
    c, d = _req(f"{base}/Shows/{series_id}/Episodes?{q}", token)
    return (d or {}).get("Items") or []


def media_segments(url, token, item_id):
    base = url.rstrip("/")
    try:
        c, d = _req(f"{base}/MediaSegments/{item_id}", token)
    except Exception:
        return []
    return (d or {}).get("Items") or []


def work_segments(url, token, title, year=""):
    """返回 {episode_name: [{type, start, end}]}"""
    ser = find_series(url, token, title, year)
    if not ser:
        return {"ok": False, "error": "Jellyfin 里没找到该剧集"}
    eps = series_episodes(url, token, ser["Id"])
    out = []
    for e in eps:
        segs = media_segments(url, token, e["Id"])
        out.append({"name": e.get("Name") or "",
                    "season": e.get("ParentIndexNumber"), "ep": e.get("IndexNumber"),
                    "segments": [{"type": sg.get("Type"),
                                  "start": round((sg.get("StartTicks") or 0) / 1e7, 1),
                                  "end": round((sg.get("EndTicks") or 0) / 1e7, 1)}
                                 for sg in segs]})
    return {"ok": True, "series": ser.get("Name"), "series_id": ser["Id"], "episodes": out}


def task_by_key(url, token, key_partial="MediaSegments"):
    base = url.rstrip("/")
    c, d = _req(base + "/ScheduledTasks", token)
    for t in d or []:
        if key_partial.lower() in (str(t.get("Key") or "") + str(t.get("Name") or "")).lower():
            return t
    return None


def run_task(url, token, task_id):
    base = url.rstrip("/")
    c, _ = _req(base + f"/ScheduledTasks/Running/{task_id}", token, method="POST", body={})
    return {"ok": c in (200, 204), "code": c}


# ---------------- 账号管理（仅新建 / 删除） ----------------
def list_users(url, token):
    base = url.rstrip("/")
    c, d = _req(base + "/Users", token)
    out = []
    for u in (d or []):
        pol = u.get("Policy") or {}
        out.append({"id": u.get("Id"), "name": u.get("Name"),
                    "admin": bool(pol.get("IsAdministrator")),
                    "disabled": bool(pol.get("IsDisabled"))})
    return {"ok": True, "users": out}


def create_user(url, token, name, password=""):
    base = url.rstrip("/")
    if not (name or "").strip():
        return {"ok": False, "error": "用户名不能为空"}
    c, d = _req(base + "/Users/New", token, method="POST",
                body={"Name": name.strip(), "Password": password or ""})
    return {"ok": True, "user": {"id": (d or {}).get("Id"), "name": (d or {}).get("Name")}}


def delete_user(url, token, user_id):
    base = url.rstrip("/")
    if not user_id:
        return {"ok": False, "error": "缺少用户 ID"}
    c, _ = _req(base + f"/Users/{user_id}", token, method="DELETE")
    return {"ok": c in (200, 204), "code": c}
