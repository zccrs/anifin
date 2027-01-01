"""Debounced Jellyfin local media updates for writes to the writable metadata layer.

The app writes upper files directly (downloads, metadata refresh, translations,
follow projections, quarter libraries) without going through the read-only FUSE
mounts. Jellyfin's realtime inotify watcher never sees those writes, and a full
``/Library/Refresh`` rescans every library. Instead, collect the changed paths,
map them to the visible Jellyfin library paths, and send one debounced
``POST /Library/Media/Updated`` batch.
"""
from __future__ import annotations

import os
import threading

import config as C
import jelly
import meta_layout as ML

DEBOUNCE_SECONDS = 2.0
MAX_BATCH = 100

_lock = threading.RLock()
_flush_lock = threading.Lock()
_pending = {}
_timer = None


def _log(msg):
    try:
        import main as _M
        _M.log(msg)
    except Exception:                               # noqa: BLE001
        pass


def _under(path, root):
    try:
        path = os.path.abspath(str(path or ""))
        root = os.path.abspath(str(root or ""))
        return bool(root) and os.path.commonpath([path, root]) == root
    except (TypeError, ValueError, OSError):
        return False


def _managed_roots(meta_dir=None):
    import jf_libraries
    roots = [ML.USER_LAYER_ROOT, ML.META_ROOT,
             jf_libraries.USER_LIBRARY_ROOT, jf_libraries.QUARTER_LIBRARY_ROOT]
    if meta_dir:
        try:
            roots.append(ML.writable_meta_root(meta_dir))
        except Exception:                           # noqa: BLE001
            pass
    return [r for r in roots if r]


def _is_managed(abs_path, meta_dir=None):
    return any(_under(abs_path, root) for root in _managed_roots(meta_dir))


def _is_ignored(path):
    name = os.path.basename(str(path or "").rstrip("/"))
    if not name or name.startswith("."):
        return True
    low = name.lower()
    if low.endswith((".tmp", ".tmp-writing", ".sources.json", ".anifin-stat")):
        return True
    return ".tmp." in low or ".tmp-" in low


def _abs_path(path, meta_dir=None):
    text = str(path or "").strip()
    if not text:
        return ""
    if not os.path.isabs(text):
        text = os.path.join(ML.writable_meta_root(meta_dir), text)
    return os.path.abspath(text)


def _refresh_target(abs_path):
    """Return the directory Jellyfin should refresh for a changed path."""
    if os.path.isdir(abs_path):
        return abs_path
    if os.path.isfile(abs_path):
        return os.path.dirname(abs_path)
    base = os.path.basename(abs_path.rstrip("/"))
    # Deleted file: refresh its parent directory. Deleted work/season dir:
    # keep the directory path itself so Jellyfin resolves the closest parent.
    if "." in base and not base.startswith("Season "):
        return os.path.dirname(abs_path)
    return abs_path


def _targets_for_rel(rel):
    import jf_libraries
    rel = str(rel or "").strip("/")
    if not rel or rel.startswith(".."):
        return []
    out = []
    try:
        user_rel = jf_libraries.user_virtual_rel(rel)
        user_abs = os.path.join(jf_libraries.USER_LIBRARY_ROOT,
                                *user_rel.split("/"))
        if os.path.exists(user_abs):
            out.append(ML.jf_visible_path(user_abs))
    except Exception:                               # noqa: BLE001
        pass
    parts = rel.split("/")
    quarter_work = (len(parts) >= 2 and parts[0] in ("动漫", "电视剧")
                    and jf_libraries.QUARTER.fullmatch(parts[1]))
    movie_work = len(parts) >= 2 and parts[0] == "电影"
    if quarter_work or movie_work:
        try:
            q_rel = jf_libraries.quarter_virtual_rel(rel)
            if quarter_work or q_rel != rel:
                q_abs = os.path.join(jf_libraries.QUARTER_LIBRARY_ROOT,
                                     *q_rel.split("/"))
                if os.path.exists(q_abs):
                    out.append(ML.jf_visible_path(q_abs))
        except Exception:                           # noqa: BLE001
            pass
    return sorted(set(out))


