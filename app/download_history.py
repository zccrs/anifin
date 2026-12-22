"""Identify completed downloads without hiding unrelated or retried tasks."""


def task_hash(item):
    return str(item.get("hash") or item.get("cloud_hash") or "").strip().lower()


def episode_key(item):
    work, ep = item.get("work"), item.get("ep")
    if work in (None, "") or ep in (None, ""):
        return None
    return str(work), str(item.get("season") or 1), str(ep)


def completed_view(history, tasks):
    records, hashes, episodes = [], {}, set()
    legacy_episodes = set()
    for item in history:
        if not isinstance(item, dict) or item.get("status") != "done":
            records.append(item)
            continue
        h, ep = task_hash(item), episode_key(item)
        known = hashes.get(h, set()) if h else set()
        if (h and known and (ep is None or None in known or ep in known)) or (
                not h and ep and ep in episodes):
            continue
        if h:
            hashes.setdefault(h, set()).add(ep)
        elif ep:
            legacy_episodes.add(ep)
        if ep:
            episodes.add(ep)
        records.append(item)

    def stale(item):
        if not isinstance(item, dict):
            return False
        h, ep = task_hash(item), episode_key(item)
        known = hashes.get(h, set()) if h else set()
        return bool((known and (ep is None or None in known or ep in known))
                    or (ep and ep in legacy_episodes))
    return records, [t for t in tasks if not stale(t)]
