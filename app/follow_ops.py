"""追番(meta -> user meta)复制 + JF 喜爱/追番库隐藏联动。"""
import timing
import os
import re
import shutil
import tempfile
import threading
import urllib.parse
import time

import config as C
import events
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


def _notify_jf_path(path, reason="follow", flush=False):
    try:
        import jf_refresh
        if not jf_refresh.notify_path(path, reason=reason):
            return False
        if flush:
            jf_refresh.flush_now(reason)
        return True
    except Exception:                               # noqa: BLE001
        return False


def notify_follow_removed(work_id, log=None, rel=""):
    """Refresh the old user-library path after a follow is removed."""
    try:
        import jf_libraries
        work = library.catalog_entry(str(work_id)) or {}
        rel = str(rel or (work or {}).get("path") or "")
        if not rel:
            return False
        view_rel = jf_libraries.projected_user_rel(rel)
        user_abs = os.path.join(jf_libraries.USER_LIBRARY_ROOT, view_rel)
        return _notify_jf_path(user_abs, reason="follow_remove", flush=True)
    except Exception as exc:                        # noqa: BLE001
        if log:
            log(f"取消追番局部刷新失败：{str(exc)[:120]}")
        return False


def _notify_follow_work(work_id, log=None, reason="follow", flush=True):
    try:
        import jf_refresh
        import jf_libraries
        work = library.catalog_entry(str(work_id)) or {}
        rel = str((work or {}).get("path") or "")
        if not rel:
            return False
        view_rel = jf_libraries.projected_user_rel(rel)
        user_abs = os.path.join(jf_libraries.USER_LIBRARY_ROOT, view_rel)
        if not jf_refresh.notify_path(user_abs, reason=reason):
            return False
        if flush:
            jf_refresh.flush_now(reason)
        return True
    except Exception as exc:                        # noqa: BLE001
        if log:
            log(f"追番局部刷新请求失败：{str(exc)[:120]}")
        return False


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

    base = os.path.basename(user_abs.rstrip("/"))
    clean = re.sub(r"\s*\{tmdb-\d+\}\s*", "", base)
    clean = re.sub(r"\s*\(\d{4}\)\s*", " ", clean).strip()
    for term in dict.fromkeys((title, base, clean)):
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


def _is_user_library_path(path):
    p = str(path or "")
    if not p:
        return False
    roots = ["/media/anif/user-library/"]
    try:
        import jf_libraries
        roots.append(ML.jf_visible_path(jf_libraries.USER_LIBRARY_ROOT).rstrip("/") + "/")
    except Exception:                               # noqa: BLE001
        pass
    return any(p.startswith(r) for r in roots)


def _cleanup_duplicate_favorites(url, key, uid, rel, title, keep_id="", log=None):
    """Remove the user's favorite copies in quarter-library/meta-view for this work."""
    removed = []
    try:
        q = urllib.parse.urlencode({"Recursive": "true", "IsFavorite": "true",
                                    "IncludeItemTypes": "Series,Movie",
                                    "Fields": "Path", "Limit": 1000})
        _, data = jelly._req(f"{url.rstrip('/')}/Users/{uid}/Items?{q}", key)
        items = (data or {}).get("Items") or []
    except Exception as exc:                        # noqa: BLE001
        if log:
            log(f"读取账号收藏失败：{str(exc)[:80]}")
        return removed
    target_rel = os.path.normpath(str(rel or ""))
    keep = str(keep_id or "")
    title = str(title or "").strip()
    for it in items:
        item_id = str(it.get("Id") or "")
        if not item_id or item_id == keep:
            continue
        path = str(it.get("Path") or "")
        if _is_user_library_path(path):
            continue
        matched = False
        mapped = _jf_rel_path(path)
        if mapped and target_rel:
            mapped_norm = os.path.normpath(mapped)
            if mapped_norm == target_rel or mapped_norm.startswith(target_rel + "/"):
                matched = True
        if not matched and title:
            name = str(it.get("Name") or "").strip()
            if name and (name == title or name in title or title in name):
                matched = True
        if not matched:
            continue
        if jelly.favorite(url, key, uid, item_id, on=False):
            removed.append({"item": item_id, "name": it.get("Name") or "", "path": path})
    if removed and log:
        try:
            log(f"已清理 Jellyfin 重复收藏 {len(removed)} 条：{title or target_rel}")
        except Exception:                           # noqa: BLE001
            pass
    return removed


