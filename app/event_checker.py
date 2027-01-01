"""事件驱动的检查器：收到数据/操作事件后立即触发引擎检查或下载。

与 scheduler.py 的分工：

- scheduler 只负责「到点触发」计划任务（追番周期/每日检查、元数据同步、
  必要的兜底检查）；
- event_checker 不轮询。它订阅 events 总线上的元数据更新、追番/点播点击、
  文件落地、任务更新等事件，合并去重后唤醒引擎检查/下载。

巡检事件由串行 worker 消费；点播/试看使用独立 worker，可以与正在执行的
巡检并行。两类请求仍分别合并去重，具体任务状态由引擎做并发合并。
"""
from __future__ import annotations

import logging
import os
import threading
import time

import config as C
import events
import scheduler
import timing

# Hold the real Thread class so tests patching threading.Thread (to run
# background callbacks inline) cannot turn the long-lived worker into a
# blocking call inside an HTTP handler.
_Thread = threading.Thread

# Event names (published via app.events; subscribers are registered by install()).
META_UPDATED = "meta.updated"
LIBRARY_CHANGED = "library.changed"
FOLLOW_CHANGED = "follow.changed"
FOLLOW_REFRESH = "follow.refresh"
DOWNLOAD_REQUESTED = "download.requested"
TASKS_CHANGED = "tasks.changed"
FILE_LANDED = "file.landed"
PLAYBACK_REQUESTED = "playback.requested"
CHECK_REQUESTED = "check.requested"
CONFIG_CHANGED = "config.changed"

# Compatibility aliases for external modules/tests using descriptive names.
META_MARKER_CHANGED = "meta.marker.changed"
DOWNLOAD_COMPLETED = "download.completed"

_EVENT_ALIASES = {
    META_UPDATED: (META_UPDATED, "meta_changed", "metadata.updated", META_MARKER_CHANGED),
    FOLLOW_REFRESH: (FOLLOW_REFRESH, "follow.refresh_requested"),
    FILE_LANDED: (FILE_LANDED, DOWNLOAD_COMPLETED, "file_created"),
}

_LOCK = threading.RLock()
_COND = threading.Condition(_LOCK)
_PENDING: list[dict] = []
_PLAYBACK_PENDING: list[dict] = []
_BUSY = False
_PLAYBACK_BUSY = False
_ACTIVE_REQ: dict | None = None
_WORKER: threading.Thread | None = None
_PLAYBACK_WORKER: threading.Thread | None = None
_STOP: threading.Event | None = None
_SUBSCRIBED = False
_STARTED = False
_TLS = threading.local()
_UNSUBS: list = []
_MANAGED_TASKS: set[str] = set()
_LOG = None
_MARKER_LOCK = threading.Lock()
_LAST_MARKER: float | None = None


def _should_handle():
    """In production all events are handled after start(); in tests, only
    explicitly emitted operations trigger before start() so low-level module
    events cannot leave a background worker running across test cases."""
    return bool(_STARTED or getattr(_TLS, "explicit", False))


def _log(msg):
    fn = _LOG
    if fn is None:
        try:
            import main as _M
            fn = _M.log
        except Exception:                               # noqa: BLE001
            fn = lambda m: print(m, flush=True)
    try:
        fn(str(msg))
    except Exception:                                   # noqa: BLE001
        pass


def _marker_path():
    cfg_path = os.environ.get("CHASEANIME_CFG", "/data/config.json") or "/data/config.json"
    return os.path.join(os.path.dirname(cfg_path), "meta_changed.marker")


def _marker_mtime():
    try:
        return float(os.path.getmtime(_marker_path()))
    except OSError:
        return 0.0


def _init_marker_state():
    global _LAST_MARKER
    with _MARKER_LOCK:
        _LAST_MARKER = _marker_mtime()


def _touch_marker_state():
    """Mark the current on-disk marker as seen (avoid duplicate fallback events)."""
    global _LAST_MARKER
    mt = _marker_mtime()
    with _MARKER_LOCK:
        if mt and (_LAST_MARKER is None or mt > _LAST_MARKER):
            _LAST_MARKER = mt
    return mt


