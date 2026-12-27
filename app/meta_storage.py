"""Metadata-only storage accounting and layer browsing.

Layers are listed top -> bottom (user-visible layer first, built-in image
layer last), so the UI can render the deepest layer at the bottom.
Only metadata layers are counted; network drives / video files are excluded.
"""
import os
import stat
import time

import meta_layout as ML
import meta_stat as MS

USER_LIBRARY_ROOT = os.environ.get("ANIFIN_USER_LIBRARY_ROOT", "/data/user-library")
USER_LIBRARY_UPPER = os.environ.get("ANIFIN_USER_LIBRARY_UPPER_ROOT", "/data/user-library-upper")

_cache = {"at": 0.0, "data": None}
_CACHE_TTL = 10.0


def _official_root_path():
    try:
        import meta_git
        root = meta_git.OFFICIAL_ROOT
        if os.path.islink(root) or os.path.basename(os.path.normpath(root)) == "current":
            return os.path.dirname(os.path.normpath(root))
        return root
    except Exception:
        return "/data/meta-official"


def layers(cfg=None):
    effective = (cfg or {}).get("meta_dir") or ML.META_ROOT
    return [
        {"id": "user_library", "label": "用户库元数据", "path": USER_LIBRARY_ROOT,
         "extra_paths": [USER_LIBRARY_UPPER] if os.path.isdir(USER_LIBRARY_UPPER) else [],
         "description": "媒体服务用户库（追番/收藏）使用的元数据视图"},
        {"id": "effective", "label": "生效中的元数据", "path": effective,
         "extra_paths": [],
         "description": "OverlayFS 合并后的实际生效元数据视图"},
        {"id": "upper", "label": "本地修改元数据", "path": ML.USER_LAYER_ROOT,
         "extra_paths": [],
         "description": "用户手动修改、追番、下载 strm 写入的 upper 层"},
        {"id": "local", "label": "本地刷新元数据", "path": ML.LOCAL_ROOT,
         "extra_paths": [],
         "description": "本机自动刷新、翻译与补全写入的元数据层"},
        {"id": "git", "label": "Git 拉取元数据", "path": _official_root_path(),
         "extra_paths": [],
         "description": "从 Git 仓库增量拉取并缓存的官方元数据层"},
        {"id": "builtin", "label": "内置元数据", "path": ML.BUILTIN_ROOT,
         "extra_paths": [],
         "description": "应用镜像内置的静态季度元数据层"},
    ]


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


def list_children(layer_id, rel="", cfg=None):
    spec = _find_layer(layer_id, cfg)
    if not spec:
        raise ValueError("元数据层不存在")
    root = os.path.abspath(os.path.expanduser(spec["path"]))
    # 用户库视图可能只有 upper 中有真实文件；浏览仍以可见视图为准。
    if not os.path.isdir(root):
        upper = (spec.get("extra_paths") or [])
        if upper and os.path.isdir(upper[0]):
            root = os.path.abspath(upper[0])
    rel = str(rel or "").replace("\\", "/").strip("/")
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
            if not doc or doc.get("path") != vrel:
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
