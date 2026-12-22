"""Read official platform links from the live metadata view."""
import json
import os
import threading
from urllib.parse import urlsplit

import meta_layout as ML
import library

_lock = threading.Lock()
_cache = (None, {})
MAX_BYTES = 32 * 1024 * 1024


def _safe_link(value):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 for c in value):
        return False
    try:
        u = urlsplit(value)
        return u.scheme in ("https", "http") and bool(u.hostname) and not u.username and not u.password
    except ValueError:
        return False


def for_work(work_id):
    global _cache
    path = os.path.join(ML.META_ROOT, "platforms.json")
    if not os.path.isfile(path) and not os.path.ismount(ML.META_ROOT):
        path = os.path.join(library.builtin_dir(), "platforms.json")
    try:
        st = os.stat(path)
        if st.st_size > MAX_BYTES:
            return []
        key = (path, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        with _lock:
            if _cache[0] != key:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    return []
                _cache = (key, data)
            record = _cache[1].get(str(work_id)) or {}
        if not isinstance(record, dict) or record.get("needs_review"):
            return []
        return [dict(p) for p in (record.get("platforms") or [])
                if isinstance(p, dict) and _safe_link(p.get("url"))]
    except (OSError, ValueError, TypeError):
        return []