def _watch_meta_marker():
    """Scheduler fallback: external writers only touch meta_changed.marker."""
    mt = _marker_mtime()
    if not mt:
        return
    changed = False
    with _MARKER_LOCK:
        global _LAST_MARKER
        if _LAST_MARKER is None:
            _LAST_MARKER = mt
        elif mt > _LAST_MARKER:
            _LAST_MARKER = mt
            changed = True
    if changed:
        events.publish(META_UPDATED, {"source": "meta_changed.marker", "mtime": mt})


def _follow_from_payload(payload):
    payload = payload or {}
    return str(payload.get("work_id") or payload.get("id") or "").strip()


def _on_meta_updated(payload):
    if not _should_handle():
        return
    _touch_marker_state()
    request_check("meta.updated", force=True, follow_check=True)


def _on_follow_refresh(payload):
    if not _should_handle():
        return
    _touch_marker_state()
    request_check("follow.refresh", force=True, follow_check=True)


def _on_library_changed(payload):
    if not _should_handle():
        return
    request_check("library.changed", force=True, follow_check=True)


def _on_follow_changed(payload):
    if not _should_handle():
        return
    payload = payload or {}
    wid = _follow_from_payload(payload)
    action = str(payload.get("action") or "changed")
    sync_schedules()
    request_check("follow." + action, force=True, follow_check=True,
                  only_work=wid or None,
                  only_season=payload.get("season"))


def _on_download_requested(payload):
    if not _should_handle():
        return
    payload = payload or {}
    request_check(str(payload.get("reason") or "download.requested"),
                  force=True,
                  follow_check=bool(payload.get("follow_check", False)),
                  only_work=payload.get("work_id") or None,
                  only_season=payload.get("season"),
                  playback_only=bool(payload.get("playback_only", False)))


def _on_file_landed(payload):
    if not _should_handle():
        return
    request_check("file.landed", force=False, follow_check=True)


def _on_playback_requested(payload):
    if not _should_handle():
        return
    request_check("playback.requested", force=True, follow_check=False,
                  playback_only=True)


def _on_check_requested(payload):
    if not _should_handle():
        return
    payload = payload or {}
    request_check(str(payload.get("reason") or "check.requested"),
                  force=bool(payload.get("force", True)),
                  follow_check=bool(payload.get("follow_check", True)),
                  only_work=payload.get("work_id") or None,
                  only_season=payload.get("season"),
                  playback_only=bool(payload.get("playback_only", False)))


def _on_tasks_changed(payload):
    if not _should_handle():
        return
    sync_schedules()
    request_check("tasks.changed", force=True, follow_check=False)


def _on_config_changed(payload):
    if not _should_handle():
        return
    sync_schedules()


def _subscribe_all():
    mapping = [
        (_EVENT_ALIASES[META_UPDATED], _on_meta_updated),
        (_EVENT_ALIASES[FOLLOW_REFRESH], _on_follow_refresh),
        ((LIBRARY_CHANGED, "library.updated", "library.invalidated"), _on_library_changed),
        ((FOLLOW_CHANGED,), _on_follow_changed),
        ((DOWNLOAD_REQUESTED,), _on_download_requested),
        (_EVENT_ALIASES[FILE_LANDED], _on_file_landed),
        ((PLAYBACK_REQUESTED,), _on_playback_requested),
        ((CHECK_REQUESTED,), _on_check_requested),
        ((TASKS_CHANGED,), _on_tasks_changed),
        ((CONFIG_CHANGED,), _on_config_changed),
    ]
    for names, cb in mapping:
        for name in names:
            _UNSUBS.append(events.subscribe(name, cb))


def install():
    """Register event subscriptions (idempotent, no worker start)."""
    global _SUBSCRIBED
    with _LOCK:
        if _SUBSCRIBED:
            return
        _subscribe_all()
        _SUBSCRIBED = True


