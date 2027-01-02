"""Per-playback danmu download records for the downloads page and SSE stream.

Kept separate from config["history"] (video downloads) so video history is never
polluted by danmu playback events. Each episode/task has a single row whose
state is updated in place as it moves through triggered/queued/saved/failed/
skipped. Records are persisted atomically and exposed as a monotonic event
stream for /api/events.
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

_STATE_FIELDS = ("status", "at", "time", "message", "error", "reason", "seq")
_META_FIELDS = ("item_id", "series", "season", "episode", "episode_name",
                "site_id", "comment_id", "provider")


def _task_key(item_id="", series="", season=None, episode=None):
    """Identity of one danmu download task (same episode/item)."""
    item_id = str(item_id or "").strip()
    if item_id:
        return "item:" + item_id
    series = str(series or "").strip()
    if series or season is not None or episode is not None:
        return "ep:%s|%s|%s" % (series, season, episode)
    return ""


def _record_task_key(rec):
    return _task_key(rec.get("item_id"), rec.get("series"),
                     rec.get("season"), rec.get("episode"))


def _merge_into(base, rec):
    """Apply a newer task state to an existing record, keeping its id/position."""
    for key in _STATE_FIELDS:
        if key in rec:
            base[key] = rec[key]
    for key in _META_FIELDS:
        value = rec.get(key)
        if value not in (None, ""):
            base[key] = value
    for key, value in rec.items():
        if key in base or key in _STATE_FIELDS or key in _META_FIELDS:
            continue
        if value not in (None, ""):
            base[key] = value
    if not base.get("id") and rec.get("id"):
        base["id"] = rec["id"]


def _load():
    global _LOADED, _SEQ
    with _LOCK:
        if _LOADED:
            return
        try:
            with open(PATH, encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError):
            _LOADED = True
            return
        records = data.get("records") if isinstance(data, dict) else data
        if isinstance(records, list):
            # Older versions recorded a throttled skip on every repeated
            # playback; drop those misleading rows when migrating.
            loaded = [
                dict(r) for r in records
                if isinstance(r, dict)
                and not (str(r.get("status") or "") == "skipped"
                         and str(r.get("reason") or "") == "throttled")
            ]
            # Legacy files (v2.1.107+) appended one row per status change; fold
            # duplicate rows of the same task into the first slot, latest state wins.
            merged = []
            by_key = {}
            for rec in loaded:
                key = _record_task_key(rec)
                if key and key in by_key:
                    _merge_into(merged[by_key[key]], rec)
                else:
                    if key:
                        by_key[key] = len(merged)
                    merged.append(rec)
            _RECORDS[:] = merged[-MAX_RECORDS:]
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
        _LOADED = True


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


def _keep_existing(existing, rec):
    """Skip noisy repeated skip rows and never downgrade saved to skipped."""
    if str(rec.get("status") or "") != "skipped":
        return False
    old_status = str(existing.get("status") or "")
    if old_status == "saved":
        return True
    if old_status != "skipped":
        return False
    for key in ("reason", "message", "error"):
        if str(existing.get(key) or "") != str(rec.get(key) or ""):
            return False
    for key in _META_FIELDS:
        value = rec.get(key)
        if value not in (None, "") and value != existing.get(key):
            return False
    return True


def record(status, *, item_id="", series="", season=None, episode=None,
           episode_name="", site_id="", comment_id="", provider="",
           message="", error="", reason="", **extra):
    """Record a danmu download state change and publish it to SSE subscribers.

    The same item/episode updates its existing row in place (stable id and
    position); the event stream still gets a new seq for every state change.
    """
    _load()
    now = int(time.time())
    with _LOCK:
        global _SEQ
        rec = {
            "item_id": str(item_id or ""),
            "series": str(series or ""),
            "season": season,
            "episode": episode,
            "episode_name": str(episode_name or ""),
            "site_id": str(site_id or ""),
            "comment_id": str(comment_id or ""),
            "provider": str(provider or (
                f"{site_id}:{comment_id}" if site_id and comment_id else "")),
            "status": str(status or ""),
            "message": str(message or ""),
            "error": str(error or ""),
            "reason": str(reason or ""),
        }
        for key, value in extra.items():
            if key not in rec and key not in ("id", "seq", "at", "time"):
                rec[key] = value
        key = _record_task_key(rec)
        existing = None
        if key:
            for old in reversed(_RECORDS):
                if _record_task_key(old) == key:
                    existing = old
                    break
        if existing is not None and _keep_existing(existing, rec):
            return dict(existing)
        _SEQ += 1
        rec["id"] = "dm-%d-%d" % (now * 1000, _SEQ)
        rec["seq"] = _SEQ
        rec["at"] = now
        rec["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        if existing is not None:
            _merge_into(existing, rec)
            saved = existing
        else:
            _RECORDS.append(rec)
            del _RECORDS[:-MAX_RECORDS]
            saved = rec
        snapshot = dict(saved)
        _EVENTS.append(snapshot)
        del _EVENTS[:-MAX_EVENTS]
        try:
            _save()
        except OSError as exc:  # noqa: BLE001
            print(f"[danmu_history] save failed: {str(exc)[:120]}", flush=True)
    events.publish("danmu.download", snapshot)
    return snapshot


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
