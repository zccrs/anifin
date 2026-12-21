"""Synchronize user libraries and one Jellyfin library per anime quarter."""
import json
import os
import shutil
import time
import re

import jelly
import meta_layout as ML

USER_CATEGORIES = ("动漫", "电影", "电视剧")
USER_LIBRARY_NAMES = {cat: cat for cat in USER_CATEGORIES}
USER_LIBRARY_ROOT = os.environ.get("ANIFIN_USER_LIBRARY_ROOT", "/data/user-library")
USER_LIB_MANIFEST = os.environ.get("ANIFIN_USER_MOUNT_MANIFEST", "/data/.anifin-overlay/user-mounts.json")
QUARTER = re.compile(r"^\d{4}年-(冬季番|春季番|夏季番|秋季番)$")
QUARTER_SUFFIX = re.compile(r"^(\d{4}年-(?:冬季番|春季番|夏季番|秋季番))(\d+)$")
SEASON_TO_MONTH = {"冬季番": "一月", "春季番": "四月", "夏季番": "七月", "秋季番": "十月"}
QUARTER_MONTH = re.compile(r"^\d{4}年-(一月|四月|七月|十月)$")
QUARTER_ANY = re.compile(r"^\d{4}年-(?:冬季番|春季番|夏季番|秋季番|一月|四月|七月|十月)\d*$")


def quarter_display_name(dir_name):
    """季度目录名（春季番）→ JF/界面显示名（四月）；目录本身保持不变。"""
    m = re.match(r"^(\d{4})年-(冬季番|春季番|夏季番|秋季番)$", str(dir_name or ""))
    return f"{m.group(1)}年-{SEASON_TO_MONTH[m.group(2)]}" if m else str(dir_name or "")


def _has_user_work(root):
    try:
        for dirpath, _dirs, files in os.walk(root):
            if any(f in files for f in ("tvshow.nfo", "movie.nfo")):
                return True
            if os.path.basename(dirpath).lower().startswith("season") and any(
                    f.lower().endswith((".strm", ".mkv", ".mp4")) for f in files):
                return True
    except OSError:
        return False
    return False


def _ensure_user_metadata(log=print):
    """用户库采用 OverlayFS（lower=meta-view），无需向用户层拷贝元数据。"""
    return 0


def _ensure_user_metadata_legacy(log=print):
    import shutil
    upper, merged = ML.USER_LAYER_ROOT, ML.META_ROOT
    copied = 0
    for cat in USER_CATEGORIES:
        base = os.path.join(upper, cat)
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            if not (any(d.lower().startswith("season") for d in dirs)
                    or any(f in files for f in ("tvshow.nfo", "movie.nfo"))):
                continue
            rel = os.path.relpath(root, upper)
            src = os.path.join(merged, rel)
            if not os.path.isdir(src):
                continue
            for fn in ("tvshow.nfo", "movie.nfo", "poster.webp", "poster.jpg", "poster.png",
                       "fanart.jpg", "cast.json"):
                sp, dp = os.path.join(src, fn), os.path.join(root, fn)
                if os.path.isfile(sp) and not os.path.exists(dp):
                    try:
                        shutil.copy2(sp, dp)
                        copied += 1
                    except OSError:
                        pass
            for d in dirs:
                if not d.lower().startswith("season"):
                    continue
                spr, ssrc = os.path.join(root, d), os.path.join(src, d)
                if not os.path.isdir(spr) or not os.path.isdir(ssrc):
                    continue
                try:
                    names = os.listdir(spr)
                except OSError:
                    continue
                for f in names:
                    if not f.lower().endswith(".strm"):
                        continue
                    nfo = os.path.splitext(f)[0] + ".nfo"
                    if not os.path.exists(os.path.join(spr, nfo)) and os.path.isfile(os.path.join(ssrc, nfo)):
                        try:
                            shutil.copy2(os.path.join(ssrc, nfo), os.path.join(spr, nfo))
                            copied += 1
                        except OSError:
                            pass
    if copied:
        log(f"用户层补齐元数据文件 {copied} 个")


def _has_real_video_work(root):
    """只把真正有视频（本地视频文件或非占位符 strm）的作品算作用户视频库。"""
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            low = f.lower()
            if low.endswith((".mkv", ".mp4", ".ts", ".avi", ".m2ts", ".mov", ".flv", ".wmv")):
                return True
            if low.endswith(".strm"):
                try:
                    with open(os.path.join(dirpath, f), "r", encoding="utf-8", errors="ignore") as fh:
                        c = fh.read(512)
                except OSError:
                    continue
                if "/v/placeholder/" in c:
                    continue
                if c.strip():
                    return True
    return False


