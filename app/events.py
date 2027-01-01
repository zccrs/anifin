"""Small in-process event helpers and debounced task scheduling.

This is intentionally dependency-free.  It covers the parts we actually need
from event-driven media apps: publish/subscribe for internal signals and a
keyed debounce so a batch of download completions triggers one media-server
refresh instead of one refresh per completed task.
"""
from __future__ import annotations

import logging
import threading
import time

_LOCK = threading.RLock()
_SUBS: dict[str, list] = {}
_TIMERS: dict[str, threading.Timer] = {}
_REVISION = 0
_SSE_CHANGE_EVENTS = frozenset({
    "download.requested", "tasks.changed", "config.changed", "meta.updated",
    "library.changed", "library.updated", "library.invalidated",
    "follow.changed", "follow.refresh", "follow.refresh_requested",
    "file.landed", "file_created", "download.completed",
    "playback.requested", "check.requested", "meta.marker.changed",
    "meta_changed", "metadata.updated",
})


def subscribe(event: str, callback, *, once: bool = False):
    """Register a callback for *event*. Returns an unsubscribe function."""
    with _LOCK:
        _SUBS.setdefault(str(event), []).append((callback, bool(once)))

    def _off():
        with _LOCK:
            entries = _SUBS.get(str(event)) or []
            _SUBS[str(event)] = [e for e in entries if e[0] is not callback]

    return _off


def publish(event: str, payload=None) -> int:
    """Call subscribers synchronously; a failing subscriber never breaks others."""
    global _REVISION
    with _LOCK:
        if str(event) in _SSE_CHANGE_EVENTS:
            _REVISION += 1
        entries = list(_SUBS.get(str(event)) or [])
        if entries:
            remaining = []
            for cb, once in entries:
                if not once:
                    remaining.append((cb, once))
            _SUBS[str(event)] = remaining
    called = 0
    for cb, _once in entries:
        try:
            cb(payload)
            called += 1
        except Exception:  # noqa: BLE001
            logging.getLogger("anifin.events").exception("event subscriber failed: %s", event)
    return called


def revision() -> int:
    """Return a monotonic counter for SSE consumers watching bus activity."""
    with _LOCK:
        return _REVISION


def debounce(key: str, delay: float, callback, *args, **kwargs) -> bool:
    """Schedule callback after *delay* seconds, coalescing calls with same key.

    Returns True because a run is always scheduled (new or replacement).  The
    callback receives its own args/kwargs; any previous pending callback with
    the same key is cancelled.  Callback exceptions are logged, never raised
    from the timer thread.
    """
    delay = max(0.0, float(delay))
    key = str(key)

    def _run():
        with _LOCK:
            _TIMERS.pop(key, None)
        try:
            callback(*args, **kwargs)
        except Exception:  # noqa: BLE001
            logging.getLogger("anifin.events").exception("debounced task failed: %s", key)

    with _LOCK:
        old = _TIMERS.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(delay, _run)
        timer.daemon = True
        _TIMERS[key] = timer
        timer.start()
    return True


def cancel(key: str) -> bool:
    with _LOCK:
        timer = _TIMERS.pop(str(key), None)
    if timer is not None:
        timer.cancel()
        return True
    return False


def pending(key: str | None = None) -> int:
    with _LOCK:
        if key is not None:
            return 1 if str(key) in _TIMERS else 0
        return len(_TIMERS)