def jf_sync_after_follow(user_root, rel, title, wid="", user_id="", original_id="", attempts=30,
                         notify_failure=True, allow_full_scan=True):
    """Wait for the user library index, then transfer the favorite for the same user."""
    # 统一元数据视图：只有一份条目，不存在 meta -> user 的收藏转移。
    if os.path.realpath(user_root) == os.path.realpath(ML.META_ROOT):
        # 统一视图：元数据仍共享，但收藏必须落到用户的「动漫/电影/电视剧」库条目，
        # 不能停留在 meta-view 点播条目上。
        try:
            import jf_libraries
            jf = C.load().get("jellyfin") or {}
            url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
            if not (url and key):
                return {"ok": False, "error": "未配置 Jellyfin"}
            uid = user_id or jf.get("user_id") or jelly.admin_user_id(url, key, jf.get("admin_user") or "anifin")
            if not uid:
                return {"ok": False, "error": "缺少 Jellyfin 用户"}
            view_rel = jf_libraries.projected_user_rel(rel)
            user_abs = os.path.join(jf_libraries.USER_LIBRARY_ROOT, view_rel)
            meta_abs = os.path.join(ML.META_ROOT, rel)
            def transfer(user_item, meta_item):
                if wid and not any(str(x.get("id")) == str(wid)
                                   for x in list_effective_follows(C.load())):
                    return {"ok": False, "cancelled": True}
                if not user_item or not jelly.favorite(url, key, uid, user_item["Id"], on=True):
                    return None
                old_id = original_id or (meta_item or {}).get("Id")
                old_removed = (not old_id or old_id == user_item["Id"] or
                               jelly.favorite(url, key, uid, old_id, on=False))
                dups = _cleanup_duplicate_favorites(
                    url, key, uid, rel, title, user_item["Id"], log=_log)
                return {"ok": bool(old_removed), "unified": True, "user_item": user_item["Id"],
                        "unfavorite_meta": bool(old_removed),
                        "unfavorite_duplicates": len(dups)}

            user_item, meta_item = _find_jf_pair(url, key, title, user_abs, meta_abs, uid)
            result = transfer(user_item, meta_item)
            if result:
                return result
            try:
                jf_libraries.sync(url, key, user_root, log=_log)
            except Exception as exc:
                _log("用户媒体库同步请求失败，继续检查索引：" + type(exc).__name__)
            _notify_jf_path(user_abs, reason="follow", flush=True)
            for attempt in range(attempts):
                user_item, meta_item = _find_jf_pair(
                    url, key, title, user_abs, meta_abs, uid,
                    full_scan=allow_full_scan and attempt in (3, 10, attempts - 1))
                result = transfer(user_item, meta_item)
                if result:
                    return result
                if attempt + 1 < attempts:
                    time.sleep(2)
            msg = f"《{title}》用户库条目尚未出现在 Jellyfin，未转移收藏。"
            _log(msg)
            if notify_failure:
                try:
                    notify.push("追番收藏同步失败", msg, kind="follow_sync_failed")
                except Exception:
                    pass
            return {"ok": False, "unified": True, "error": msg}
        except Exception as e:                  # noqa: BLE001
            _log(f"Jellyfin 用户库收藏转移失败 {str(e)[:120]}")
            return {"ok": False, "unified": True, "error": str(e)[:160]}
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
        _notify_jf_path(user_abs, reason="follow", flush=True)
    except Exception as e:
        _log(f"Jellyfin 扫描请求失败 {str(e)[:100]}")
    for attempt in range(attempts):
        user_item, meta_item = _find_jf_pair(
            url, key, title, user_abs, os.path.join(ML.META_ROOT, rel), uid,
            full_scan=allow_full_scan and attempt in (5, 15, 29))
        if user_item:
            if not jelly.favorite(url, key, uid, user_item["Id"], on=True):
                continue
            old_id = original_id or (meta_item or {}).get("Id")
            old_removed = not old_id or old_id == user_item["Id"] or jelly.favorite(url, key, uid, old_id, on=False)
            dups = _cleanup_duplicate_favorites(
                url, key, uid, rel, title, user_item["Id"], log=_log)
            result = {"ok": bool(old_removed), "user_item": user_item["Id"],
                      "unfavorite_meta": bool(old_removed),
                      "unfavorite_duplicates": len(dups)}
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
    cached = library.catalog_entry(wid)
    if cached:
        return cached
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


def ensure_meta_reference(user_root, wid, title="", follow_existing=None, work_hint=None):
    """追番不复制元数据：统一 Overlay 视图直接引用；独立目录模式用软链接引用。

    用户库里只有下载完成后写入的真实 .strm 文件，不再把 tvshow.nfo/poster/
    Season 目录/分集 NFO 等元数据整份复制进用户库。
    """
    work = work_hint or _get_work_wait(user_root, str(wid))
    if not work:
        work = library.catalog_entry(str(wid))
    if not work:
        return {"ok": False, "error": "找不到作品", "copied": False, "work": None}
    rel = work.get("path") or ""
    if not rel:
        return {"ok": False, "error": "缺少作品路径", "copied": False, "work": work}
    user_abs = os.path.join(user_root, rel)
    meta_abs = os.path.join(ML.META_ROOT, rel)
    # 合并视图 / 已有引用：元数据已在可见层，无需任何复制。
    if os.path.isdir(user_abs) or os.path.islink(user_abs):
        return {"ok": True, "copied": False, "referenced": True, "work": work, "rel": rel}
    if not os.path.isdir(meta_abs):
        return {"ok": False, "error": "元数据目录不存在", "copied": False, "work": work, "rel": rel}
    # 独立目录兼容：只建符号链接引用元数据，不复制文件。
    try:
        os.makedirs(os.path.dirname(user_abs), exist_ok=True)
        os.symlink(os.path.relpath(meta_abs, os.path.dirname(user_abs)), user_abs)
        library.invalidate()
        _log(f"追番元数据软链引用 {rel} -> {user_root}/{rel}")
        return {"ok": True, "copied": False, "symlinked": True, "work": work, "rel": rel}
    except Exception as e:                          # noqa: BLE001
        _log(f"追番元数据软链失败 {rel}: {str(e)[:160]}")
        return {"ok": False, "error": f"建立元数据引用失败: {str(e)[:120]}", "copied": False, "work": work}

