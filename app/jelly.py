"""Jellyfin 极简客户端：连通性测试 / 全库刷新 / 按名刷新"""
import timing
import json, os, threading, time, urllib.error, urllib.parse, urllib.request

_refresh_lock = threading.Lock()
_refresh_last = {}
_REFRESH_COALESCE_SECONDS = 60


def _refresh_scan_state(url, token):
    """Return (running, known) for Jellyfin's full library scan task."""
    try:
        _code, tasks = _req(url.rstrip("/") + "/ScheduledTasks", token)
    except Exception:
        return False, False
    if not isinstance(tasks, list):
        return False, False
    found = False
    for task in tasks:
        if not isinstance(task, dict):
            continue
        identity = (str(task.get("Key") or "") + " "
                    + str(task.get("Name") or "")).lower()
        if "refreshlibrary" not in identity and "scanning" not in identity:
            continue
        state = str(task.get("State") or "").lower()
        if state == "running":
            return True, True
        if state != "idle":
            # Missing/unrecognized state is not evidence that no scan is active.
            return False, False
        found = True
    # Missing task means the status is unknown; fail closed rather than risk
    # cancelling a scan that this Jellyfin instance labels differently.
    return False, found


def _req(url, token, method="GET", body=None, timeout=None):
    # Jellyfin 12.x 只认 Authorization: MediaBrowser Token=...（X-Emby-Token 会 401）
    hdr = {"Authorization": 'MediaBrowser Token="%s"' % token,
           "X-Emby-Token": token, "Accept": "application/json"}
    data = None
    if body is not None:
        hdr["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    rq = urllib.request.Request(url, data=data, headers=hdr, method=method)
    with urllib.request.urlopen(rq, timeout=timeout or timing.seconds("cloud_seconds")) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode("utf-8", "replace"))


def ping(url, token):
    base = url.rstrip("/")
    try:
        c, d = _req(base + "/System/Info", token)
        return {"ok": True, "server": (d or {}).get("ServerName"), "version": (d or {}).get("Version")}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def list_plugins(url, token):
    try:
        _, data = _req(url.rstrip("/") + "/Plugins", token)
        return {"ok": True, "items": data if isinstance(data, list) else []}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def libraries(url, token, user_id=""):
    base = url.rstrip("/")
    try:
        if user_id:
            c, d = _req(f"{base}/Users/{user_id}/Views", token)
        else:
            c, d = _req(base + "/Library/VirtualFolders", token)
        arr = d.get("Items") if isinstance(d, dict) else (d or [])
        return {"ok": True, "items": [{"Name": x.get("Name"), "Id": x.get("Id") or x.get("ItemId")}
                                      for x in (arr or []) if isinstance(x, dict)]}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def refresh_all(url, token):
    base = url.rstrip("/")
    now = time.monotonic()
    with _refresh_lock:
        last = _refresh_last.get(base, 0)
        if last and now - last < _REFRESH_COALESCE_SECONDS:
            return {"ok": True, "coalesced": True}
        running, known = _refresh_scan_state(base, token)
        if running:
            return {"ok": True, "skipped": True, "reason": "refresh_library_running"}
        if not known:
            # Keep fail-closed behavior observable so an operator can repair
            # Jellyfin task permissions or version compatibility.
            _log_refresh_warning("scheduled_tasks_unavailable_or_unrecognized")
            return {"ok": False, "skipped": True,
                    "reason": "refresh_library_state_unknown"}
        c, _ = _req(base + "/Library/Refresh", token, method="POST", body={})
        if c in (200, 204):
            _refresh_last[base] = time.monotonic()
        return {"ok": c in (200, 204), "code": c}


def _log_refresh_warning(reason):
    try:
        import main as _main
        _main.log("Jellyfin 全库刷新未执行：无法确认 RefreshLibrary 扫描状态；"
                  f"原因={reason}。请检查 ScheduledTasks 权限和任务名称")
    except Exception:                               # noqa: BLE001
        pass


