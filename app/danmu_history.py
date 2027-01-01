"""Per-playback danmu download records for the downloads page and SSE stream.

Kept separate from config["history"] (video downloads) so video history is never
polluted by danmu playback events. Records are merged per danmu task (item_id,
or series/season/episode when item_id is absent) so one task keeps a single
entry whose status/message are updated in place; the event stream still carries
every update. Records are persisted atomically and exposed newest-updated first.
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
_TEXT_FIELDS = ("item_id", "series", "episode_name", "site_id", "comment_id",
                "provider")
_OUTCOME_FIELDS = ("status", "message", "error", "reason")
_FIXED_FIELDS = set(_TEXT_FIELDS) | set(_OUTCOME_FIELDS) | {
    "id", "seq", "at", "time", "season", "episode",
}


def _key_part(value):
    return "" if value is None else str(value).strip()


def _task_key(rec):
    """Identity of one danmu task: item_id first, else series/season/episode."""
    if not isinstance(rec, dict):
        return None
    item_id = _key_part(rec.get("item_id"))
    if item_id:
        return ("item", item_id)
    series = _key_part(rec.get("series"))
    if series:
        return ("series", series, _key_part(rec.get("season")),
                _key_part(rec.get("episode")))
    return None


def _seq_of(rec):
    try:
        return int(rec.get("seq") or 0)
    except (TypeError, ValueError):
        return 0


def _merge_record(base, update):
    """Apply a newer outcome for the same task onto ``base`` in place."""
    for field in _TEXT_FIELDS:
        value = str(update.get(field) or "")
        if value:
            base[field] = value
    for field in ("season", "episode"):
        value = update.get(field)
        if value is not None and value != "":
            base[field] = value
    for field in _OUTCOME_FIELDS:
        if field in update:
            base[field] = str(update.get(field) or "")
    if "seq" in update:
        base["seq"] = _seq_of(update)
    if "at" in update:
        base["at"] = update.get("at")
    if "time" in update:
        base["time"] = update.get("time") or ""
    for key, value in update.items():
        if key not in _FIXED_FIELDS:
            base[key] = value
    return base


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
        merged: list[dict] = []
        for item in records:
            if not isinstance(item, dict):
                continue
            rec = dict(item)
            key = _task_key(rec)
            target = None
            if key is not None:
                for existing in merged:
                    if _task_key(existing) == key:
                        target = existing
                        break
            if target is not None:
                _merge_record(target, rec)
            else:
                merged.append(rec)
        merged.sort(key=_seq_of)
        _RECORDS[:] = merged[-MAX_RECORDS:]
    if isinstance(data, dict):
        try:
            _SEQ = int(data.get("seq") or 0)
        except (TypeError, ValueError):
            _SEQ = 0
    for rec in _RECORDS:
        _SEQ = max(_SEQ, _seq_of(rec))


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
    """Merge one danmu download outcome into its task and publish it to SSE."""
    _load()
    now = int(time.time())
    with _LOCK:
        global _SEQ
        _SEQ += 1
        incoming = {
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
            if key not in incoming and key != "id":
                incoming[key] = value
        task_key = _task_key(incoming)
        rec = None
        if task_key is not None:
            for existing in _RECORDS:
                if _task_key(existing) == task_key:
                    rec = _merge_record(existing, incoming)
                    _RECORDS.remove(existing)
                    _RECORDS.append(rec)
                    break
        if rec is None:
            incoming["id"] = "dm-%d-%d" % (now * 1000, _SEQ)
            rec = incoming
            _RECORDS.append(rec)
        del _RECORDS[:-MAX_RECORDS]
        _EVENTS.append(dict(rec))
        del _EVENTS[:-MAX_EVENTS]
        try:
            _save()
        except OSError as exc:  # noqa: BLE001
            print(f"[danmu_history] save failed: {str(exc)[:120]}", flush=True)
        out = dict(rec)
    events.publish("danmu.download", out)
    return out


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
        return [dict(r) for r in _EVENTS if _seq_of(r) > seq]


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