def select_default_source_group(cfg, work, season):
    """按元数据 sidecar 为追番自动选一个默认字幕组（保证追番一定有已选来源）。"""
    try:
        import download_sources as DS
        import engine
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        season = library.resolve_season_number(work or {}, season)
        side = DS.sources_for_work(str(work.get("id") or ""), meta_dir=meta_dir,
                                    rel_path=work.get("path"))
        items = engine._items_from_sidecars(side, season_filter=season)
        if not (((cfg.get("sources") or {}).get("bilibili") or {}).get("cookies")):
            items = [it for it in items if not it.get("direct")]
        items = engine._normalize_season_items(items, work, season)
        expected = engine._season_expected_eps(work, season)
        group, _info = engine.choose_follow_source_group(
            items, "", expected_eps=expected, work=work, season=season)
        return str(group or "")
    except Exception:
        return ""


def ensure_follow_source(cfg, follow_rec, work, season=None, explicit="", source=""):
    """给追番条目补上默认/指定来源，写入 source_groups / source_prefs 并落盘。"""
    if not isinstance(follow_rec, dict):
        return ""
    sns = []
    for x in (follow_rec.get("seasons") or [1]):
        try:
            sns.append(int(x))
        except (TypeError, ValueError):
            pass
    if not sns:
        sns = [1]
    try:
        raw_season = int(season) if season else max(sns)
    except (TypeError, ValueError):
        raw_season = max(sns)
    ssn = library.resolve_season_number(work or {}, raw_season)
    sg = dict(follow_rec.get("source_groups") or {}) if isinstance(follow_rec.get("source_groups"), dict) else {}
    group = str(explicit or library.follow_season_value(sg, work or {}, ssn)
                or follow_rec.get("source_group") or "").strip()
    prefs = dict(cfg.get("source_prefs") or {}) if isinstance(cfg.get("source_prefs"), dict) else {}
    wid = str(follow_rec.get("id") or "")
    wp = dict(prefs.get(wid) or {}) if isinstance(prefs.get(wid), dict) else {}
    existing_pref = library.follow_season_value(wp, work or {}, ssn)
    if not group and isinstance(existing_pref, dict):
        group = str(existing_pref.get("group") or "").strip()
    if not group:
        group = select_default_source_group(cfg, work or {}, ssn)
    if not group:
        return ""
    keys = library.follow_season_keys(work or {}, ssn)
    for key in keys:
        sg[key] = group
    follow_rec["source_groups"] = sg
    if len(sns) <= 1:
        follow_rec["source_group"] = group
    src_val = str(source or (existing_pref.get("source") if isinstance(existing_pref, dict) else "") or "")
    for key in keys:
        wp[key] = {"source": src_val, "group": group}
    prefs[wid] = wp
    cfg["source_prefs"] = prefs
    return group


def start_follow(user_root, wid, title="", follow_existing=None, user_id="", original_id=""):
    """追番入口：先按 meta/user 规则处理复制，再返回是否允许继续登记追番。"""
    r = ensure_meta_reference(user_root, wid, title=title, follow_existing=follow_existing)
    if not r.get("ok"):
        return r
    rel = r.get("rel")
    if r.get("copied") and rel:
        t = threading.Thread(target=jf_sync_after_follow, args=(user_root, rel, title or (r.get("work") or {}).get("title") or "", str(wid), user_id, original_id), daemon=True)
        t.start()
    return r


_event_lock = threading.Lock()
_pending_lock = threading.Lock()
_queue_lock = threading.Lock()
_last_pending_attempt = 0


def queue_favorite_transfer(root, rel, title, wid, uid, original):
    entry = {"root": root, "rel": rel, "title": title, "id": str(wid),
             "user": uid, "original": original}
    with _queue_lock:
        pending = C.load().get("jf_follow_pending") or []
        if not any(str(x.get("id")) == str(wid) and str(x.get("user")) == str(uid)
                   for x in pending if isinstance(x, dict)):
            C.patch({"jf_follow_pending": pending + [entry]})
    def run():
        result = jf_sync_after_follow(root, rel, title, str(wid), uid, original,
                                     notify_failure=False)
        if result.get("ok") or result.get("cancelled"):
            with _queue_lock:
                pending = C.load().get("jf_follow_pending") or []
                C.patch({"jf_follow_pending": [x for x in pending if x != entry]})
    threading.Thread(target=run, daemon=True).start()


