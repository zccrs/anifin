"""Jellyfin 极简客户端：连通性测试 / 全库刷新 / 按名刷新"""
import json, urllib.parse, urllib.request


def _req(url, token, method="GET", body=None, timeout=40):
    hdr = {"X-Emby-Token": token, "Accept": "application/json"}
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