def _followed_paths():
    """用户动漫/电影/电视剧库成员：只包含 APP 追番或 JF 喜爱触发的追番条目。"""
    try:
        import config as C
        import library as L
    except Exception:
        return set()
    cfg = C.load()
    meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    out = set()
    for f in cfg.get("follow") or []:
        wid = str((f or {}).get("id") or "")
        if not wid:
            continue
        w = L.get(meta, wid) or L.catalog_entry(wid)
        if w and w.get("path"):
            out.add(os.path.normpath(str(w.get("path"))))
    return out


USER_LIBRARY_UPPER = os.environ.get("ANIFIN_USER_LIBRARY_UPPER_ROOT", "/data/user-library-upper")


def _prepare_user_library(allowed_paths=None):
    """用户库用软链下层元数据 + 真实上层覆盖文件的方式重建，元数据更新自动透出。"""
    allowed = sorted({os.path.normpath(str(x)) for x in (allowed_paths or []) if x})
    try:
        if os.path.isdir(USER_LIBRARY_ROOT):
            shutil.rmtree(USER_LIBRARY_ROOT)
        os.makedirs(USER_LIBRARY_ROOT, exist_ok=True)
    except OSError:
        return
    for rel in allowed:
        src = os.path.join(ML.META_ROOT, rel)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(USER_LIBRARY_ROOT, rel)
        up = os.path.join(USER_LIBRARY_UPPER, rel)
        try:
            os.makedirs(dst, exist_ok=True)
        except OSError:
            continue
        for root, dirs, files in os.walk(src):
            sub = os.path.relpath(root, src)
            dd = dst if sub == "." else os.path.join(dst, sub)
            try:
                os.makedirs(dd, exist_ok=True)
            except OSError:
                continue
            for fn in files:
                sp = os.path.join(root, fn)
                dp = os.path.join(dd, fn)
                upf = os.path.join(up, sub, fn) if sub != "." else os.path.join(up, fn)
                target = upf if os.path.isfile(upf) else sp
                try:
                    if os.path.lexists(dp):
                        os.unlink(dp)
                    os.symlink(target, dp)
                except OSError:
                    pass
        if os.path.isdir(up):
            for root, dirs, files in os.walk(up):
                sub = os.path.relpath(root, up)
                dd = dst if sub == "." else os.path.join(dst, sub)
                try:
                    os.makedirs(dd, exist_ok=True)
                except OSError:
                    continue
                for fn in files:
                    dp = os.path.join(dd, fn)
                    try:
                        if os.path.lexists(dp):
                            os.unlink(dp)
                        os.symlink(os.path.join(root, fn), dp)
                    except OSError:
                        pass


def sync_user_work(rel):
    """Update symlinks for one work in the user library without rebuilding the whole tree."""
    rel = str(rel or "").strip("/")
    if not rel:
        return
    src = os.path.join(ML.META_ROOT, rel)
    dst = os.path.join(USER_LIBRARY_ROOT, rel)
    up = os.path.join(USER_LIBRARY_UPPER, rel)
    if not os.path.isdir(src):
        return
    try:
        os.makedirs(dst, exist_ok=True)
    except OSError:
        return
    for root, dirs, files in os.walk(src):
        sub = os.path.relpath(root, src)
        dd = dst if sub == "." else os.path.join(dst, sub)
        try:
            os.makedirs(dd, exist_ok=True)
        except OSError:
            continue
        for fn in files:
            sp = os.path.join(root, fn)
            dp = os.path.join(dd, fn)
            upf = os.path.join(up, sub, fn) if sub != "." else os.path.join(up, fn)
            target = upf if os.path.isfile(upf) else sp
            try:
                if os.path.lexists(dp):
                    os.unlink(dp)
                os.symlink(target, dp)
            except OSError:
                pass
    if os.path.isdir(up):
        for root, dirs, files in os.walk(up):
            sub = os.path.relpath(root, up)
            dd = dst if sub == "." else os.path.join(dst, sub)
            try:
                os.makedirs(dd, exist_ok=True)
            except OSError:
                continue
            for fn in files:
                dp = os.path.join(dd, fn)
                try:
                    if os.path.lexists(dp):
                        os.unlink(dp)
                    os.symlink(os.path.join(root, fn), dp)
                except OSError:
                    pass


def _user_layer_category_paths(cat):
    """返回实际含有『真实视频』作品的季度/分组目录（JF 库需要把作品直接作为一级子目录）。"""
    base = os.path.join(USER_LIBRARY_ROOT, cat)
    if not os.path.isdir(base):
        return []
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    paths = []
    for name in names:
        p = os.path.join(base, name)
        if not os.path.isdir(p):
            continue
        try:
            has_work = any(os.path.isdir(os.path.join(p, x)) for x in os.listdir(p) if not x.startswith("."))
        except OSError:
            has_work = False
        if has_work:
            paths.append(ML.jf_visible_path(p))
    return paths