def uninstall():
    global _SUBSCRIBED
    with _LOCK:
        for off in list(_UNSUBS):
            try:
                off()
            except Exception:                           # noqa: BLE001
                pass
        _UNSUBS.clear()
        _SUBSCRIBED = False


def emit(event, payload=None):
    """Publish an event to the app event bus, installing subscriptions lazily."""
    install()
    prev = getattr(_TLS, "explicit", False)
    _TLS.explicit = True
    try:
        return events.publish(event, payload)
    finally:
        _TLS.explicit = prev


def meta_updated(reason="", **data):
    return emit(META_UPDATED, {"reason": str(reason or ""), **data})


def follow_changed(action="changed", work_id="", **data):
    return emit(FOLLOW_CHANGED, {"action": str(action or "changed"),
                                 "work_id": str(work_id or ""), **data})


def download_requested(reason="", **data):
    return emit(DOWNLOAD_REQUESTED, {"reason": str(reason or ""), **data})


def file_landed(work_id="", season=None, ep=None, provider="", **data):
    return emit(FILE_LANDED, {"work_id": str(work_id or ""), "season": season,
                              "ep": ep, "provider": str(provider or ""), **data})


def playback_requested(work_id="", season=None, ep=None, **data):
    return emit(PLAYBACK_REQUESTED, {"work_id": str(work_id or ""),
                                     "season": season, "ep": ep, **data})


def check_requested(reason="manual", **data):
    return emit(CHECK_REQUESTED, {"reason": str(reason or "manual"), **data})


def config_changed(**data):
    return emit(CONFIG_CHANGED, dict(data))


def tasks_changed(**data):
    return emit(TASKS_CHANGED, dict(data))


def _ensure_worker():
    global _WORKER, _STOP
    with _LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return _WORKER
        _STOP = threading.Event()
        _WORKER = _Thread(target=_worker_loop, args=(_STOP,),
                          name="anifin-event-checker", daemon=True)
        _WORKER.start()
        return _WORKER


def _ensure_playback_worker():
    global _PLAYBACK_WORKER, _STOP
    with _LOCK:
        if _PLAYBACK_WORKER is not None and _PLAYBACK_WORKER.is_alive():
            return _PLAYBACK_WORKER
        if _STOP is None:
            _STOP = threading.Event()
        _PLAYBACK_WORKER = _Thread(target=_playback_worker_loop, args=(_STOP,),
                                   name="anifin-playback-checker", daemon=True)
        _PLAYBACK_WORKER.start()
        return _PLAYBACK_WORKER


def request_check(reason="event", *, force=True, follow_check=True,
                  only_work=None, only_season=None, playback_only=False,
                  jf_refresh=True, daily_day="", daily_engine=None):
    """Queue an immediate engine check; coalesces pending equivalent checks."""
    req = {
        "reason": str(reason or "event"),
        "force": bool(force),
        "follow_check": bool(follow_check),
        "only_work": str(only_work) if only_work not in (None, "") else None,
        "only_season": only_season,
        "playback_only": bool(playback_only),
        "jf_refresh": bool(jf_refresh),
        "daily_day": str(daily_day or ""),
        "daily_engine": dict(daily_engine or {}) if daily_engine else None,
    }
    key = (req["only_work"], str(req["only_season"]) if req["only_season"] is not None else "",
           req["playback_only"])
    queue = _PLAYBACK_PENDING if req["playback_only"] else _PENDING
    with _COND:
        merged = None
        for item in queue:
            if (item["only_work"],
                    str(item["only_season"]) if item["only_season"] is not None else "",
                    item["playback_only"]) == key:
                merged = item
                break
        if merged is None:
            queue.append(req)
        else:
            merged["force"] = merged["force"] or req["force"]
            merged["follow_check"] = merged["follow_check"] or req["follow_check"]
            merged["jf_refresh"] = merged["jf_refresh"] or req["jf_refresh"]
            if req["daily_day"] and not merged.get("daily_day"):
                merged["daily_day"] = req["daily_day"]
                merged["daily_engine"] = req["daily_engine"]
            if req["reason"] not in merged["reason"]:
                merged["reason"] = merged["reason"] + "+" + req["reason"]
        _COND.notify_all()
    if req["playback_only"]:
        _ensure_playback_worker()
    else:
        _ensure_worker()
    return req


