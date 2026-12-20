"""Synchronize user libraries and one Jellyfin library per anime quarter."""
import os
import re

import jelly
import meta_layout as ML

USER_CATEGORIES = ("动漫", "电影", "电视剧")
QUARTER = re.compile(r"^\d{4}年-(冬季番|春季番|夏季番|秋季番)$")


def plan(user_root):
    unified = os.path.realpath(str(user_root)) == os.path.realpath(str(ML.META_ROOT))
    result = []
    if unified:
        # 统一元数据视图：动漫按季度拆成多个库；电影/电视剧各一个多路径库
        # （元数据目录内按年份分组，直接交给多路径媒体库，避免年份目录被当成条目）。
        for cat in ("电影", "电视剧"):
            paths = [ML.jf_visible_path(p) for p in ML.meta_category_dirs(cat)]
            if paths:
                result.append((cat, paths, "movies" if cat == "电影" else "tvshows"))
    else:
        result = [(cat, [ML.jf_visible_path(p) for p in ML.user_category_dirs(user_root, cat)],
                   "movies" if cat == "电影" else "tvshows") for cat in USER_CATEGORIES]
    seasons = {"冬季番": 1, "春季番": 2, "夏季番": 3, "秋季番": 4}
    quarters = [n for n in ML.meta_quarters("动漫") if QUARTER.fullmatch(n)]
    for name in sorted(quarters, key=lambda n: (int(n[:4]), seasons[n[6:]]), reverse=True):
        if QUARTER.fullmatch(name):
            result.append((name, [ML.jf_visible_path(os.path.join(ML.META_ROOT, "动漫", name))], "tvshows"))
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
    for name, paths, kind in desired:
        lib = by_name.get(name)
        if lib:
            old = (lib.get("Locations") or [])
            root = (ML.jf_visible_path(os.path.join(user_root, name)) if name in USER_CATEGORIES
                    else paths[0])
            if name in USER_CATEGORIES:
                if set(map(os.path.normpath, old)) != set(map(os.path.normpath, paths)):
                    allowed = [root, ML.jf_visible_path(os.path.join("/data/user_meta", name))]
                    jelly.book_library(url, key, name, paths, kind, owned_root=allowed)
                    changed = True
                continue
            if not old or not all(_inside(p, root) for p in old):
                raise ValueError("同名媒体库路径冲突：" + name)
        pairs = [("name", name), ("collectionType", kind), ("refreshLibrary", "false")]
        pairs.extend(("paths", p) for p in paths)
        import urllib.parse
        jelly._req(url + "/Library/VirtualFolders?" + urllib.parse.urlencode(pairs), key,
                   method="POST", body={})
        by_name[name] = {"Locations": paths}
        changed = True
    # Remove only obsolete aggregate views backed entirely by our metadata tree.
    for name, lib in list(by_name.items()):
        paths = lib.get("Locations") or []
        obsolete_quarter = bool(name and QUARTER.fullmatch(name) and name not in {n for n, _, _ in desired}
                                and paths and all(os.path.normpath(p) == os.path.join(meta_base, "动漫", name) for p in paths))
        if (name in ("Anifin·追番", "Anifin·新番点播", "Anifin·电视剧", "Anifin·电影", "追番", "新番点播")
                or obsolete_quarter) and paths and all(_inside(p, meta_base) for p in paths):
            r = jelly.delete_library(url, key, name, refresh=True)
            if not r.get("ok"):
                log("旧媒体库移除失败：" + name)
            else:
                changed = True
    if changed:
        jelly.refresh_all(url, key)
    try:
        order_views(url, key, [n for n, _, _ in desired])
    except Exception as exc:
        log("Jellyfin 用户库排序失败：" + type(exc).__name__)
    return {"ok": True, "names": [n for n, _, _ in desired]}
