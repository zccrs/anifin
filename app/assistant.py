"""小龙猫（AI 助手）联动：任务队列 + 可选外部消息接口。

应用不内嵌 AI：
  - 小龙猫 → 应用：通过 MCP（/mcp）+ Skill（/skill）主动操作
  - 应用 → 小龙猫：把需要 AI 的请求写入 assistant_tasks，站内通知提示，
    若配置了 assistant.endpoint 则同时 POST 一条文本消息过去；
    小龙猫读取技能后可用 MCP 工具 anifin_assistant_tasks 拉取并处理。
"""
import timing
import json
import time
import urllib.request
import uuid

import config as C


def _mask_objs(v):
    if isinstance(v, dict):
        out = {}
        for k, x in v.items():
            if any(s in k.lower() for s in ("key", "token", "secret", "password", "cookies")):
                out[k] = "***已配置***" if x else ""
            else:
                out[k] = _mask_objs(x)
        return out
    if isinstance(v, list):
        return [_mask_objs(x) for x in v]
    return v


def enqueue(kind, title, body="", extra=None, notify_user=True):
    """写入一条待小龙猫处理的任务，并尝试通知（站内 + 可选外部 endpoint）。"""
    cfg = C.load()
    tasks = list(cfg.get("assistant_tasks") or [])
    t = {"id": "at_" + uuid.uuid4().hex[:10], "type": kind, "title": title,
         "body": body, "status": "pending", "created": int(time.time())}
    if extra:
        t.update(extra)
    tasks.insert(0, t)
    C.patch({"assistant_tasks": tasks[:100]})

    sent, _ = _deliver(cfg, t)
    if notify_user:
        try:
            import notify
            notify.push("小龙猫请求：" + title, body, kind="assistant",
                        extra={"assistant_task": t["id"], "work": t.get("work_id")})
        except Exception:
            pass
    return t, sent