def playback_request_pending():
    """Return whether a playback-only check is queued or running."""
    with _COND:
        return bool(_PLAYBACK_BUSY or _PLAYBACK_PENDING)


def _jf_refresh_cb():
    try:
        import main as _M
        jf = C.load().get("jellyfin") or {}
        return _M._jf_after_download(jf)
    except Exception as exc:                            # noqa: BLE001
        _log("事件检查后刷新媒体库失败：" + str(exc)[:120])
        return None


def _record_daily(req, result):
    day = str(req.get("daily_day") or "")
    eng = req.get("daily_engine")
    if not day or not isinstance(eng, dict):
        return
    if not result.get("ok"):
        return
    try:
        current = C.load().get("engine") or {}
        if all(current.get(k) == eng.get(k) for k in ("schedule_mode", "daily_time", "timezone")):
            C.patch({"engine": {"last_daily": day}})
    except Exception as exc:                            # noqa: BLE001
        _log("记录每日计划完成状态失败：" + str(exc)[:120])


def _worker_loop(stop):
    global _ACTIVE_REQ, _BUSY
    while not stop.is_set():
        with _COND:
            while not _PENDING and not stop.is_set():
                _COND.wait(timeout=0.5)
            if stop.is_set() and not _PENDING:
                return
            req = _PENDING.pop(0)
            _ACTIVE_REQ = req
            _BUSY = True
        try:
            _run_request(req, stop)
        finally:
            with _COND:
                _ACTIVE_REQ = None
                _BUSY = False
                _COND.notify_all()


def _playback_worker_loop(stop):
    global _PLAYBACK_BUSY
    while not stop.is_set():
        with _COND:
            while not _PLAYBACK_PENDING and not stop.is_set():
                _COND.wait(timeout=0.5)
            if stop.is_set() and not _PLAYBACK_PENDING:
                return
            req = _PLAYBACK_PENDING.pop(0)
            _PLAYBACK_BUSY = True
            _COND.notify_all()
        try:
            _run_request(req, stop)
        finally:
            with _COND:
                _PLAYBACK_BUSY = False
                _COND.notify_all()


def _run_request(req, stop):
    try:
        import engine
    except Exception as exc:                            # noqa: BLE001
        _log("事件检查加载引擎失败：" + str(exc)[:120])
        return
    jf = _jf_refresh_cb if req.get("jf_refresh", True) else None
    while not stop.is_set():
        try:
            r = engine.run_and_save(
                log=_log,
                jf_refresh=jf,
                force=bool(req.get("force")),
                follow_check=bool(req.get("follow_check")),
                playback_only=bool(req.get("playback_only")),
                only_work=req.get("only_work"),
                only_season=req.get("only_season"),
            )
        except Exception as exc:                        # noqa: BLE001
            _log("事件检查失败（%s）：%s" % (req.get("reason"), str(exc)[:160]))
            return
        _record_daily(req, r if isinstance(r, dict) else {})
        if isinstance(r, dict):
            if r.get("queued") or r.get("done") or r.get("failed") or r.get("works"):
                _log("事件检查 %s: %s" % (req.get("reason"), r))
            if r.get("done"):
                try:
                    cfg = C.load()
                    if cfg.get("jf_follow_pending"):
                        import follow_ops
                        _Thread(target=follow_ops.process_pending,
                                kwargs={"force": True}, daemon=True).start()
                except Exception:                       # noqa: BLE001
                    pass
        try:
            sync_schedules()
        except Exception:                               # noqa: BLE001
            pass
        return


def _follow_scheduled(wid):
    request_check("scheduler:follow:%s" % wid, force=True, follow_check=True,
                  only_work=wid)


def _daily_follow_check():
    cfg = C.load()
    eng = cfg.get("engine") or {}
    if not eng.get("enabled", True) or not cfg.get("follow"):
        return
    day = timing.daily_due(eng)
    if not day:
        return
    request_check("scheduler:daily", force=True, follow_check=True,
                  daily_day=day, daily_engine=eng)


