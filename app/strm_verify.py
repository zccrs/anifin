"""作品详情页 .strm 存在性核验缓存：读路径零网盘、零写副作用。

B09 约束：``/api/work`` 详情只能读本地 ``.strm``，绝不列网盘目录。核验（云端
视频是否还在）由本模块的后台 worker / 定时 sweep 执行，结果落盘；详情读路径
只读该缓存，缓存缺失或过期一律按“不可核验 → 保留本地 strm”处理。

删重复 ``.strm``（``VideoManager.cleanup_duplicate_strm``）连同 ``jf_refresh``
通知也只在后台核验里发生，详情 GET 不再有写副作用。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import re
import threading
import time

DEFAULT_TTL = 6 * 3600.0
DEFAULT_SWEEP_INTERVAL = 900.0
MIN_REFRESH_INTERVAL = 60.0
PRUNE_AGE = 30 * 86400.0

_Thread = threading.Thread

_LOCK = threading.Lock()
_PENDING = set()
_LAST_RUN = {}
_QUEUE = queue.Queue(maxsize=512)
_WORKER = None
_STOP = None
_LOGGER = None
_EPISODE_STATUS = {}
_SAFE_KEY = re.compile(r"[^0-9A-Za-z._-]")


def log(msg):
    try:
        if _LOGGER is not None:
            _LOGGER(msg)
            return
    except Exception:                                   # noqa: BLE001
        pass
    try:
        import logging
        logging.getLogger("anifin.strm_verify").info(msg)
    except Exception:                                   # noqa: BLE001
        pass


def ttl_seconds():
    try:
        return max(0.0, float(os.environ.get("ANIFIN_STRM_VERIFY_TTL", DEFAULT_TTL)))
    except (TypeError, ValueError):
        return DEFAULT_TTL


def sweep_seconds():
    try:
        return max(60.0, float(os.environ.get("ANIFIN_STRM_VERIFY_SWEEP", DEFAULT_SWEEP_INTERVAL)))
    except (TypeError, ValueError):
        return DEFAULT_SWEEP_INTERVAL


def cache_root():
    """核验缓存目录：状态目录而非元数据目录（不能被 JF 扫描/提交）。"""
    env = str(os.environ.get("ANIFIN_STRM_VERIFY_DIR") or "").strip()
    if env:
        return env
    return "/data/.anifin-overlay/strm-verify"


def work_key(work):
    if not isinstance(work, dict):
        return ""
    raw = str(work.get("id") or "").strip() or str(work.get("path") or "").strip()
    if not raw:
        return ""
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    return _SAFE_KEY.sub("_", raw)[:64] + "-" + digest


def _snapshot(work):
    """核验所需的作品快照（不含体积大的 seasons 明细）。"""
    if not isinstance(work, dict):
        return {}
    return {k: v for k, v in work.items()
            if k not in ("seasons", "videos", "episodes", "detail")}


def _cache_path(work):
    key = work_key(work)
    if not key:
        return ""
    return os.path.join(cache_root(), key + ".json")


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path, payload):
    # 每次唯一临时名：worker / sweep / 手动整理可能并发写同一作品缓存。
    tmp = "%s.%d.%d.%d.tmp" % (path, os.getpid(), threading.get_ident(), time.time_ns())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def _decode_targets(payload):
    out = {}
    targets = payload.get("targets") if isinstance(payload, dict) else None
    if not isinstance(targets, dict):
        return out
    for key, recs in targets.items():
        provider, _, mid = str(key).partition("|")
        if not provider or not isinstance(recs, list):
            continue
        out[(provider, mid)] = [r for r in recs if isinstance(r, dict)]
    return out


def _encode_targets(verified):
    out = {}
    for key, recs in (verified or {}).items():
        try:
            provider, mid = key
        except (TypeError, ValueError):
            continue
        out["%s|%s" % (provider, mid)] = list(recs or [])
    return out


def files_signature(files):
    """本地 .strm 集合指纹：路径 + URL，用于识别缓存之后新增/改写/删除的 strm。"""
    items = []
    for entry in files or []:
        if not isinstance(entry, dict):
            continue
        items.append((str(entry.get("rel") or ""), str(entry.get("url") or "")))
    items.sort()
    raw = json.dumps(items, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _fresh_payload(cfg, work, now=None, files=None):
    """未过期的缓存内容；损坏字段（含坏 ts）按过期处理，绝不抛给读路径。

    传入 ``files`` 时还要求本地 strm 集合与核验落盘时完全一致；旧版缓存
    没有指纹、或本地新增/改写/删除了 strm，都按过期处理，避免用旧快照
    把刚下载的集误判成“网盘已删除”而隐藏。
    """
    path = _cache_path(work)
    if not path:
        return None
    payload = _read_json(path)
    if not payload:
        return None
    try:
        ts = float(payload.get("ts") or 0)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts):
        return None
    if files is not None:
        stored = payload.get("files_sig")
        if not isinstance(stored, str) or stored != files_signature(files):
            return None
    ttl = ttl_seconds()
    now = time.time() if now is None else now
    if ttl > 0 and (now - ts) > ttl:
        return None
    return payload


def lookup(cfg, work, now=None, files=None):
    """读路径唯一入口：只读本地缓存，绝不触发网盘请求。

    返回 ``(records, current)``：``records`` 是 ``{(provider, mount_id): [records]}``；
    ``current`` 表示是否有未过期且与当前本地 strm 集合同步的核验快照。缓存缺失/
    过期/本地新增或改写 strm 后指纹不符时 ``records`` 为 ``{}``，调用方据此按
    “不可核验 → 保留本地 strm”处理。
    """
    payload = _fresh_payload(cfg, work, now, files=files)
    if payload is None:
        return {}, False
    return _decode_targets(payload), True


def load(cfg, work, now=None, files=None):
    return lookup(cfg, work, now, files=files)[0]


def save(cfg, work, verified, now=None, files=None):
    path = _cache_path(work)
    if not path:
        return False
    if files is None:
        try:
            import video_manager as VM
            files = VM.VideoManager(cfg)._collect_strm_files(work)
        except Exception:                               # noqa: BLE001
            files = []
    return _write_json(path, {
        "ts": time.time() if now is None else now,
        "work": _snapshot(work),
        "files_sig": files_signature(files),
        "targets": _encode_targets(verified),
    })


def refresh(cfg, work, *, cleanup=True):
    """后台核验：列网盘真实视频 → 收敛重复 .strm → 落盘缓存。

    只允许后台 worker / 定时任务 / 下载整理调用；详情 GET 不得调用。
    """
    import video_manager as VM
    vm = VM.VideoManager(cfg)
    files = vm._collect_strm_files(work)
    verified = vm._verified_target_records(work) if files else {}
    if cleanup and files:
        try:
            removed = set(vm.cleanup_duplicate_strm(
                work, files=files, verified=verified) or [])
        except Exception as exc:                        # noqa: BLE001
            log("清理重复 .strm 失败：%s" % str(exc)[:120])
        else:
            if removed:
                files = [f for f in files
                         if vm._writable_strm_path(f, work) not in removed]
    save(cfg, work, verified, files=files)
    return verified


def episode_key(work, season, episode):
    return (work_key(work), int(season), int(episode))


def episode_status(work, season, episode):
    """Latest user-requested single-episode verification state."""
    try:
        key = episode_key(work, season, episode)
    except (TypeError, ValueError):
        return {"state": "missing", "updated_at": None}
    with _LOCK:
        return dict(_EPISODE_STATUS.get(key) or {"state": "missing", "updated_at": None})


def request_episode(cfg, work, season, episode):
    """Verify only one episode on a background thread and expose its progress."""
    try:
        season, episode = int(season), int(episode)
        key = episode_key(work, season, episode)
    except (TypeError, ValueError):
        return False
    if not work_key(work) or season < 0 or episode < 0:
        return False
    now = time.time()
    with _LOCK:
        current = _EPISODE_STATUS.get(key) or {}
        if current.get("state") == "in_progress":
            return False
        _EPISODE_STATUS[key] = {"state": "in_progress", "updated_at": now,
                                "season": season, "episode": episode}

    def run():
        try:
            import video_manager as VM
            verified = VM.VideoManager(cfg)._verified_target_records(
                work, season=season, episode=episode, strict=True)
            found = any(int(rec.get("season") or 0) == season and
                        int(rec.get("episode") or 0) == episode
                        for records in verified.values() for rec in records)
            state = "success" if found else "missing"
        except Exception as exc:  # noqa: BLE001
            log("单集 .strm 核验失败：%s" % str(exc)[:120])
            state = "failed"
        with _LOCK:
            _EPISODE_STATUS[key] = {"state": state, "updated_at": time.time(),
                                    "season": season, "episode": episode}

    try:
        _Thread(target=run, daemon=True, name="strm-verify-episode").start()
    except Exception as exc:  # noqa: BLE001
        log("启动单集 .strm 核验线程失败：%s" % str(exc)[:120])
        with _LOCK:
            _EPISODE_STATUS[key] = {"state": "failed", "updated_at": time.time(),
                                    "season": season, "episode": episode}
        return False
    return True


def request_refresh(cfg, work, *, force=False, cooldown=None):
    """把作品排进后台核验队列；同一作品有冷却，重复请求直接丢弃。"""
    key = work_key(work)
    if not key:
        return False
    now = time.time()
    wait = MIN_REFRESH_INTERVAL if cooldown is None else max(0.0, float(cooldown))
    with _LOCK:
        if key in _PENDING:
            return False
        last = float(_LAST_RUN.get(key) or 0)
        if not force and last and (now - last) < wait:
            return False
        _PENDING.add(key)
    try:
        _QUEUE.put_nowait((key, cfg if isinstance(cfg, dict) else None,
                           _snapshot(work)))
    except queue.Full:
        with _LOCK:
            _PENDING.discard(key)
        return False
    return True


def pending():
    with _LOCK:
        return len(_PENDING)


def _worker_loop(stop):
    while not stop.is_set():
        try:
            key, cfg, work = _QUEUE.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            refresh(cfg, work)
        except Exception as exc:                        # noqa: BLE001
            log("后台核验 .strm 失败：%s" % str(exc)[:120])
        finally:
            with _LOCK:
                _PENDING.discard(key)
                _LAST_RUN[key] = time.time()


def start(log_fn=None):
    """启动后台核验 worker（幂等）。只在服务启动时调用。"""
    global _WORKER, _STOP, _LOGGER
    if log_fn is not None:
        _LOGGER = log_fn
    with _LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return True
        _STOP = threading.Event()
        stop = _STOP
        _WORKER = _Thread(target=_worker_loop, args=(stop,), daemon=True,
                          name="strm-verify")
    _WORKER.start()
    return True


def stop():
    global _WORKER, _STOP
    with _LOCK:
        worker, stop_ev = _WORKER, _STOP
        _WORKER, _STOP = None, None
    if stop_ev is not None:
        stop_ev.set()
    if worker is not None and worker.is_alive() and worker is not threading.current_thread():
        worker.join(timeout=1.0)


def reset():
    """测试钩子：停 worker 并清空队列/冷却状态。"""
    stop()
    while True:
        try:
            _QUEUE.get_nowait()
        except queue.Empty:
            break
    with _LOCK:
        _PENDING.clear()
        _LAST_RUN.clear()
        _EPISODE_STATUS.clear()


def sweep(cfg=None, *, limit=25, now=None):
    """定时 sweep：把缓存已过期的作品重新排进后台核验。返回入队数量。

    候选按缓存时间从旧到新；同一作品在一次 sweep 周期内试过就跳过，避免核验
    一直失败的作品长期占满名额。超龄（作品已不在库里）的缓存顺手清掉。
    """
    root = cache_root()
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    now = time.time() if now is None else now
    stale_after = max(60.0, ttl_seconds() / 2.0)
    retry_after = 2 * sweep_seconds()
    candidates = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(root, name)
        payload = _read_json(path)
        work = payload.get("work") if isinstance(payload, dict) else {}
        if not isinstance(work, dict) or not work:
            work = {}
        try:
            ts = float(payload.get("ts") or 0) if payload else 0.0
        except (TypeError, ValueError):
            ts = 0.0
        if not math.isfinite(ts):
            ts = 0.0
        if not work or (now - ts) > PRUNE_AGE:
            # 坏缓存 / 作品已不在库：超龄删除，避免无界增长
            try:
                if (now - os.path.getmtime(path)) > PRUNE_AGE:
                    os.remove(path)
            except OSError:
                pass
            continue
        if (now - ts) >= stale_after:
            candidates.append((ts, name, work))
    candidates.sort()
    queued = 0
    for _ts, _name, work in candidates:
        if queued >= limit:
            break
        if request_refresh(cfg, work, cooldown=retry_after):
            queued += 1
    with _LOCK:
        cutoff = now - 86400.0
        for key in [k for k, seen in _LAST_RUN.items() if seen < cutoff]:
            _LAST_RUN.pop(key, None)
    return queued
