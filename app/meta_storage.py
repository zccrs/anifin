"""Metadata-only storage accounting and layer browsing.

Layers are listed top -> bottom (user-visible upper layer, temporary image
cache layer, then the read-only git layer), so the UI can render the deepest
layer at the bottom.
Only metadata layers are counted; network drives / video files are excluded.
"""
import json
import os
import stat
import threading
import time

import meta_fuse as MF
import meta_layout as ML
import meta_stat as MS


_cache = {"at": 0.0, "data": None}
_CACHE_TTL = 10.0
_image_cache_summary = {"root": "", "at": 0.0, "data": None}
_IMAGE_CACHE_SUMMARY_TTL = 15.0
_IMAGE_CACHE_SUMMARY_REFRESH_LOCK = threading.Lock()
_IMAGE_CACHE_SUMMARY_REFRESH = {"on": False}
_image_cache_list_cache = {"root": "", "at": 0.0, "data": None}
_IMAGE_CACHE_LIST_TTL = 15.0
IMAGE_CACHE_PAGE_SIZE = 100
IMAGE_CACHE_MAX_PAGE_SIZE = 500
# Bump when cache-summary counting semantics change so persisted summaries from
# older releases cannot be served before the new scan completes.
_IMAGE_CACHE_SUMMARY_SCHEMA = 2


def _official_root_path():
    try:
        import meta_git
        return meta_git.WORKTREE_ROOT
    except Exception:
        return "/data/meta-git/worktree"


def _image_cache_path():
    default = getattr(MF, "DEFAULT_CACHE_DIR", "/data/.anifin-image-cache")
    raw = os.environ.get("ANIFIN_META_IMAGE_CACHE") or default
    return os.path.abspath(os.path.expanduser(raw))


def layers(cfg=None):
    return [
        {"id": "upper", "label": "用户可写元数据", "path": ML.USER_LAYER_ROOT,
         "extra_paths": [],
         "description": "用户修改、追番和下载 STRM 持久化目录"},
        {"id": "image_cache", "label": "图片缓存", "path": _image_cache_path(),
         "extra_paths": [],
         "description": "临时数据写入层：按需下载的图片缓存，FUSE 命中才落盘，按设置的保留天数自动清理"},
        {"id": "git", "label": "Git 元数据工作树", "path": _official_root_path(),
         "extra_paths": [],
         "description": "镜像 base 与后续 Git 更新组成的单一只读工作树"},
    ]


def _scan_image_cache(root, collect_items):
    """Walk the cache once; build item rows only when the list view asks."""
    items = [] if collect_items else None
    count = 0
    total = 0
    exists = os.path.isdir(root)
    if exists:
        # os.walk(followlinks=False) 不会进入目录软链；文件用 lstat 判定，避免重复 stat。
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                if (name.startswith(".") or ".tmp-" in name or ".tmp." in name):
                    continue
                fp = os.path.join(dirpath, name)
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rel = os.path.relpath(fp, root).replace(os.sep, "/")
                # .series-nfo entries are synthesized metadata used by FUSE, not
                # downloaded image-cache records shown in the downloads page.
                if rel == ".series-nfo" or rel.startswith(".series-nfo/"):
                    continue
                count += 1
                total += int(st.st_size)
                if collect_items:
                    items.append({
                        "path": rel,
                        "relative_path": rel,
                        "size": int(st.st_size),
                        "downloaded_at": int(st.st_mtime),
                    })
    if collect_items:
        items.sort(key=lambda x: (-x["downloaded_at"], x["path"]))
    return exists, count, total, items


def _image_cache_summary_file(root):
    return root.rstrip(os.sep) + ".summary.json"


def image_cache_revision_file(root=None):
    root = root or _image_cache_path()
    return root.rstrip(os.sep) + ".rev"


def image_cache_revision(root=None):
    try:
        return os.stat(image_cache_revision_file(root)).st_mtime_ns
    except OSError:
        return 0


def touch_image_cache_revision(root=None):
    """Record an image-cache add/change/delete for SSE snapshots."""
    root = root or _image_cache_path()
    path = image_cache_revision_file(root)
    try:
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        try:
            prev = os.stat(path).st_mtime_ns
        except OSError:
            prev = 0
        now = max(time.time_ns(), prev + 1)
        with open(path, "a", encoding="utf-8"):
            pass
        os.utime(path, ns=(now, now))
    except OSError:
        pass