def plan(user_root):
    unified = os.path.realpath(str(user_root)) == os.path.realpath(str(ML.META_ROOT))
    result = []
    if unified:
        # 顶级库只展示「用户层」里的内容（追番、下载的 strm、手动修改）；
        # 所有季度点播番剧只放在各自的季度库里，不再聚合到「动漫」。
        for cat in USER_CATEGORIES:
            paths = _user_layer_category_paths(cat)
            if paths:
                name = USER_LIBRARY_NAMES.get(cat, cat)
                result.append((name, paths, "movies" if cat == "电影" else "tvshows"))
    else:
        result = [(USER_LIBRARY_NAMES.get(cat, cat),
                   [ML.jf_visible_path(p) for p in ML.user_category_dirs(user_root, cat)],
                   "movies" if cat == "电影" else "tvshows") for cat in USER_CATEGORIES]
    seasons = {"冬季番": 1, "春季番": 2, "夏季番": 3, "秋季番": 4}
    quarters = [n for n in ML.meta_quarters("动漫") if QUARTER.fullmatch(n)]
    for name in sorted(quarters, key=lambda n: (int(n[:4]), seasons[n[6:]]), reverse=True):
        if QUARTER.fullmatch(name):
            result.append((quarter_display_name(name), [ML.jf_visible_path(os.path.join(ML.META_ROOT, "动漫", name))], "tvshows"))
    return result


def _inside(path, root):
    return os.path.commonpath([os.path.normpath(path), os.path.normpath(root)]) == os.path.normpath(root)


def order_views(url, key, names):
    """Set per-user home order while retaining unrelated libraries and preferences."""
    _, users = jelly._req(url + "/Users", key)
    for user in users or []:
        uid = user.get("Id")
        if not uid:
            continue
        _, views = jelly._req(url + "/Users/" + uid + "/Views", key)
        views = (views or {}).get("Items") or []
        ids = {v.get("Name"): v.get("Id") for v in views if v.get("Id")}
        _, full = jelly._req(url + "/Users/" + uid, key)
        config = (full or {}).get("Configuration")
        if not isinstance(config, dict):
            continue
        ordered = [ids[n] for n in names if n in ids]
        if not ordered:
            continue
        old = config.get("OrderedViews") or []
        order = list(dict.fromkeys(ordered + old))
        if order != old:
            config["OrderedViews"] = order
            jelly._req(url + "/Users/" + uid + "/Configuration", key, method="POST", body=config)