def media_updated(url, token, updates, update_type="Modified"):
    """Report changed media paths so Jellyfin refreshes only those directories.

    Jellyfin ignores UpdateType and re-reads each path; the important part is
    sending the specific directory/file instead of /Library/Refresh.
    """
    base = url.rstrip("/")
    items = []
    for update in updates or []:
        if isinstance(update, dict):
            path = str(update.get("Path") or update.get("path") or "").strip()
            utype = str(update.get("UpdateType") or update.get("update_type")
                        or update_type)
        else:
            path = str(update or "").strip()
            utype = str(update_type)
        if not path:
            continue
        items.append({"Path": path, "UpdateType": utype})
    if not items:
        return {"ok": True, "code": 204, "count": 0}
    try:
        c, _ = _req(base + "/Library/Media/Updated", token, method="POST",
                    body={"Updates": items})
        return {"ok": c in (200, 204), "code": c, "count": len(items)}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120], "count": len(items)}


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


def trigger_media_segments_scan(url, token, log=None):
    """触发 Jellyfin 的片头片尾（MediaSegments）扫描任务；兼容 IntroSkipper 任务名。"""
    t = task_by_key(url, token, "MediaSegments") or task_by_key(url, token, "IntroSkipper")
    if not t:
        return {"ok": False, "error": "找不到媒体分段扫描任务"}
    r = run_task(url, token, t["Id"])
    out = {"ok": bool(r.get("ok")), "task": t.get("Name"), "task_id": t.get("Id"),
           "code": r.get("code")}
    if log:
        log(f"触发媒体分段扫描 {t.get('Name')} → {out}")
    return out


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
    uid = (d or {}).get("Id")
    # 新用户默认也关闭服务端音视频转码，只直出视频流由客户端处理。
    if uid:
        try:
            pol = dict((d or {}).get("Policy") or {})
            if any(pol.get(k) != v for k, v in NO_TRANSCODE_POLICY.items()):
                pol.update(NO_TRANSCODE_POLICY)
                _req(base + f"/Users/{uid}/Policy", token, method="POST", body=pol)
        except Exception:                           # noqa: BLE001
            pass
    return {"ok": True, "user": {"id": uid, "name": (d or {}).get("Name")}}


# 与自建 Jellyfin 一致：服务端不做音视频转码，只直出/remux 原始流，让客户端自行解码。
NO_TRANSCODE_POLICY = {
    "EnableVideoPlaybackTranscoding": False,
    "EnableAudioPlaybackTranscoding": False,
    "ForceRemoteSourceTranscoding": False,
}


def disable_transcoding(url, token):
    """把内嵌 Jellyfin 所有用户的视频/音频转码关闭，并回读确认。"""
    base = url.rstrip("/")
    c, users = _req(base + "/Users", token)
    if c != 200 or not isinstance(users, list):
        return {"ok": False, "error": "列出用户失败", "changed": []}
    changed, failed = [], []
    for u in users:
        uid = u.get("Id")
        if not uid:
            continue
        pol = dict(u.get("Policy") or {})
        if all(pol.get(k) == v for k, v in NO_TRANSCODE_POLICY.items()):
            continue
        pol.update(NO_TRANSCODE_POLICY)
        try:
            rc, _ = _req(base + f"/Users/{uid}/Policy", token, method="POST", body=pol)
            if rc in (200, 204):
                changed.append(u.get("Name") or uid)
            else:
                failed.append(u.get("Name") or uid)
        except Exception:                           # noqa: BLE001
            failed.append(u.get("Name") or uid)
    remaining = []
    try:
        _, after = _req(base + "/Users", token)
        for u in (after or []) if isinstance(after, list) else []:
            pol = u.get("Policy") or {}
            if any(pol.get(k) != v for k, v in NO_TRANSCODE_POLICY.items()):
                remaining.append(u.get("Name") or u.get("Id"))
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": "回读失败 " + str(e)[:80],
                "changed": changed, "failed": failed}
    return {"ok": not failed and not remaining, "changed": changed,
            "failed": failed, "remaining": remaining, "users": len(users)}


