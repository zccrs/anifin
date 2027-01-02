"""读取元数据目录中每集对应的下载来源文件：<剧集基名>.sources.json。

每个剧集文件（strm/nfo）旁边有一个同名 .sources.json，包含该集候选来源和默认下载。
"""
import base64
import glob
import gzip
import json
import logging
import os
import re
import threading
import tempfile
import urllib.parse

_LOGGER = logging.getLogger("anifin.download_sources")

_lock = threading.Lock()
_cat_cache = {"path": "", "mtime": 0.0, "map": None}
_persist_lock = threading.Lock()


def _norm_key_text(value):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())


def _infohash_value(value):
    h = str(value or "").strip()
    if re.fullmatch(r"[0-9a-fA-F]{40}", h):
        return h.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", h):
        try:
            return base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return ""


def _magnet_infohash(url):
    m = re.search(r"xt=urn:btih:([0-9A-Za-z]+)", str(url or ""), re.I)
    return _infohash_value(m.group(1)) if m else ""


def _torrent_url_infohash(url):
    try:
        path = urllib.parse.urlparse(str(url or "")).path or ""
    except Exception:
        path = str(url or "")
    base = path.rsplit("/", 1)[-1]
    if base.lower().endswith(".torrent"):
        base = base[:-8]
    return _infohash_value(base)


def _candidate_infohash(cand):
    ih = _infohash_value(cand.get("infohash"))
    if ih:
        return ih
    for key in ("magnet", "torrent", "torrent_url"):
        value = str(cand.get(key) or "").strip()
        if not value:
            continue
        ih = _magnet_infohash(value) if value.startswith("magnet:") else _torrent_url_infohash(value)
        if ih:
            return ih
    return ""


def _torrent_url_key(cand):
    url = str(cand.get("torrent_url") or "").strip()
    if not url:
        raw = str(cand.get("torrent") or "").strip()
        if raw and not raw.startswith("magnet:"):
            url = raw
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        path = (parts.path or "").strip().rstrip("/").lower()
        query = "&".join(sorted(p for p in (parts.query or "").split("&") if p)).lower()
    except Exception:
        path, query = url.strip().rstrip("/").lower(), ""
    if path and query:
        return path + "?" + query
    return path or (url.lower().rstrip("/"))


def _candidate_group(cand):
    group = cand.get("group")
    if not group:
        be = cand.get("bili_ep") if isinstance(cand.get("bili_ep"), dict) else {}
        if str(cand.get("source") or "").lower() == "bilibili" or be.get("bvid"):
            group = "B站"
        else:
            quality = cand.get("quality")
            if isinstance(quality, dict):
                group = quality.get("group") or ""
            if not group:
                title = str(cand.get("release_title") or cand.get("title") or "")
                m = re.match(r"[\[【]([^\]】]{1,64})[\]】]", title)
                if m:
                    group = m.group(1)
                elif "/" in title:
                    group = title.split("/", 1)[0][:64]
    return _norm_key_text(group)