def cancel_favorite_transfer(wid):
    with _queue_lock:
        pending = C.load().get("jf_follow_pending") or []
        unique = {}
        for entry in pending:
            if isinstance(entry, dict):
                unique.setdefault((str(entry.get("id") or ""),
                                   str(entry.get("user") or "")), entry)
        pending = list(unique.values())
        C.patch({"jf_follow_pending": [x for x in pending if str(x.get("id")) != str(wid)]})


def process_pending(force=False):
    """Retry favorite transfer after Jellyfin indexes downloaded media."""
    global _last_pending_attempt
    if (not force and time.time() - _last_pending_attempt < timing.seconds("pending_retry_seconds")) or not _pending_lock.acquire(blocking=False):
        return
    try:
        pending = C.load().get("jf_follow_pending") or []
        unique = {}
        for entry in pending:
            if isinstance(entry, dict):
                unique.setdefault((str(entry.get("id") or ""),
                                   str(entry.get("user") or "")), entry)
        pending = list(unique.values())
        if not pending:
            return
        _last_pending_attempt = time.time()
        for entry in pending:
            result = jf_sync_after_follow(entry["root"], entry["rel"], entry["title"],
                                         entry["id"], entry["user"], entry["original"],
                                         attempts=1, notify_failure=False,
                                         allow_full_scan=False)
            if result.get("ok") or result.get("cancelled"):
                with _queue_lock:
                    current = C.load().get("jf_follow_pending") or []
                    C.patch({"jf_follow_pending": [x for x in current if x != entry]})
    finally:
        _pending_lock.release()


def _jf_rel_path(path):
    """把 Jellyfin 看到的元数据路径转成 meta 相对路径（兼容旧前缀）。"""
    raw = str(path or "")
    try:
        import jf_libraries as _jf
        qroot = ML.jf_visible_path(_jf.QUARTER_LIBRARY_ROOT).rstrip("/") + "/"
        qprefixes = [qroot, "/media/anif/quarter-library/"]
    except Exception:
        qprefixes = ["/media/anif/quarter-library/"]
    for prefix in dict.fromkeys(qprefixes):
        if raw.startswith(prefix):
            rel = raw[len(prefix):]
            try:
                import jf_libraries as _jf
                return _jf.quarter_rel_to_real(rel)
            except Exception:
                return rel
    prefixes = []
    for root in (ML.META_ROOT, "/data/meta-view", "/data/meta", "/data/user_meta"):
        try:
            prefixes.append(ML.jf_visible_path(root).rstrip("/") + "/")
        except Exception:
            pass
    try:
        import jf_libraries as _jf
        ulib_prefixes = [ML.jf_visible_path(_jf.USER_LIBRARY_ROOT).rstrip("/") + "/",
                         "/media/anif/user-library/"]
    except Exception:
        ulib_prefixes = ["/media/anif/user-library/"]
    for prefix in dict.fromkeys(ulib_prefixes):
        if raw.startswith(prefix):
            rel = raw[len(prefix):]
            try:
                import jf_libraries as _jf
                return _jf.user_virtual_to_real(rel)
            except Exception:
                return rel
    prefixes += ["/media/anif/meta-view/", "/media/anif/meta/", "/media/anif/user_meta/"]
    for prefix in dict.fromkeys(prefixes):
        if raw.startswith(prefix):
            return raw[len(prefix):]
    return ""


def _work_has_placeholder(meta_dir, rel):
    """作品是否还处于元数据占位态（至少一个 .strm 指向 /v/placeholder/）。"""
    try:
        import placeholder as _PH
        root = os.path.join(str(meta_dir or ""), str(rel or ""))
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not name.lower().endswith(".strm"):
                    continue
                try:
                    with open(os.path.join(dirpath, name), "r", encoding="utf-8", errors="ignore") as fh:
                        if _PH.is_placeholder_url(fh.read(512)):
                            return True
                except OSError:
                    continue
    except Exception:                               # noqa: BLE001
        return False
    return False


def _default_follow_seasons(cfg, work):
    seasons = []
    for si, s in enumerate((work or {}).get("seasons") or []):
        try:
            sn = int(s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        if sn not in seasons:
            seasons.append(sn)
    if not seasons:
        seasons = [1]
    return [max(seasons)]


def refresh_user_library(log=None):
    """按追番列表更新用户库软链接并刷新 Jellyfin。"""
    try:
        import jf_libraries
        cfg = C.load()
        jf = cfg.get("jellyfin") or {}
        url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
        meta_root = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        if url and key:
            jf_libraries.sync(url, key, meta_root, log=log or _log)
        else:
            jf_libraries._prepare_user_library(jf_libraries._followed_paths(),
                                               meta_dir=meta_root)
        return True
    except Exception as exc:                      # noqa: BLE001
        if log:
            log(f"用户库刷新失败：{str(exc)[:120]}")
        return False


def _work_matches_jf_path(work, meta_dir, rel):
    wp = os.path.normpath(str(work.get("path") or ""))
    rp = os.path.normpath(str(rel or ""))
    if not wp or not rp:
        return False
    if wp == rp:
        return True
    try:
        return os.path.realpath(os.path.join(meta_dir, wp)) == os.path.realpath(os.path.join(meta_dir, rp))
    except OSError:
        return False


def is_meta_view_item(item_id, user_id=""):
    """返回该 Jellyfin 条目路径是否属于 meta-view 点播视图。"""
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key and item_id):
        return False
    try:
        _, item = jelly._req(f"{url}/Items/{item_id}?userId={user_id}", key)
        if isinstance(item, dict) and not item.get("Path"):
            item = jelly.item_with_path(url, key, item_id, user_id)
        p = str((item or {}).get("Path") or "").replace("\\", "/")
        return "/meta-view/" in p or "/quarter-library/" in p
    except Exception:
        return False


