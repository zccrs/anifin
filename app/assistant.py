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


def enqueue(kind, title, body="", extra=None):
    """写入一条待小龙猫处理的任务，并尝试通知（站内 + 可选外部 endpoint）。"""
    cfg = C.load()
    tasks = list(cfg.get("assistant_tasks") or [])
    t = {"id": "at_" + uuid.uuid4().hex[:10], "type": kind, "title": title,
         "body": body, "status": "pending", "created": int(time.time())}
    if extra:
        t.update(extra)
    tasks.insert(0, t)
    C.patch({"assistant_tasks": tasks[:100]})

    sent = False
    ep = str((cfg.get("assistant") or {}).get("endpoint") or "").strip()
    if ep:
        try:
            payload = {"text": (title + ("\n" + body if body else "")).strip(), "task": t}
            rq = urllib.request.Request(ep, data=json.dumps(payload, ensure_ascii=False).encode(),
                                        headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(rq, timeout=timing.seconds("notify_seconds")).read()
            sent = True
        except Exception:
            sent = False
    try:
        import notify
        notify.push("小龙猫请求：" + title, body, kind="assistant",
                    extra={"assistant_task": t["id"], "work": t.get("work_id")})
    except Exception:
        pass
    return t, sent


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
