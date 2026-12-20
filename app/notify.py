"""新集下载完成通知：站内通知列表（config.notifications）+ 可选 Webhook / Bark / Telegram 推送"""
import timing
import json, time, urllib.parse, urllib.request

import config as C


def _post_json(url, payload, timeout=None):
    rq = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(),
                                headers={"Content-Type": "application/json"}, method="POST")
    return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("notify_seconds")).read()


def _send_one(kind_, cfg_, title, body, payload):
    try:
        if kind_ == "webhook":
            url = (cfg_.get("url") or "").strip()
            if not url:
                return False
            _post_json(url, payload); return True
        if kind_ == "bark":
            base = (cfg_.get("url") or cfg_.get("bark") or "").strip()
            if not base:
                return False
            base = base.rstrip("/")
            if base.endswith("/push"):
                _post_json(base, {"title": title, "body": body, "group": "Anifin"})
            else:
                u = "%s/%s/%s?group=Anifin" % (base, urllib.parse.quote(title, safe=""),
                                              urllib.parse.quote(body or title, safe=""))
                urllib.request.urlopen(u, timeout=timing.seconds("notify_seconds")).read()
            return True
        if kind_ == "telegram":
            tok = (cfg_.get("token") or "").strip()
            chat = (cfg_.get("chat") or "").strip()
            if not (tok and chat):
                return False
            _post_json("https://api.telegram.org/bot%s/sendMessage" % tok,
                       {"chat_id": chat, "text": (title + "\n" + body).strip() if body else title,
                        "disable_web_page_preview": True})
            return True
    except Exception as e:  # noqa: BLE001
        return str(e)[:120]
    return False


def _send_external(nt, title, body, kind):
    results = {}
    if not nt.get("enabled", True):
        return results
    payload = {"title": title, "body": body, "kind": kind, "time": int(time.time())}
    for ch in (nt.get("channels") or []):
        cid = ch.get("id") or ch.get("type")
        results[cid] = _send_one(ch.get("type"), ch, title, body, payload)
    hook = (nt.get("webhook") or "").strip()
    if hook:
        try:
            _post_json(hook, payload); results["webhook"] = True
        except Exception as e:            # noqa: BLE001
            results["webhook"] = str(e)[:120]
    bark = (nt.get("bark") or "").strip()
    if bark:
        try:
            base = bark.rstrip("/")
            if base.endswith("/push"):
                _post_json(base, {"title": title, "body": body, "group": "Anifin"})
            else:
                u = "%s/%s/%s?group=Anifin" % (base, urllib.parse.quote(title, safe=""),
                                              urllib.parse.quote(body or title, safe=""))
                urllib.request.urlopen(u, timeout=timing.seconds("notify_seconds")).read()
            results["bark"] = True
        except Exception as e:            # noqa: BLE001
            results["bark"] = str(e)[:120]
    tok = (nt.get("telegram_token") or "").strip()
    chat = (nt.get("telegram_chat") or "").strip()
    if tok and chat:
        try:
            _post_json("https://api.telegram.org/bot%s/sendMessage" % tok,
                       {"chat_id": chat, "text": (title + "\n" + body).strip() if body else title,
                        "disable_web_page_preview": True})
            results["telegram"] = True
        except Exception as e:            # noqa: BLE001
            results["telegram"] = str(e)[:120]
    return results


def push(title, body="", kind="download", extra=None, delivery=None):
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
        results = _send_external(C.load().get("notify") or {}, title, body, kind)
        if delivery is not None:
            delivery.update({str(k): v is True for k, v in results.items()})
    except Exception:
        if delivery is not None:
            delivery["external"] = False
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