def _deliver(cfg, task):
    ep = str((cfg.get("assistant") or {}).get("endpoint") or "").strip()
    if not ep:
        return False, "未配置消息接口，消息已加入 MCP 待办，需小龙猫主动读取"
    try:
        payload = {"text": (task["title"] + ("\n" + task["body"] if task["body"] else "")).strip(), "task": task}
        rq = urllib.request.Request(ep, data=json.dumps(payload, ensure_ascii=False).encode(),
                                    headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(rq, timeout=timing.seconds("notify_seconds")) as response:
            response.read()
        return True, ""
    except Exception as exc:
        return False, "消息接口请求失败（" + type(exc).__name__ + "），消息仍可通过 MCP 读取"


def test_connection():
    task, sent = enqueue("connection_test", "Anifin 联动测试",
                         "这是一条来自 Anifin 的小龙猫联动测试消息。请在对话中告知用户已收到，无需执行其他操作。",
                         notify_user=False)
    cfg = C.load()
    configured = bool(str((cfg.get("assistant") or {}).get("endpoint") or "").strip())
    # HTTP acceptance does not establish that a message was displayed.
    return {"ok": True, "task_id": task["id"], "sent": sent,
            "message": ("消息接口已接收，请在小龙猫确认显示" if sent else
                        ("消息接口请求失败，消息已加入 MCP 待办" if configured else
                         "消息已加入 MCP 待办，请让小龙猫读取待办并确认"))}


def task_done(task_id, result=None):
    cfg = C.load()
    tasks = list(cfg.get("assistant_tasks") or [])
    found = None
    for x in tasks:
        if x.get("id") == task_id:
            x["status"] = "done"
            x["done_at"] = int(time.time())
            if result is not None:
                x["result"] = result
            found = x
            break
    if found:
        C.patch({"assistant_tasks": tasks})
    return found


def record_result(kind, data):
    cfg = C.load()
    res = list(cfg.get("assistant_results") or [])
    item = {"kind": kind, "at": int(time.time()), "data": data}
    res.insert(0, item)
    C.patch({"assistant_results": res[:100]})
    return item


ONLINE_TIMEOUT = 600
CLIENT_STATES = {
    "online": "online", "connected": "online", "alive": "online", "ok": "online",
    "key_invalid": "key_invalid", "invalid_key": "key_invalid", "auth_failed": "key_invalid",
    "disconnected": "disconnected", "closed": "disconnected",
    "offline": "offline", "stale": "offline", "unreachable": "offline", "error": "offline",
}


def connection_status(cfg=None, now=None):
    """返回给 UI/小龙猫的统一连接状态；connected 仅在最近有活动时为真。"""
    cfg = cfg if cfg is not None else C.load()
    now = int(now if now is not None else time.time())
    conn = dict(((cfg.get("assistant") or {}).get("connection") or {}))
    raw_connected = bool(conn.get("connected")) and not bool(conn.get("disconnected"))
    ls = int(conn.get("last_seen") or 0)
    ago = (now - ls) if ls else None
    online = bool(raw_connected and ago is not None and 0 <= ago < ONLINE_TIMEOUT)
    offline_reason = str(conn.get("offline_reason") or "")
    if online:
        status = "online"
    elif conn.get("disconnected"):
        status = "disconnected"
        offline_reason = offline_reason or "user_disconnected"
    elif offline_reason == "key_invalid":
        status = "key_invalid"
    elif raw_connected:
        status = "offline"
        offline_reason = offline_reason or "stale"
    elif offline_reason:
        status = offline_reason
    else:
        status = "never"
    report = conn.get("last_client_report") or {}
    return {
        "connected": bool(online),
        "online": bool(online),
        "raw_connected": bool(raw_connected),
        "disconnected": bool(conn.get("disconnected")),
        "status": status,
        "offline_reason": offline_reason,
        "last_seen": ls,
        "ago": ago,
        "client": conn.get("client") or "",
        "first_at": conn.get("first_at") or 0,
        "disconnected_at": conn.get("disconnected_at") or 0,
        "offline_timeout": ONLINE_TIMEOUT,
        "client_report": report,
        "client_reported_at": int(report.get("at") or 0) if isinstance(report, dict) else 0,
        "server_time": now,
        "pending": sum(1 for t in (cfg.get("assistant_tasks") or []) if t.get("status") != "done"),
    }


def report_client_status(body, now=None):
    """无 key 状态通道：小龙猫上报自己这侧看到的连接状态（不授权任何工具操作）。"""
    body = body if isinstance(body, dict) else {}
    raw = str(body.get("state") or body.get("status") or "").strip().lower()
    mapped = CLIENT_STATES.get(raw)
    if not mapped:
        return {"ok": False, "error": "state 仅支持 online / key_invalid / disconnected / offline"}
    cfg = C.load()
    now = int(now if now is not None else time.time())
    a = dict(cfg.get("assistant") or {})
    conn = dict(a.get("connection") or {})
    client = str(body.get("client") or "").strip()[:80]
    detail = str(body.get("detail") or "").strip()[:300]
    conn["last_client_report"] = {"at": now, "state": mapped, "client": client, "detail": detail}
    if mapped == "online":
        conn["connected"] = True
        conn["disconnected"] = False
        conn["disconnected_at"] = 0
        conn["offline_reason"] = ""
        if not conn.get("first_at"):
            conn["first_at"] = now
        conn["last_seen"] = now
        if client:
            conn["client"] = client
    elif mapped == "key_invalid":
        # 客户端可能只是探测时漏带 key；保留服务端有效连接状态，不据此误报失效
        conn["client_key_invalid_at"] = now
        if conn.get("offline_reason") == "key_invalid":
            conn["offline_reason"] = ""
    elif mapped == "disconnected":
        conn["connected"] = False
        conn["offline_reason"] = "client_disconnected"
        conn["client_disconnected_at"] = now
    else:
        conn["connected"] = False
        conn["offline_reason"] = "client_offline"
        conn["client_offline_at"] = now
    a["connection"] = conn
    C.patch({"assistant": a})
    return {"ok": True, "status": connection_status(C.load(), now=now)}


def ping_client(body=None, now=None):
    """设置页进入小龙猫区域时主动发一条探测消息（走用户配置的 endpoint，仅探测状态）。"""
    cfg = C.load()
    now = int(now if now is not None else time.time())
    a = dict(cfg.get("assistant") or {})
    ep = str(a.get("endpoint") or "").strip()
    pub = C.public_base(cfg)
    ping_id = "ping_" + str(now) + "_" + uuid.uuid4().hex[:6]
    sent, err = False, ""
    payload = {
        "event": "assistant_ping",
        "type": "connection_ping",
        "ping_id": ping_id,
        "server_time": now,
        "status_url": pub + "/api/assistant/status",
        "text": ("Anifin 正在检查小龙猫在线状态。请请求 GET " + pub +
                 "/api/assistant/status 获取状态，然后 POST 同路径上报 "
                 "{\"state\":\"online\",\"client\":\"hermes 1.0\"}；"
                 "如果 MCP key 已失效，请上报 state=key_invalid。"),
    }
    if ep:
        try:
            rq = urllib.request.Request(ep, data=json.dumps(payload, ensure_ascii=False).encode(),
                                        headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(rq, timeout=timing.seconds("notify_seconds")).read()
            sent = True
        except Exception as e:                      # noqa: BLE001
            err = str(e)[:160]
    conn = dict(a.get("connection") or {})
    conn["last_ping"] = {"at": now, "id": ping_id, "sent": sent, "endpoint": bool(ep), "error": err}
    a["connection"] = conn
    C.patch({"assistant": a})
    return {"ok": True, "sent": sent, "ping_id": ping_id, "endpoint": bool(ep), "error": err}