def _jf_target_users(url, key):
    users = jelly.users(url, key) or []
    normal = [u for u in users if u and not ((u.get("Policy") or {}).get("IsAdministrator"))]
    return normal or users


def set_work_favorite(work_id, on=True):
    """Set Favorite only for the configured authoritative Jellyfin user."""
    cfg = C.load(); jf = cfg.get("jellyfin") or {}
    url, key, uid = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or "", _selected_user(cfg)
    if not (url and key and uid):
        return {"ok": False, "error": "请先在设置中选择追番关联的 Jellyfin 用户"}
    work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, work_id) or library.catalog_entry(work_id)
    if not work:
        return {"ok": False, "error": "找不到作品"}
    try:
        q = urllib.parse.urlencode({"Recursive": "true", "IncludeItemTypes": "Series,Movie", "Fields": "Path", "Limit": 1000})
        _, data = jelly._req(f"{url}/Users/{uid}/Items?{q}", key)
        target = None
        rel = os.path.normpath(str(work.get("path") or ""))
        for it in (data or {}).get("Items") or []:
            mapped = _jf_rel_path(str(it.get("Path") or ""))
            if mapped == rel or (it.get("Type") == "Movie" and os.path.dirname(mapped) == rel):
                target = it; break
        if not target:
            return {"ok": False, "error": "Jellyfin 中找不到该作品条目"}
        fq = urllib.parse.urlencode({"Recursive": "true", "IsFavorite": "true",
                                     "IncludeItemTypes": "Series,Movie", "Limit": 1000})
        _, fav_data = jelly._req(f"{url}/Users/{uid}/Items?{fq}", key)
        is_favorite = any(str(x.get("Id") or "") == str(target.get("Id") or "")
                          for x in (fav_data or {}).get("Items") or [])
        if is_favorite == bool(on):
            return {"ok": True, "item_id": target.get("Id"), "changed": False}
        ok = jelly.favorite(url, key, uid, str(target.get("Id") or ""), on=bool(on))
        return {"ok": bool(ok), "item_id": target.get("Id"), "changed": bool(ok),
                **({} if ok else {"error": "Jellyfin 收藏操作失败"})}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:160]}


def save_follow_meta(work_id, record):
    cfg = C.load(); meta = _migrate_follow_meta(cfg)
    meta[str(work_id)] = {k: v for k, v in dict(record or {}).items() if k != "id"}
    C.patch({"follow_meta": meta})
    return meta[str(work_id)]


def save_follow_records(records, cfg=None):
    cfg = cfg or C.load(); meta = _migrate_follow_meta(cfg)
    for rec in records or []:
        if isinstance(rec, dict) and rec.get("id"):
            meta[str(rec["id"])] = {k: v for k, v in rec.items() if k != "id"}
    C.patch({"follow_meta": meta})
    return meta


def delete_follow_meta(work_id):
    cfg = C.load()
    meta = _migrate_follow_meta(cfg)
    meta.pop(str(work_id or ""), None)
    legacy = [x for x in (cfg.get("follow") or [])
              if str((x or {}).get("id") or "") != str(work_id or "")]
    C.patch({"follow_meta": meta, "follow": legacy})
    return meta


def favorite_on_jellyfin(work_id, log=None, attempts=25):
    """Anifin 侧收藏/追番时，把用户库条目同步标记为喜爱（普通账号，无普通账号时管理员）。"""
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key and work_id):
        return {"ok": False, "error": "Jellyfin 未配置"}
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    work = library.get(meta_dir, work_id) or library.catalog_entry(work_id)
    if not work:
        return {"ok": False, "error": "找不到作品"}
    rel = os.path.normpath(str(work.get("path") or ""))
    title = str(work.get("title") or "")
    try:
        import jf_libraries
        view_rel = jf_libraries.projected_user_rel(rel)
        user_abs = os.path.join(jf_libraries.USER_LIBRARY_ROOT, view_rel)
    except Exception:
        user_abs = os.path.join("/data/user-library", rel)
    meta_abs = os.path.join(ML.META_ROOT, rel)
    selected = _selected_user(cfg)
    users = [u for u in jelly.users(url, key) if str(u.get("Id") or "") == selected] if selected else []
    if not users:
        if log:
            log(f"同步 JF 收藏失败：{title}（缺少 Jellyfin 用户）")
        return {"ok": False, "error": "缺少 Jellyfin 用户", "favorited": [], "failed": []}
    done = []
    failed = []
    refreshed = False
    for u in users:
        uid = str((u or {}).get("Id") or "")
        if not uid:
            continue
        ok = False
        for attempt in range(attempts):
            user_item, _meta_item = _find_jf_pair(url, key, title, user_abs, meta_abs, uid,
                                                  full_scan=attempt in (3, 8, 15, attempts - 1))
            if user_item:
                if jelly.favorite(url, key, uid, user_item["Id"], on=True):
                    ok = True
                    dups = _cleanup_duplicate_favorites(
                        url, key, uid, rel, title, user_item["Id"], log=log)
                    done.append({"user": u.get("Name") or uid, "item": user_item["Id"],
                                 "unfavorite_duplicates": len(dups)})
                break
            if not refreshed and attempt >= 2:
                refreshed = True
                _notify_jf_path(user_abs, reason="favorite", flush=True)
            if attempt + 1 < attempts:
                time.sleep(2)
        if not ok:
            failed.append({"id": uid, "user": u.get("Name") or uid})
            if log:
                log(f"同步 JF 收藏失败：{title} ({u.get('Name') or uid})")
    if log:
        log(f"Anifin 收藏已同步 JF：{title} {done}")
    return {"ok": bool(done) and not failed, "favorited": done, "failed": failed,
            "error": "" if done else f"未找到《{title}》的用户库条目"}


