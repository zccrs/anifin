"""Download history normalization helpers.

A download for one episode is one record whose status changes in place while
it moves through searching/queued/downloading/done/failed.  Older clients and
older code appended separate records for each attempt/state; this module
provides the canonical key + merge helpers and removes those legacy duplicates
from the displayed history.
"""


def task_hash(item):
    return str(item.get("hash") or item.get("cloud_hash") or "").strip().lower()


def episode_key(item):
    work, ep = item.get("work"), item.get("ep")
    if work in (None, "") or ep in (None, ""):
        return None
    return str(work), str(item.get("season") or 1), str(ep)


def record_key(item):
    """Canonical key for one downloadable file/record."""
    return episode_key(item)


_VOLATILE = (
    "error", "warning", "stage", "state", "progress", "progress_text",
    "task_state", "retries", "cooldown_until", "state_updated",
    "strm", "size_bytes", "name", "download_type", "preexisting",
    "done_at", "finished_at", "started_at",
)


def merge_record(current, entry, now):
    """Update one history record in place with the latest state.

    The first ``added`` timestamp is retained, old transient fields are cleared
    unless supplied by the new state, and useful file metadata is kept when a
    later failure record does not carry it.
    """
    added = current.get("added")
    old_name = current.get("name")
    old_size = current.get("size_bytes", current.get("size"))
    old_title = current.get("title")
    new_status = str(entry.get("status") or "")
    for key in _VOLATILE:
        if key not in entry:
            current.pop(key, None)
    current.update(entry)
    if added not in (None, ""):
        current["added"] = added
    current["at"] = now
    current["updated"] = now
    if new_status == "done":
        if not current.get("name") and old_name:
            current["name"] = old_name
        if current.get("size_bytes") in (None, 0) and old_size not in (None, 0):
            current["size_bytes"] = old_size
        if not current.get("title") and old_title:
            current["title"] = old_title
    return current


ACTIVE_STATES = ("searching", "queued", "downloading", "pending")


def completed_view(history, tasks):
    """Return (deduped_history, remaining_tasks).

    History is expected newest-first (the API reverses stored history before
    calling this).  Keeps one displayed entry per episode/file: the newest
    record normally wins.  An active record without a matching task is stale
    (e.g. process restarted mid-download); fall back to the previous terminal
    record for that episode, or surface it as interrupted instead of showing a
    forever-"preparing" row.
    """
    active_keys = set()
    for t in tasks or []:
        if isinstance(t, dict):
            k = episode_key(t)
            if k:
                active_keys.add(k)

    keys = {}
    for idx, item in enumerate(history):
        if not isinstance(item, dict):
            continue
        ep = episode_key(item)
        if ep:
            keys.setdefault(ep, []).append((idx, item))

    skip_indices = set()
    replacements = {}
    for ep, arr in keys.items():
        newest_idx, newest = arr[0]
        if str(newest.get("status") or "") not in ACTIVE_STATES or ep in active_keys:
            # duplicate older rows are dropped below
            for idx, _ in arr[1:]:
                skip_indices.add(idx)
            continue
        terminal = next(((i, it) for i, it in arr[1:]
                         if str(it.get("status") or "") not in ACTIVE_STATES), None)
        if terminal:
            # keep terminal selected; skip the stale newest + remaining dupes
            chosen_idx = terminal[0]
            for idx, _ in arr:
                if idx != chosen_idx:
                    skip_indices.add(idx)
        else:
            # no task and no older final state: show a clear interruption row
            copy = dict(newest)
            copy.update(status="failed", error="下载任务已中断，请重新触发下载",
                        task_state="failed", progress_text="下载任务已中断")
            replacements[newest_idx] = copy
            for idx, _ in arr[1:]:
                skip_indices.add(idx)

    records = []
    seen_episodes = set()
    seen_done_hashes = set()
    hashes, legacy_episodes = {}, set()
    for idx, item in enumerate(history):
        if not isinstance(item, dict):
            records.append(item)
            continue
        if idx in skip_indices:
            continue
        item = replacements.get(idx, item)
        status = item.get("status")
        h, ep = task_hash(item), episode_key(item)
        if status == "done":
            if h:
                hashes.setdefault(h, set()).add(ep)
            elif ep:
                legacy_episodes.add(ep)
        # unkeyed done duplicates are still collapsed by hash
        if not ep and status == "done" and h:
            if h in seen_done_hashes:
                continue
            seen_done_hashes.add(h)
        records.append(item)

    def stale(task):
        if not isinstance(task, dict):
            return False
        h, ep = task_hash(task), episode_key(task)
        known = hashes.get(h, set()) if h else set()
        return bool((known and (ep is None or None in known or ep in known))
                    or (ep and ep in legacy_episodes))
    return records, [t for t in tasks if not stale(t)]