def _meta_git_scheduled():
    try:
        import meta_git
        cfg = C.load()
        res = meta_git.check_once(cfg, log=_log)
        if res.get("ok"):
            if res.get("updated"):
                _log("元数据已更新到 %s（%s 个文件）" % (res.get("version"), res.get("files", 0)))
            try:
                import main as _M
                _M._after_meta_git_update(res)
            except Exception as exc:                    # noqa: BLE001
                _log("元数据更新后刷新失败：" + str(exc)[:160])
    except Exception as exc:                            # noqa: BLE001
        _log("元数据 git 计划任务异常：" + str(exc)[:160])
    sync_schedules()


def _jellyfin_refresh_scheduled():
    """Run the configured daily Jellyfin library refresh."""
    try:
        import jelly
        cfg = C.load()
        jf = cfg.get("jellyfin") or {}
        plan = cfg.get("jellyfin_refresh") or {}
        if plan.get("enabled", True) and jf.get("url") and jf.get("api_key"):
            result = jelly.refresh_all(jf["url"], jf["api_key"])
            _log("Jellyfin 定时刷新" + ("已触发" if result.get("ok") else "失败") +
                 ("（已合并近期刷新）" if result.get("coalesced") else ""))
    except Exception as exc:                         # noqa: BLE001
        _log("Jellyfin 定时刷新异常：" + str(exc)[:160])


def _download_fallback():
    """Scheduler fallback for in-flight downloads/offline tasks (cheap check)."""
    try:
        cfg = C.load()
        if not cfg.get("tasks"):
            return
        import engine
        if engine.state_snapshot()["running"]:
            return
        request_check("scheduler:download_fallback", force=True, follow_check=False)
    except Exception:                                   # noqa: BLE001
        pass


def _follow_pending_fallback():
    try:
        cfg = C.load()
        if not cfg.get("jf_follow_pending"):
            return
        import follow_ops
        _Thread(target=follow_ops.process_pending, daemon=True).start()
    except Exception:                                   # noqa: BLE001
        pass


def _played_guard_fallback():
    try:
        import played_guard
        played_guard.clean_placeholder_played(log=_log)
    except Exception:                                   # noqa: BLE001
        pass


def _cloud_temp_sweep():
    """Scheduler maintenance: delete unreferenced Anifin-* cloud temp dirs."""
    try:
        cfg = C.load()
        if not (cfg.get("tasks") or cfg.get("video_target") or
                cfg.get("video_fallback_target") or cfg.get("mounts") or
                cfg.get("history")):
            return
        import video_store
        video_store.sweep_cloud_temp_if_due(cfg, log=_log)
    except Exception as exc:                            # noqa: BLE001
        _log("定期清扫网盘临时目录失败：" + str(exc)[:120])


def _strm_verify_sweep():
    """Scheduler maintenance: re-verify .strm targets in the background only.

    详情读路径零网盘（B09），缓存过期就由这里排队重跑核验。
    """
    try:
        import strm_verify
        strm_verify.sweep(C.load())
    except Exception as exc:                            # noqa: BLE001
        _log("定期核验 .strm 目标失败：" + str(exc)[:120])


def _existing_preserve_next(name, now, *, every=None, daily=None, timezone=None):
    cur = scheduler.get_task(name)
    if not cur or cur.get("next_run") is None:
        return None
    if every is not None and cur.get("every") != float(every):
        return None
    if daily is not None and (cur.get("daily") != daily or
                              cur.get("timezone") != timezone):
        return None
    if float(cur["next_run"]) > now:
        return float(cur["next_run"])
    return None