def _queue_favorite_retries(work_id, failed, url, key, log=None):
    try:
        cfg = C.load()
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        work = library.get(meta_dir, work_id) or library.catalog_entry(work_id)
        rel = str((work or {}).get("path") or "")
        targets = failed or []
        if not targets:
            targets = [{"id": str(u.get("Id") or "?"), "user": u.get("Name") or ""}
                       for u in _jf_target_users(url, key) if u.get("Id")]
        if rel and targets:
            pending = list(cfg.get("jf_follow_pending") or [])
            changed = False
            for t in targets:
                entry = {"root": meta_dir, "rel": rel,
                         "title": str((work or {}).get("title") or ""),
                         "id": str(work_id), "user": str(t.get("id") or ""),
                         "original": ""}
                if not any(str(x.get("id")) == str(work_id) and
                           str(x.get("user")) == str(t.get("id") or "")
                           for x in pending if isinstance(x, dict)):
                    pending.append(entry)
                    changed = True
            if changed:
                C.patch({"jf_follow_pending": pending})
    except Exception as exc:                           # noqa: BLE001
        if log:
            log(f"追番收藏待重试队列写入失败：{str(exc)[:100]}")


def sync_follow_to_jellyfin(work_id, log=None):
    """Anifin 新增收藏/追番：先刷新用户库视图并触发 JF 扫描，再写入 Jellyfin 喜爱。"""
    try:
        refresh_user_library(log=log)
    except Exception:
        pass
    jf = C.load().get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if url and key:
        _notify_follow_work(work_id, log=log, reason="follow", flush=True)
    result = favorite_on_jellyfin(work_id, log=log)
    if not result.get("ok", False):
        if log:
            log(f"追番收藏同步未完成：{work_id} {result.get('error') or ''}")
        _queue_favorite_retries(work_id, result.get("failed") or [], url, key, log=log)
    return result


def sync_all_follows_to_jellyfin(log=None, attempts=2):
    """启动对账：刷新用户库视图，并把现有追番同步标记到 Jellyfin 各普通账号的喜爱。"""
    try:
        refresh_user_library(log=log)
    except Exception:
        pass
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key):
        return {"ok": True, "synced": [], "failed": []}
    follows = [str(f.get("id") or "") for f in list_effective_follows(cfg)
               if isinstance(f, dict) and f.get("id")]
    if not follows:
        return {"ok": True, "synced": [], "failed": []}
    notified = False
    for wid in follows:
        if _notify_follow_work(wid, log=log, reason="follow", flush=False):
            notified = True
    if notified:
        try:
            import jf_refresh
            jf_refresh.flush_now("follow_startup")
        except Exception:
            pass
    synced, failed = [], []
    for wid in follows:
        res = favorite_on_jellyfin(wid, log=log, attempts=attempts)
        if res.get("ok"):
            synced.append(wid)
        else:
            failed.append(wid)
            _queue_favorite_retries(wid, res.get("failed") or [], url, key, log=log)
    if log and (synced or failed):
        log(f"启动追番喜爱同步：成功 {len(synced)}，失败 {len(failed)}")
    return {"ok": not failed, "synced": synced, "failed": failed}