def sync(url, key, user_root, log=print):
    url = url.rstrip("/")
    try:
        _ensure_user_metadata(log)
        _prepare_user_library(_followed_paths())
    except Exception as exc:                    # noqa: BLE001
        log(f"用户层元数据补齐失败：{str(exc)[:120]}")
    desired = plan(user_root)
    _, libs = jelly._req(url + "/Library/VirtualFolders", key)
    if not isinstance(libs, list):
        raise ValueError("无法读取 Jellyfin 媒体库")
    by_name = {x.get("Name"): x for x in libs}
    changed = False
    user_base = ML.jf_visible_path(user_root)
    meta_base = ML.jf_visible_path(ML.META_ROOT)
    legacy_user = {"动漫": "我的追番", "电影": "我的电影", "电视剧": "我的电视剧"}
    # Rename only libraries whose locations belong to the user metadata tree.
    for name, old in legacy_user.items():
        for prefix in ("Anifin·", "", "Anifin "):
            candidate = prefix + old
            lib = by_name.get(candidate)
            paths = (lib or {}).get("Locations") or []
            if name not in by_name and paths and all(_inside(p, user_base) for p in paths):
                r = jelly.rename_library(url, key, candidate, name)
                if not r.get("ok"):
                    raise ValueError("媒体库改名失败：" + candidate)
                by_name[name] = by_name.pop(candidate)
                changed = True
                break
    unified = os.path.realpath(str(user_root)) == os.path.realpath(str(ML.META_ROOT))
    cat_by_libname = {v: k for k, v in USER_LIBRARY_NAMES.items()}
    # 用户库（我的番剧/我的电影/我的电视剧）：只指向用户层里有作品的季度/分组目录
    for name, paths, kind in desired:
        cat = cat_by_libname.get(name)
        if not cat:
            continue
        base_root = ML.USER_LAYER_ROOT if unified else user_root
        allowed = [ML.jf_visible_path(os.path.join(USER_LIBRARY_ROOT if unified else base_root, cat))]
        lib = by_name.get(name)
        if lib:
            old = (lib.get("Locations") or [])
            if set(map(os.path.normpath, old)) != set(map(os.path.normpath, paths)):
                r = jelly.book_library(url, key, name, paths, kind, owned_root=allowed)
                if not r.get("ok"):
                    raise ValueError("用户媒体库路径更新失败：" + name)
                lib["Locations"] = paths
                changed = True
            continue
        r = jelly.book_library(url, key, name, paths, kind, owned_root=allowed)
        if not r.get("ok"):
            raise ValueError("用户媒体库创建失败：" + name)
        by_name[name] = {"Name": name, "Locations": paths}
        changed = True
    # 季度库：按路径找现有库，旧名称/重名库就重命名，已有正确名称的绝不重复创建
    for name, paths, kind in desired:
        if name in USER_CATEGORIES or name in USER_LIBRARY_NAMES.values():
            continue
        want = sorted(os.path.normpath(p) for p in paths)
        matching = [x for x in by_name.values()
                    if sorted(os.path.normpath(p) for p in (x.get("Locations") or [])) == want]
        if any(x.get("Name") == name for x in matching):
            continue
        candidate = next((x for x in matching if QUARTER_ANY.match(str(x.get("Name") or ""))), None)
        if candidate:
            old_name = candidate.get("Name")
            r = jelly.rename_library(url, key, old_name, name)
            if not r.get("ok"):
                raise ValueError("季度媒体库改名失败：" + str(old_name))
            by_name[name] = candidate
            by_name.pop(old_name, None)
            candidate["Name"] = name
            changed = True
            continue
        if matching:
            raise ValueError("同名媒体库路径冲突：" + name)
        pairs = [("name", name), ("collectionType", kind), ("refreshLibrary", "false")]
        pairs.extend(("paths", p) for p in paths)
        import urllib.parse
        jelly._req(url + "/Library/VirtualFolders?" + urllib.parse.urlencode(pairs), key,
                   method="POST", body={})
        by_name[name] = {"Name": name, "Locations": paths}
        changed = True

    # 删除旧/重复季度库（带数字后缀的历史重复库）以及旧版聚合库
    desired_names = {n for n, _, _ in desired}
    meta_base = ML.jf_visible_path(ML.META_ROOT)
    meta_anime = os.path.normpath(os.path.join(meta_base, "动漫"))
    legacy_base = ML.jf_visible_path("/data/user_meta")
    def _is_meta_quarter_lib(lib):
        locs = [os.path.normpath(p) for p in (lib.get("Locations") or [])]
        return bool(locs) and all(os.path.dirname(p) == meta_anime and QUARTER.fullmatch(os.path.basename(p))
                                  for p in locs)
    for name, lib in list(by_name.items()):
        if name in desired_names:
            continue
        paths = lib.get("Locations") or []
        if not paths:
            continue
        in_meta = all(_inside(p, meta_base) for p in paths)
        in_legacy = all(_inside(p, legacy_base) or _inside(p, meta_base) for p in paths)
        obsolete_quarter = bool(QUARTER_ANY.match(str(name or "")) and _is_meta_quarter_lib(lib))
        legacy_category = (name in ("动漫", "Anifin·追番", "Anifin·新番点播", "Anifin·电视剧",
                                    "Anifin·电影", "追番", "新番点播")
                           and name not in desired_names and in_legacy and in_meta)
        orphan_category = (name in USER_CATEGORIES and name not in desired_names
                           and in_legacy and in_meta)
        legacy_userlib = (name in ("我的番剧", "我的电影", "我的电视剧")
                          and name not in desired_names
                          and bool(paths) and all((_inside(p, ML.jf_visible_path(ML.USER_LAYER_ROOT)) or _inside(p, ML.jf_visible_path(USER_LIBRARY_ROOT))) for p in paths))
        if obsolete_quarter or legacy_category or orphan_category or legacy_userlib:
            try:
                r = jelly.delete_library(url, key, name, refresh=False)
            except Exception as exc:                # noqa: BLE001
                log("旧媒体库移除失败：" + str(name) + " " + str(exc)[:80])
                continue
            if not r.get("ok"):
                log("旧媒体库移除失败：" + str(name))
            else:
                log("移除旧/重复媒体库：" + str(name))
                changed = True
    if changed:
        jelly.refresh_all(url, key)
    try:
        order_views(url, key, [n for n, _, _ in desired])
    except Exception as exc:
        log("Jellyfin 用户库排序失败：" + type(exc).__name__)
    return {"ok": True, "names": [n for n, _, _ in desired]}