def _candidate_keys(cand):
    """Return (strong identity keys, weak title key) for cross-provider dedupe.

    Mirrors use different hosts for the same torrent path (mikanime.tv vs
    mikanani.me) and different providers expose the same release either as a
    magnet (base32 infohash) or an HTTPS torrent URL (hex infohash).
    """
    if not isinstance(cand, dict):
        return (), None
    rng = cand.get("episode_range")
    rng_key = None
    if isinstance(rng, (list, tuple)) and len(rng) >= 2:
        try:
            rng_key = (int(rng[0]), int(rng[1]))
        except (TypeError, ValueError):
            rng_key = None

    def _int_or_none(value):
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    ep = cand.get("episode")
    if ep in (None, ""):
        ep = cand.get("ep")
    scope = (_int_or_none(cand.get("season")), _int_or_none(ep),
             bool(cand.get("batch")), rng_key)
    strong = []
    ih = _candidate_infohash(cand)
    if ih:
        strong.append(scope + ("ih:" + ih,))
    url_key = _torrent_url_key(cand)
    if url_key:
        strong.append(scope + ("url:" + url_key,))
    be = cand.get("bili_ep") if isinstance(cand.get("bili_ep"), dict) else {}
    if be.get("bvid") or be.get("cid"):
        strong.append(scope + ("bili:%s:%s:%s" % (
            be.get("bvid") or "", be.get("page") or "", be.get("cid") or ""),))
    title = _norm_key_text(cand.get("release_title") or cand.get("title") or "")
    group = _candidate_group(cand)
    weak = ((group,) + scope + ("title:" + title,)) if title else None
    if not strong and weak is None:
        raw = _norm_key_text(json.dumps(cand, ensure_ascii=False, sort_keys=True))[:200]
        strong.append(scope + ("raw:" + raw,))
    return tuple(strong), weak


def source_key(cand):
    """Return all identity keys for a candidate (strong keys plus title key)."""
    strong, weak = _candidate_keys(cand)
    return strong + ((weak,) if weak else ())


def dedupe_candidates(items):
    """Collapse duplicate releases, preserving first entry and filling gaps.

    Strong identities (infohash, normalized torrent URL path, Bilibili page)
    must match to merge two candidates that both carry one. A title-only
    candidate (or one whose matching existing entry has no strong identity)
    falls back to normalized group + release title. Two releases with
    different infohashes are kept even when their titles are identical.
    """
    out, seen_strong, seen_weak, has_strong = [], {}, {}, []
    for cand in items or []:
        if not isinstance(cand, dict):
            continue
        strong, weak = _candidate_keys(cand)
        cand_ih = _candidate_infohash(cand)
        match = None
        for key in strong:
            idx = seen_strong.get(key)
            if idx is None:
                continue
            prev_ih = _candidate_infohash(out[idx])
            if cand_ih and prev_ih and cand_ih != prev_ih:
                continue
            match = idx
            break
        if match is None and weak:
            weak_idx = seen_weak.get(weak)
            if weak_idx is not None and (not strong or not has_strong[weak_idx]):
                match = weak_idx
        if match is not None:
            merged = out[match]
            for field, value in cand.items():
                if merged.get(field) in (None, "") and value not in (None, ""):
                    merged[field] = value
            for key in strong:
                seen_strong.setdefault(key, match)
            if strong:
                has_strong[match] = True
            if weak:
                seen_weak.setdefault(weak, match)
            continue
        idx = len(out)
        out.append(dict(cand))
        for key in strong:
            seen_strong.setdefault(key, idx)
        if weak:
            seen_weak.setdefault(weak, idx)
        has_strong.append(bool(strong))
    return out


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


_FUSE_MOUNTS = ("/data/meta-view", "/data/user-library", "/data/quarter-library")


def _fuse_view_rel(path):
    """Return the real metadata rel for a path inside a public FUSE view.

    Handles all public view mountpoints, not just META_ROOT, and maps the
    series-aggregated user/quarter projections back to their real work rel.
    Returns "" for non-view paths.
    """
    raw = str(path or "")
    if not raw:
        return ""
    try:
        import meta_layout as ML
        abs_path = os.path.normpath(os.path.abspath(raw))
        candidates = [abs_path]
        try:
            real_path = os.path.normpath(os.path.realpath(abs_path))
            if real_path not in candidates:
                candidates.append(real_path)
        except OSError:
            pass
        for candidate in candidates:
            if not ML.is_fuse_view_path(candidate):
                continue
            for mount in _FUSE_MOUNTS:
                if candidate == mount or candidate.startswith(mount + os.sep):
                    rel = os.path.relpath(candidate, mount)
                    if rel in ("", "."):
                        return ""
                    if mount in ("/data/user-library", "/data/quarter-library"):
                        try:
                            import jf_libraries as JF
                            mapped = (JF.quarter_rel_to_real(rel)
                                      if mount == "/data/quarter-library"
                                      else JF.user_virtual_to_real(rel))
                            if mapped and mapped != ".":
                                rel = mapped
                        except Exception as exc:          # noqa: BLE001
                            _LOGGER.warning(
                                "映射 FUSE 视图路径失败 %s: %s", candidate, exc)
                    return rel
        # Tests/custom layouts may point META_ROOT directly at a non-standard view.
        meta_root = os.path.normpath(os.path.abspath(str(getattr(ML, "META_ROOT", "") or "")))
        if meta_root and (abs_path == meta_root or abs_path.startswith(meta_root + os.sep)):
            rel = os.path.relpath(abs_path, meta_root)
            return "" if rel in ("", ".") else rel
    except Exception as exc:                              # noqa: BLE001
        _LOGGER.warning("解析 FUSE 视图路径失败 %s: %s", raw, exc)
    return ""