def delete_user(url, token, user_id):
    base = url.rstrip("/")
    if not user_id:
        return {"ok": False, "error": "缺少用户 ID"}
    c, _ = _req(base + f"/Users/{user_id}", token, method="DELETE")
    return {"ok": c in (200, 204), "code": c}


# ---------------- 内嵌 Jellyfin 自动初始化 ----------------
def public_info(url):
    base = url.rstrip("/")
    rq = urllib.request.Request(base + "/System/Info/Public",
                                headers={"Accept": "application/json"})
    return json.loads(urllib.request.urlopen(rq, timeout=timing.seconds("network_seconds")).read() or b"{}")


def _post(url, body=None):
    data = json.dumps(body or {}).encode()
    rq = urllib.request.Request(url, data=data, method="POST",
                                headers={"Content-Type": "application/json",
                                         "Accept": "application/json"})
    with urllib.request.urlopen(rq, timeout=timing.seconds("network_seconds")) as r:
        raw = r.read()
        return r.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw)


def setup_wizard(url, ui_culture="zh-CN", country="CN", language="zh",
                 admin_name="anifin", admin_password=""):
    """走完 Jellyfin 首次启动向导：配置语言地区 → 建管理员 → 完成（404 时短重试，避免服务刚启动时序问题）"""
    import time as _t
    import urllib.error as _ue
    base = url.rstrip("/")
    # Jellyfin 12 initializes its first user in GET /Startup/User.
    # POST only updates an existing user and returns 404 if none exists.
    rq = urllib.request.Request(base + "/Startup/User", headers={"Accept": "application/json"})
    for attempt in range(60):
        try:
            with urllib.request.urlopen(rq, timeout=timing.seconds("network_seconds")) as response:
                response.read()
            break
        except _ue.HTTPError as e:
            if e.code in (404, 502, 503, 504) and attempt < 59:
                _t.sleep(2)
                continue
            raise RuntimeError(f"Startup/User 初始化失败 HTTP {e.code} {e.reason}") from e
        except _ue.URLError:
            if attempt == 59:
                raise
            _t.sleep(2)
    steps = [("Configuration", "/Startup/Configuration",
              {"UICulture": ui_culture, "MetadataCountryCode": country,
               "PreferredMetadataLanguage": language}),
             ("User", "/Startup/User", {"Name": admin_name, "Password": admin_password}),
             ("Complete", "/Startup/Complete", {})]
    codes = []
    user = None
    for name, path, body in steps:
        last = ""
        max_try = 3 if name == "User" else 30
        for attempt in range(max_try):
            try:
                c, r = _post(base + path, body)
            except _ue.HTTPError as e:
                last = f"HTTP {e.code} {e.reason}"
                if e.code in (404, 502, 503, 504) and attempt < max_try - 1:
                    _t.sleep(1.0)
                    continue
                if name == "User" and e.code == 403:
                    # 用户已经建好（重复初始化），继续 Complete
                    codes.append(200)
                    break
                raise RuntimeError(f"Startup/{name} 失败 {last}")
            if c in (200, 204):
                codes.append(c)
                if name == "User" and isinstance(r, dict):
                    user = r.get("Name")
                break
            last = f"HTTP {c}"
            if c == 404 and attempt < max_try - 1:
                _t.sleep(1.0)
                continue
            if name == "User" and c == 403:
                codes.append(200)
                break
            raise RuntimeError(f"Startup/{name} 失败 {last}")
        else:
            raise RuntimeError(f"Startup/{name} 失败 {last}")
    return {"ok": len(codes) == 3, "codes": codes, "user": user}


