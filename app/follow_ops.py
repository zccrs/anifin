"""追番(meta -> user meta)复制 + JF 喜爱/追番库隐藏联动。"""
import timing
import os
import shutil
import tempfile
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


def _path_match(item_path, target, item_type=""):
    p = os.path.normpath(str(item_path or ""))
    t = os.path.normpath(str(target or ""))
    return bool(item_path and target) and (p == t or
           (item_type == "Movie" and os.path.dirname(p) == t))


def _find_jf_pair(url, key, title, user_abs, meta_abs, user_id, full_scan=False):
    """按 Path 判断同一作品在 JF 用户库/追番库的条目（搜索结果可能同时有两条）。"""
    want_u = ML.jf_visible_path(user_abs)
    want_m = ML.jf_visible_path(meta_abs)
    u = m = None
    def match(items):
        nonlocal u, m
        for it in items:
            if not isinstance(it, dict):
                continue
            p = it.get("Path") or ""
            if _path_match(p, want_u, it.get("Type")):
                u = it
            elif _path_match(p, want_m, it.get("Type")):
                m = it

    for term in dict.fromkeys((title, os.path.basename(user_abs.rstrip("/")))):
        if not term:
            continue
        items = jelly.find_items(url, key, term, types="Series,Movie", limit=50)
        match(items)
        if u:
            return u, m
    # 搜索标题可能与目录名不同，按分页读取 Path 兜底。
    if full_scan:
        for page in jelly.item_pages(url, key):
            match(page)
            if u:
                break
    return u, m


def jf_sync_after_follow(user_root, rel, title, wid="", user_id="", original_id="", attempts=30, notify_failure=True):
    """Wait for the user library index, then transfer the favorite for the same user."""
    # 统一元数据视图：只有一份条目，不存在 meta -> user 的收藏转移。
    if os.path.realpath(user_root) == os.path.realpath(ML.META_ROOT):
        return {"ok": True, "unified": True, "user_item": original_id or "", "unfavorite_meta": False}
    jf = C.load().get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key):
        return {"ok": False, "error": "未配置 JF"}
    uid = user_id or jf.get("user_id") or jelly.admin_user_id(url, key, jf.get("admin_user") or "anifin")
    if not uid:
        return {"ok": False, "error": "缺少 Jellyfin 用户"}
    user_abs = os.path.join(user_root, rel)
    try:
        category = rel.split("/", 1)[0]
        library_name = {"动漫": "动漫", "电视剧": "电视剧", "电影": "电影"}.get(category)
        if library_name:
            paths = [ML.jf_visible_path(p) for p in ML.user_category_dirs(user_root, category)]
            if paths:
                jelly.book_library(url, key, library_name, paths,
                                   "movies" if category == "电影" else "tvshows",
                                   owned_root=ML.jf_visible_path(os.path.join(user_root, category)))
        jelly.refresh_all(url, key)
    except Exception as e:
        _log(f"Jellyfin 扫描请求失败 {str(e)[:100]}")
    for attempt in range(attempts):
        user_item, meta_item = _find_jf_pair(url, key, title, user_abs, os.path.join(ML.META_ROOT, rel), uid,
                                             full_scan=attempt in (5, 15, 29) or attempts == 1)
        if user_item:
            if not jelly.favorite(url, key, uid, user_item["Id"], on=True):
                continue
            old_id = original_id or (meta_item or {}).get("Id")
            old_removed = not old_id or old_id == user_item["Id"] or jelly.favorite(url, key, uid, old_id, on=False)
            result = {"ok": bool(old_removed), "user_item": user_item["Id"], "unfavorite_meta": bool(old_removed)}
            _log(f"追番喜爱同步《{title}》 {result}")
            return result
        if attempt + 1 < attempts:
            time.sleep(2)
    msg = f"《{title}》用户库扫描未完成或路径未匹配，未转移喜爱。"
    _log(msg)
    if notify_failure:
        try:
            notify.push("追番喜爱同步失败", msg, kind="follow_sync_failed")
        except Exception:
            pass
    return {"ok": False, "error": msg}


def _get_work_wait(user_root, wid, tries=40):
    """取作品；翻译保存等操作会 invalidate 媒体库缓存，扫描期间等它完成再查。"""
    w = library.get(user_root, str(wid))
    if w:
        return w
    for _ in range(tries):
        try:
            _works, scanning = library.ensure(user_root)
        except Exception:
            scanning = False
        if not scanning:
            w = library.get(user_root, str(wid))
            if w:
                return w
        time.sleep(0.5)
    return library.get(user_root, str(wid))


