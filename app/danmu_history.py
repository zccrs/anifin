"""Per-playback danmu download records for the downloads page and SSE stream.

Kept separate from config["history"] (video downloads) so video history is never
polluted by danmu playback events. Records are persisted atomically and exposed
as a monotonic event stream for /api/events.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time

import events

PATH = os.environ.get("ANIFIN_DANMU_HISTORY", "/data/danmu_history.json")
MAX_RECORDS = 200
MAX_EVENTS = 200
_LOCK = threading.RLock()
_RECORDS: list[dict] = []
_EVENTS: list[dict] = []
_SEQ = 0
_LOADED = False


def _load():
    global _LOADED, _SEQ
    if _LOADED:
        return
    _LOADED = True
    try:
        with open(PATH, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return
    records = data.get("records") if isinstance(data, dict) else data
    if isinstance(records, list):
        _RECORDS[:] = [r for r in records if isinstance(r, dict)][-MAX_RECORDS:]
    if isinstance(data, dict):
        try:
            _SEQ = int(data.get("seq") or 0)
        except (TypeError, ValueError):
            _SEQ = 0
    for rec in _RECORDS:
        try:
            _SEQ = max(_SEQ, int(rec.get("seq") or 0))
        except (TypeError, ValueError):
            pass


def _save():
    parent = os.path.dirname(PATH) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".danmu_history.", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"seq": _SEQ, "records": _RECORDS}, stream,
                      ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, PATH)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def record(status, *, item_id="", series="", season=None, episode=None,
           episode_name="", site_id="", comment_id="", provider="",
           message="", error="", reason="", **extra):
    """Append one danmu download outcome and publish it to SSE subscribers."""
    _load()
    now = int(time.time())
    with _LOCK:
        global _SEQ
        _SEQ += 1
        rec = {
            "id": "dm-%d-%d" % (now * 1000, _SEQ),
            "seq": _SEQ,
            "at": now,
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "status": str(status or ""),
            "item_id": str(item_id or ""),
            "series": str(series or ""),
            "season": season,
            "episode": episode,
            "episode_name": str(episode_name or ""),
            "site_id": str(site_id or ""),
            "comment_id": str(comment_id or ""),
            "provider": str(provider or (
                f"{site_id}:{comment_id}" if site_id and comment_id else "")),
            "message": str(message or ""),
            "error": str(error or ""),
            "reason": str(reason or ""),
        }
        for key, value in extra.items():
            if key not in rec:
                rec[key] = value
        _RECORDS.append(rec)
        del _RECORDS[:-MAX_RECORDS]
        _EVENTS.append(rec)
        del _EVENTS[:-MAX_EVENTS]
        try:
            _save()
        except OSError as exc:  # noqa: BLE001
            print(f"[danmu_history] save failed: {str(exc)[:120]}", flush=True)
    events.publish("danmu.download", rec)
    return rec


def records(limit=MAX_RECORDS):
    _load()
    with _LOCK:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = MAX_RECORDS
        if limit <= 0:
            return []
        return [dict(r) for r in reversed(_RECORDS[-limit:])]


def latest_seq():
    _load()
    with _LOCK:
        return _SEQ


def events_after(seq):
    _load()
    try:
        seq = int(seq or 0)
    except (TypeError, ValueError):
        seq = 0
    with _LOCK:
        return [dict(r) for r in _EVENTS if int(r.get("seq") or 0) > seq]


def reset_state():
    """Reset in-memory and persisted state (tests only)."""
    global _LOADED, _SEQ
    with _LOCK:
        _LOADED = True
        _SEQ = 0
        _RECORDS.clear()
        _EVENTS.clear()
        try:
            os.unlink(PATH)
        except OSError:
            pass