def _layer_work_dirs(rel, meta_dir=None, visible_roots=None):
    """Return ordered work dirs across visible, writable and read-only layers."""
    if not rel:
        return []
    out = []
    seen = set()

    def _add(path):
        if not path or not os.path.isdir(path):
            return
        key = os.path.realpath(path)
        if key in seen:
            return
        seen.add(key)
        out.append(path)

    if visible_roots is None:
        roots = []
        if meta_dir:
            roots.append(meta_dir)
        for r in _meta_roots():
            if r not in roots:
                roots.append(r)
        for r in roots:
            _add(os.path.join(r, rel))
    else:
        for d in visible_roots:
            _add(d)
    try:
        import meta_layout as ML
        _add(os.path.join(ML.writable_meta_root(meta_dir), rel))
        probe = ([meta_dir, ML.META_ROOT] + list(_meta_roots()) +
                 list(visible_roots or []))
        fuse_view = any(p and ML.is_fuse_view_path(p) for p in probe)
        if fuse_view:
            # Intentional additive exception: read metadata lowers directly even
            # when the FUSE view shadows or whites them out, because source
            # refresh/read must never drop metadata-bundled or local rows.
            # LOCAL_ROOT is legacy (no longer mounted) and only included when
            # an old deployment still has that directory.
            for base in (ML.OFFICIAL_ROOT, ML.BUILTIN_ROOT, ML.LOCAL_ROOT):
                if base:
                    _add(os.path.join(base, rel))
    except Exception as exc:                              # noqa: BLE001
        _LOGGER.warning("发现元数据层目录失败 rel=%s: %s", rel, exc)
    return out


def work_layer_dirs(wid, meta_dir=None, rel_path=None):
    """Return every layer's work dir for *wid*, visible view first.

    The FUSE/overlay visible view shadows a lower sidecar with the upper file
    of the same name, so refresh and read paths must also inspect the writable
    upper and the read-only metadata lowers directly. Otherwise a refresh
    writes only the upper subset back and silently drops metadata-bundled or
    local sources that were shadowed in the view. Reading lower layers directly
    (bypassing FUSE whiteouts) is an intentional additive-source exception.
    LOCAL_ROOT is legacy and only included when present.
    """
    rel = rel_path or _catalog_path(wid)
    if not rel:
        return []
    return _layer_work_dirs(
        rel, meta_dir=meta_dir,
        visible_roots=_work_dirs(wid, meta_dir=meta_dir, rel_path=rel))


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
    for wd in work_layer_dirs(wid, meta_dir=meta_dir, rel_path=rel_path):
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
    return out


def _work_for_candidates(wid, meta_dir=None, rel_path=None, work=None):
    if isinstance(work, dict) and work:
        return work
    try:
        import library as L
        # Catalog lookup is cheap and cached; never trigger a full metadata scan
        # from a source-sidecar read.
        return L.catalog_entry(str(wid or "")) or None
    except Exception:                                     # noqa: BLE001
        return None


