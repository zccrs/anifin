"""读取元数据目录中每集对应的下载来源文件：<剧集基名>.sources.json。

每个剧集文件（strm/nfo）旁边有一个同名 .sources.json，包含该集候选来源和默认下载。
"""
import glob
import gzip
import json
import os
import threading
import tempfile

_lock = threading.Lock()
_cat_cache = {"path": "", "mtime": 0.0, "map": None}
_persist_lock = threading.Lock()


def _repo_meta_root():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "builtin_meta")


def _meta_roots():
    env = os.environ.get("CHASEANIME_DOWNLOAD_SOURCES_ROOT", "").strip()
    out = []
    if env:
        out.append(env)
    view = os.environ.get("ANIFIN_META_ROOT", "").strip()
    builtin = os.environ.get("ANIFIN_BUILTIN_ROOT", "").strip()
    if view:
        # Reading the lower layer directly would bypass overlay deletions.
        out.append(view)
    elif builtin:
        out.append(builtin)
    else:
        out += ["/data/builtin_meta", _repo_meta_root()]
    return out


def _catalog_path(wid):
    wid = str(wid or "")
    if not wid:
        return ""
    for root in _meta_roots():
        p = os.path.join(root, "catalog.json.gz")
        if not os.path.isfile(p):
            continue
        try:
            mt = os.path.getmtime(p)
        except OSError:
            continue
        with _lock:
            if _cat_cache["path"] == p and _cat_cache["mtime"] == mt and _cat_cache["map"] is not None:
                m = _cat_cache["map"]
            else:
                try:
                    d = json.loads(gzip.open(p, "rb").read())
                    m = {str(x.get("id") or ""): str(x.get("path") or "")
                         for x in (d.get("works") or [])}
                except Exception:
                    m = {}
                _cat_cache.update(path=p, mtime=mt, map=m)
        if wid in m:
            return m[wid]
    return ""


def _work_dirs(wid, meta_dir=None, rel_path=None):
    rel = rel_path or _catalog_path(wid)
    if not rel:
        return []
    roots = []
    if meta_dir:
        roots.append(meta_dir)
    for r in _meta_roots():
        if r not in roots:
            roots.append(r)
    out = []
    for r in roots:
        d = os.path.join(r, rel)
        if os.path.isdir(d) and d not in out:
            out.append(d)
    return out


def _is_batch_source(src):
    if not isinstance(src, dict):
        return False
    if src.get("batch") is True:
        return True
    if src.get("batch") is False:
        return False
    if src.get("episode") not in (None, "") or src.get("ep") not in (None, ""):
        return False
    return "episode_range" in src


def _normalize_range(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            a, b = int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return None
        return [a, b] if 0 < a <= b else None
    return None


def defaults_for_work(wid, meta_dir=None, rel_path=None):
    """返回 {(season, ep): candidate}；优先单集候选，单集缺失时才返回合集候选。"""
    out = {}
    for wd in _work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path):
        found_here = False
        for fp in glob.glob(os.path.join(wd, "**", "*.sources.json"), recursive=True):
            try:
                with open(fp, encoding="utf-8") as fh:
                    obj = json.load(fh)
            except Exception:
                continue
            srcs = obj.get("sources") or []
            if not srcs:
                continue
            idx = obj.get("default_index", 0)
            try:
                idx = int(idx)
            except Exception:
                idx = 0
            if idx < 0 or idx >= len(srcs):
                idx = 0
            singles = [s for s in srcs if isinstance(s, dict) and not _is_batch_source(s)]
            if singles:
                c = dict(srcs[idx]) if isinstance(srcs[idx], dict) and not _is_batch_source(srcs[idx]) else dict(singles[0])
            else:
                c = dict(srcs[idx]) if isinstance(srcs[idx], dict) else {}
            if not c:
                continue
            try:
                season = int(obj.get("season") or 1)
                ep = int(obj.get("episode"))
            except Exception:
                continue
            c["season"] = season
            c["ep"] = ep
            if _is_batch_source(c):
                c["batch"] = True
                c["episode_range"] = _normalize_range(c.get("episode_range"))
                c.pop("episode", None)
            key = (season, ep)
            if key not in out:
                out[key] = c
                found_here = True
        if found_here:
            break
    return out


def sources_for_work(wid, meta_dir=None, rel_path=None):
    out = []
    for wd in _work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path):
        for fp in glob.glob(os.path.join(wd, "**", "*.sources.json"), recursive=True):
            try:
                with open(fp, encoding="utf-8") as f:
                    obj = json.load(f)
                season = obj.get("season")
                episode = obj.get("episode")
                if episode in (None, ""):
                    episode = obj.get("ep")
                for src in (obj.get("sources") or []):
                    if not isinstance(src, dict):
                        continue
                    item = dict(src)
                    if item.get("season") in (None, "") and season not in (None, ""):
                        item["season"] = season
                    if _is_batch_source(item):
                        item["batch"] = True
                        item["episode_range"] = _normalize_range(item.get("episode_range"))
                        item.pop("episode", None)
                        item.pop("ep", None)
                    elif (item.get("episode") in (None, "") and
                            item.get("ep") in (None, "") and episode not in (None, "")):
                        item["episode"] = episode
                    out.append(item)
            except Exception:
                continue
        if out:
            break
    return out