def sync_schedules(cfg=None):
    """Sync scheduler tasks with current config/follow settings.

    Only scheduler task definitions are managed here; callbacks perform any
    business checks when the scheduler fires them.
    """
    try:
        cfg = cfg if cfg is not None else C.load()
    except Exception:                                   # noqa: BLE001
        cfg = {}
    now = time.time()
    desired = {}
    eng = cfg.get("engine") or {}
    enabled = eng.get("enabled", True)
    follows = [f for f in (cfg.get("follow") or [])
               if isinstance(f, dict) and f.get("id") and f.get("name")]
    if enabled and follows:
        if eng.get("schedule_mode") == "daily":
            daily = str(eng.get("daily_time") or "09:00")
            tz = str(eng.get("timezone") or "Asia/Shanghai")
            due = timing.daily_due(eng)
            nxt = now if due else scheduler.next_daily(now, daily, tz)
            cur = _existing_preserve_next("follow_daily", now, daily=daily,
                                          timezone=tz)
            desired["follow_daily"] = {
                "callback": _daily_follow_check, "daily": daily, "timezone": tz,
                "next_run": cur if cur is not None else nxt,
                "meta": {"kind": "follow_daily", "mode": "daily"},
            }
        else:
            gdef = int(eng.get("interval_minutes") or timing.DEFAULT_FOLLOW_INTERVAL_MINUTES)
            for f in follows:
                wid = str(f.get("id") or "")
                try:
                    iv = max(1, int(f.get("interval_minutes") or gdef)) * 60
                except (TypeError, ValueError):
                    iv = max(1, gdef) * 60
                last = int(f.get("last_check") or 0)
                nxt = (last + iv) if last else now
                if nxt < now:
                    nxt = now
                name = "follow:" + wid
                cur = _existing_preserve_next(name, now, every=iv)
                desired[name] = {
                    "callback": _follow_scheduled, "args": (wid,), "every": iv,
                    "next_run": cur if cur is not None else nxt,
                    "meta": {"kind": "follow", "work_id": wid,
                             "interval_seconds": iv},
                }
    # Necessary timer fallbacks (cheap checks; engine decisions remain in callbacks).
    desired["meta_marker_watch"] = {
        "callback": _watch_meta_marker,
        "every": float(timing.META_MARKER_WATCH_SECONDS),
        "meta": {"kind": "fallback", "source": "meta_changed.marker"},
    }
    desired["download_fallback"] = {
        "callback": _download_fallback, "every": 10.0,
        "meta": {"kind": "fallback", "source": "active_downloads"},
    }
    desired["follow_pending_fallback"] = {
        "callback": _follow_pending_fallback,
        "every": max(10.0, min(60.0, float(timing.seconds("pending_retry_seconds")))),
        "meta": {"kind": "fallback", "source": "jf_follow_pending"},
    }
    desired["played_guard_cleanup"] = {
        "callback": _played_guard_fallback, "every": 20.0,
        "meta": {"kind": "maintenance", "source": "played_guard"},
    }
    try:
        import video_store
        sweep_interval = max(60.0, float(video_store.CLOUD_SWEEP_INTERVAL))
    except Exception:                                   # noqa: BLE001
        sweep_interval = 1800.0
    cur = _existing_preserve_next("cloud_temp_sweep", now, every=sweep_interval)
    desired["cloud_temp_sweep"] = {
        "callback": _cloud_temp_sweep, "every": sweep_interval,
        "next_run": cur if cur is not None else now,
        "meta": {"kind": "maintenance", "source": "cloud_temp"},
    }
    try:
        import strm_verify
        verify_interval = strm_verify.sweep_seconds()
    except Exception:                                   # noqa: BLE001
        verify_interval = 900.0
    cur = _existing_preserve_next("strm_verify_sweep", now, every=verify_interval)
    desired["strm_verify_sweep"] = {
        "callback": _strm_verify_sweep, "every": verify_interval,
        "next_run": cur if cur is not None else now,
        "meta": {"kind": "maintenance", "source": "strm_verify"},
    }
    jf = cfg.get("jellyfin") or {}
    plan = cfg.get("jellyfin_refresh") if isinstance(cfg.get("jellyfin_refresh"), dict) else {}
    if plan.get("enabled", True) and jf.get("url") and jf.get("api_key"):
        daily = str(plan.get("time") or "02:00")
        try:
            timing.validate_jellyfin_refresh({"time": daily})
        except ValueError:
            daily = "02:00"
        tz = str(eng.get("timezone") or "Asia/Shanghai")
        cur = _existing_preserve_next("jellyfin_daily_refresh", now,
                                      daily=daily, timezone=tz)
        desired["jellyfin_daily_refresh"] = {
            "callback": _jellyfin_refresh_scheduled, "daily": daily,
            "timezone": tz,
            "next_run": cur if cur is not None else scheduler.next_daily(now, daily, tz),
            "meta": {"kind": "jellyfin_refresh", "mode": "daily"},
        }
    try:
        import meta_git
        ms = meta_git.settings(cfg)
        if ms.get("enabled", True) and ms.get("mode") == "git":
            interval = max(60.0, float(ms.get("interval_minutes") or 60) * 60.0)
            state = meta_git._load_state(meta_git.OFFICIAL_ROOT)
            last = int(state.get("last_check") or 0)
            nxt = (last + interval) if last else now
            if nxt < now:
                nxt = now
            cur = _existing_preserve_next("meta_git_sync", now, every=interval)
            desired["meta_git_sync"] = {
                "callback": _meta_git_scheduled, "every": interval,
                "next_run": cur if cur is not None else nxt,
                "meta": {"kind": "meta_sync", "interval_seconds": interval},
            }
    except Exception:                                   # noqa: BLE001
        pass

    global _MANAGED_TASKS
    with _LOCK:
        for name in list(_MANAGED_TASKS):
            if name not in desired:
                scheduler.cancel(name)
                _MANAGED_TASKS.discard(name)
    for name, spec in desired.items():
        spec = dict(spec)
        callback = spec.pop("callback")
        scheduler.schedule(name, callback, meta=spec.pop("meta", None),
                           replace=True, **spec)
        with _LOCK:
            _MANAGED_TASKS.add(name)


