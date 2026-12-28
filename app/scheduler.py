"""计划任务调度器（仅负责到点触发回调，不做业务判断）。

模块/用户可以注册三类计划任务：

- interval: ``every`` 秒后触发，之后按固定间隔重复；
- daily: 每天在指定时区 ``daily`` (HH:MM) 触发；
- once: 指定 ``at``/``next_run`` 时间戳触发一次。

调度器只维护任务表和下一次触发时间；到期时把回调交给工作线程执行。
回调内部是否检查追番、下载、刷新媒体库等业务判断由调用方负责。
"""
from __future__ import annotations

import datetime
import logging
import re
import threading
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_HHMM = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_LOCK = threading.RLock()
_COND = threading.Condition(_LOCK)
_TASKS: dict[str, dict] = {}
_RUNNING: set[str] = set()
_THREAD = None
_STOP = None


def _zone(name):
    try:
        return ZoneInfo(str(name or "Asia/Shanghai"))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return datetime.timezone(datetime.timedelta(hours=8))


def _parse_daily(value):
    value = str(value or "").strip()
    if not _HHMM.fullmatch(value):
        raise ValueError("每日计划时间应为 HH:MM")
    hour, minute = value.split(":", 1)
    return int(hour), int(minute)


def next_daily(timestamp, daily, timezone="Asia/Shanghai"):
    """Return the next epoch timestamp for *daily* at/after *timestamp*."""
    hour, minute = _parse_daily(daily)
    zone = _zone(timezone)
    now = datetime.datetime.fromtimestamp(float(timestamp), tz=zone)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target = target + datetime.timedelta(days=1)
    return target.timestamp()


def _freeze(value):
    if isinstance(value, dict):
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(x) for x in value)
    if isinstance(value, (str, int, float, bool, bytes, type(None))):
        return value
    return repr(value)


def _snapshot(task):
    return {
        "name": task["name"],
        "kind": task["kind"],
        "every": task.get("every"),
        "daily": task.get("daily"),
        "timezone": task.get("timezone"),
        "next_run": task.get("next_run"),
        "last_run": task.get("last_run"),
        "runs": task.get("runs", 0),
        "last_error": task.get("last_error", ""),
        "meta": dict(task.get("meta") or {}),
        "handler": getattr(task.get("callback"), "__name__", ""),
    }


def schedule(name, callback, *, every=None, daily=None, timezone="Asia/Shanghai",
             at=None, next_run=None, args=(), kwargs=None, meta=None, replace=True):
    """Create or update a planned task. Returns a JSON-safe snapshot.

    ``every`` is seconds (interval task). ``daily`` is HH:MM in ``timezone``.
    ``at`` or ``next_run`` is an epoch timestamp for a one-shot task or an
    explicit initial due time for interval/daily tasks. Re-registering an
    identical task preserves its current next_run unless a new one is given.
    """
    name = str(name or "").strip()
    if not name:
        raise ValueError("计划任务名称不能为空")
    if not callable(callback):
        raise TypeError("计划任务回调必须可调用")
    args = tuple(args or ())
    kwargs = dict(kwargs or {})
    meta = dict(meta or {})
    if daily is not None:
        _parse_daily(daily)
        kind = "daily"
        interval = None
        timezone = str(timezone or "Asia/Shanghai")
        daily = str(daily).strip()
    elif every is not None:
        interval = float(every)
        if not interval > 0:
            raise ValueError("every 必须大于 0")
        kind = "interval"
        daily = None
        timezone = ""
    else:
        interval = None
        daily = None
        kind = "once"
        timezone = ""

    explicit_next = next_run is not None or at is not None
    if next_run is not None:
        nxt = float(next_run)
    elif at is not None:
        nxt = float(at)
    elif kind == "interval":
        nxt = time.time() + interval
    elif kind == "daily":
        nxt = next_daily(time.time(), daily, timezone)
    else:
        raise ValueError("一次性计划任务需要 at 或 next_run")

    signature = (kind, interval, daily, timezone, callback, args,
                 _freeze(kwargs), _freeze(meta))
    task = {
        "name": name, "callback": callback, "args": args, "kwargs": kwargs,
        "kind": kind, "every": interval, "interval": interval,
        "daily": daily, "timezone": timezone, "next_run": nxt,
        "last_run": None, "runs": 0, "last_error": "", "meta": meta,
        "signature": signature,
    }
    with _COND:
        old = _TASKS.get(name)
        if old is not None and replace and old.get("signature") == signature:
            if not explicit_next or abs(float(old.get("next_run") or 0) - nxt) < 1e-6:
                return _snapshot(old)
            old["next_run"] = nxt
            _COND.notify_all()
            return _snapshot(old)
        if old is not None and not replace:
            raise ValueError("计划任务已存在：" + name)
        _TASKS[name] = task
        _COND.notify_all()
        return _snapshot(task)