def summary(wid=None, meta_dir=None, rel_path=None):
    dirs = _work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path) if wid else []
    files = []
    for d in dirs:
        files += glob.glob(os.path.join(d, "**", "*.sources.json"), recursive=True)
    return {"ok": bool(files), "work_id": wid, "files": len(files), "dirs": dirs}


def episode_sources(root):
    """Read source sidecars for a single work, indexed by season and episode."""
    out = {}
    if not root or not os.path.isdir(root):
        return out
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if not name.endswith(".sources.json"):
                continue
            try:
                path = os.path.join(directory, name)
                if os.path.getsize(path) > 2**20:
                    continue
                with open(path, encoding="utf-8") as f:
                    obj = json.load(f)
                key = (int(obj.get("season") or 1), int(obj["episode"]))
                sources = obj.get("sources") or []
                if not isinstance(sources, list):
                    continue
                out[key] = {"sources": [{
                    k: s.get(k) for k in
                    ("source", "release_title", "title", "score", "size", "quality",
                     "page_url", "batch", "episode_range", "episode",
                     "direct", "remaster", "bili_ep")
                    if k in s and (s.get(k) is not None or k in ("batch", "episode_range"))
                } for s in sources if isinstance(s, dict)],
                    "default_index": obj.get("default_index", 0)}
            except (OSError, ValueError, TypeError, KeyError):
                continue
    return out


def persist_ugc_bili_sources(wid, meta_dir, rel_path, items):
    """Merge expanded UGC page rows into writable per-episode sidecars.

    The public metadata path can be a read-only FUSE view. Write to its upper
    layer at the same relative file path so normal sidecar readers see the
    update and retain all non-Bilibili sources.
    """
    if not items:
        return 0
    import meta_layout as ML

    visible_dirs = _work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path)
    if not visible_dirs:
        return 0
    visible_root = visible_dirs[0]
    writable_root = os.path.join(ML.writable_meta_root(meta_dir), str(rel_path or ""))
    grouped = {}
    for src in items:
        if not isinstance(src, dict):
            continue
        try:
            season = int(src.get("season") or 1)
            episode = int(src.get("episode") or src.get("ep") or 0)
        except (TypeError, ValueError):
            continue
        be = src.get("bili_ep") if isinstance(src.get("bili_ep"), dict) else {}
        try:
            cid = int(be.get("cid") or 0)
        except (TypeError, ValueError):
            cid = 0
        if episode <= 0 or not be.get("bvid") or cid <= 0:
            continue
        grouped.setdefault((season, episode), []).append(dict(src))
    if not grouped:
        return 0

    sidecars = {}
    for directory, _dirs, files in os.walk(visible_root, followlinks=False):
        for name in files:
            if not name.endswith(".sources.json"):
                continue
            path = os.path.join(directory, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    obj = json.load(fh)
                osn = int(obj.get("season") or 1)
                raw_ep = obj.get("episode") if obj.get("episode") is not None else obj.get("ep")
                oep = int(raw_ep or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
            if oep > 0:
                entry = sidecars.setdefault((osn, oep), {"paths": [], "sources": []})
                entry["paths"].append(path)
                entry["sources"].extend(x for x in (obj.get("sources") or [])
                                         if isinstance(x, dict))

    written = 0
    with _persist_lock:
        for (season, episode), candidates in grouped.items():
            existing = sidecars.get((season, episode), {"paths": [], "sources": []})
            paths = list(existing["paths"])
            old_sources = existing["sources"]
            sources = []
            candidate_bvs = {str((c.get("bili_ep") or {}).get("bvid") or "") for c in candidates}
            for old in old_sources:
                be = old.get("bili_ep") if isinstance(old.get("bili_ep"), dict) else {}
                if (str(old.get("source") or "").lower() == "bilibili"
                        and str(be.get("bvid") or "") in candidate_bvs):
                    continue
                sources.append(old)
            sources.extend(candidates)
            # Keep candidate rows unique if two old sidecars represented the same episode.
            unique, seen = [], set()
            for src in sources:
                be = src.get("bili_ep") if isinstance(src.get("bili_ep"), dict) else {}
                try:
                    page, cid = int(be.get("page") or 0), int(be.get("cid") or 0)
                except (TypeError, ValueError):
                    page = cid = 0
                key = (str(src.get("source") or ""), str(src.get("release_title") or src.get("title") or ""),
                       str(be.get("bvid") or ""), page, cid,
                       str(src.get("infohash") or src.get("magnet") or src.get("torrent_url") or ""))
                if key in seen:
                    continue
                seen.add(key)
                unique.append(src)
            if not paths:
                paths = [os.path.join(visible_root, f"Season {season:02d}",
                                      f"S{season:02d}E{episode:02d}.ugc.sources.json")]
            payload = {"schema": 1, "season": season, "episode": episode,
                       "default_index": 0, "sources": unique}
            rels = {os.path.relpath(path, visible_root) for path in paths}
            for rel in rels:
                target = os.path.join(writable_root, rel)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                fd, tmp = tempfile.mkstemp(prefix=".sources.", suffix=".tmp",
                                           dir=os.path.dirname(target))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(payload, fh, ensure_ascii=False)
                    os.replace(tmp, target)
                finally:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                written += 1
    return written
