"""Expand stale Bilibili UGC source sidecars once and reuse the result."""
import copy
import hashlib
import json
import threading
import time

import vbili

_LOCK = threading.Lock()
_CACHE = {}
_TTL = 3600


def _bili_items(side_items):
    out = []
    for src in side_items or []:
        if not isinstance(src, dict) or str(src.get("source") or "").lower() != "bilibili":
            continue
        be = src.get("bili_ep") if isinstance(src.get("bili_ep"), dict) else {}
        bvid = str(be.get("bvid") or "").strip()
        out.append(src)
    return out


def _work_key(work, cookies):
    episodes = []
    for ix, season in enumerate(work.get("seasons") or []):
        if not isinstance(season, dict):
            continue
        sn = season.get("season") if season.get("season") is not None else ix + 1
        for ep in season.get("episodes") or season.get("eps") or []:
            if isinstance(ep, dict):
                episodes.append((sn, ep.get("ep") or ep.get("episode")))
    ck = hashlib.sha256(str(cookies or "").encode("utf-8")).hexdigest()
    return (str(work.get("id") or ""), str(work.get("title") or ""),
            tuple(episodes), ck)


def _collect(work, cookies):
    found, _errors = vbili.collect_for_work(work, cookies=cookies or "")
    result = []
    for (season, ep), candidates in (found or {}).items():
        for src in candidates or []:
            be = src.get("bili_ep") if isinstance(src, dict) else None
            if not isinstance(be, dict) or not be.get("bvid") or int(be.get("ep_id") or 0):
                continue
            item = copy.deepcopy(src)
            item["season"] = int(season or 1)
            item["episode"] = int(ep)
            result.append(item)
    return result


def candidates_for_stale_sidecars(work, cookies, side_items):
    """Return current parsed UGC rows when sidecars differ from the parser result."""
    old = _bili_items(side_items)
    if not old:
        return []
    key = _work_key(work, cookies)
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and now - cached[0] < _TTL:
            return copy.deepcopy(cached[1])
        rows = _collect(work, cookies)
        old_pages = {}
        for src in old:
            be = src.get("bili_ep") if isinstance(src.get("bili_ep"), dict) else {}
            old_pages[(int(src.get("season") or 1), int(src.get("episode") or src.get("ep") or 0))] = (
                str(be.get("bvid") or ""), int(be.get("page") or 0), int(be.get("cid") or 0))
        new_pages = {}
        for src in rows:
            be = src.get("bili_ep") or {}
            new_pages[(int(src.get("season") or 1), int(src.get("episode") or 0))] = (
                str(be.get("bvid") or ""), int(be.get("page") or 0), int(be.get("cid") or 0))
        if old_pages == new_pages and all(page > 0 and cid > 0 for _, page, cid in old_pages.values()):
            rows = []
        _CACHE[key] = (now, copy.deepcopy(rows))
        if len(_CACHE) > 256:
            for old_key, value in list(_CACHE.items()):
                if now - value[0] >= _TTL:
                    _CACHE.pop(old_key, None)
    return rows


def expand_and_persist(work, cookies, side_items, meta_dir, rel_path):
    rows = candidates_for_stale_sidecars(work, cookies, side_items)
    if not rows:
        return 0
    import download_sources
    return download_sources.persist_ugc_bili_sources(
        str(work.get("id") or ""), meta_dir, rel_path, rows)


def clear_cache():
    with _LOCK:
        _CACHE.clear()
