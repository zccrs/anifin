"""追番(meta -> user meta)复制 + JF 喜爱/追番库隐藏联动。"""
import os
import shutil
import threading
import time

import config as C
import jelly
import library
import meta_layout as ML
import notify


def _log(msg):
    try:
        import main as _M
        _M.log(msg)
    except Exception:                               # noqa: BLE001
        print(msg, flush=True)


def _hide_from_jf_meta(meta_abs):
    """在 /data/meta 的季度作品下放 .ignore：JF 跳过该作品（追番库立即移除此项）；应用/内置目录照常可浏览。"""
    try:
        if os.path.isdir(meta_abs):
            rp = os.path.join(meta_abs, ".ignore")
            if not os.path.exists(rp):
                open(rp, "w", encoding="utf-8").write("anifin: 已追番，元数据已复制到 user meta\n")
            return True
    except Exception as e:                          # noqa: BLE001
        _log(f"写 .ignore 失败 {str(e)[:120]}")
    return False


def _path_match(item_path, target):
    p = os.path.normpath(str(item_path or ""))
    t = os.path.normpath(str(target or ""))
    return p == t or p.startswith(t + os.sep) or t in p


def _find_jf_pair(url, key, title, user_abs, meta_abs, user_id):
    """按 Path 判断同一作品在 JF 用户库/追番库的条目（搜索结果可能同时有两条）。"""
    want_u = ML.jf_visible_path(user_abs)
    want_m = ML.jf_visible_path(meta_abs)
    for term in (title, os.path.basename(user_abs.rstrip("/"))):
        if not term:
            continue
        items = jelly.find_items(url, key, term, types="Series,Movie", limit=50)
        u = m = None
        for it in items:
            if not isinstance(it, dict):
                continue
            p = it.get("Path") or ""
            if _path_match(p, want_u):
                u = it
            elif _path_match(p, want_m):
                m = it
        if u or m:
            return u, m
        # 有的版本 Path 只给库内相对/别名字段：用 Name+年兜底
        for it in items:
            if not isinstance(it, dict):
                continue
            if str(it.get("Name") or "") == str(title or ""):
                if u is None:
                    u = it
        if u or m:
            return u, m
    return None, None


def jf_sync_after_follow(user_root, rel, title, wid=""):
    """追番后：元数据已复制到 user meta；JF 追番库隐藏该条并刷新，用户库条目加入喜爱。"""
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key):
        return {"ok": False, "error": "未配置 JF"}
    user_abs = os.path.join(user_root, rel)
    meta_abs = os.path.join(ML.META_ROOT, rel)
    # 1) 追番库(meta) 立即移除：.ignore 让 JF 媒体库扫描跳过
    hidden = _hide_from_jf_meta(meta_abs)
    try:
        jelly.refresh_all(url, key)
    except Exception:                               # noqa: BLE001
        pass
    # 2) 等扫描（最多 ~12s）找条目
    uid = ""
    user_item = meta_item = None
    for i in range(8):
        time.sleep(1.2)
        if not uid:
            try:
                uid = (jf.get("user_id") or "").strip() or jelly.admin_user_id(url, key, jf.get("admin_user") or "anifin")
            except Exception:                       # noqa: BLE001
                uid = ""
        user_item, meta_item = _find_jf_pair(url, key, title, user_abs, meta_abs, uid)
        if user_item:
            break
    out = {"ok": bool(user_item and uid), "hidden_meta": hidden, "user_id": uid,
           "user_item": (user_item or {}).get("Id"), "meta_item": (meta_item or {}).get("Id"),
           "favorite": False, "unfavorite_meta": False}
    if meta_item and uid:
        out["unfavorite_meta"] = jelly.favorite(url, key, uid, meta_item["Id"], on=False)
    if user_item and uid:
        out["favorite"] = jelly.favorite(url, key, uid, user_item["Id"], on=True)
    _log(f"追番 JF 同步《{title}》: {out}")
    return out


def copy_meta_to_user(user_root, wid, title="", follow_existing=None):
    """若作品来自 meta（user meta 尚无），复制其元数据到 user meta（不移动、不复制 strm）。"""
    work = library.get(user_root, str(wid))
    if not work:
        return {"ok": True, "copied": False, "work": None}
    rel = work.get("path") or ""
    if not rel:
        return {"ok": True, "copied": False, "work": work}
    user_abs = os.path.join(user_root, rel)
    meta_abs = os.path.join(ML.META_ROOT, rel)
    user_exists = os.path.isdir(user_abs)
    meta_exists = os.path.isdir(meta_abs)
    in_follow = bool(follow_existing is not None and
                     any(str(x.get("id")) == str(wid) for x in (follow_existing or [])))
    if user_exists and meta_exists and not in_follow:
        # 用户元数据库已经有同名作品：按要求不覆盖，忽略复制并通知用户
        msg = f"《{title or work.get('title') or rel}》在用户元数据库(user meta)已存在，未覆盖，已忽略本次复制。"
        try:
            notify.push("追番失败：用户库已存在", msg, kind="follow_conflict")
        except Exception:                           # noqa: BLE001
            pass
        return {"ok": False, "error": "用户元数据库已存在该作品，未覆盖", "copied": False, "work": work}
    if user_exists:
        return {"ok": True, "copied": False, "work": work, "rel": rel}
    if not meta_exists:
        return {"ok": True, "copied": False, "work": work, "rel": rel}
    # 复制元数据（不复制 .strm，不复制 .ignore；后续下载会写入 strm）
    try:
        os.makedirs(os.path.dirname(user_abs), exist_ok=True)
        if os.path.exists(user_abs):
            return {"ok": True, "copied": False, "work": work, "rel": rel}
        shutil.copytree(meta_abs, user_abs, symlinks=True,
                        ignore=shutil.ignore_patterns("*.strm", ".ignore", "*.!qB", "*.aria2"))
        library.invalidate()
        _log(f"追番复制元数据 {rel} -> {user_root}/{rel}")
        return {"ok": True, "copied": True, "work": work, "rel": rel}
    except Exception as e:                          # noqa: BLE001
        _log(f"追番复制元数据失败 {rel}: {str(e)[:160]}")
        return {"ok": False, "error": f"复制元数据失败: {str(e)[:120]}", "copied": False, "work": work}


def start_follow(user_root, wid, title="", follow_existing=None):
    """追番入口：先按 meta/user 规则处理复制，再返回是否允许继续登记追番。"""
    r = copy_meta_to_user(user_root, wid, title=title, follow_existing=follow_existing)
    if not r.get("ok"):
        return r
    rel = r.get("rel")
    if r.get("copied") and rel:
        t = threading.Thread(target=jf_sync_after_follow, args=(user_root, rel, title or (r.get("work") or {}).get("title") or "", str(wid)), daemon=True)
        t.start()
    return r