def complete_wizard(url):
    base = url.rstrip("/")
    for attempt in range(20):
        try:
            c, _ = _post(base + "/Startup/Complete", {})
            if c in (200, 204):
                return {"ok": True, "code": c}
        except urllib.error.HTTPError as e:
            if e.code == 404 and attempt < 19:
                time.sleep(1.0)
                continue
            return {"ok": False, "code": e.code}
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": str(e)[:100]}
        time.sleep(1.0)
    return {"ok": False, "code": 404}


def book_library(url, token, name, path, collection_type="tvshows", owned_root=None,
                 timeout=None):
    """创建媒体库，已有库通过增减路径校正，保留库 ID 和用户设置。"""
    base = url.rstrip("/")
    paths = [path] if isinstance(path, str) else list(path)
    roots = []
    if owned_root:
        vals = [owned_root] if isinstance(owned_root, (str, bytes)) else list(owned_root)
        roots = [os.path.normpath(str(x)) for x in vals if x]
    c, libs = _req(base + "/Library/VirtualFolders", token, timeout=timeout)
    wanted = {os.path.normpath(x) for x in paths}
    for lib in (libs or []):
        if (lib.get("Name") or "") != name:
            continue
        old = [os.path.normpath(x) for x in (lib.get("Locations") or [])]
        if roots:
            def _owned(p):
                for r in roots:
                    try:
                        if os.path.commonpath([p, r]) == r:
                            return True
                    except ValueError:
                        continue
                return False
            if any(not _owned(p) for p in old):
                raise ValueError("同名媒体库的路径不属于当前应用")
        want = [os.path.normpath(x) for x in paths]
        if set(old) == set(want):
            return {"ok": True, "existed": True}
        if not want:
            return {"ok": False, "error": "媒体库路径不能为空"}
        # 先添加再移除，避免库在同步过程中没有可用路径。
        for p in want:
            if p not in old:
                _req(base + "/Library/VirtualFolders/Paths?refreshLibrary=false", token,
                     method="POST", body={"Name": name, "Path": p}, timeout=timeout)
        for p in old:
            if p not in want:
                q = urllib.parse.urlencode({"name": name, "path": p, "refreshLibrary": "false"})
                _req(base + "/Library/VirtualFolders/Paths?" + q, token,
                     method="DELETE", timeout=timeout)
        return {"ok": True, "existed": True, "paths": len(want)}
    # Library creation is part of a batched sync.  Let the caller trigger one
    # full refresh after every collection and path has been configured.
    pairs = [("name", name), ("collectionType", collection_type), ("refreshLibrary", "false")]
    pairs += [("paths", x) for x in paths]
    q = urllib.parse.urlencode(pairs)
    c, _ = _req(base + "/Library/VirtualFolders?" + q, token, method="POST", body={},
                timeout=timeout)
    return {"ok": c in (200, 204), "code": c, "paths": len(paths)}


def disable_automatic_series_grouping(url, token, name):
    """Disable cross-folder series merging for one library, preserving its other options."""
    base = url.rstrip("/")
    endpoint = base + "/Library/VirtualFolders/LibraryOptions"
    try:
        code, folders = _req(base + "/Library/VirtualFolders", token)
        if code != 200 or not isinstance(folders, list):
            return {"ok": False, "error": "无法读取媒体库选项"}
        folder = next((item for item in folders
                       if isinstance(item, dict) and item.get("Name") == name), None)
        options = (folder or {}).get("LibraryOptions")
        if not isinstance(options, dict):
            return {"ok": False, "error": "找不到媒体库选项：" + str(name)}
        library_id = str((folder or {}).get("ItemId") or (folder or {}).get("Id") or "")
        if not library_id:
            return {"ok": False, "error": "媒体库缺少 ItemId：" + str(name)}
        if options.get("EnableAutomaticSeriesGrouping") is False:
            return {"ok": True, "changed": False, "options": options}
        options["EnableAutomaticSeriesGrouping"] = False
        code, _ = _req(endpoint, token, method="POST",
                       body={"Id": library_id, "LibraryOptions": options})
        return {"ok": code in (200, 204), "changed": code in (200, 204),
                "options": options, "code": code}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:120]}