def unfavorite_from_jellyfin(work_id, log=None):
    """Anifin 移除追番时，同步取消该作品在所有 Jellyfin 账号上的收藏。"""
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key and work_id):
        return {"ok": False, "error": "Jellyfin 未配置"}
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    work = library.get(meta_dir, work_id) or library.catalog_entry(work_id)
    if not work:
        return {"ok": False, "error": "找不到作品", "removed": 0}
    removed = []
    selected = _selected_user(cfg)
    for u in jelly.users(url, key):
        uid = str((u or {}).get("Id") or "")
        if not uid or uid != selected:
            continue
        try:
            q = urllib.parse.urlencode({"Recursive": "true", "IsFavorite": "true",
                                        "IncludeItemTypes": "Series,Movie", "Fields": "Path", "Limit": 1000})
            _, data = jelly._req(f"{url}/Users/{uid}/Items?{q}", key)
            items = (data or {}).get("Items") or []
        except Exception as exc:                  # noqa: BLE001
            if log:
                log(f"读取账号收藏失败：{str(exc)[:80]}")
            continue
        for it in items:
            rel = _jf_rel_path(str(it.get("Path") or ""))
            if not _work_matches_jf_path(work, meta_dir, rel):
                continue
            item_id = str(it.get("Id") or "")
            if item_id and jelly.favorite(url, key, uid, item_id, on=False):
                removed.append({"user": u.get("Name") or uid, "item": item_id,
                                "name": it.get("Name") or "", "path": it.get("Path") or ""})
    if log:
        log(f"移除追番时已取消 JF 收藏 {len(removed)} 条：{work.get('title')}")
    return {"ok": True, "removed": len(removed), "items": removed}


def unfollow_from_jellyfin(item_id, user_id):
    """在 Jellyfin 取消收藏时，反向移除 Anifin 的追番。"""
    if str(user_id or "") != _selected_user():
        return {"ok": True, "removed": False}
    cfg = C.load()
    jf = cfg.get("jellyfin") or {}
    url, key = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or ""
    if not (url and key and item_id and user_id):
        return {"ok": False, "error": "Jellyfin 未配置"}
    try:
        _, item = jelly._req(f"{url}/Items/{item_id}?userId={user_id}", key)
        if isinstance(item, dict) and not item.get("Path"):
            item = jelly.item_with_path(url, key, item_id, user_id)
    except Exception as exc:                      # noqa: BLE001
        _log(f"读取 Jellyfin 取消收藏条目失败 {str(exc)[:100]}")
        return {"ok": False}
    rel = _jf_rel_path(str((item or {}).get("Path") or ""))
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    work = library.work_at_path(rel)
    if not work:
        works = library.scan(meta_dir) or []
        work = next((w for w in works if _work_matches_jf_path(w, meta_dir, rel)), None)
    if not work:
        return {"ok": True, "removed": False}
    wid = str(work.get("id") or "")
    follows = list_effective_follows(cfg)
    left = [f for f in follows if str(f.get("id") or "") != wid]
    if len(left) == len(follows):
        return {"ok": True, "removed": False, "id": wid}
    save_follow_records(left, cfg)
    events.publish("follow.changed", {"action": "remove", "work_id": wid,
                                      "source": "jellyfin"})
    cancel_favorite_transfer(wid)
    _log(f"Jellyfin 取消收藏，已移除追番 {work.get('title') or wid}")
    return {"ok": True, "removed": True, "id": wid, "name": work.get("title") or wid}


def follow_from_jellyfin(item_id, user_id):
    """Handle a successful favorite request for a series/movie in the meta library."""
    if str(user_id or "") != _selected_user():
        return {"ok": True, "ignored": True}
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
        rel = _jf_rel_path(path)
        if not rel or (item or {}).get("Type") not in ("Series", "Movie"):
            return {"ok": True, "ignored": True}
        if os.path.normpath(rel) != rel or rel.startswith("../"):
            return {"ok": False, "error": "非法路径"}
        user_root = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        work = library.work_at_path(rel)
        if not work and (item or {}).get("Type") == "Movie":
            work = library.work_at_path(os.path.dirname(rel))
        if not work:
            work = next((w for w in library.scan(user_root) if w.get("path") == rel), None)
        if not work:
            _log(f"未找到 Jellyfin 元数据路径 {rel}")
            return {"ok": False, "error": "未找到作品路径"}
        # 收藏即视为追番（即使整部作品已经下载完；无占位源也要纳入追番标记）
        wid = str(work["id"])
        follows = list_effective_follows(cfg)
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
            copied = ensure_meta_reference(user_root, wid, title=title, follow_existing=follows, work_hint=work)
            if not copied.get("ok"):
                return copied
            _rec = {"id": wid, "path": rel, "name": title, "channels": ["mikan"],
                    "added": int(time.time()),
                    "seasons": _default_follow_seasons(C.load(), work)}
            ensure_follow_source(cfg, _rec, work)
            follows = follows + [_rec]
            save_follow_records(follows, cfg)
            _log(f"Jellyfin 喜爱触发追番 {title}（统一元数据层）")
            events.publish("follow.changed", {"action": "add", "work_id": wid,
                                              "source": "jellyfin"})
            queue_favorite_transfer(user_root, rel, title, wid, user_id, item_id)
            return {"ok": True, "copied": bool(copied.get("copied")), "unified": True,
                    "work": work, "rel": rel,
                    "transfer_async": ("/meta-view/" in path.replace("\\", "/") or
                                       "/quarter-library/" in path.replace("\\", "/"))}
        result = ensure_meta_reference(user_root, wid, title=title, follow_existing=follows)
        if not result.get("ok"):
            return result
        _rec = {"id": wid, "name": title, "channels": ["mikan"], "added": int(time.time()),
                "seasons": _default_follow_seasons(cfg, work)}
        ensure_follow_source(cfg, _rec, work)
        follows = follows + [_rec]
        pending = cfg.get("jf_follow_pending") or []
        pending = pending + [{"root": user_root, "rel": rel, "title": title, "id": wid,
                              "user": user_id, "original": item_id}]
        save_follow_records(follows, cfg)
        C.patch({"jf_follow_pending": pending})
        events.publish("follow.changed", {"action": "add", "work_id": wid,
                                          "source": "jellyfin"})
        threading.Thread(target=process_pending, daemon=True).start()
        _log(f"Jellyfin 喜爱触发追番 {title}")
        return result