def copy_meta_to_user(user_root, wid, title="", follow_existing=None):
    """若作品来自 meta（user meta 尚无），复制其元数据到 user meta（不移动、不复制 strm）。"""
    if os.path.realpath(user_root) == os.path.realpath(ML.META_ROOT):
        # 统一视图：作品本来就在合并目录里，无需复制；后续写入落用户层。
        work = _get_work_wait(user_root, str(wid))
        rel = (work or {}).get("path") or ""
        return {"ok": bool(work), "copied": False, "unified": True, "work": work, "rel": rel}
    work = _get_work_wait(user_root, str(wid))
    if not work:
        return {"ok": False, "error": "找不到作品", "copied": False, "work": None}
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "缺少作品路径", "copied": False, "work": work}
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
        return {"ok": False, "error": "元数据目录不存在", "copied": False, "work": work, "rel": rel}
    # 先复制到临时目录，确保失败时不会留下不完整的用户元数据。
    tmp = None
    try:
        os.makedirs(os.path.dirname(user_abs), exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".follow-", dir=os.path.dirname(user_abs))
        staged = os.path.join(tmp, "work")
        def _ignore(src, names):
            out = []
            try:
                import placeholder as _PH
            except Exception:
                _PH = None
            for name in names:
                if name.endswith(("!.qB", ".aria2")):
                    out.append(name)
                elif name.lower().endswith(".strm"):
                    fp = os.path.join(src, name)
                    try:
                        with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                            content = fh.read(512)
                    except OSError:
                        content = ""
                    if not (_PH and _PH.is_placeholder_url(content)):
                        out.append(name)
            return out
        shutil.copytree(meta_abs, staged, symlinks=False, ignore=_ignore)
        if os.path.lexists(user_abs):
            raise FileExistsError("用户元数据目录已存在")
        os.rename(staged, user_abs)
        library.invalidate()
        _log(f"追番复制元数据 {rel} -> {user_root}/{rel}")
        return {"ok": True, "copied": True, "work": work, "rel": rel}
    except Exception as e:                          # noqa: BLE001
        _log(f"追番复制元数据失败 {rel}: {str(e)[:160]}")
        return {"ok": False, "error": f"复制元数据失败: {str(e)[:120]}", "copied": False, "work": work}
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def start_follow(user_root, wid, title="", follow_existing=None, user_id="", original_id=""):
    """追番入口：先按 meta/user 规则处理复制，再返回是否允许继续登记追番。"""
    r = copy_meta_to_user(user_root, wid, title=title, follow_existing=follow_existing)
    if not r.get("ok"):
        return r
    rel = r.get("rel")
    if r.get("copied") and rel:
        t = threading.Thread(target=jf_sync_after_follow, args=(user_root, rel, title or (r.get("work") or {}).get("title") or "", str(wid), user_id, original_id), daemon=True)
        t.start()
    return r


_event_lock = threading.Lock()
_pending_lock = threading.Lock()
_last_pending_attempt = 0


def process_pending(force=False):
    """Retry favorite transfer after Jellyfin indexes downloaded media."""
    global _last_pending_attempt
    if (not force and time.time() - _last_pending_attempt < timing.seconds("pending_retry_seconds")) or not _pending_lock.acquire(blocking=False):
        return
    try:
        pending = C.load().get("jf_follow_pending") or []
        if not pending:
            return
        _last_pending_attempt = time.time()
        for entry in pending:
            result = jf_sync_after_follow(entry["root"], entry["rel"], entry["title"],
                                         entry["id"], entry["user"], entry["original"],
                                         attempts=1, notify_failure=False)
            if result.get("ok"):
                with _event_lock:
                    current = C.load().get("jf_follow_pending") or []
                    C.patch({"jf_follow_pending": [x for x in current if x != entry]})
    finally:
        _pending_lock.release()


def follow_from_jellyfin(item_id, user_id):
    """Handle a successful favorite request for a series/movie in the meta library."""
    with _event_lock:
        cfg = C.load()
        jf = cfg.get("jellyfin") or {}
        url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
        if not (url and key and user_id):
            return {"ok": False, "error": "Jellyfin 未配置"}
        try:
            _, item = jelly._req(f"{url}/Items/{item_id}?userId={user_id}", key)
            if isinstance(item, dict) and not item.get("Path"):
                item = jelly.item_with_path(url, key, item_id, user_id)
        except Exception as e:
            _log(f"读取 Jellyfin 条目失败 {str(e)[:100]}")
            return {"ok": False}
        path = str((item or {}).get("Path") or "")
        prefix = "/media/anif/meta/"
        if not path.startswith(prefix) or (item or {}).get("Type") not in ("Series", "Movie"):
            return {"ok": True, "ignored": True}
        rel = path[len(prefix):]
        if not rel or os.path.normpath(rel) != rel or rel.startswith("../"):
            return {"ok": False, "error": "非法路径"}
        user_root = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        works = library.scan(user_root)
        work = next((w for w in works if w.get("path") == rel), None)
        if not work and (item or {}).get("Type") == "Movie":
            work = next((w for w in works if w.get("path") and
                         rel.startswith(w["path"] + "/") and
                         os.path.dirname(rel) == w["path"]), None)
        if not work:
            _log(f"未找到 Jellyfin 元数据路径 {rel}")
            return {"ok": False, "error": "未找到作品路径"}
        wid = str(work["id"])
        follows = cfg.get("follow") or []
        title = work.get("title") or (item or {}).get("Name") or rel
        unified = os.path.realpath(user_root) == os.path.realpath(ML.META_ROOT)
        if not unified and os.path.isdir(os.path.join(user_root, work["path"])):
            msg = f"《{title}》已存在于用户元数据库，已忽略本次追番。"
            notify.push("追番失败：用户库已存在", msg, kind="follow_conflict")
            return {"ok": False, "error": msg}
        if any(str(f.get("id")) == wid for f in follows):
            return {"ok": True, "ignored": True}
        rel = work["path"]
        if unified:
            follows = follows + [{"id": wid, "name": title, "channels": ["mikan"], "added": int(time.time())}]
            C.patch({"follow": follows})
            _log(f"Jellyfin 喜爱触发追番 {title}（统一元数据层）")
            return {"ok": True, "copied": False, "unified": True, "work": work, "rel": rel}
        result = copy_meta_to_user(user_root, wid, title=title, follow_existing=follows)
        if not result.get("ok"):
            return result
        follows = follows + [{"id": wid, "name": title, "channels": ["mikan"], "added": int(time.time())}]
        pending = cfg.get("jf_follow_pending") or []
        pending = pending + [{"root": user_root, "rel": rel, "title": title, "id": wid,
                              "user": user_id, "original": item_id}]
        C.patch({"follow": follows, "jf_follow_pending": pending})
        threading.Thread(target=process_pending, daemon=True).start()
        _log(f"Jellyfin 喜爱触发追番 {title}")
        return result