def start(log=None, stop_event=None, *, start_scheduler=True, sync=True):
    """Install event subscriptions, start scheduler + event worker."""
    global _LOG, _STARTED
    if log is not None:
        _LOG = log
    install()
    _STARTED = True
    _init_marker_state()
    if start_scheduler:
        scheduler.start(log=log, stop_event=stop_event)
    if sync:
        sync_schedules()
    _ensure_worker()
    return True


def wait_idle(timeout=5.0):
    """Wait until queued event checks have finished (useful for tests/shutdown)."""
    deadline = time.time() + float(timeout) if timeout is not None else None
    with _COND:
        while _PENDING or _BUSY or _PLAYBACK_PENDING or _PLAYBACK_BUSY:
            remain = 0.05
            if deadline is not None:
                remain = deadline - time.time()
                if remain <= 0:
                    return False
                remain = min(0.05, remain)
            _COND.wait(timeout=remain)
    return True


def reset():
    """Test hook: stop worker, uninstall subscriptions, clear queues/scheduler."""
    global _WORKER, _PLAYBACK_WORKER, _STOP, _ACTIVE_REQ, _BUSY, _PLAYBACK_BUSY
    global _SUBSCRIBED, _STARTED, _LOG, _LAST_MARKER, _MANAGED_TASKS
    with _LOCK:
        if _STOP is not None:
            _STOP.set()
        _COND.notify_all()
    worker = _WORKER
    playback_worker = _PLAYBACK_WORKER
    if worker is not None and worker.is_alive() and worker is not threading.current_thread():
        worker.join(timeout=1.0)
    if playback_worker is not None and playback_worker.is_alive() and playback_worker is not threading.current_thread():
        playback_worker.join(timeout=1.0)
    with _LOCK:
        _PENDING.clear()
        _PLAYBACK_PENDING.clear()
        _ACTIVE_REQ = None
        _BUSY = False
        _PLAYBACK_BUSY = False
        _WORKER = None
        _PLAYBACK_WORKER = None
        _STOP = None
        _STARTED = False
        _LOG = None
        _MANAGED_TASKS = set()
    uninstall()
    scheduler.stop()
    scheduler.reset()
    with _MARKER_LOCK:
        _LAST_MARKER = None