def reset_password(url, token, user_id, new_password):
    base = url.rstrip("/")
    try:
        c, _ = _req(base + f"/Users/{user_id}/Password", token, method="POST",
                    body={"CurrentPw": "", "NewPw": new_password})
        return {"ok": c in (200, 204), "code": c}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def ensure_admin(url, token, admin_name="anifin", new_password=""):
    """确保内嵌 Jellyfin 存在可用管理员：存在则重置密码，不存在则创建并设为管理员。"""
    base = url.rstrip("/")
    try:
        c, users = _req(base + "/Users", token)
        users = users if isinstance(users, list) else []
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": "列出用户失败 " + str(e)[:100]}
    u = next((x for x in users if str(x.get("Name") or "") == admin_name), None)
    created = False
    if not u:
        try:
            c, u = _req(base + "/Users/New", token, method="POST", body={"Name": admin_name})
            if not isinstance(u, dict) or not u.get("Id"):
                return {"ok": False, "error": "创建管理员失败 " + str(u)[:100]}
            created = True
        except Exception as e:                      # noqa: BLE001
            return {"ok": False, "error": "创建管理员异常 " + str(e)[:100]}
    uid = u.get("Id")
    r = reset_password(url, token, uid, new_password)
    if not r.get("ok"):
        return {"ok": False, "error": "重置管理员密码失败 " + str(r)[:100]}
    if created or not ((u.get("Policy") or {}).get("IsAdministrator")):
        try:
            pol = dict(u.get("Policy") or {})
            pol.update({"IsAdministrator": True, "EnableAllFolders": True,
                        "EnableRemoteAccess": True, "EnableContentDownloading": True,
                        **NO_TRANSCODE_POLICY})
            _req(base + f"/Users/{uid}/Policy", token, method="POST", body=pol)
            # 确保用户能看到所有媒体库（EnabledFolders 空 = 全部）
        except Exception as e:
            return {"ok": False, "error": "设置管理员权限失败 " + str(e)[:100]}
    try:
        _, confirmed = _req(base + "/Users", token)
        actual = next((x for x in confirmed if x.get("Id") == uid), None) if isinstance(confirmed, list) else None
        if not actual or not (actual.get("Policy") or {}).get("IsAdministrator"):
            return {"ok": False, "error": "管理员回读验证失败"}
    except Exception as e:
        return {"ok": False, "error": "管理员回读失败 " + str(e)[:100]}
    return {"ok": True, "user": admin_name, "user_id": uid, "password": new_password,
            "created": created, "reset": True}