def _targets_for_abs(abs_path, meta_dir=None):
    import jf_libraries
    abs_path = os.path.abspath(abs_path)
    for root in (jf_libraries.USER_LIBRARY_ROOT, jf_libraries.QUARTER_LIBRARY_ROOT):
        if _under(abs_path, root):
            if os.path.exists(abs_path):
                return [ML.jf_visible_path(abs_path)]
            parent = os.path.dirname(abs_path)
            if parent and parent != root and os.path.exists(parent):
                return [ML.jf_visible_path(parent)]
            return []
    target = _refresh_target(abs_path)
    roots = [ML.USER_LAYER_ROOT, ML.META_ROOT]
    if meta_dir:
        roots.append(ML.writable_meta_root(meta_dir))
    for root in roots:
        if root and _under(target, root):
            rel = os.path.relpath(target, root).replace(os.sep, "/")
            return _targets_for_rel(rel)
    return []


def _schedule(delay=None):
    global _timer
    d = DEBOUNCE_SECONDS if delay is None else max(0.0, float(delay))
    with _lock:
        if _timer is not None:
            _timer.cancel()
        timer = threading.Timer(d, _flush_async)
        timer.daemon = True
        _timer = timer
        timer.start()


def _flush_async():
    try:
        flush_now("debounce")
    except Exception as exc:                        # noqa: BLE001
        _log(f"Jellyfin 局部刷新异常：{str(exc)[:120]}")


def notify_path(path, update_type="Modified", reason="", meta_dir=None, delay=None):
    """Record one changed path and schedule a coalesced local Jellyfin update."""
    abs_path = _abs_path(path, meta_dir)
    if not abs_path or _is_ignored(abs_path) or not _is_managed(abs_path, meta_dir):
        return False
    with _lock:
        _pending[abs_path] = {"update_type": str(update_type or "Modified"),
                              "meta_dir": str(meta_dir) if meta_dir else ""}
    _schedule(delay)
    return True


def notify_paths(paths, update_type="Modified", reason="", meta_dir=None, delay=None):
    changed = 0
    for path in paths or []:
        if notify_path(path, update_type=update_type, reason=reason,
                       meta_dir=meta_dir, delay=delay):
            changed += 1
    return changed


def pending_count():
    with _lock:
        return len(_pending)


def flush_now(reason="manual"):
    """Send all pending paths as one (or a few bounded) local update request(s)."""
    global _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        if not _pending:
            return {"ok": True, "sent": 0, "skipped": True, "paths": []}
        pending = dict(_pending)
        _pending.clear()
    with _flush_lock:
        try:
            cfg = C.load()
            jf = cfg.get("jellyfin") or {}
            url = str(jf.get("url") or "").rstrip("/")
            key = str(jf.get("api_key") or "")
        except Exception as exc:                    # noqa: BLE001
            with _lock:
                for path, meta in pending.items():
                    _pending.setdefault(path, meta)
            return {"ok": False, "error": str(exc)[:120], "paths": []}
        if not (url and key):
            return {"ok": False, "skipped": True, "error": "Jellyfin 未配置",
                    "paths": []}
        updates = {}
        for abs_path, meta in pending.items():
            utype = (meta or {}).get("update_type") or "Modified"
            meta_dir = (meta or {}).get("meta_dir") or None
            for jf_path in _targets_for_abs(abs_path, meta_dir=meta_dir):
                updates[jf_path] = utype
        if not updates:
            return {"ok": True, "sent": 0, "skipped": True, "paths": []}
        paths = sorted(updates)
        ok = True
        codes = []
        for start in range(0, len(paths), MAX_BATCH):
            chunk = paths[start:start + MAX_BATCH]
            result = jelly.media_updated(
                url, key, [{"Path": p, "UpdateType": updates[p]} for p in chunk])
            ok = ok and bool(result.get("ok"))
            codes.append(result.get("code") or result.get("error") or "")
        out = {"ok": ok, "sent": len(paths), "paths": paths, "codes": codes,
               "reason": str(reason or "")}
        if ok:
            _log(f"Jellyfin 局部刷新 {len(paths)} 个路径（{reason or '变更'}）")
        else:
            _log(f"Jellyfin 局部刷新失败：{out}")
        return out


def reset():
    """Clear pending state (tests)."""
    global _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
        _pending.clear()
