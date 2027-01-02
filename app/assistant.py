"""小龙猫（AI 助手）联动：任务队列、播放事件与可选外部消息接口。

应用不内嵌 AI：
  - 小龙猫 → 应用：通过 MCP（/mcp）+ Skill（/skill）主动操作
  - 应用 → 小龙猫：把需要 AI 的请求写入 assistant_tasks，站内通知提示，
    若配置了 assistant.endpoint 则同时 POST 一条文本消息过去；
    小龙猫读取技能后可用 MCP 工具 anifin_assistant_tasks 拉取并处理。
"""
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import threading
import urllib.parse
import uuid

import timing

import config as C


_PLAYBACK_EVENT_LOCK = threading.Lock()
_PLAYBACK_PROGRESS_STEP = 60 * 10_000_000  # Jellyfin ticks: one minute
_PLAYBACK_DEDUPE_TTL = 30 * 86400
_PLAYBACK_DEDUPE_LIMIT = 500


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

    now = int(time.time())
    conn = dict(((cfg.get("assistant") or {}).get("connection") or {}))
    conn_patch = _probe_patch(conn, "message", now, _probe_timeout(cfg), t["id"])
    C.patch({"assistant_tasks": tasks[:100], "assistant": {"connection": conn_patch}})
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
        send_callback(ep, payload, timeout=timing.seconds("notify_seconds"))
        return True, ""
    except Exception as exc:
        return False, "消息接口请求失败（" + type(exc).__name__ + "），消息仍可通过 MCP 读取"


_BLOCKED_CALLBACK_HOSTS = {"localhost", "metadata.google.internal"}


def _parse_callback_url(url):
    """校验回调 URL 的结构与端口，返回 (parsed, host, port)。"""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("callback url must be http or https")
    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise ValueError("callback url has no host")
    if host in _BLOCKED_CALLBACK_HOSTS or host.endswith(".localhost"):
        raise ValueError("callback host is not allowed")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("callback port is invalid") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    if not 1 <= port <= 65535:
        raise ValueError("callback port is invalid")
    return parsed, host, port


def _resolve_public_ips(host, port):
    """解析目标并确认全部地址都是公网地址，返回固定 IP 列表。"""
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            raise ValueError("callback hostname resolution failed") from exc
        addresses = []
        for info in infos:
            try:
                addr = ipaddress.ip_address(info[4][0])
            except (ValueError, IndexError):
                continue
            if addr not in addresses:
                addresses.append(addr)
    if not addresses:
        raise ValueError("callback hostname resolution failed")
    if any(not addr.is_global for addr in addresses):
        raise ValueError("callback target is not public")
    return addresses


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout,
                                             self.source_address)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, pinned_ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout,
                                        self.source_address)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            sock.close()
            raise


def send_callback(endpoint, payload, timeout=None):
    """向 assistant.endpoint 发送 JSON POST 的唯一出口。

    每次发送都重新解析并校验全部解析结果为公网 IP，连接时固定到已校验 IP
    （避免保存时快照与连接时的 DNS rebinding/TOCTOU）；不跟随任何重定向。
    """
    parsed, host, port = _parse_callback_url(str(endpoint or "").strip())
    addresses = _resolve_public_ips(host, port)
    body = json.dumps(payload, ensure_ascii=False).encode()
    path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    timeout = timing.seconds("notify_seconds") if timeout is None else timeout
    last_error = None
    for addr in addresses:
        conn_cls = _PinnedHTTPSConnection if parsed.scheme == "https" else _PinnedHTTPConnection
        conn = conn_cls(host, port, str(addr), timeout)
        try:
            conn.connect()
        except OSError as exc:
            last_error = exc
            conn.close()
            continue
        try:
            conn.request("POST", path, body=body, headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "Connection": "close",
            })
            response = conn.getresponse()
            status = response.status
            response.read()
            if 300 <= status < 400:
                raise ValueError("callback redirect is not allowed")
            if not 200 <= status < 300:
                raise ValueError("callback returned HTTP %d" % status)
            return status
        finally:
            conn.close()
    if last_error is not None:
        raise last_error
    raise ValueError("callback connection failed")


