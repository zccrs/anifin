"""读取内置元数据里的下载来源汇总（download_sources.json）。

每个作品按季/集保存候选来源，sources 按质量分降序，default_index 指向默认下载。
未找到文件时返回空，不阻塞应用运行。
"""
import json
import os
import threading

_lock = threading.Lock()
_cache = {"path": "", "mtime": 0.0, "data": None}


def _candidates():
    env = os.environ.get("CHASEANIME_DOWNLOAD_SOURCES", "").strip()
    out = []
    if env:
        out.append(env)
    out.append("/data/builtin_meta/download_sources.json")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out.append(os.path.join(here, "builtin_meta", "download_sources.json"))
    return out


def data_path():
    for p in _candidates():
        if os.path.isfile(p):
            return p
    return ""


def load():
    p = data_path()
    if not p:
        return None
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return None
    with _lock:
        if _cache["path"] == p and _cache["mtime"] == mt and _cache["data"] is not None:
            return _cache["data"]
        try:
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            return None
        _cache.update(path=p, mtime=mt, data=d)
        return d


def work_recon(wid):
    d = load()
    if not d:
        return None
    return (d.get("works") or {}).get(str(wid))


def defaults_for_work(wid):
    """返回 {(season, ep): candidate}，candidate 已带 season/ep。"""
    w = work_recon(wid)
    if not w:
        return {}
    out = {}
    for s_key, s_obj in (w.get("seasons") or {}).items():
        try:
            season = int(s_key)
        except Exception:
            season = 1
        for e_key, e_obj in ((s_obj or {}).get("episodes") or {}).items():
            srcs = (e_obj or {}).get("sources") or []
            if not srcs:
                continue
            idx = e_obj.get("default_index", 0)
            try:
                idx = int(idx)
            except Exception:
                idx = 0
            if idx < 0 or idx >= len(srcs):
                idx = 0
            c = dict(srcs[idx])
            try:
                ep = int(e_key)
            except Exception:
                continue
            c["season"] = season
            c["ep"] = ep
            out[(season, ep)] = c
    return out


def sources_for_work(wid):
    w = work_recon(wid)
    if not w:
        return []
    out = []
    for s_key, s_obj in (w.get("seasons") or {}).items():
        for e_obj in ((s_obj or {}).get("episodes") or {}).values():
            out.extend((e_obj or {}).get("sources") or [])
    return out


def summary():
    d = load()
    if not d:
        return {"ok": False, "path": data_path(), "works": 0, "episodes": 0}
    works = d.get("works") or {}
    eps = sum(sum(len(se.get("episodes") or {}) for se in (v.get("seasons") or {}).values())
              for v in works.values())
    return {"ok": True, "path": data_path(), "schema": d.get("schema"),
            "generated_at": d.get("generated_at"), "works": len(works), "episodes": eps}
