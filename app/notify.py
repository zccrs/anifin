"""新集下载完成通知：站内通知列表（config.notifications）+ 可选 Webhook 推送"""
import json, time, urllib.request

import config as C


def push(title, body="", kind="download", extra=None):
    entry = {"id": int(time.time() * 1000), "ts": int(time.time()),
             "title": title, "body": body, "kind": kind, "read": False}
    if extra:
        entry.update(extra)
    try:
        n = C.load().get("notifications") or []
        n.insert(0, entry)
        C.patch({"notifications": n[:120]})
    except Exception:
        pass
    try:
        nt = (C.load().get("notify") or {})
        hook = (nt.get("webhook") or "").strip()
        if hook and nt.get("enabled", True):
            payload = {"title": title, "body": body, "kind": kind, "time": int(time.time())}
            rq = urllib.request.Request(hook,
                                        data=json.dumps(payload, ensure_ascii=False).encode(),
                                        headers={"Content-Type": "application/json"},
                                        method="POST")
            urllib.request.urlopen(rq, timeout=8).read()
    except Exception:
        pass
    return entry


def mark_read(ids=None, all_=False):
    cfg = C.load()
    n = cfg.get("notifications") or []
    if all_:
        for x in n:
            x["read"] = True
    elif ids:
        s = set(map(str, ids))
        for x in n:
            if str(x.get("id")) in s:
                x["read"] = True
    C.patch({"notifications": n})
    return n


def snapshot():
    n = C.load().get("notifications") or []
    return {"items": n[:80], "unread": sum(1 for x in n if not x.get("read"))}