def sources_for_work(wid, meta_dir=None, rel_path=None, work=None):
    work = _work_for_candidates(wid, meta_dir=meta_dir, rel_path=rel_path, work=work)
    out = []
    by_ep = {}
    for wd in work_layer_dirs(wid, meta_dir=meta_dir, rel_path=rel_path):
        for fp in glob.glob(os.path.join(wd, "**", "*.sources.json"), recursive=True):
            try:
                with open(fp, encoding="utf-8") as f:
                    obj = json.load(f)
                season = obj.get("season")
                episode = obj.get("episode")
                if episode in (None, ""):
                    episode = obj.get("ep")
                rows = []
                for src in (obj.get("sources") or []):
                    if not isinstance(src, dict):
                        continue
                    item = dict(src)
                    if work is not None:
                        try:
                            import library as L
                            if not L.candidate_season_ok(work, season, item):
                                continue
                        except Exception:                     # noqa: BLE001
                            pass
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
                    rows.append(item)
                by_ep.setdefault((season, episode), []).extend(rows)
            except Exception:
                continue
    singles, batches = [], []
    for rows in by_ep.values():
        for item in dedupe_candidates(rows):
            if item.get("batch"):
                batches.append(item)
            else:
                singles.append(item)
    # Batch sidecars repeat the same season-wide release under every covered
    # episode; collapse them once while keeping per-episode singles distinct.
    return dedupe_candidates(batches) + singles


def summary(wid=None, meta_dir=None, rel_path=None):
    dirs = work_layer_dirs(wid, meta_dir=meta_dir, rel_path=rel_path) if wid else []
    files = []
    seen = set()
    for d in dirs:
        for fp in glob.glob(os.path.join(d, "**", "*.sources.json"), recursive=True):
            rel = os.path.relpath(fp, d)
            if rel in seen:
                continue
            seen.add(rel)
            files.append(fp)
    return {"ok": bool(files), "work_id": wid, "files": len(files), "dirs": dirs}


def _dedupe_with_default(sources, default_index=0):
    raw = [s for s in (sources or []) if isinstance(s, dict)]
    try:
        idx = int(default_index or 0)
    except (TypeError, ValueError):
        idx = 0
    default = raw[idx] if 0 <= idx < len(raw) else None
    deduped = dedupe_candidates(raw)
    if not deduped:
        return [], 0
    new_idx = 0
    if default is not None:
        keys = set(source_key(default))
        for i, src in enumerate(deduped):
            if keys & set(source_key(src)):
                new_idx = i
                break
    return deduped, new_idx