def image_cache_snapshot(root=None):
    """Cheap mtime signature for the image cache layer."""
    root = root or _image_cache_path()
    vals = []
    for p in (root, image_cache_revision_file(root), _image_cache_summary_file(root)):
        try:
            vals.append(os.stat(p).st_mtime_ns)
        except OSError:
            vals.append(0)
    return tuple(vals)


def _read_image_cache_summary_file(root):
    try:
        with open(_image_cache_summary_file(root), encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data.get("ok"):
            return None
        if data.get("schema") != _IMAGE_CACHE_SUMMARY_SCHEMA:
            return None
        return {
            "ok": True,
            "exists": bool(data.get("exists")),
            "count": int(data.get("count") or 0),
            "total_bytes": int(data.get("total_bytes") or 0),
            "generated_at": int(data.get("generated_at") or 0),
        }
    except (OSError, ValueError, TypeError):
        return None


def _store_image_cache_summary(root, exists, count, total, rev=None):
    data = {
        "ok": True,
        "schema": _IMAGE_CACHE_SUMMARY_SCHEMA,
        "exists": exists,
        "count": count,
        "total_bytes": total,
        "generated_at": int(time.time()),
    }
    if rev is None:
        rev = image_cache_revision(root)
    _image_cache_summary.update({"root": root, "at": time.time(), "rev": rev, "data": data})
    try:
        path = _image_cache_summary_file(root)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        pass
    return data


def _start_image_cache_summary_refresh(root):
    with _IMAGE_CACHE_SUMMARY_REFRESH_LOCK:
        if _IMAGE_CACHE_SUMMARY_REFRESH["on"]:
            return
        _IMAGE_CACHE_SUMMARY_REFRESH["on"] = True

    def run():
        try:
            rev = image_cache_revision(root)
            exists, count, total, _items = _scan_image_cache(root, collect_items=False)
            _store_image_cache_summary(root, exists, count, total, rev=rev)
        finally:
            with _IMAGE_CACHE_SUMMARY_REFRESH_LOCK:
                _IMAGE_CACHE_SUMMARY_REFRESH["on"] = False

    try:
        threading.Thread(target=run, daemon=True).start()
    except Exception:
        with _IMAGE_CACHE_SUMMARY_REFRESH_LOCK:
            _IMAGE_CACHE_SUMMARY_REFRESH["on"] = False


def image_cache_summary(force=False):
    """Return lightweight cache counts for the collapsed header row."""
    root = _image_cache_path()
    rev = image_cache_revision(root)
    cached = _image_cache_summary
    if (not force and cached.get("root") == root and cached.get("data")
            and cached.get("rev") == rev
            and time.time() - cached["at"] < _IMAGE_CACHE_SUMMARY_TTL):
        return dict(cached["data"])
    if not force:
        persisted = _read_image_cache_summary_file(root)
        if persisted:
            # 首页/下载页进入不等待全量遍历：先返回上次摘要，后台刷新最新计数。
            _start_image_cache_summary_refresh(root)
            return persisted
    exists, count, total, _items = _scan_image_cache(root, collect_items=False)
    return _store_image_cache_summary(root, exists, count, total, rev=rev)


def _cached_image_cache_items(root, force=False):
    cached = _image_cache_list_cache
    rev = image_cache_revision(root)
    if (not force and cached.get("root") == root and cached.get("data")
            and cached.get("rev") == rev
            and time.time() - cached["at"] < _IMAGE_CACHE_LIST_TTL):
        return cached["data"]
    exists, count, total, items = _scan_image_cache(root, collect_items=True)
    summary = _store_image_cache_summary(root, exists, count, total, rev=rev)
    data = {
        "exists": exists,
        "count": count,
        "total_bytes": total,
        "items": items,
        "generated_at": summary["generated_at"],
    }
    _image_cache_list_cache.update({"root": root, "at": time.time(), "rev": rev, "data": data})
    return data


def image_cache_list(offset=0, limit=IMAGE_CACHE_PAGE_SIZE, force=False):
    """Return one page of cached image files, newest first."""
    root = _image_cache_path()
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = IMAGE_CACHE_PAGE_SIZE
    offset = max(0, offset)
    if limit <= 0:
        limit = IMAGE_CACHE_PAGE_SIZE
    limit = min(limit, IMAGE_CACHE_MAX_PAGE_SIZE)
    data = _cached_image_cache_items(root, force=force)
    items = data["items"][offset:offset + limit]
    total = data["count"]
    return {
        "ok": True,
        "exists": data["exists"],
        "count": total,
        "total": total,
        "total_bytes": data["total_bytes"],
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(items) < total,
        "items": items,
        "generated_at": data["generated_at"],
    }


def _dir_stats(path):
    total = 0
    files = 0
    if not path:
        return total, files
    try:
        if not os.path.lexists(path):
            return total, files
        if os.path.isfile(path) and not os.path.isdir(path):
            st = os.stat(path)
            return st.st_size, 1
        for root, dirs, names in os.walk(path, followlinks=False):
            for name in names:
                if MS.is_stat_name(name):
                    continue
                fp = os.path.join(root, name)
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
                    files += 1
    except OSError:
        pass
    return total, files


def analysis(cfg=None, force=False):
    now = time.time()
    if not force and _cache.get("data") and now - _cache["at"] < _CACHE_TTL:
        return _cache["data"]
    items = []
    total = 0
    for spec in layers(cfg):
        size = 0
        files = 0
        paths = [spec["path"]] + list(spec.get("extra_paths") or [])
        for p in paths:
            sz, cnt = _dir_stats(p)
            size += sz
            files += cnt
        exists = any(os.path.lexists(p) for p in paths if p)
        item = {
            "id": spec["id"],
            "label": spec["label"],
            "path": spec["path"],
            "extra_paths": spec.get("extra_paths") or [],
            "description": spec.get("description") or "",
            "exists": exists,
            "bytes": size,
            "files": files,
        }
        total += size
        items.append(item)
    for it in items:
        it["percent"] = round((it["bytes"] / total * 100.0), 1) if total else 0.0
    data = {
        "ok": True,
        "total_bytes": total,
        "layers": items,
        "generated_at": int(now),
        "note": "仅统计元数据层，不包含网盘与视频文件",
    }
    _cache["at"] = now
    _cache["data"] = data
    return data


def _find_layer(layer_id, cfg=None):
    for spec in layers(cfg):
        if spec["id"] == layer_id:
            return spec
    return None


def _official_view_path(root):
    """Resolve a meta-git root or a direct worktree path to its visible tree."""
    if not root:
        return ""
    path = os.path.abspath(os.path.expanduser(str(root)))
    if os.path.basename(os.path.normpath(path)) in ("current", "worktree"):
        return path
    worktree = os.path.join(path, "worktree")
    return worktree if os.path.lexists(worktree) else path


def _is_whiteout_path(path):
    if os.path.basename(path).startswith(".wh."):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0


def _is_whiteout_entry(ent):
    if ent.name.startswith(".wh."):
        return True
    try:
        st = ent.stat(follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == 0 and os.minor(st.st_rdev) == 0


def _merged_target(root, rel):
    root = os.path.abspath(os.path.expanduser(str(root)))
    target = os.path.abspath(os.path.join(root, rel)) if rel else root
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("路径越界")
    return root, target


def _path_hidden(roots, rel):
    parts = rel.split("/") if rel else []
    for index, part in enumerate(parts):
        parent_rel = "/".join(parts[:index])
        for root in roots:
            base = os.path.abspath(os.path.expanduser(str(root)))
            parent = os.path.join(base, *parent_rel.split("/")) if parent_rel else base
            if os.path.lexists(os.path.join(parent, ".wh." + part)):
                return True
            target = os.path.join(parent, part)
            if not os.path.lexists(target):
                continue
            if _is_whiteout_path(target):
                return True
            break
    return False


def _list_merged_children(roots, rel):
    roots = [os.path.abspath(os.path.expanduser(str(r))) for r in roots if r]
    for root in roots:
        _merged_target(root, rel)
    if _path_hidden(roots, rel):
        return []
    resolved = False
    for root in roots:
        _root, target = _merged_target(root, rel)
        if not os.path.lexists(target):
            continue
        if not os.path.isdir(target):
            return []
        resolved = True
        break
    if not resolved:
        return []
    layers = []
    hidden = set()
    for root in roots:
        _root, target = _merged_target(root, rel)
        if not os.path.isdir(target):
            continue
        try:
            with os.scandir(target) as iterator:
                entries = list(iterator)
        except OSError as exc:
            raise RuntimeError(str(exc)[:120])
        layers.append(entries)
        for ent in entries:
            if ent.name.startswith(".wh."):
                hidden.add(ent.name[4:])
            elif _is_whiteout_entry(ent):
                hidden.add(ent.name)
    real = {}
    sidecars = {}
    for entries in layers:
        for ent in entries:
            name = ent.name
            if name in (".", "..") or _is_whiteout_entry(ent):
                continue
            if name in hidden:
                continue
            if MS.is_stat_name(name):
                vname = MS.virtual_name(name)
                if not vname or vname in sidecars:
                    continue
                sidecars[vname] = ent
                continue
            if name in real:
                continue
            real[name] = ent
    items = []
    for name, ent in real.items():
        relpath = (rel + "/" + name).strip("/") if rel else name
        try:
            is_dir = ent.is_dir(follow_symlinks=True)
        except OSError:
            is_dir = False
        if is_dir:
            items.append({"id": relpath, "name": name, "dir": True})
        else:
            try:
                size = ent.stat(follow_symlinks=True).st_size
            except OSError:
                size = 0
            items.append({"id": relpath, "name": name, "dir": False, "size": size})
    for vname, ent in sidecars.items():
        if vname in real or vname in hidden:
            continue
        vrel = (rel + "/" + vname).strip("/") if rel else vname
        doc = MS.parse_stat_file(ent.path)
        if not doc or doc.get("media_path") != vrel:
            continue
        items.append({"id": vrel, "name": vname, "dir": False,
                      "size": int(doc.get("size") or 0)})
    items.sort(key=lambda x: (not x.get("dir"), str(x.get("name") or "").lower()))
    return items


def list_children(layer_id, rel="", cfg=None):
    spec = _find_layer(layer_id, cfg)
    if not spec:
        raise ValueError("元数据层不存在")
    rel = str(rel or "").replace("\\", "/").strip("/")
    if layer_id == "git":
        roots = [_official_view_path(spec.get("path"))]
        roots.extend(spec.get("extra_paths") or [])
        return _list_merged_children(roots, rel)
    root = os.path.abspath(os.path.expanduser(spec["path"]))
    # 用户库视图可能只有 upper 中有真实文件；浏览仍以可见视图为准。
    if not os.path.isdir(root):
        upper = (spec.get("extra_paths") or [])
        if upper and os.path.isdir(upper[0]):
            root = os.path.abspath(upper[0])
    target = os.path.abspath(os.path.join(root, rel)) if rel else root
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("路径越界")
    if not os.path.isdir(target):
        return []
    items = []
    try:
        with os.scandir(target) as it:
            entries = list(it)
    except OSError as exc:
        raise RuntimeError(str(exc)[:120])
    real_names = {ent.name for ent in entries}
    virtual = {}
    for ent in entries:
        name = ent.name
        relpath = (rel + "/" + name).strip("/") if rel else name
        if MS.is_stat_name(name):
            vname = MS.virtual_name(name)
            if not vname or vname in real_names:
                continue
            vrel = (rel + "/" + vname).strip("/") if rel else vname
            doc = MS.parse_stat_file(ent.path)
            if not doc or doc.get("media_path") != vrel:
                continue
            virtual[vname] = (vrel, doc)
            continue
        try:
            is_dir = ent.is_dir(follow_symlinks=True)
        except OSError:
            is_dir = False
        if is_dir:
            items.append({"id": relpath, "name": name, "dir": True})
        else:
            try:
                size = ent.stat(follow_symlinks=True).st_size
            except OSError:
                size = 0
            items.append({"id": relpath, "name": name, "dir": False, "size": size})
    for vname, (vrel, doc) in virtual.items():
        items.append({"id": vrel, "name": vname, "dir": False,
                      "size": int(doc.get("size") or 0)})
    items.sort(key=lambda x: (not x.get("dir"), str(x.get("name") or "").lower()))
    return items