def sync_all_jellyfin_favorites(force=False, log=None):
    """Calibrate selected Jellyfin user's Favorite set and publish membership changes."""
    global _FAV_SYNC_LAST
    now = time.time()
    with _FAV_SYNC_LOCK:
        if not force and now - _FAV_SYNC_LAST < 300:
            return {"ok": True, "skipped": True}
        _FAV_SYNC_LAST = now
    try:
        cfg = C.load()
        if not _selected_user(cfg):
            return {"ok": True, "added": 0, "removed": 0}
        prior = set(str(x) for x in (cfg.get("_follow_snapshot") or []))
        current = list_effective_follows(cfg, refresh=True)
        present = {str(x.get("id")) for x in current}
        added, removed = sorted(present - prior), sorted(prior - present)
        C.patch({"_follow_snapshot": sorted(present)})
        if added or removed:
            events.publish("follow.changed", {"action": "sync", "work_ids": added + removed,
                                              "added": added, "removed": removed,
                                              "source": "jellyfin"})
        return {"ok": True, "added": len(added), "removed": len(removed)}
    except Exception as exc:
        if log: log("收藏快照校准失败：" + str(exc)[:120])
        return {"ok": False, "error": str(exc)[:120]}


_FAV_SYNC_LOCK = threading.Lock()
_FAV_SYNC_LAST = 0.0


def _selected_user(cfg=None):
    cfg = cfg or C.load()
    jf = cfg.get("jellyfin") or {}
    return str(jf.get("user_id") or "")


def _favorite_works(cfg=None, force=False):
    """Resolve selected Jellyfin account favorites to works; selected account is authoritative."""
    cfg = cfg or C.load()
    jf = cfg.get("jellyfin") or {}
    url, key, uid = (jf.get("url") or "").rstrip("/"), jf.get("api_key") or "", _selected_user(cfg)
    if not (url and key and uid):
        return None
    q = urllib.parse.urlencode({"Recursive": "true", "IsFavorite": "true",
                                "IncludeItemTypes": "Series,Movie", "Fields": "Path", "Limit": 1000})
    _, data = jelly._req(f"{url}/Users/{uid}/Items?{q}", key)
    root = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    works = library.scan(root) or []
    by_path = {str(w.get("path") or ""): w for w in works}
    out = {}
    for it in (data or {}).get("Items") or []:
        rel = _jf_rel_path(str(it.get("Path") or ""))
        w = by_path.get(rel)
        if not w and it.get("Type") == "Movie":
            w = next((x for x in works if os.path.dirname(rel) == str(x.get("path") or "")), None)
        if not w:
            w = next((x for x in works if str(x.get("title") or "") == str(it.get("Name") or "")), None)
        if w and w.get("id"):
            out[str(w["id"])] = w
    return out


def _migrate_follow_meta(cfg):
    """Idempotently preserve legacy follow data as non-authoritative metadata."""
    persist = cfg is None
    cfg = cfg or C.load()
    meta = dict(cfg.get("follow_meta") or {})
    changed = False
    for old in (cfg.get("follow") or []):
        if not isinstance(old, dict) or not old.get("id"):
            continue
        wid = str(old["id"])
        if wid not in meta:
            meta[wid] = {k: v for k, v in old.items() if k != "id"}
            changed = True
        prefs = (cfg.get("source_prefs") or {}).get(wid)
        if prefs and not meta[wid].get("source_prefs"):
            meta[wid]["source_prefs"] = prefs
            changed = True
    if changed:
        cfg["follow_meta"] = meta
        if persist:
            C.patch({"follow_meta": meta})
    return meta


def list_effective_follows(cfg=None, refresh=False):
    """Return selected user's current Jellyfin favorites joined with app-only metadata."""
    cfg = cfg or C.load()
    meta = _migrate_follow_meta(cfg)
    if not _selected_user(cfg):
        # Keep migrated installations usable until the owner picks the authoritative account.
        return [{"id": wid, **dict(rec)} for wid, rec in meta.items()]
    favorites = _favorite_works(cfg, force=refresh)
    if favorites is None:
        return []
    rows = []
    for wid, work in favorites.items():
        rec = dict(meta.get(wid) or {})
        rec.update({"id": wid, "name": rec.get("name") or work.get("title") or wid,
                    "path": rec.get("path") or work.get("path") or "", "favorite": True})
        if not rec.get("added"):
            rec["added"] = int(time.time())
        rows.append(rec)
    return rows