def episode_sources(root, work=None, extra_roots=None):
    """Read source sidecars for a single work, indexed by season and episode."""
    out = {}
    roots = []
    seen = set()
    candidates = [root] + list(extra_roots or [])
    rel = _fuse_view_rel(root)
    if rel:
        candidates.extend(_layer_work_dirs(rel, meta_dir=root, visible_roots=[root]))
    for candidate in candidates:
        if not candidate or not os.path.isdir(candidate):
            continue
        key = os.path.realpath(candidate)
        if key in seen:
            continue
        seen.add(key)
        roots.append(candidate)
    for root_dir in roots:
        for directory, dirs, files in os.walk(root_dir, followlinks=False):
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
                    rows = []
                    for s in sources:
                        if not isinstance(s, dict):
                            continue
                        if work is not None:
                            try:
                                import library as L
                                if not L.candidate_season_ok(work, key[0], s):
                                    continue
                            except Exception:                     # noqa: BLE001
                                pass
                        row = {
                            k: s.get(k) for k in
                            ("source", "group", "release_title", "title", "score", "size", "quality",
                             "infohash", "torrent", "torrent_url", "torrent_b64", "magnet",
                             "page_url", "batch", "episode_range", "episode",
                             "direct", "remaster", "bili_ep")
                            if k in s and (s.get(k) is not None or k in ("batch", "episode_range"))
                        }
                        if not row.get("batch"):
                            if row.get("season") in (None, ""):
                                row["season"] = key[0]
                            if row.get("episode") in (None, ""):
                                row["episode"] = key[1]
                        rows.append(row)
                    deduped, default_index = _dedupe_with_default(rows, obj.get("default_index", 0))
                    prev = out.get(key)
                    if prev:
                        prev_sources = prev.get("sources") or []
                        merged = dedupe_candidates(prev_sources + deduped)
                        prev_idx = prev.get("default_index", 0)
                        prev_default = (prev_sources[prev_idx]
                                        if isinstance(prev_idx, int) and 0 <= prev_idx < len(prev_sources)
                                        else None)
                        cur_default = (deduped[default_index]
                                       if 0 <= default_index < len(deduped) else None)
                        chosen_idx = 0
                        for candidate_default in (prev_default, cur_default):
                            if candidate_default is None:
                                continue
                            keys = set(source_key(candidate_default))
                            if not keys:
                                continue
                            mapped = next((i for i, src in enumerate(merged)
                                           if keys & set(source_key(src))), None)
                            if mapped is not None:
                                chosen_idx = mapped
                                break
                        out[key] = {"sources": merged, "default_index": chosen_idx}
                    else:
                        out[key] = {"sources": deduped, "default_index": default_index}
                except (OSError, ValueError, TypeError, KeyError):
                    continue
    return out