def authenticate(url, username, password):
    base = url.rstrip("/")
    hdr = {"Content-Type": "application/json",
           "Authorization": 'MediaBrowser Client="anifin", Device="anifin-srv", DeviceId="anifin-srv", Version="1.0.0"'}
    import json as _j
    import urllib.request as _u
    rq = _u.Request(base + "/Users/AuthenticateByName",
                    data=_j.dumps({"Username": username, "Pw": password}).encode(),
                    headers=hdr, method="POST")
    try:
        with _u.urlopen(rq, timeout=timing.seconds("network_seconds")) as r:
            d = _j.loads(r.read())
            return {"ok": True, "token": d.get("AccessToken"), "userId": (d.get("User") or {}).get("Id")}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def ensure_api_key(url, access_token):
    """通过 Jellyfin API 创建或复用 Anifin 专用密钥。"""
    base = url.rstrip("/")
    try:
        def existing_key():
            _, data = _req(base + "/Auth/Keys", access_token)
            for item in (data or {}).get("Items", []):
                key = item.get("AccessToken")
                if item.get("AppName") == "Anifin" and key and ping(base, key).get("ok"):
                    return key
            return ""
        key = existing_key()
        if not key:
            _req(base + "/Auth/Keys?app=Anifin", access_token, method="POST")
            key = existing_key()
        if key:
            return {"ok": True, "key": key}
        return {"ok": False, "error": "Jellyfin 未返回 API Key"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def set_base_url(url, token, base_path="/jellyfin"):
    base = url.rstrip("/")
    c, cfg = _req(f"{base}/System/Configuration/network", token)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": "读不到网络配置"}
    if (cfg.get("BaseUrl") or "").rstrip("/") == base_path.rstrip("/"):
        return {"ok": True, "changed": False}
    cfg["BaseUrl"] = base_path
    c2, _ = _req(f"{base}/System/Configuration/network", token, method="POST", body=cfg)
    return {"ok": c2 in (200, 204), "changed": True, "code": c2}


MANAGED_LIB_PREFIX = "Anifin·"


def managed_library_name(name):
    """应用管理的 Jellyfin 资源库统一用 Anifin· 前缀（Jellyfin 库名不接受 /），方便与用户自建库区分。"""
    n = str(name or "")
    if n == "动漫":
        n = "追番"
    if n.startswith(MANAGED_LIB_PREFIX) or n.startswith("Anifin/") or n.startswith("Anifin "):
        return n
    return MANAGED_LIB_PREFIX + n


MANAGED_ALIASES = {
    "Anifin·追番": ["Anifin·追番", "Anifin 追番", "Anifin/追番", "Anifin 动漫", "Anifin/动漫", "Anifin 动漫2", "动漫"],
    "Anifin·新番点播": ["Anifin·新番点播", "Anifin 新番点播", "Anifin/新番点播", "Anifin 新番点播2", "新番点播"],
    "Anifin·电视剧": ["Anifin·电视剧", "Anifin 电视剧", "Anifin/电视剧", "Anifin 电视剧2", "电视剧"],
    "Anifin·电影": ["Anifin·电影", "Anifin 电影", "Anifin/电影", "Anifin 电影2", "电影"],
}


def rename_library(url, token, old_name, new_name):
    """重命名 Jellyfin 资源库（Library/VirtualFolders/Name）。返回 {ok, code, error}。"""
    base = url.rstrip("/")
    q = urllib.parse.urlencode({"name": old_name, "newName": new_name})
    try:
        c, _ = _req(f"{base}/Library/VirtualFolders/Name?{q}", token, method="POST", body={})
        return {"ok": c in (200, 204), "code": c}
    except urllib.error.HTTPError as e:
        return {"ok": False, "code": e.code, "error": str(e)[:120]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def delete_library(url, token, name, refresh=False):
    base = url.rstrip("/")
    q = urllib.parse.urlencode({"name": name, "refreshLibrary": str(bool(refresh)).lower()})
    try:
        c, _ = _req(f"{base}/Library/VirtualFolders?{q}", token, method="DELETE")
        return {"ok": c in (200, 204), "code": c}
    except urllib.error.HTTPError as e:
        return {"ok": False, "code": e.code, "error": str(e)[:120]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def normalize_managed_libraries(url, token, log=None):
    """Rename only explicitly prefixed libraries; preserve IDs and never delete libraries."""
    try:
        code, libs = _req(url.rstrip("/") + "/Library/VirtualFolders", token)
    except Exception as exc:
        return {"error": str(exc)[:120]}
    if code >= 300 or not isinstance(libs, list):
        return {"error": "读取媒体库失败"}
    names = {x.get("Name") for x in libs if isinstance(x, dict)}
    out = {"renamed": [], "conflicts": []}
    for target in ("追番", "电视剧", "电影", "我的追番", "我的电视剧", "我的电影", "新番点播"):
        for old in ("Anifin·" + target, "Anifin " + target, "Anifin/" + target):
            if old not in names:
                continue
            if target in names:
                out["conflicts"].append([old, target])
                continue
            result = rename_library(url, token, old, target)
            if result.get("ok"):
                names.remove(old)
                names.add(target)
                out["renamed"].append([old, target])
            elif log:
                log(f"媒体库改名失败 {old}: {result}")
    return out


def ensure_managed_library_names(url, token, log=None):
    return normalize_managed_libraries(url, token, log=log)


def set_server_name(url, token, name="anifin"):
    """把 Jellyfin 服务器名改为应用名（如 anifin）。"""
    base = url.rstrip("/")
    c, cfg = _req(f"{base}/System/Configuration", token)
    if c >= 300 or not isinstance(cfg, dict):
        return {"ok": False, "error": "读不到系统配置 HTTP %s" % c}
    if (cfg.get("ServerName") or "") == name:
        return {"ok": True, "changed": False, "server": name}
    cfg["ServerName"] = name
    try:
        c2, _ = _req(f"{base}/System/Configuration", token, method="POST", body=cfg)
        return {"ok": c2 in (200, 204), "changed": True, "code": c2, "server": name}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


def restart(url, token):
    base = url.rstrip("/")
    try:
        c, _ = _req(base + "/System/Restart", token, method="POST", body={})
        return {"ok": c in (200, 204), "code": c}
    except Exception as e:                          # noqa: BLE001
        return {"ok": False, "error": str(e)[:100]}

# ---------------- 用户 / 收藏 / 搜索（追番后同步 JF 喜爱） ----------------
def users(url, token):
    base = url.rstrip("/")
    try:
        c, d = _req(f"{base}/Users", token)
        return d if isinstance(d, list) else []
    except Exception:                               # noqa: BLE001
        return []


def admin_user_id(url, token, prefer=""):
    us = users(url, token)
    if prefer:
        for u in us:
            if isinstance(u, dict) and (u.get("Name") == prefer or u.get("Id") == prefer):
                return u.get("Id") or prefer
    for u in us:
        if isinstance(u, dict) and ((u.get("Policy") or {}).get("IsAdministrator") or False):
            return u.get("Id") or ""
    return ((us[0] or {}).get("Id") if us and isinstance(us[0], dict) else "") or ""


def find_items(url, token, term, types="Series,Movie", limit=30):
    base = url.rstrip("/")
    q = urllib.parse.urlencode({"searchTerm": term, "Recursive": "true",
                                "IncludeItemTypes": types, "Limit": limit,
                                "Fields": "Path,ProductionYear,Name"})
    try:
        c, d = _req(f"{base}/Items?{q}", token)
        return (d or {}).get("Items") or [] if isinstance(d, dict) else []
    except Exception:                               # noqa: BLE001
        return []


def item_with_path(url, token, item_id, user_id=""):
    q = urllib.parse.urlencode({"Ids": item_id, "Fields": "Path", "UserId": user_id,
                                "Recursive": "true"})
    _, data = _req(f"{url.rstrip('/')}/Items?{q}", token)
    return next((item for item in (data or {}).get("Items", [])
                 if item.get("Id", "").replace("-", "").lower() == item_id.replace("-", "").lower()), {})


def item_pages(url, token, page_size=200):
    offset = 0
    while True:
        q = urllib.parse.urlencode({"Recursive": "true", "IncludeItemTypes": "Series,Movie",
                                    "Fields": "Path", "StartIndex": offset, "Limit": page_size,
                                    "EnableImages": "false", "EnableTotalRecordCount": "false"})
        try:
            _, data = _req(f"{url.rstrip('/')}/Items?{q}", token)
            items = (data or {}).get("Items") or []
        except Exception:
            return
        if not items:
            return
        yield items
        if len(items) < page_size:
            return
        offset += len(items)


def favorite(url, token, user_id, item_id, on=True):
    base = url.rstrip("/")
    path = f"{base}/Users/{user_id}/FavoriteItems/{item_id}"
    try:
        if on:
            c, _ = _req(path, token, method="POST", body={})
        else:
            c, _ = _req(path, token, method="DELETE")
        return c in (200, 204)
    except Exception:                               # noqa: BLE001
        return False
