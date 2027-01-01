"""追番(meta -> user meta)复制 + JF 喜爱/追番库隐藏联动。"""
import timing
import os
import re
import threading
import time

import config as C
import jelly
import library
import meta_layout as ML


def follow_preflight(cfg):
    """Return a user-facing error when required follow/download configuration is unusable."""
    # Keep this at the shared follow boundary so HTTP and MCP callers agree. The
    # target validator also checks mount credentials, local downloader auth, and
    # whether the selected directory can still be resolved.
    import video_store
    return video_store.target_error(cfg or {})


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
    """Deprecated compatibility no-op: never changes Jellyfin favorites."""
    return []

def jf_sync_after_follow(user_root, rel, title, wid="", user_id="", original_id="", attempts=30,
                         notify_failure=True, allow_full_scan=True):
    """Compatibility no-op; follow projection is handled by jf_libraries."""
    return {"ok": True, "disabled": True}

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
                                    rel_path=work.get("path"), work=work)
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
    return r


_queue_lock = threading.Lock()


def queue_favorite_transfer(root, rel, title, wid, uid, original):
    """Deprecated compatibility no-op; never queues Jellyfin Favorite writes."""
    return False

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
    """Discard legacy pending Favorite transfers without issuing Jellyfin writes."""
    try:
        cfg = C.load()
        if cfg.get("jf_follow_pending"):
            C.patch({"jf_follow_pending": []})
    except Exception:
        pass
    return {"ok": True, "processed": 0, "disabled": True}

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


def schedule_user_library_refresh(log=None):
    """Refresh the three user-library projections after an app follow change."""
    try:
        threading.Thread(target=refresh_user_library, kwargs={"log": log}, daemon=True).start()
        return True
    except Exception:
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


def favorite_on_jellyfin(work_id, log=None, attempts=25):
    """Compatibility no-op: application follows never modify Jellyfin favorites."""
    return {"ok": True, "favorited": [], "failed": [], "disabled": True}

def _queue_favorite_retries(work_id, failed, url, key, log=None):
    """Deprecated compatibility no-op."""
    return False

def sync_follow_to_jellyfin(work_id, log=None):
    """Compatibility no-op: follows are projected into user-library directories."""
    return {"ok": True, "disabled": True}

def sync_all_follows_to_jellyfin(log=None, attempts=2):
    """Compatibility no-op; application follows do not affect Jellyfin favorites."""
    return {"ok": True, "disabled": True}

def unfavorite_from_jellyfin(work_id, log=None):
    """Compatibility no-op: unfollow never changes Jellyfin favorites."""
    return {"ok": True, "removed": 0, "disabled": True}

def unfollow_from_jellyfin(item_id, user_id):
    """Compatibility no-op: Jellyfin favorite changes do not affect follows."""
    return {"ok": True, "removed": False, "ignored": True}

def follow_from_jellyfin(item_id, user_id):
    """Compatibility no-op: Jellyfin favorite changes do not affect follows."""
    return {"ok": True, "ignored": True}

def sync_all_jellyfin_favorites(force=False, log=None):
    """Compatibility no-op: Jellyfin favorites are unrelated to app follows."""
    return {"ok": True, "added": 0, "ignored": True}