def read_sidecar_index(visible_root):
    """Read all per-episode sidecars under *visible_root* into one index."""
    side_index = {}
    ep_stem_rel = {}
    if not visible_root or not os.path.isdir(visible_root):
        return side_index, ep_stem_rel
    for directory, dirs, files in os.walk(visible_root, followlinks=False):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if name.endswith(".sources.json"):
                path = os.path.join(directory, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        obj = json.load(fh)
                    sn = int(obj.get("season") or 1)
                    raw_ep = obj.get("episode") if obj.get("episode") is not None else obj.get("ep")
                    ep = int(raw_ep or 0)
                except (OSError, ValueError, TypeError, AttributeError):
                    continue
                if ep <= 0:
                    continue
                rel = os.path.relpath(path, visible_root)
                entry = side_index.setdefault((sn, ep), {"rels": [], "sources": []})
                if rel not in entry["rels"]:
                    entry["rels"].append(rel)
                entry["sources"].extend(x for x in (obj.get("sources") or [])
                                         if isinstance(x, dict))
            elif name.endswith((".nfo", ".strm")):
                m = re.search(r"S(\d{1,2})E(\d{1,3})", name, re.I)
                if not m:
                    continue
                sn, ep = int(m.group(1)), int(m.group(2))
                stem = os.path.splitext(name)[0]
                rel = os.path.relpath(os.path.join(directory, stem + ".sources.json"),
                                      visible_root)
                ep_stem_rel.setdefault((sn, ep), rel)
    return side_index, ep_stem_rel


def _read_sidecar_sources(path):
    """Read one sidecar's source rows; unreadable or invalid files yield []."""
    try:
        with open(path, encoding="utf-8") as fh:
            obj = json.load(fh)
        return [s for s in (obj.get("sources") or []) if isinstance(s, dict)]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _combined_sidecar_index(visible_root, writable_root, extra_roots=None):
    """Index sidecars across the visible view, writable upper and metadata lowers.

    The visible view shadows a lower sidecar with the upper file of the same
    name, so reading only the view (or the view plus upper) loses metadata
    sources that are present only in a lower layer. Merge every layer before a
    refresh writes its result back to upper.
    """
    side_index, ep_stem_rel = {}, {}
    roots = []
    seen = set()
    for candidate in [visible_root, writable_root] + list(extra_roots or []):
        if not candidate:
            continue
        key = os.path.realpath(candidate)
        if key in seen:
            continue
        seen.add(key)
        roots.append(candidate)
    for root in roots:
        if not os.path.isdir(root):
            continue
        index, stem_rel = read_sidecar_index(root)
        for key, entry in index.items():
            cur = side_index.setdefault(key, {"rels": [], "sources": []})
            for rel in entry.get("rels") or []:
                if rel not in cur["rels"]:
                    cur["rels"].append(rel)
            cur["sources"].extend(entry.get("sources") or [])
        for key, rel in stem_rel.items():
            ep_stem_rel.setdefault(key, rel)
    return side_index, ep_stem_rel


def _write_sidecar_atomic(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sources.", suffix=".tmp",
                               dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _scope_rows(rows, season, episode):
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        if not _is_batch_source(item):
            if item.get("season") in (None, ""):
                item["season"] = season
            if item.get("episode") in (None, "") and item.get("ep") in (None, ""):
                item["episode"] = episode
        out.append(item)
    return out


def _default_sidecar_rel(work, visible_root, season, episode, suffix=".sources.json"):
    """Sidecar path: movie root strm uses a same-stem sidecar in the work dir."""
    movie = False
    try:
        import library as _L
        movie = _L.is_movie_work(work)
    except Exception:                                 # noqa: BLE001
        movie = str((work or {}).get("library") or "") == "电影"
    if not movie:
        path_text = "/" + str(visible_root or "").replace("\\", "/").strip("/")
        movie = "/电影/" in path_text
    if int(season) == 1 and int(episode) == 1:
        try:
            names = sorted(os.listdir(visible_root))
        except OSError:
            names = []
        strms = [n for n in names if n.lower().endswith(".strm")]
        if strms and (movie or not any(
                os.path.isdir(os.path.join(visible_root, n)) and n.lower().startswith("season")
                for n in names)):
            return os.path.splitext(strms[0])[0] + suffix
        if movie:
            base = os.path.basename(os.path.normpath(str(visible_root or "")))
            base = base or str((work or {}).get("title") or "movie")
            return base + suffix
    return f"Season {int(season):02d}/S{int(season):02d}E{int(episode):02d}{suffix}"


def _choose_season_group(work, season, merged_by_ep):
    try:
        import engine as E
        items = []
        for ep, sources in merged_by_ep.items():
            for src in sources:
                it = dict(src)
                it.setdefault("ep", ep)
                it.setdefault("season", season)
                items.append(it)
        if not items:
            return ""
        try:
            expected = E._season_expected_eps(work, season)
        except Exception:
            expected = None
        chosen, _info = E.choose_series_source(items, expected_eps=expected)
        return chosen or ""
    except Exception:
        return ""


def _default_index_for_group(sources, group):
    if not group:
        return 0
    try:
        import engine as E
        target = _norm_key_text(group)
        for idx, src in enumerate(sources or []):
            try:
                name = E._item_group(src)
            except Exception:
                name = _candidate_group(src)
            if name == group or _norm_key_text(name) == target:
                return idx
    except Exception:
        pass
    return 0


def merge_and_write_sidecars(work, meta_dir, rel_path, season, new_by_ep):
    """Serialize the read-modify-write cycle against other sidecar writers."""
    with _persist_lock:
        return _merge_and_write_sidecars_locked(
            work, meta_dir, rel_path, season, new_by_ep)


def _merge_and_write_sidecars_locked(work, meta_dir, rel_path, season, new_by_ep):
    """Append refreshed candidates to existing sidecars, dedupe, and write upper.

    Strictly additive: existing local and metadata-bundled sources are never
    dropped, even when the same source id is refreshed or the visible FUSE view
    disagrees with the writable upper layer. Shared by the background source
    refresh (``source_refresh``) and detached live-search refresh
    (``download_manager``).
    """
    import meta_layout as ML
    try:
        season = int(season)
    except (TypeError, ValueError):
        return 0, 0
    work = work if isinstance(work, dict) else {}
    try:
        import library as L
        if work and L is not None:
            pass
    except Exception:                                     # noqa: BLE001
        L = None
    wid = str(work.get("id") or "")
    rel_path = str(rel_path or "")
    visible_dirs = _work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path)
    visible_root = visible_dirs[0] if visible_dirs else os.path.join(meta_dir, rel_path)
    writable_root = os.path.join(ML.writable_meta_root(meta_dir), rel_path)
    layer_roots = work_layer_dirs(wid, meta_dir=meta_dir, rel_path=rel_path)
    side_index, ep_stem_rel = _combined_sidecar_index(
        visible_root, writable_root, layer_roots)
    merged_by_ep = {}
    rels_by_ep = {}
    def _season_ok(src):
        if not L or not work:
            return True
        try:
            return L.candidate_season_ok(work, season, src)
        except Exception:                                 # noqa: BLE001
            return True

    for (sn, ep), entry in side_index.items():
        if sn != season:
            continue
        merged_by_ep[ep] = [s for s in (entry.get("sources") or [])
                            if isinstance(s, dict)]
        rels_by_ep[ep] = list(dict.fromkeys(entry.get("rels") or []))
    new_clean = {}
    for ep, items in (new_by_ep or {}).items():
        try:
            ep = int(ep)
        except (TypeError, ValueError):
            continue
        rows = [it for it in (items or [])
                if isinstance(it, dict) and _season_ok(it)]
        if rows:
            new_clean[ep] = rows
    if not new_clean:
        return 0, 0
    for ep, rows in new_clean.items():
        existing = merged_by_ep.get(ep, [])
        merged_by_ep[ep] = dedupe_candidates(
            _scope_rows(existing, season, ep) + _scope_rows(rows, season, ep))
    merged_by_ep = {ep: dedupe_candidates(_scope_rows(rows, season, ep))
                    for ep, rows in merged_by_ep.items()}
    merged_by_ep = {ep: rows for ep, rows in merged_by_ep.items() if rows}
    if not merged_by_ep:
        return 0, 0
    chosen = _choose_season_group(work, season, merged_by_ep)
    written_eps = 0
    merged_rows = 0
    # Rewrite every episode of the touched season so its default_index matches
    # the season-wide default group chosen from the merged candidates.
    for ep in sorted(merged_by_ep):
        sources = merged_by_ep.get(ep) or []
        if not sources:
            continue
        rels = rels_by_ep.get(ep) or []
        if not rels:
            stem_rel = ep_stem_rel.get((season, ep))
            rels = [stem_rel] if stem_rel else [
                _default_sidecar_rel(work, visible_root, season, ep)]
        for rel in rels:
            target = os.path.join(writable_root, rel)
            target_sources = _read_sidecar_sources(target)
            if target_sources:
                sources = dedupe_candidates(
                    _scope_rows(sources, season, ep) +
                    _scope_rows(target_sources, season, ep))
            payload = {
                "schema": 1,
                "work_id": wid,
                "title": str(work.get("title") or ""),
                "year": str(work.get("year") or ""),
                "tmdb": str(work.get("tmdb") or ""),
                "path": rel_path,
                "season": season,
                "episode": ep,
                "default_index": _default_index_for_group(sources, chosen),
                "sources": sources,
            }
            _write_sidecar_atomic(target, payload)
        written_eps += 1
        merged_rows += len(sources)
    return written_eps, merged_rows


def _scan_sidecars(visible_root):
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
                entry = sidecars.setdefault((osn, oep), {
                    "paths": [], "sources": [], "default_index": obj.get("default_index", 0)})
                entry["paths"].append(path)
                entry["sources"].extend(x for x in (obj.get("sources") or [])
                                         if isinstance(x, dict))
    return sidecars


def _merge_scans(primary, secondary, visible_root, source_root):
    """Union two sidecar scans, mapping secondary paths into visible_root rels."""
    out = {key: {"paths": list(entry.get("paths") or []),
                 "sources": list(entry.get("sources") or []),
                 "default_index": entry.get("default_index", 0)}
           for key, entry in (primary or {}).items()}
    for key, entry in (secondary or {}).items():
        cur = out.setdefault(key, {"paths": [], "sources": [], "default_index": 0})
        for path in entry.get("paths") or []:
            mapped = os.path.join(visible_root, os.path.relpath(path, source_root))
            if mapped not in cur["paths"]:
                cur["paths"].append(mapped)
        cur["sources"].extend(entry.get("sources") or [])
    return out


def persist_ugc_bili_sources(wid, meta_dir, rel_path, items):
    """Append expanded UGC page rows into writable per-episode sidecars.

    The public metadata path can be a read-only FUSE view. Write to its upper
    layer at the same relative file path so normal sidecar readers see the
    update and retain all existing Bilibili and non-Bilibili sources.
    """
    if not items:
        return 0
    import meta_layout as ML

    visible_dirs = _work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path)
    if not visible_dirs:
        return 0
    visible_root = visible_dirs[0]
    writable_root = os.path.join(ML.writable_meta_root(meta_dir), str(rel_path or ""))
    layer_roots = work_layer_dirs(wid, meta_dir=meta_dir, rel_path=rel_path)
    work = _work_for_candidates(wid, meta_dir=meta_dir, rel_path=rel_path)
    grouped = {}
    for src in items:
        if not isinstance(src, dict):
            continue
        if work is not None:
            try:
                import library as L
                try:
                    _sn = int(src.get("season") or 1)
                except (TypeError, ValueError):
                    _sn = 1
                if not L.candidate_season_ok(work, _sn, src):
                    continue
            except Exception:                             # noqa: BLE001
                pass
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

    written = 0
    with _persist_lock:
        sidecars = _scan_sidecars(visible_root)
        seen_roots = {os.path.realpath(visible_root)}
        for root in [writable_root] + list(layer_roots):
            if not root or not os.path.isdir(root):
                continue
            key = os.path.realpath(root)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            sidecars = _merge_scans(sidecars, _scan_sidecars(root),
                                    visible_root, root)
        for (season, episode), candidates in grouped.items():
            existing = sidecars.get((season, episode), {"paths": [], "sources": []})
            paths = list(existing["paths"])
            old_sources = [s for s in (existing.get("sources") or [])
                           if isinstance(s, dict)]
            sources = list(old_sources) + list(candidates)
            unique = dedupe_candidates(
                _scope_rows(sources, season, episode))
            default_idx = 0
            try:
                old_idx = int(existing.get("default_index") or 0)
            except (TypeError, ValueError):
                old_idx = 0
            if 0 <= old_idx < len(old_sources):
                old_keys = set(source_key(old_sources[old_idx]))
                if old_keys:
                    default_idx = next((i for i, src in enumerate(unique)
                                        if old_keys & set(source_key(src))), 0)
            if not paths:
                paths = [os.path.join(
                    visible_root,
                    _default_sidecar_rel(work, visible_root, season, episode,
                                         ".ugc.sources.json"))]
            rels = {os.path.relpath(path, visible_root) for path in paths}
            for rel in rels:
                target = os.path.join(writable_root, rel)
                target_sources = _read_sidecar_sources(target)
                target_unique = unique
                if target_sources:
                    target_unique = dedupe_candidates(
                        _scope_rows(unique, season, episode) +
                        _scope_rows(target_sources, season, episode))
                payload = {"schema": 1, "work_id": str(wid or ""), "path": str(rel_path or ""),
                           "season": season, "episode": episode,
                           "default_index": default_idx, "sources": target_unique}
                _write_sidecar_atomic(target, payload)
                written += 1
    return written