def _playback_item(cfg, user_id, item_id):
    """Resolve display metadata without exposing Jellyfin credentials to the client."""
    jf = cfg.get("jellyfin") or {}
    base = str(jf.get("url") or "").strip().rstrip("/")
    token = str(jf.get("api_key") or "").strip()
    if not base or not token or not user_id or not item_id:
        return {}
    try:
        import jelly
        path = (base + "/Users/" + urllib.parse.quote(str(user_id)) + "/Items/" +
                urllib.parse.quote(str(item_id)) + "?Fields=ProviderIds,SeriesName,SeasonName,IndexNumber,ParentIndexNumber,RunTimeTicks")
        code, data = jelly._req(path, token)
        if code and int(code) >= 400:
            return {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _playback_event_key(event):
    raw = "|".join(str(event.get(k) or "") for k in
                   ("user_id", "session_id", "item_id", "action"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def notify_playback_event(event):
    """Push an opted-in Jellyfin playback event to the connected assistant callback.

    Started/stopped duplicates are coalesced per user/session/item. Progress is
    emitted only after another minute of playback, keeping routine progress pings
    from flooding the assistant. The dedupe ledger stores hashes and timestamps,
    not titles or playback details.
    """
    event = event if isinstance(event, dict) else {}
    item_id = str(event.get("item_id") or "").strip()
    action = str(event.get("action") or "").strip().lower()
    if not item_id or action not in ("started", "progress", "stopped"):
        return False
    user_id = str(event.get("user_id") or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", user_id):
        return False
    cfg = C.load()
    assistant = cfg.get("assistant") or {}
    if assistant.get("share_watch_history") is False:
        return False
    endpoint = str(assistant.get("endpoint") or "").strip()
    try:
        if not endpoint or not connection_status(cfg).get("online"):
            return False
    except Exception:
        return False

    now = int(time.time())
    key = _playback_event_key(event)
    position = max(0, int(event.get("position_ticks") or 0))
    # Serialize dedupe check + delivery so concurrent repeated proxy pings cannot
    # send the same event twice. This runs on a daemon worker, outside playback I/O.
    with _PLAYBACK_EVENT_LOCK:
        cfg = C.load()
        assistant = cfg.get("assistant") or {}
        if assistant.get("share_watch_history") is False or assistant.get("endpoint") != endpoint:
            return False
        conn = assistant.get("connection") or {}
        if conn.get("disconnected") or not conn.get("connected"):
            return False
        ledger = cfg.get("assistant_playback_dedupe")
        ledger = [x for x in ledger if isinstance(x, dict) and
                  now - int(x.get("at") or 0) < _PLAYBACK_DEDUPE_TTL] if isinstance(ledger, list) else []
        previous = next((x for x in ledger if x.get("key") == key), None)
        if previous:
            age = max(0, now - int(previous.get("at") or 0))
            if action == "progress":
                old_position = max(0, int(previous.get("position_ticks") or 0))
                # Resume/replay can reset position while a client reuses an empty
                # session id; treat a reset or a long gap as a new playback.
                if (position >= old_position and
                        position < old_position + _PLAYBACK_PROGRESS_STEP and age < 300):
                    return False
            elif event.get("session_id") or age < 300:
                return False

        media = _playback_item(cfg, user_id, item_id)
        title = str(media.get("Name") or event.get("title") or "").strip()
        series = str(media.get("SeriesName") or event.get("series_name") or "").strip()
        season = media.get("ParentIndexNumber", event.get("season"))
        episode = media.get("IndexNumber", event.get("episode"))
        try:
            season = int(season) if season is not None else None
        except (TypeError, ValueError):
            season = None
        try:
            episode = int(episode) if episode is not None else None
        except (TypeError, ValueError):
            episode = None
        runtime = max(0, int(media.get("RunTimeTicks") or event.get("runtime_ticks") or 0))
        playback = {
            "action": action,
            "item_id": item_id,
            "title": title,
            "series_name": series,
            "season": season,
            "episode": episode,
            "position_ticks": position,
            "position_seconds": round(position / 10_000_000, 1),
            "runtime_ticks": runtime,
            "runtime_seconds": round(runtime / 10_000_000, 1),
            "is_paused": bool(event.get("is_paused")),
            "occurred_at": now,
        }
        label = title or series or item_id
        where = (" 第%d季第%d集" % (season, episode)
                 if season is not None and episode is not None else "")
        payload = {"event": "anifin_playback", "type": "playback_event",
                   "text": "播放事件：%s%s，%s，进度 %.1f / %.1f 分钟。" % (
                       label, where, {"started": "开始播放", "progress": "播放进度更新",
                                      "stopped": "停止播放"}[action],
                       position / 600_000_000, runtime / 600_000_000),
                   "playback": playback}
        try:
            send_callback(endpoint, payload, timeout=timing.seconds("notify_seconds"))
        except Exception:
            return False
        ledger = [x for x in ledger if x.get("key") != key]
        ledger.append({"key": key, "at": now, "position_ticks": position})
        C.patch({"assistant_playback_dedupe": ledger[-_PLAYBACK_DEDUPE_LIMIT:]})
        return True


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


# 连接过（有效 MCP 调用或 online 上报）即保持在线，不因静默自动降级。
# 只有三种情况视为断开：key_invalid 上报、发消息无回应超时、手动检查无回应超时。
PROBE_TIMEOUT = 180  # 秒：消息/检查发出后等待小龙猫回应的时限（默认 3 分钟）
PROBE_REASONS = {"message": "message_no_response", "check": "check_no_response"}
TIMEOUT_REASONS = tuple(PROBE_REASONS.values())
LEGACY_CLIENT_REASONS = ("client_offline", "client_disconnected")
CLIENT_STATES = {
    "online": "online", "connected": "online", "alive": "online", "ok": "online",
    "key_invalid": "key_invalid", "invalid_key": "key_invalid", "auth_failed": "key_invalid",
    "disconnected": "disconnected", "closed": "disconnected",
    "offline": "offline", "stale": "offline", "unreachable": "offline", "error": "offline",
}


def _probe_timeout(cfg):
    try:
        v = int(((cfg or {}).get("assistant") or {}).get("probe_timeout") or 0)
    except Exception:
        v = 0
    return v if v > 0 else PROBE_TIMEOUT


def _probe_patch(conn, kind, now, timeout, probe_id):
    """生成 pending_probe 补丁。

    已有未过期的探测时保留最早的截止时间，避免重复发消息/检查无限延长超时；
    已过期则先把原因固化为 offline_reason，避免新消息让断开状态凭空恢复在线。
    """
    old = conn.get("pending_probe")
    patch = {}
    if isinstance(old, dict):
        old_kind = str(old.get("kind") or "")
        try:
            old_deadline = int(old.get("deadline") or 0)
        except Exception:
            old_deadline = 0
        if old_kind in PROBE_REASONS and old_deadline:
            if now < old_deadline:
                return patch
            if not conn.get("offline_reason") and not conn.get("disconnected"):
                patch["offline_reason"] = PROBE_REASONS[old_kind]
    patch["pending_probe"] = {"kind": kind, "started_at": now,
                              "deadline": now + timeout, "id": probe_id}
    return patch


def connection_status(cfg=None, now=None):
    """返回给 UI/小龙猫的统一连接状态。

    连接过即保持在线；只有 key_invalid 上报、发消息无回应超时、手动检查无回应超时判为断开。
    """
    cfg = cfg if cfg is not None else C.load()
    now = int(now if now is not None else time.time())
    conn = dict(((cfg.get("assistant") or {}).get("connection") or {}))
    user_disconnected = bool(conn.get("disconnected"))
    ls = int(conn.get("last_seen") or 0)
    ago = (now - ls) if ls else None
    stored_reason = str(conn.get("offline_reason") or "")
    legacy_client_report = stored_reason in LEGACY_CLIENT_REASONS
    if legacy_client_report:
        # 旧版本会把客户端 offline/disconnected 上报持久化为 offline_reason；
        # 新策略下它们不再触发断开，按既有连接记录恢复在线。
        stored_reason = ""
    raw_connected = bool(
        conn.get("connected")
        or (legacy_client_report and (conn.get("first_at") or ls))
    ) and not user_disconnected
    timeout = _probe_timeout(cfg)

    probe = conn.get("pending_probe")
    probe = probe if isinstance(probe, dict) else None
    probe_kind = str(probe.get("kind") or "") if probe else ""
    try:
        probe_deadline = int(probe.get("deadline") or 0) if probe else 0
    except Exception:
        probe_deadline = 0
    probe_valid = probe_kind in PROBE_REASONS and probe_deadline > 0
    probe_expired = bool(probe_valid and now >= probe_deadline)
    probe_active = bool(probe_valid and now < probe_deadline)
    waiting = bool(probe_active and not user_disconnected and stored_reason != "key_invalid")

    if user_disconnected:
        status = "disconnected"
        offline_reason = "user_disconnected"
        online = False
    elif stored_reason == "key_invalid":
        status = "key_invalid"
        offline_reason = "key_invalid"
        online = False
    elif probe_expired:
        status = "offline"
        offline_reason = PROBE_REASONS[probe_kind]
        online = False
    elif stored_reason in TIMEOUT_REASONS:
        status = "offline"
        offline_reason = stored_reason
        online = False
    elif raw_connected:
        status = "online"
        offline_reason = ""
        online = True
    elif stored_reason:
        status = "offline"
        offline_reason = stored_reason
        online = False
    else:
        status = "never"
        offline_reason = ""
        online = False

    report = conn.get("last_client_report") or {}
    probe_out = None
    if probe_valid:
        probe_out = {"kind": probe_kind,
                     "started_at": int(probe.get("started_at") or 0),
                     "deadline": probe_deadline,
                     "remaining": max(0, probe_deadline - now),
                     "expired": probe_expired,
                     "id": str(probe.get("id") or "")}
    return {
        "connected": bool(online),
        "online": bool(online),
        "raw_connected": bool(raw_connected),
        "disconnected": user_disconnected,
        "status": status,
        "offline_reason": offline_reason,
        "last_seen": ls,
        "ago": ago,
        "client": conn.get("client") or "",
        "first_at": conn.get("first_at") or 0,
        "disconnected_at": conn.get("disconnected_at") or 0,
        "offline_timeout": timeout,
        "probe_timeout": timeout,
        "pending_probe": probe_out,
        "waiting": waiting,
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
    user_disconnected = bool(conn.get("disconnected"))
    if mapped == "online":
        if not user_disconnected:
            conn["connected"] = True
            conn["disconnected"] = False
            conn["disconnected_at"] = 0
            conn["offline_reason"] = ""
            conn["pending_probe"] = None
            if not conn.get("first_at"):
                conn["first_at"] = now
            conn["last_seen"] = now
            if client:
                conn["client"] = client
    elif mapped == "key_invalid":
        # 小龙猫 MCP 调用发现 key 不对后主动上报：这是三种判连情况之一，立即视为断开
        conn["client_key_invalid_at"] = now
        if not user_disconnected:
            conn["connected"] = False
            conn["offline_reason"] = "key_invalid"
            conn["pending_probe"] = None
    elif mapped == "disconnected":
        # 新策略只按 key_invalid / 消息无回应 / 检查无回应判断开；offline/disconnected 上报仅记录
        conn["client_disconnected_at"] = now
    else:
        conn["client_offline_at"] = now
    a["connection"] = conn
    C.patch({"assistant": a})
    return {"ok": True, "status": connection_status(C.load(), now=now)}


def save_callback_endpoint(endpoint):
    """保存已通过 MCP key 校验的客户端回调地址。"""
    callback = str(endpoint or "").strip()
    if len(callback) > 2048:
        return False
    if callback:
        try:
            _, host, port = _parse_callback_url(callback)
            _resolve_public_ips(host, port)
        except ValueError:
            return False
    cfg = C.load()
    a = dict(cfg.get("assistant") or {})
    a["endpoint"] = callback
    C.patch({"assistant": a})
    return True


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
    conn0 = dict(a.get("connection") or {})
    deadline = 0
    armed = False
    if ep and not conn0.get("disconnected"):
        pp = _probe_patch(conn0, "check", now, _probe_timeout(cfg), ping_id)
        if pp.get("pending_probe"):
            # 先登记探测再发 HTTP：小龙猫可能在请求返回前就上报 online / 调 MCP，
            # 若等发送完再写探测会覆盖这次回应并误判超时。
            C.patch({"assistant": {"connection": pp}})
            armed = True
            deadline = int(pp["pending_probe"].get("deadline") or 0)
        elif isinstance(conn0.get("pending_probe"), dict):
            try:
                deadline = int(conn0["pending_probe"].get("deadline") or 0)
            except Exception:
                deadline = 0
    if ep:
        try:
            send_callback(ep, payload, timeout=timing.seconds("notify_seconds"))
            sent = True
        except Exception as e:                      # noqa: BLE001
            err = str(e)[:160]
    if armed and not sent:
        # 发送失败时撤回本次探测（仅在仍是本次探测时），不覆盖期间收到的回应或新状态
        fresh = C.load()
        cur = dict(((fresh.get("assistant") or {}).get("connection") or {}))
        probe = cur.get("pending_probe")
        if isinstance(probe, dict) and str(probe.get("id") or "") == ping_id:
            C.patch({"assistant": {"connection": {"pending_probe": None}}})
        deadline = 0
    # 发送后重新读取配置再记录 last_ping，避免用旧快照覆盖并发的断开/key_invalid 更新
    fresh = C.load()
    cur = dict(((fresh.get("assistant") or {}).get("connection") or {}))
    probe = cur.get("pending_probe")
    if sent and isinstance(probe, dict):
        try:
            deadline = int(probe.get("deadline") or 0)
        except Exception:
            deadline = 0
    else:
        deadline = 0
    C.patch({"assistant": {"connection": {
        "last_ping": {"at": now, "id": ping_id, "sent": sent, "endpoint": bool(ep), "error": err},
    }}})
    return {"ok": True, "sent": sent, "ping_id": ping_id, "endpoint": bool(ep), "error": err,
            "deadline": deadline}