# Friendly aliases for callers/tests.
add = schedule
register = schedule


def cancel(name):
    name = str(name or "")
    with _COND:
        existed = _TASKS.pop(name, None) is not None
        if existed:
            _COND.notify_all()
        return existed


remove = cancel


def cancel_prefix(prefix):
    prefix = str(prefix or "")
    with _COND:
        names = [n for n in _TASKS if n.startswith(prefix)]
        for n in names:
            _TASKS.pop(n, None)
        if names:
            _COND.notify_all()
        return len(names)


def get_task(name):
    with _COND:
        task = _TASKS.get(str(name or ""))
        return _snapshot(task) if task else None


def tasks():
    """Return snapshots ordered by next due time."""
    with _COND:
        rows = [_snapshot(t) for t in _TASKS.values()]
    rows.sort(key=lambda t: (t["next_run"] if t["next_run"] is not None else float("inf"),
                             t["name"]))
    return rows


list_tasks = tasks


def pending():
    with _COND:
        return len(_TASKS)


def _advance(task, now):
    if task["kind"] == "interval":
        return now + task["interval"]
    if task["kind"] == "daily":
        return next_daily(now, task["daily"], task["timezone"])
    return None


def _due_locked(now):
    due = []
    for name in sorted(_TASKS):
        task = _TASKS[name]
        if name in _RUNNING:
            continue
        nxt = task.get("next_run")
        if nxt is None or float(nxt) > float(now):
            continue
        task["next_run"] = _advance(task, float(now))
        if task["kind"] == "once":
            _TASKS.pop(name, None)
        _RUNNING.add(name)
        due.append((name, task["callback"], task["args"], task["kwargs"]))
    return due


def _invoke(name, callback, args, kwargs, log=None):
    err = ""
    try:
        callback(*args, **kwargs)
    except Exception as exc:                          # noqa: BLE001
        err = "%s: %s" % (type(exc).__name__, str(exc)[:200])
        (log or logging.getLogger("anifin.scheduler").error)(
            "计划任务失败 %s：%s", name, err)
    finally:
        with _COND:
            _RUNNING.discard(name)
            task = _TASKS.get(name)
            if task is not None:
                task["last_run"] = time.time()
                task["runs"] = int(task.get("runs") or 0) + 1
                task["last_error"] = err
            _COND.notify_all()


def run_due(now=None, log=None):
    """Run all due callbacks synchronously and return their task names."""
    now = time.time() if now is None else float(now)
    with _COND:
        due = _due_locked(now)
    for name, callback, args, kwargs in due:
        _invoke(name, callback, args, kwargs, log=log)
    return [x[0] for x in due]


def loop(stop_event=None, log=None):
    """Blocking scheduler loop; callbacks are dispatched on worker threads."""
    stop = stop_event or threading.Event()
    while not stop.is_set():
        due = []
        with _COND:
            if stop.is_set():
                break
            now = time.time()
            due = _due_locked(now)
            if not due:
                times = [float(t["next_run"]) for n, t in _TASKS.items()
                         if n not in _RUNNING and t.get("next_run") is not None]
                timeout = 1.0
                if times:
                    timeout = max(0.0, min(1.0, min(times) - now))
                _COND.wait(timeout)
        for name, callback, args, kwargs in due:
            threading.Thread(target=_invoke,
                             args=(name, callback, args, kwargs, log),
                             name="scheduler-" + name, daemon=True).start()


def start(log=None, stop_event=None):
    """Start the singleton scheduler loop if it is not already running."""
    global _THREAD, _STOP
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return _THREAD
        _STOP = stop_event or threading.Event()
        _THREAD = threading.Thread(target=loop,
                                   args=(_STOP, log),
                                   name="anifin-scheduler", daemon=True)
        _THREAD.start()
        return _THREAD


def stop():
    global _THREAD, _STOP
    with _LOCK:
        if _STOP is not None:
            _STOP.set()
        with _COND:
            _COND.notify_all()
        _THREAD = None
        _STOP = None


def reset():
    """Test hook: clear registered tasks and running markers."""
    with _COND:
        _TASKS.clear()
        _RUNNING.clear()
        _COND.notify_all()
