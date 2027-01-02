#!/usr/bin/env python3
"""追番管家 —— 单文件 HTTP 服务（标准库 + p115client）
路由：/ 界面；/api/* 配置与操作；/v/115/<fid>/<name> 取流代理
"""
import timing
import gzip, json, os, re, secrets, sys, threading, time, urllib.parse, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config as C
import v115, jelly, bgm, seasons, metajobs, meta_refresh, notify, proxy, vquark, vbili, bili_ugc_sources, library, mounts as M, lazy_drive, engine, video_manager, jfproxy, meta_auto, meta_git, backfill_history, meta_storage
import placeholder
import quark_offline
import meta_layout as ML
import meta_stat as MS
import meta_manifest as MM
import video_store
import follow_ops
import events
import event_checker
import assistant as AST
import source_sites
import videolayout as VL
import source_refresh
import danmu_history


def _queue_follow_source_refresh(wid, work=None, season=None):
    """Queue the shared background source refresh task; returns its task info."""
    try:
        return source_refresh.start_refresh(str(wid), season=season, log=log)
    except Exception as exc:                                  # noqa: BLE001
        log(f"启动追番来源后台刷新失败 {wid}: {str(exc)[:160]}")
        return {"ok": False, "error": str(exc)[:160]}


def _source_page_url(site, title):
    q = urllib.parse.quote(str(title or "").strip())
    site = str(site or "").strip().lower()
    if not q or not site:
        return ""
    if site in ("mikan", "mikan_cn"):
        return "https://mikanani.me/Home/Search?searchstr=" + q
    if site == "dmhy":
        return "https://www.dmhy.org/topics/list?keyword=" + q
    if site == "acg_rip":
        return "https://acg.rip/?term=" + q
    if site == "nyaa":
        return "https://nyaa.si/?q=" + q
    if site == "bilibili":
        # B 站来源必须直达视频/番剧页；拿不到具体页时不要退化成搜索页。
        return ""
    return ""


def _sidecar_page_url(srcs, release_title="", site="", group=""):
    """Prefer the concrete source page from sidecar candidates; B站可用 bili_ep 兜底。"""
    cands = [s for s in (srcs or []) if isinstance(s, dict)]
    rt = str(release_title or "").strip()
    if rt:
        for s in cands:
            if str(s.get("release_title") or "").strip() == rt and s.get("page_url"):
                return str(s.get("page_url"))
        rt_norm = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", rt.lower())
        if rt_norm:
            for s in cands:
                sr = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(s.get("release_title") or "").lower())
                if sr == rt_norm and s.get("page_url"):
                    return str(s.get("page_url"))
    site_l = str(site or "").strip().lower()
    group_s = str(group or "").strip()
    for s in cands:
        if not s.get("page_url"):
            continue
        if site_l and str(s.get("source") or "").strip().lower() != site_l:
            continue
        if group_s:
            q = s.get("quality") if isinstance(s.get("quality"), dict) else {}
            sg = str(q.get("group") or s.get("group") or "").strip()
            if sg and sg != group_s:
                continue
        return str(s.get("page_url"))
    if site_l == "bilibili":
        for s in cands:
            be = s.get("bili_ep") if isinstance(s.get("bili_ep"), dict) else {}
            if be.get("bvid"):
                return f"https://www.bilibili.com/video/{be.get('bvid')}"
            if be.get("ep_id"):
                return f"https://www.bilibili.com/bangumi/play/ep{int(be.get('ep_id'))}"
    return ""


HERE = os.path.dirname(os.path.abspath(__file__))
LOGS = []
MIGRATE_STATE = {"running": False, "done": False}
_DOWNLOAD_WORK_INDEX = {"key": None, "data": None}
_DOWNLOAD_WORK_INDEX_LOCK = threading.Lock()
_LIBRARY_API_CACHE = {"key": None, "body": None}
_LIBRARY_API_CACHE_LOCK = threading.Lock()
_LIBRARY_HOME_LOCK = threading.Lock()
_LIBRARY_HOME_CACHE = {"key": None, "visible": None, "by_quarter": {}, "counts": {}, "quarters": []}
_LIBRARY_HOME_INFLIGHT = {}
_LIBRARY_INDEX_LOCK = threading.Lock()
_LIBRARY_INDEX_CACHE = {}
_LIBRARY_INDEX_INFLIGHT = {}
_QR = {}            # uid -> {time, sign}
_CHANNEL_CACHE = {} # work_id -> (ts, ranked channels)


def _clear_channel_cache():
    _CHANNEL_CACHE.clear()


_QKQ = {}           # query_token -> True（夸克网页扫码会话）
_MIRROR_LOCK = threading.Lock()


def _events_snapshot():
    """Data sources that drive the page-wide /api/events change stream."""
    vals = [events.revision()]
    cfg_dir = os.path.dirname(C.CFG_PATH) or "/data"
    for fp in (C.CFG_PATH,
               getattr(metajobs, "PATH", "/data/meta_jobs.json"),
               os.path.join(cfg_dir, "library_cache.json")):
        try:
            vals.append(os.stat(fp).st_mtime_ns)
        except OSError:
            vals.append(0)
    vals.extend(meta_storage.image_cache_snapshot())
    vals.append(danmu_history.latest_seq())
    try:
        state = engine.state_snapshot()
        vals.append((1 if state.get("running") else 0, int(state.get("last_run") or 0)))
    except Exception:                               # noqa: BLE001
        vals.append((0, 0))
    return tuple(vals)


def _merge_engine_save(before, after):
    """引擎跑完后只回写它改过的字段，避免覆盖期间用户改的配置"""
    try:
        engine.save_engine_changes(before, after)
    except Exception as e:                      # noqa: BLE001
        log(f"引擎配置合并保存失败 {str(e)[:120]}")


def log(msg):
    line = f"[{time.strftime('%F %T')}] {msg}"
    LOGS.append(line)
    del LOGS[:-200]
    try:
        print(line, flush=True)
    except Exception:
        pass


def _date_weekday(value):
    import datetime as _dt
    try:
        return _dt.date.fromisoformat(str(value)[:10]).weekday()
    except (ValueError, TypeError):
        return None


def _follow_timeline_payload(cfg):
    follows = cfg.get("follow") or []
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    today_q = library.quarter_of_date(time.strftime("%F", time.localtime()))
    entries = []
    for f in follows:
        wid = str(f.get("id") or "")
        if not wid:
            continue
        try:
            work = library.get(meta_dir, wid) or library.catalog_entry(wid) or {}
        except Exception:
            work = library.catalog_entry(wid) or {}
        work = dict(work)
        _apply_poster_cache(work, meta_dir)
        qlist = library.work_quarters(work)
        by_q = {}
        for s in work.get("seasons") or []:
            for e in s.get("episodes") or []:
                day = str(e.get("aired") or "")[:10]
                q = library.quarter_of_date(day)
                if not q:
                    continue
                item = by_q.setdefault(q, {"dates": [], "weekdays": [], "seasons": set()})
                item["dates"].append(day)
                try:
                    item["seasons"].add(int(s.get("season") or 1))
                except (TypeError, ValueError):
                    pass
                wd = _date_weekday(day)
                if wd is not None:
                    item["weekdays"].append(wd)
        qs = []
        for q in qlist:
            info = by_q.get(q) or {}
            dates = sorted(info.get("dates") or [])
            weekdays = info.get("weekdays") or []
            weekday = None
            if weekdays:
                counts = {}
                for wd in weekdays:
                    counts[wd] = counts.get(wd, 0) + 1
                weekday = max(counts, key=lambda k: (counts[k], -k))
            seasons = sorted(int(x) for x in (info.get("seasons") or []) if str(x).isdigit())
            qs.append({"quarter": q, "weekday": weekday,
                       "seasons": seasons or [1],
                       "air_start": dates[0] if dates else "", "air_end": dates[-1] if dates else ""})
        ep_counts = {}
        ep_total = 0
        for _s in work.get("seasons") or []:
            try:
                _sn = int(_s.get("season") or 1)
                _cnt = len(_s.get("episodes") or _s.get("eps") or [])
            except (TypeError, ValueError):
                _sn, _cnt = 1, 0
            ep_counts[str(_sn)] = _cnt
            ep_total += _cnt
        try:
            _added = int(f.get("added") or 0)
        except (TypeError, ValueError):
            _added = 0
        _added_q = library.quarter_of_date(time.strftime("%F", time.localtime(_added))) if _added else ""
        sf = library.series_fields(work)
        entries.append({
            "id": wid, "name": f.get("name") or work.get("title") or wid,
            "channels": f.get("channels") or [], "added": _added,
            "added_quarter": _added_q,
            "work": {"id": wid, "title": work.get("title") or f.get("name") or wid,
                     "year": work.get("year") or "", "rating": work.get("rating") or "",
                     "path": work.get("path") or "", "library": work.get("library") or "动漫",
                     "series_id": sf["series_id"], "season_number": sf["season_number"],
                     "season_label": sf["season_label"],
                     "episodes": ep_total, "season_episode_counts": ep_counts,
                     "has_poster": bool(work.get("has_poster")),
                     "poster": work.get("poster_name") or work.get("poster") or "",
                     "poster_cache": bool(work.get("poster_cache")),
                     "poster_v": work.get("poster_v") or ""},
            "quarters": qs,
        })
    return {"ok": True, "current_quarter": today_q, "entries": entries}


_ABOUT_CACHE = {"key": None, "data": None}


def _default_follow_source_group(cfg, work, season):
    """追番时总要有一个已选来源：按现有元数据 sidecar 选默认字幕组（不依赖用户手动选择）。"""
    try:
        import download_sources as _DS
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        season = library.resolve_season_number(work or {}, season)
        side = _DS.sources_for_work(str(work.get("id") or ""), meta_dir=meta_dir,
                                    rel_path=work.get("path"), work=work)
        items = engine._items_from_sidecars(side, season_filter=season)
        if not (((cfg.get("sources") or {}).get("bilibili") or {}).get("cookies")):
            items = [it for it in items if not it.get("direct")]
        items = engine._normalize_season_items(items, work, season)
        expected = engine._season_expected_eps(work, season)
        group, info = engine.choose_follow_source_group(
            items, "", expected_eps=expected, work=work, season=season)
        if group:
            log(f"追番默认来源 {work.get('title') or ''} 第{season}季 -> {group} "
                f"({info.get('coverage')}/{info.get('total')} 集)")
        return str(group or "")
    except Exception as exc:                           # noqa: BLE001
        log(f"追番默认来源选择失败: {str(exc)[:120]}")
        return ""


def _seed_pending_downloads(cfg, work, wid, seasons=None, after=None, source="manual_backfill",
                            chosen_group=""):
    """点击「补全/下载本季」或刚开始追番时立刻落占位，避免下载页短暂空白。"""
    if not isinstance(work, dict):
        return 0
    import download_history
    import download_sources as _DS
    hist = list(cfg.get("history") or [])
    wanted = set()
    for x in (seasons or []):
        try:
            wanted.add(int(x))
        except (TypeError, ValueError):
            pass
    done = set()
    pending = set()
    existing = {}
    for h in hist:
        if not isinstance(h, dict) or str(h.get("work") or "") != str(wid):
            continue
        try:
            key = (int(h.get("season") or 1), int(h.get("ep") or 0))
        except (TypeError, ValueError):
            continue
        st = str(h.get("status") or "")
        if st in ("done", "preexisting", "done_existing"):
            done.add(key)
        elif st in ("searching", "queued", "downloading", "pending"):
            pending.add(key)
        existing.setdefault(key, h)
    covered = {}
    try:
        side = _DS.sources_for_work(str(wid),
                                    meta_dir=cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT,
                                    rel_path=work.get("path"), work=work)
        side_items = engine._items_from_sidecars(side)
        for si, s in enumerate(work.get("seasons") or []):
            if not isinstance(s, dict):
                continue
            try:
                sn = int(s.get("season") if s.get("season") is not None else si + 1)
            except (TypeError, ValueError):
                sn = si + 1
            if wanted and sn not in wanted:
                continue
            norm_items = engine._normalize_season_items(side_items, work, sn)
            for it in norm_items:
                if chosen_group and engine._norm_group_name(engine._item_group(it)) != engine._norm_group_name(chosen_group):
                    continue
                if engine.is_batch_item(it):
                    for bep in engine.batch_episodes_for(it, work, sn) or []:
                        covered.setdefault((sn, int(bep)), it)
                    continue
                iep = engine._item_episode(it)
                if iep:
                    covered.setdefault((sn, int(iep)), it)
    except Exception:
        covered = {}
    now = int(time.time())
    added = 0
    for si, s in enumerate(work.get("seasons") or []):
        if not isinstance(s, dict):
            continue
        try:
            sn = int(s.get("season") if s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        if wanted and sn not in wanted:
            continue
        min_ep = 0
        if after is not None:
            raw_after = after
            if isinstance(raw_after, dict):
                raw_after = raw_after.get(sn, raw_after.get(str(sn), 0))
            try:
                min_ep = int(raw_after or 0)
            except (TypeError, ValueError):
                min_ep = 0
        expected_eps = set(engine._season_expected_eps(work, sn) or [])
        eps = [e for e in (s.get("episodes") or []) if isinstance(e, dict)]
        for e in eps:
            try:
                ep = int(e.get("ep") or e.get("episode") or 0)
            except (TypeError, ValueError):
                ep = 0
            if ep <= 0 or ep <= min_ep or (sn, ep) in done or (sn, ep) in pending:
                continue
            if expected_eps and ep not in expected_eps:
                continue
            name = str(e.get("name") or "").strip()
            found = covered.get((sn, ep))
            if found:
                found_title = str(found.get("title") or found.get("release_title") or "").strip()
                entry = {
                    "work": str(wid), "work_name": str(work.get("title") or ""),
                    "season": sn, "ep": ep,
                    "title": found_title or name or ("%s 第%d集" % (work.get("title") or "", ep)),
                    "status": "queued", "stage": "已找到片源，准备下载",
                    "added": now, "at": now, "source": source,
                    "source_group": chosen_group,
                    "source_url": str(found.get("url") or found.get("magnet") or ""),
                }
            else:
                entry = {
                    "work": str(wid), "work_name": str(work.get("title") or ""),
                    "season": sn, "ep": ep,
                    "title": name or ("%s 第%d集" % (work.get("title") or "", ep)),
                    "status": "searching", "stage": "查找片源中…",
                    "added": now, "at": now, "source": source,
                }
            entry.update(download_history.identity_fields(work, sn))
            old = existing.get((sn, ep))
            if old is not None:
                download_history.reset_stale_attempt_fields(old, entry)
                download_history.merge_record(old, entry, now)
            else:
                hist.append(entry)
                existing[(sn, ep)] = entry
            pending.add((sn, ep))
            added += 1
    if added:
        C.patch({"history": hist[-400:]})
    return added


def _cleanup_ghost_history(cfg, work_index):
    """清理不在当前作品标准分集内的失败/搜索幽灵记录（例如发布编号 27 被当成本季 E27）。"""
    hist = list(cfg.get("history") or [])
    if not hist or not hasattr(work_index, "by_id"):
        return 0
    keep = []
    removed = 0
    for h in hist:
        if not isinstance(h, dict):
            keep.append(h)
            continue
        if str(h.get("status") or "") not in ("failed", "searching"):
            keep.append(h)
            continue
        wid = str(h.get("work") or "")
        work = work_index.by_id.get(wid)
        if not work:
            keep.append(h)
            continue
        try:
            sn = int(h.get("season") or 1)
            ep = int(h.get("ep") or 0)
        except (TypeError, ValueError):
            keep.append(h)
            continue
        if ep <= 0:
            keep.append(h)
            continue
        try:
            allowed = set(engine._season_episode_numbers(
                work, library.resolve_season_number(work, sn)))
        except Exception:
            allowed = set()
        if allowed and ep not in allowed:
            removed += 1
            continue
        keep.append(h)
    if removed:
        C.patch({"history": keep})
    return removed


def _heal_existing_video_failures(cfg, work_index):
    """Repair stale failed history rows when their episode is already present.

    A cloud task may fail long after its video was imported. History is shown
    independently from the current task queue, so the task completion guard
    cannot repair failures written before that guard was deployed.
    """
    import download_history
    hist = list(cfg.get("history") or [])
    if not hist or not hasattr(work_index, "by_id"):
        return 0
    vm = None
    now = int(time.time())
    healed = 0
    for item in hist:
        if not isinstance(item, dict):
            continue
        was_failed = item.get("status") == "failed"
        already_done_with_failure_text = (
            item.get("status") == "done"
            and (item.get("error") or item.get("status_text") == "下载失败"))
        if not was_failed and not already_done_with_failure_text:
            continue
        try:
            season = int(item.get("season") or 1)
            episode = int(item.get("ep") or 0)
        except (TypeError, ValueError):
            continue
        if episode <= 0:
            continue
        if was_failed:
            try:
                work = download_history.resolve_work(item, work_index)
                if not work:
                    continue
                if vm is None:
                    import video_manager
                    vm = video_manager.VideoManager(cfg)
                if not vm.has_video(work, season, episode):
                    continue
            except Exception:
                # A storage outage is not evidence that a failed episode exists.
                continue
        item["status"] = "done"
        item["task_state"] = "done"
        if was_failed:
            item["preexisting"] = True
        item["retries"] = 0
        item["at"] = now
        item["updated"] = now
        item["state_updated"] = now
        for key in ("error", "status_text", "progress_text", "primary_error",
                    "fallback_error", "cooldown_until"):
            item.pop(key, None)
        healed += 1
    if healed:
        C.patch({"history": hist})
    return healed


def _download_work_index_key(cfg, meta_dir):
    try:
        cat_path = library._catalog_file()
        cat_stat = os.stat(cat_path)
        catalog_key = (cat_path, cat_stat.st_mtime_ns, cat_stat.st_size)
    except OSError:
        catalog_key = ("", 0, 0)
    ignored = tuple(sorted(str(x) for x in (cfg.get("ignored_builtin") or [])))
    cache = getattr(library, "_CACHE", {}) or {}
    scan = getattr(library, "_SCAN", {}) or {}
    return (
        meta_dir,
        getattr(library, "_GENERATION", 0),
        ignored,
        catalog_key,
        cache.get("dir"),
        cache.get("ts") or 0,
        bool(cache.get("stale")),
        bool(scan.get("on")),
    )


def _remember_download_work_index(cfg, works):
    """以已加载的作品列表预热索引，避免下载页首次进入时再扫一遍作品库。"""
    import download_history
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    key = _download_work_index_key(cfg, meta_dir)
    with _DOWNLOAD_WORK_INDEX_LOCK:
        cached = _DOWNLOAD_WORK_INDEX
        if cached.get("key") == key and cached.get("data") is not None:
            return cached["data"]
        index = download_history.WorkIndex(works or [])
        cached.update({"key": key, "data": index})
        return index


def _download_work_index(cfg):
    """当前作品索引：用于把旧 work_id 解析到拆分后的单季作品并补齐系列字段。"""
    import download_history
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    if not _LAYOUT_READY.is_set():
        return download_history.WorkIndex([])
    key = _download_work_index_key(cfg, meta_dir)
    cached = _DOWNLOAD_WORK_INDEX
    if cached.get("key") == key and cached.get("data") is not None:
        return cached["data"]
    with _DOWNLOAD_WORK_INDEX_LOCK:
        if cached.get("key") == key and cached.get("data") is not None:
            return cached["data"]
        try:
            works, _scanning = library.merged(meta_dir)
        except Exception:
            try:
                works = library.scan(meta_dir) or []
            except Exception:
                works = []
        index = download_history.WorkIndex(works or [])
        # merged() 可能刚刚启动后台扫描，按扫描后的状态缓存，避免下一次请求立即失效。
        key_after = _download_work_index_key(cfg, meta_dir)
        cached.update({"key": key_after, "data": index})
        return index


def _library_api_cache_key(cfg, works, scanning, meta_dir):
    try:
        ignored = tuple(sorted(str(x) for x in (cfg.get("ignored_builtin") or [])))
    except Exception:
        ignored = ()
    f = cfg.get("filter") or {}
    fkey = (str(f.get("min_rating") or ""), bool(f.get("filter_kids", True)),
            bool(f.get("filter_r18", True)))
    return (id(works), str(meta_dir), bool(scanning), fkey, ignored,
            getattr(library, "_GENERATION", 0),
            library._CACHE.get("ts") or 0,
            library._CACHE.get("sig"),
            bool(library._CACHE.get("stale")),
            id(library._CACHE.get("data")))


def _library_payload_bytes(cfg, force=False):
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    works, scanning = library.merged(meta_dir, force=force)
    cache_key = _library_api_cache_key(cfg, works, scanning, meta_dir)
    cached = _LIBRARY_API_CACHE
    if cached.get("key") == cache_key and cached.get("body") is not None:
        return cached["body"]
    _remember_download_work_index(cfg, works)
    # /api/library is the authoritative catalog/index used to open works and
    # their seasons. Display preferences must not make catalog paths disappear.
    light = [_library_light_work(w) for w in works]
    light_by_id = {str(w.get("id") or ""): row for w, row in zip(works, light)}
    visible = [light_by_id[str(w.get("id") or "")]
               for w in _apply_work_filter(works, cfg)
               if str(w.get("id") or "") in light_by_id]
    cache_ts = library._CACHE.get("ts") or 0
    fallback_v = ("cache-%x" % int(cache_ts)) if cache_ts else ""
    for _w in light + visible:
        if fallback_v and _w.get("has_poster") and _w.get("poster") and not _w.get("poster_v"):
            _w["poster_v"] = fallback_v
        _apply_poster_cache(_w, meta_dir)
    payload = {"ok": True, "works": light, "display_works": visible,
               "scanning": scanning,
               "meta_dir": cfg.get("meta_dir")}
    body = json.dumps(payload, ensure_ascii=False).encode()
    cached.update(key=cache_key, body=body)
    return body


def _library_payload_cached(cfg, force=False):
    with _LIBRARY_API_CACHE_LOCK:
        return _library_payload_bytes(cfg, force=force)


def _library_card_work(w, meta_dir=None):
    """首屏卡片/轮播所需字段；裁剪 plot、season overview 等首屏不用的长文本。"""
    sf = library.series_fields(w)
    raw_sm = w.get("season_meta")
    if not isinstance(raw_sm, list) or not raw_sm:
        raw_sm = library.season_meta(w)
    season_meta = []
    for s in raw_sm or []:
        if not isinstance(s, dict):
            continue
        season_meta.append({
            "season": s.get("season"),
            "title": s.get("title") or "",
            "rating": s.get("rating") or "",
            "episodes": s.get("episodes") or 0,
            "series_id": s.get("series_id") or sf["series_id"],
            "season_number": s.get("season_number") or sf["season_number"],
            "season_label": s.get("season_label") or "",
        })
    out = {
        "id": w.get("id"), "title": w.get("title"), "year": w.get("year"),
        "rating": w.get("rating", ""), "library": w.get("library", ""),
        "updated": w.get("updated", 0), "episodes": w.get("episodes", 0),
        "series_id": sf["series_id"], "season_number": sf["season_number"],
        "season_label": sf["season_label"], "series_title": w.get("series_title", ""),
        "path": w.get("path", ""), "quarters": library.work_quarters(w),
        "weekdays": w.get("weekdays") or library.work_weekdays(w),
        "season_by_quarter": w.get("season_by_quarter") or library.work_quarter_seasons(w),
        "season_meta": season_meta,
        "has_poster": w.get("has_poster", False),
        "has_fanart": w.get("has_fanart", False),
        "poster": w.get("poster_name") or w.get("poster") or "",
        "poster_cache": w.get("poster_cache", False),
        "poster_v": w.get("poster_v", ""),
        "fanart": w.get("fanart", ""), "fanart_v": w.get("fanart_v", ""),
        "local": w.get("local", True),
    }
    return _apply_poster_cache(out, meta_dir)


def _library_home_base(cfg, works, scanning, meta_dir):
    """按当前过滤规则建立季度分组与计数；只缓存引用/计数，不复制全量作品。"""
    key = _library_api_cache_key(cfg, works, scanning, meta_dir)
    while True:
        with _LIBRARY_HOME_LOCK:
            cached = _LIBRARY_HOME_CACHE
            if cached.get("key") == key and cached.get("visible") is not None:
                return cached
            ev = _LIBRARY_HOME_INFLIGHT.get(key)
            if ev is None:
                ev = threading.Event()
                _LIBRARY_HOME_INFLIGHT[key] = ev
                owner = True
                break
        ev.wait()
    try:
        _remember_download_work_index(cfg, works)
        visible = _apply_work_filter(works, cfg)
        by_quarter = {}
        counts = {}
        for w in visible:
            for q in library.work_quarters(w):
                counts[q] = counts.get(q, 0) + 1
                by_quarter.setdefault(q, []).append(w)
        quarters = [{"name": q, "count": counts[q]}
                    for q in sorted(counts.keys(), key=library._quarter_sort_key, reverse=True)]
        data = {"key": key, "visible": visible, "by_quarter": by_quarter,
                "counts": counts, "quarters": quarters}
        with _LIBRARY_HOME_LOCK:
            _LIBRARY_HOME_CACHE.update(data)
        return data
    finally:
        if owner:
            with _LIBRARY_HOME_LOCK:
                _LIBRARY_HOME_INFLIGHT.pop(key, None)
            ev.set()


def _library_num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _library_sort_works(works, sort):
    if sort == "rating":
        return sorted(works, key=lambda w: (-_library_num(w.get("rating")), -_library_num(w.get("updated")), str(w.get("id") or "")))
    if sort == "rating_asc":
        return sorted(works, key=lambda w: (_library_num(w.get("rating")), -_library_num(w.get("updated")), str(w.get("id") or "")))
    if sort == "title":
        return sorted(works, key=lambda w: (str(w.get("title") or ""), str(w.get("id") or "")))
    if sort == "title_desc":
        return sorted(works, key=lambda w: (str(w.get("title") or ""), str(w.get("id") or "")), reverse=True)
    if sort == "episodes":
        return sorted(works, key=lambda w: (-int(_library_num(w.get("episodes"))), -_library_num(w.get("updated")), str(w.get("id") or "")))
    return sorted(works, key=lambda w: (-_library_num(w.get("updated")), str(w.get("id") or "")))


def _library_home_payload(cfg, quarter="", offset=0, limit=24, sort="updated", force=False):
    """首页首屏：只返回当前季度分页 + 裁剪字段 + 各季度数量，不返回全库。"""
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    works, scanning = library.merged(meta_dir, force=force)
    base = _library_home_base(cfg, works, scanning, meta_dir)
    q = str(quarter or "").strip()
    if not q:
        q = library.quarter_of_date(time.strftime("%F", time.localtime()))
        if q not in base["counts"] and base["quarters"]:
            q = base["quarters"][0]["name"]
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(200, int(limit or 24)))
    except (TypeError, ValueError):
        limit = 24
    quarter_works = base["by_quarter"].get(q)
    if quarter_works is None and q not in base["counts"]:
        # 与旧首页保持一致：空季度回退到全部可见作品，而不是误报「还没有番剧」。
        quarter_works = base["visible"]
    selected = _library_sort_works(quarter_works or [], str(sort or "updated"))
    page = selected[offset:offset + limit]
    items = [_library_card_work(w, meta_dir) for w in page]
    return {
        "ok": True, "partial": True, "works": items,
        "quarter": q, "quarters": base["quarters"], "quarter_counts": base["counts"],
        "total": len(selected), "offset": offset, "limit": limit,
        "has_more": offset + len(items) < len(selected),
        "scanning": scanning, "meta_dir": cfg.get("meta_dir"),
    }


def _library_index_row(w, fields, meta_dir=None):
    sf = library.series_fields(w)
    row = {
        "id": w.get("id"), "title": w.get("title"), "year": w.get("year"),
        "rating": w.get("rating", ""), "library": w.get("library", ""),
        "updated": w.get("updated", 0), "episodes": w.get("episodes", 0),
        "series_id": sf["series_id"], "season_number": sf["season_number"],
        "season_label": sf["season_label"], "series_title": w.get("series_title", ""),
        "path": w.get("path", ""), "quarters": library.work_quarters(w),
        "weekdays": w.get("weekdays") or library.work_weekdays(w),
        "season_meta": w.get("season_meta") or library.season_meta(w),
        "season_by_quarter": w.get("season_by_quarter") or library.work_quarter_seasons(w),
        "has_poster": w.get("has_poster", False),
        "has_fanart": w.get("has_fanart", False),
        "poster": w.get("poster_name") or w.get("poster") or "",
        "poster_cache": w.get("poster_cache", False),
        "poster_v": w.get("poster_v", ""),
        "local": w.get("local", True),
    }
    if fields == "search":
        row.update({
            "plot": (w.get("plot") or "")[:200],
            "genres": w.get("genres", []),
            "tmdb": w.get("tmdb", ""),
            "imdb": w.get("imdb", ""),
        })
    return _apply_poster_cache(row, meta_dir)


def _library_index_payload(cfg, fields="map", force=False):
    """搜索/详情季兄弟/下载历史按需使用的轻量索引（不用于首屏）。"""
    fields = "search" if str(fields or "") == "search" else "map"
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    works, scanning = library.merged(meta_dir, force=force)
    key = (_library_api_cache_key(cfg, works, scanning, meta_dir), fields)
    while True:
        with _LIBRARY_INDEX_LOCK:
            cached = _LIBRARY_INDEX_CACHE.get(key)
            if cached is not None:
                return cached
            ev = _LIBRARY_INDEX_INFLIGHT.get(key)
            if ev is None:
                ev = threading.Event()
                _LIBRARY_INDEX_INFLIGHT[key] = ev
                owner = True
                break
        ev.wait()
    try:
        visible = _apply_work_filter(works, cfg)
        payload = {"ok": True, "works": [_library_index_row(w, fields, meta_dir) for w in visible],
                   "scanning": scanning}
        with _LIBRARY_INDEX_LOCK:
            if len(_LIBRARY_INDEX_CACHE) > 8:
                _LIBRARY_INDEX_CACHE.clear()
            _LIBRARY_INDEX_CACHE[key] = payload
        return payload
    finally:
        if owner:
            with _LIBRARY_INDEX_LOCK:
                _LIBRARY_INDEX_INFLIGHT.pop(key, None)
            ev.set()


def _app_version():
    v = os.environ.get("ANIFIN_VERSION", "").strip()
    if v:
        return v
    for fp in ("/lzcapp/pkg/package.yml", "/app/package.yml"):
        try:
            with open(fp, encoding="utf-8") as fh:
                m = re.search(r"^version:\s*(\S+)", fh.read(), re.M)
            if m:
                return m.group(1)
        except OSError:
            pass
    return ""


def _version_changelog():
    """Read the checked-in Chinese release notes; each release tag adds one entry."""
    path = os.path.join(HERE, "changelog.json")
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        versions = payload.get("versions") if isinstance(payload, dict) else []
        versions = [x for x in versions if isinstance(x, dict) and x.get("version")]
    except (OSError, ValueError, TypeError):
        versions = []
    current = _app_version().lstrip("v")
    return {"current_changelog": next((x for x in versions if str(x["version"]).lstrip("v") == current), None),
            "changelog_history": versions}


def _nonnegative_file_count(value):
    """Coerce metadata file counts safely for older or malformed job records."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _catalog_change_summary(previous, current, files=0):
    """Summarize two catalog snapshots in Chinese for metadata sync history."""
    def index(rows):
        out = {}
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("path") or row.get("id") or row.get("title") or "").strip()
            if key:
                out[key] = row
        return out
    old, new = index(previous), index(current)
    added, removed, changed = [], [], []
    for key in new.keys() - old.keys():
        added.append(str(new[key].get("title") or key))
    for key in old.keys() - new.keys():
        removed.append(str(old[key].get("title") or key))
    for key in new.keys() & old.keys():
        a, b = old[key], new[key]
        if a == b:
            continue
        title = str(b.get("title") or key)
        details = []
        if a.get("title") != b.get("title"):
            details.append("改名")
        if a.get("seasons") != b.get("seasons"):
            details.append("季度/分集信息变化")
        if not details:
            details.append("作品信息修改")
        changed.append(title + "（" + "、".join(details) + "）")
    files = _nonnegative_file_count(files)
    parts = [f"新增 {len(added)} 部", f"修改 {len(changed)} 部", f"删除 {len(removed)} 部", f"更改 {files} 个文件"]
    for label, values in (("新增", added), ("修改", changed), ("删除", removed)):
        if values:
            parts.append(label + "：《" + "》《".join(values[:20]) + "》" + (f"等 {len(values)} 部" if len(values) > 20 else ""))
    return "；".join(parts) + "。"


def _meta_job_changelog(job):
    """Return truthful Chinese detail even for sync rows created before snapshots existed."""
    existing = str((job or {}).get("changelog") or "").strip()
    files = _nonnegative_file_count((job or {}).get("done"))
    if existing:
        if re.search(r"更改\s*-\d+\s*个文件", existing):
            return re.sub(r"更改\s*-\d+\s*个文件", f"更改 {files} 个文件", existing)
        if re.search(r"更改\s*\d+\s*个文件", existing):
            return existing
        return existing.rstrip("。；; ") + f"；更改 {files} 个文件。"
    title = str((job or {}).get("title") or "未知版本")
    return (f"已同步到元数据版本 {title}，历史记录登记更改 {files} 个文件。"
            "该记录创建于作品目录快照功能上线前，未保存旧 catalog，无法还原具体作品、季度或分集差异。")


def _meta_job_stored_total_works(job):
    job = job if isinstance(job, dict) else {}
    try:
        stored = int(job.get("total_works"))
        if stored >= 0:
            return stored
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _meta_job_total_works(job, fallback=0):
    """Return the metadata catalog total for a git-sync history row."""
    stored = _meta_job_stored_total_works(job)
    if stored is not None:
        return stored
    return _nonnegative_file_count(fallback)


def _about_payload():
    bd = library.builtin_dir()
    works = library.catalog()
    try:
        try:
            cpath = library._catalog_file()
            stamp = (os.path.getmtime(cpath), os.path.getmtime(os.path.join(bd, "cast")))
        except OSError:
            stamp = (0, 0)
    except OSError:
        stamp = (0, 0)
    code_repo = MM.configured_code_repo()
    meta_repo = MM.configured_meta_repo()
    code_url = MM.github_html_url(code_repo)
    meta_url = MM.github_html_url(meta_repo)
    key = (bd, stamp, code_repo, meta_repo)
    if _ABOUT_CACHE["key"] == key and _ABOUT_CACHE["data"]:
        return _ABOUT_CACHE["data"]
    libs = {}
    episodes, quarters = 0, set()
    cast_works, cast_records = 0, 0
    for w in works:
        lib = str(w.get("library") or "")
        libs[lib] = libs.get(lib, 0) + 1
        parts = str(w.get("path") or "").split("/")
        if len(parts) > 1 and parts[1]:
            quarters.add(parts[1])
        count = 0
        for s in w.get("seasons") or []:
            eps = s.get("episodes") if isinstance(s, dict) else None
            if eps is None and isinstance(s, dict):
                eps = s.get("eps")
            if isinstance(eps, list):
                count += len(eps)
        if not count:
            try:
                count = int(w.get("episodes") or 0)
            except (TypeError, ValueError):
                count = 0
        episodes += count
        rel = str(w.get("path") or "")
        fp = os.path.join(bd, rel, "cast.json") if rel else ""
        if fp and os.path.isfile(fp):
            try:
                with open(fp, encoding="utf-8") as fh:
                    actors = json.load(fh).get("actors") or []
                cast_works += 1
                cast_records += len(actors)
            except (OSError, ValueError):
                pass
    avatars = 0
    cast_dir = os.path.join(bd, "cast")
    if os.path.isdir(cast_dir):
        try:
            avatars = sum(1 for n in MS.visible_names(os.listdir(cast_dir))
                          if n.lower().endswith(".webp"))
        except OSError:
            avatars = 0
    data = {
        "version": _app_version(),
        **_version_changelog(),
        "project": {
            "name": "Anifin",
            "package": "cloud.lazycat.app.anifin",
            "description": "运行在懒猫微服上的媒体追番管理工具：内置季度番剧元数据与媒体库浏览，支持 115 离线下载、夸克挂载、本地下载与自动追番入库，并集成内置媒体服务与小龙猫联动。连接小龙猫并登录 GitHub 后，可让小龙猫代为提交问题反馈、数据纠错与代码 PR。",
            "license": "MIT",
            "repo": code_url,
            "meta_repo": meta_url,
            "releases": f"{code_url}/releases" if code_url else "",
            "issues": f"{code_url}/issues" if code_url else "",
        },
        "stats": {
            "works": len(works),
            "anime": libs.get("动漫", 0),
            "movies": libs.get("电影", 0),
            "tv": libs.get("电视剧", 0),
            "episodes": episodes,
            "quarters": len(quarters),
            "cast_works": cast_works,
            "cast_records": cast_records,
            "avatars": avatars,
        },
        "credits": [
            {"name": "Liquid Glass 控件库", "detail": "bilalgursen/liquid-glass · MIT"},
            {"name": "内置媒体服务", "detail": "媒体库浏览、播放与片头片尾识别"},
            {"name": "网盘与下载", "detail": "115 / 夸克挂载、懒猫下载器、p115client"},
            {"name": "元数据", "detail": "Bangumi、TMDB、AniList 等（详见 NOTICE）"},
        ],
    }
    _ABOUT_CACHE["key"], _ABOUT_CACHE["data"] = key, data
    return data


_KID_GENRE_KW = ("子供向", "少儿", "儿童", "儿童向", "低幼", "亲子", "幼儿", "启蒙", "益智", "宝宝", "kids", "preschool", "baby")
_KID_TITLE_KW = ("儿童", "少儿", "亲子", "幼儿", "启蒙", "益智", "宝宝", "kids", "preschool", "baby")
_KID_PLOT_RE = re.compile(
    r"儿童|少儿|亲子|启蒙|益智|低幼|幼儿(?!园)|kids|preschool|baby")


def _work_is_kids(w):
    """按结构化类型/标题优先判定儿童向；剧情仅匹配高置信词，避免“幼儿园/鸭宝宝”误伤。"""
    genres = " ".join(str(x) for x in (w.get("genres") or [])).lower()
    title = str(w.get("title") or "").lower()
    plot = str(w.get("plot") or "")[:300].lower()
    if any(k in genres for k in _KID_GENRE_KW):
        return True
    if any(k in title for k in _KID_TITLE_KW):
        return True
    return bool(_KID_PLOT_RE.search(plot))


def _apply_work_filter(works, cfg):
    """设置页过滤规则：评分下限 / 过滤儿童剧 / 过滤 R18。只影响展示（库/搜索），不删除数据。"""
    f = cfg.get("filter") or {}
    try:
        minr = float(f.get("min_rating") or 0)
    except Exception:
        minr = 0.0
    kids = bool(f.get("filter_kids", True))
    r18 = bool(f.get("filter_r18", True))
    if minr <= 0 and not kids and not r18:
        return works
    r18_kw = ("r18", "r-18", "18+", "里番", "成人", "工口", "エロ", "hentai", "nsfw", "漏点", "无修")
    def ok(w):
        try:
            if minr > 0 and w.get("rating") not in (None, "") and float(w.get("rating")) < minr:
                return False
        except Exception:
            pass
        if kids and _work_is_kids(w):
            return False
        txt = " ".join([str(w.get("title") or ""), str(w.get("plot") or "")[:300],
                        " ".join(str(x) for x in (w.get("genres") or []))]).lower()
        if r18 and any(k in txt for k in r18_kw):
            return False
        return True
    return [w for w in works if ok(w)]


def _file_version(path):
    try:
        st = os.stat(path)
        return "%x-%x" % (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""


_POSTER_BASENAMES = ("poster.webp", "poster.jpg", "poster.png", "folder.jpg", "folder.png")


def _poster_names(w=None):
    names = []
    for key in ("poster", "poster_name"):
        value = str((w or {}).get(key) or "").strip()
        if value and "/" not in value and "\\" not in value and value not in (".", "..") and value not in names:
            names.append(value)
    for name in _POSTER_BASENAMES:
        if name not in names:
            names.append(name)
    return names


def _find_metadata_poster(meta_dir, rel, work=None):
    """在 metadata view（及配置根/旧根）中查找封面，包括 FUSE 虚拟图片（.anifin-stat 映射）。"""
    rel = str(rel or "").strip("/")
    if not rel:
        return "", ""
    bases = []
    for base in (meta_dir, ML.META_ROOT, "/data/meta"):
        text = str(base or "").strip()
        if not text:
            continue
        path = os.path.abspath(text)
        if path not in bases:
            bases.append(path)
    names = _poster_names(work)
    for base in bases:
        directory = os.path.abspath(os.path.join(base, rel))
        if not directory.startswith(base + os.sep):
            continue
        for name in names:
            fp = os.path.join(directory, name)
            if os.path.isfile(fp):
                return fp, name
    return "", ""


def _builtin_poster_file(wid, prefix=""):
    """内置只读元数据里的海报文件：内置树 <dir>/<path>/poster.jpg，或 dev 目录 posters/<id>.jpg"""
    if not re.match(r"^[0-9a-fA-F]{6,24}$", str(wid or "")):
        return ""
    if prefix:
        for fn in ("poster.webp", "poster.jpg", "poster.png"):
            f = os.path.join(prefix, fn)
            if os.path.isfile(f):
                return f
    # dev / 旧路径 fallback
    b = os.path.join(os.path.dirname(os.path.abspath(library.__file__)), "data", "builtin_posters", str(wid) + ".jpg")
    if os.path.isfile(b):
        return b
    return ""


def _apply_poster_cache(w, meta_dir=None):
    """补全封面可用标记与版本：/data/posters 缓存、metadata view 作品目录（含 FUSE 虚拟图片），或内置目录 poster 文件"""
    if not isinstance(w, dict):
        return w
    wid = str(w.get("id") or "")
    if not re.match(r"^[0-9a-fA-F]{6,24}$", wid):
        return w
    found = ""
    found_name = ""
    if os.path.isdir("/data/posters"):
        for ext in (".jpg", ".png", ".webp"):
            cand = f"/data/posters/{wid}{ext}"
            if os.path.isfile(cand):
                w["has_poster"] = True
                w["poster_cache"] = True
                found = cand
                found_name = os.path.basename(cand)
                break
    if not found:
        # 扫描缓存已带受版本控制的海报信息，避免每部作品在 FUSE 上反复 stat。
        if w.get("has_poster") and w.get("poster") and w.get("poster_v"):
            return w
        # 目录条目可能缺少 has_poster/poster 字段（如年度增量 catalog），
        # 仍需在 metadata view 中探测标准 poster 文件；FUSE 图片可能只有 sidecar。
        bpath = str(w.get("path") or "")
        fp, name = _find_metadata_poster(meta_dir, bpath, w)
        if fp:
            found, found_name = fp, name
            w["has_poster"] = True
            w["poster_cache"] = False
    if not found:
        bpath = str(w.get("path") or "")
        if bpath:
            cand = _builtin_poster_file(wid, os.path.join(library.builtin_dir(), bpath))
            if cand:
                found = cand
                found_name = os.path.basename(cand)
                w["has_poster"] = True
                w["poster_cache"] = True
        if not found:
            cand = _builtin_poster_file(wid)
            if cand:
                found = cand
                found_name = os.path.basename(cand)
                w["has_poster"] = True
                w["poster_cache"] = True
    if found:
        if found_name:
            w["poster"] = found_name
            w["poster_name"] = found_name
        w["poster_v"] = _file_version(found)
    return w


def _library_light_work(w):
    """首页/推荐接口统一的作品轻量字段（不含任何凭据）。"""
    sf = library.series_fields(w)
    return {"id": w["id"], "title": w["title"], "year": w["year"],
            "rating": w.get("rating", ""), "plot": (w.get("plot") or "")[:200],
            "series_id": sf["series_id"], "season_number": sf["season_number"],
            "season_label": sf["season_label"], "series_title": w.get("series_title", ""),
            "episodes": w.get("episodes", 0), "library": w.get("library", ""),
            "updated": w.get("updated", 0), "quality": w.get("quality", []),
            "groups": w.get("groups", []), "has_poster": w.get("has_poster", False),
            "has_fanart": w.get("has_fanart", False), "tmdb": w.get("tmdb", ""),
            "fanart": w.get("fanart", ""), "fanart_v": w.get("fanart_v", ""),
            "last_ep": w.get("last_ep"),
            "poster": w.get("poster_name", ""), "poster_cache": w.get("poster_cache", False),
            "poster_v": w.get("poster_v", ""),
            "path": w.get("path", ""), "quarters": library.work_quarters(w),
            "weekdays": library.work_weekdays(w),
            "season_meta": w.get("season_meta") or library.season_meta(w),
            "season_by_quarter": w.get("season_by_quarter") or library.work_quarter_seasons(w),
            "local": w.get("local", True)}


def _recommendations_payload(cfg=None):
    """小龙猫推荐作品（首页轮播用）：附带完整作品轻量字段与推荐理由，不受季度限制。"""
    cfg = cfg if cfg is not None else C.load()
    meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    ignored = set(str(x) for x in (cfg.get("ignored_builtin") or []))
    items = []
    for rec in cfg.get("assistant_recommendations") or []:
        if not isinstance(rec, dict):
            continue
        wid = str(rec.get("work_id") or rec.get("id") or "").strip()
        if not wid:
            continue
        w = None
        try:
            w = library.get(meta, wid)
        except Exception:
            w = None
        if not w:
            w = library.catalog_entry(wid)
            if w:
                w = dict(w)
                w["local"] = False
        if not w:
            continue
        if str(w.get("id") or "") in ignored or not _apply_work_filter([w], cfg):
            continue
        try:
            work = _apply_poster_cache(_library_light_work(w), meta)
        except Exception:
            continue
        items.append({"id": str(rec.get("id") or ("rec_" + wid)),
                      "work_id": wid,
                      "title": str(rec.get("title") or work.get("title") or ""),
                      "reason": str(rec.get("reason") or ""),
                      "source": str(rec.get("source") or "小龙猫"),
                      "created_at": rec.get("created_at") or 0,
                      "updated_at": rec.get("updated_at") or 0,
                      "visible": True,
                      "work": work})
    return {"ok": True, "items": items, "count": len(items)}


def _remove_recommendation(rid="", wid=""):
    rid, wid = str(rid or "").strip(), str(wid or "").strip()
    if not rid and not wid:
        return {"ok": False, "error": "需要推荐 id 或 work_id"}
    box = {"kept": [], "removed": 0}

    def _apply(cur):
        recs = [x for x in (cur.get("assistant_recommendations") or []) if isinstance(x, dict)]
        kept, removed = [], 0
        for x in recs:
            match = (rid and (str(x.get("id") or "") == rid or str(x.get("work_id") or "") == rid)) or \
                    (wid and str(x.get("work_id") or "") == wid)
            if match:
                removed += 1
            else:
                kept.append(x)
        if removed:
            cur["assistant_recommendations"] = kept
        box["kept"], box["removed"] = kept, removed

    C.update(_apply)
    return {"ok": True, "removed": box["removed"], "count": len(box["kept"])}


_PLOT_ZH = {"mt": 0, "map": {}}


def mask(cfg):
    out = json.loads(json.dumps(cfg))
    out["mounts"] = M.visible(out)
    st = out.get("storage", {})
    for k in ("115",):
        if st.get(k, {}).get("cookies"):
            st[k]["cookies"] = "***已配置***"
            st[k]["has_cookies"] = True
    qk = st.get("quark", {})
    qk_raw = dict(qk)
    _qclient = quark_offline.client_for_record(qk_raw)
    for f in ("access_token", "refresh_token", "cookies"):
        if qk.get(f):
            qk[f] = "***已配置***"
    if qk.get("access_token") or qk.get("refresh_token"):
        qk["has_token"] = True
    if st.get("quark", {}).get("cookies") == "***已配置***":
        qk["has_cookies"] = True
    qk["login_mode"] = quark_offline.login_mode(qk_raw)
    qk["offline_supported"] = qk["login_mode"] == "web"
    if _qclient.get("app"):
        qk["client"] = _qclient
    src = out.get("sources", {})
    bb = src.get("bilibili", {})
    if bb.get("cookies"):
        bb["cookies"] = "***已配置***"
        bb["has_cookies"] = True
    j = out.get("jellyfin", {})
    if j.get("admin_password"):
        j["admin_password"] = "***已配置***"
        j["has_admin_password"] = True
    if j.get("api_key"):
        j["api_key"] = "***已配置***"
        j["has_key"] = True
    h = out.get("hermes", {})
    if h.get("api_key"):
        h["api_key"] = "***已配置***"
        h["has_key"] = True
    ms = out.get("meta_sync") or {}
    if ms.get("token"):
        ms["token"] = "***已配置***"
        ms["has_token"] = True
    out.pop("storage", None)
    out["storage"] = st
    try:
        out["user_meta_host_default"] = C.default_user_meta_host(cfg)
    except Exception:
        out["user_meta_host_default"] = ""
    return out


def _sync_metadata_libraries():
    """Synchronize user libraries and per-quarter anime libraries."""
    jf = C.load().get("jellyfin") or {}
    if not (jf.get("url") and jf.get("api_key")):
        return
    import jf_libraries
    return jf_libraries.sync(jf["url"], jf["api_key"],
                             C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT, log=log)


def _work_metadata_root(cfg, work):
    """Read the merged view so Git updates and user edits remain visible."""
    rel = work.get("path") or ""
    if not rel:
        return ""
    if work.get("local", True):
        root = library._work_root(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, work)
        if root:
            return root
    for base in (ML.META_ROOT, library.builtin_dir()):
        root = os.path.join(base, rel)
        if os.path.isdir(root):
            return root
    return ""


def _after_meta_git_update(res):
    """After the official Git delta layer is mounted, refresh app/JF views."""
    res = res or {}
    updated = bool(res.get("updated"))
    files = _nonnegative_file_count(res.get("files"))
    try:
        import metajobs
        if updated:
            snapshot_path = os.path.join(os.path.dirname(getattr(metajobs, "PATH", "/data/meta_jobs.json")), "meta_catalog_snapshot.json")
            current_catalog = library.catalog()
            previous_catalog = []
            try:
                with open(snapshot_path, encoding="utf-8") as fh:
                    previous_catalog = json.load(fh)
            except (OSError, ValueError, TypeError):
                pass
            summary = (_catalog_change_summary(previous_catalog, current_catalog, files) if previous_catalog else
                       f"元数据已同步到 {str(res.get('version') or '')[:12]}，涉及 {files} 个文件；本次尚无上次目录快照，后续同步将列出作品级新增、修改、删除及季/集变化。")
            try:
                tmp_path = snapshot_path + ".tmp"
                with open(tmp_path, "w", encoding="utf-8") as fh:
                    json.dump(current_catalog, fh, ensure_ascii=False)
                os.replace(tmp_path, snapshot_path)
            except OSError as exc:
                log(f"保存元数据目录快照失败：{str(exc)[:100]}")
            metajobs.record("meta_git", str(res.get("version") or ""),
                            done=files, total=files, ok=files,
                            total_works=len(current_catalog),
                            started=res.get("checked_at"), ended=int(time.time()),
                            source=res.get("source") or "", changelog=summary)
        cleaned = res.get("cleaned") or {}
        freed = int(cleaned.get("freed_bytes") or 0)
        removed = int(cleaned.get("versions_removed") or 0)
        if freed > 0 or removed > 0:
            mb = freed / 1048576.0
            metajobs.record("meta_git_cleanup",
                            f"清理 git 元数据历史（释放 {mb:.1f} MB）" if freed else "清理旧元数据版本",
                            done=0, total=0, ok=0,
                            started=res.get("checked_at"), ended=int(time.time()),
                            freed_bytes=freed, versions_removed=removed,
                            source=res.get("source") or "")
    except Exception as exc:                      # noqa: BLE001
        log(f"记录 git 元数据历史失败：{str(exc)[:100]}")
    if not updated:
        return
    try:
        library.invalidate()
    except Exception as exc:                      # noqa: BLE001
        log(f"元数据 git 更新后清缓存失败：{str(exc)[:100]}")
    try:
        events.publish(event_checker.META_UPDATED,
                       {"source": "meta_git", "version": res.get("version") or "",
                        "files": files})
    except Exception:                             # noqa: BLE001
        pass
    try:
        _sync_metadata_libraries()
    except Exception as exc:                      # noqa: BLE001
        log(f"元数据 git 更新后同步媒体库失败：{str(exc)[:120]}")
    try:
        jf = C.load().get("jellyfin") or {}
        if jf.get("url") and jf.get("api_key"):
            _refresh_jellyfin_after_meta_git_update(jf, res.get("version"))
    except Exception as exc:                      # noqa: BLE001
        log(f"元数据 git 更新后刷新 JF 失败：{str(exc)[:120]}")


def _refresh_jellyfin_after_meta_git_update(jf, version=""):
    import jf_refresh
    local = jf_refresh.flush_now("meta_git_update")
    if local.get("sent"):
        log(f"元数据 git 更新到 {version}，已定向刷新 {local['sent']} 个路径")
        return local
    # Meta Git deltas do not expose changed paths. Never fall back to a
    # periodic full scan here; writers with concrete paths use jf_refresh.
    result = {"ok": True, "skipped": True, "reason": "no_targeted_paths"}
    log(f"元数据 git 更新到 {version}，没有待刷新的定向路径，跳过全库刷新")
    return result


def _jf_after_download(jf):
    """下载（strm）完成后刷新 Jellyfin 媒体库，并延迟自动触发片头片尾扫描。

    写入 upper 的 strm/nfo 已由 jf_refresh 记录并 debounce；这里强制把待发送的
    局部路径刷新出去（只刷新变更目录，不做全库扫描），再延迟触发片头片尾扫描。
    """
    url = (jf or {}).get("url") or ""
    key = (jf or {}).get("api_key") or ""
    if not (url and key):
        return None
    import events

    def _run():
        try:
            import jf_refresh
            r = jf_refresh.flush_now("download")
            if r.get("sent"):
                log(f"下载后局部刷新媒体库 → {r}")
        except Exception as e:                      # noqa: BLE001
            log(f"下载后局部刷新媒体库失败: {str(e)[:120]}")

        def _seg():
            # 等 JF 把新的 strm 扫进库后再触发分段探测
            time.sleep(timing.seconds("segment_delay_seconds"))
            try:
                r = jelly.trigger_media_segments_scan(url, key, log=log)
                if not r.get("ok"):
                    log(f"下载后自动片头片尾扫描未触发: {r}")
            except Exception as e:                  # noqa: BLE001
                log(f"下载后自动片头片尾扫描异常: {str(e)[:140]}")
        threading.Thread(target=_seg, daemon=True).start()

    events.debounce("jf_after_download", 5.0, _run)
    return {"scheduled": True}


# 旧的 60 秒 engine_loop 轮询已拆分：
# - app/scheduler.py 负责到点触发计划任务（追番周期/每日、元数据同步、定时兜底）；
# - app/event_checker.py 订阅数据/操作事件并立即触发引擎检查或下载。
# 启动入口见 initialize_background()。


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- 工具 ----------
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        encoding = ""
        if len(body) >= 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
            body = gzip.compress(body, compresslevel=5)
            encoding = "gzip"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, fp, ctype, max_age=86400, immutable=False):
        """Serve a static/image file with ETag revalidation and browser caching."""
        try:
            st = os.stat(fp)
        except OSError:
            return self._send(404, {"ok": False, "error": "not found"})
        etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, max-age=%d%s" % (
                max_age, ", immutable" if immutable else ""))
            self.end_headers()
            return
        try:
            with open(fp, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._send(404, {"ok": False, "error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "public, max-age=%d%s" % (
            max_age, ", immutable" if immutable else ""))
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw or b"{}")
        except Exception:
            return {}

    # ---------- GET ----------
    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        path, q = p.path, urllib.parse.parse_qs(p.query)
        try:
            if path.startswith("/v/signed/"):
                import playback_urls
                return playback_urls.serve(self)
            if path.startswith("/v/local/"):
                return lazy_drive.stream(self, path.split("/")[3],
                                         trace=uuid.uuid4().hex[:12])
            if path.startswith("/v/placeholder/"):
                return placeholder.serve(self, path, q)
            if path.startswith("/v/test302/"):
                import test302
                return test302.serve(self, path, q)
            if path.startswith("/v/"):
                return proxy.handle_request(self, path[3:])
            if path.startswith("/jellyfin"):
                return jfproxy.proxy(self)
            if path == "/api/events":
                import time as _time
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.close_connection = True
                self.end_headers()
                _snap = _events_snapshot
                _sr_seq = source_refresh.latest_seq()
                _sr_last = source_refresh.latest_event()
                _dm_seq = danmu_history.latest_seq()
                try:
                    self.wfile.write(b": connected\n\n")
                    if _sr_last:
                        self.wfile.write(
                            ("event: source-refresh\ndata: " +
                             json.dumps(_sr_last, ensure_ascii=False, separators=(",", ":")) +
                             "\n\n").encode("utf-8"))
                    self.wfile.flush()
                    last = _snap()
                    ping = _time.time() + 15
                    while True:
                        _time.sleep(0.1)
                        wrote = False
                        for _ev in source_refresh.events_after(_sr_seq):
                            try:
                                _ev_seq = int(_ev.get("seq") or 0)
                            except (TypeError, ValueError):
                                _ev_seq = 0
                            if _ev_seq > _sr_seq:
                                _sr_seq = _ev_seq
                            self.wfile.write(
                                ("event: source-refresh\ndata: " +
                                 json.dumps(_ev, ensure_ascii=False, separators=(",", ":")) +
                                 "\n\n").encode("utf-8"))
                            wrote = True
                        for _dm in danmu_history.events_after(_dm_seq):
                            try:
                                _dm_seq = max(_dm_seq, int(_dm.get("seq") or 0))
                            except (TypeError, ValueError):
                                pass
                            self.wfile.write(
                                ("event: danmu-download\ndata: " +
                                 json.dumps(_dm, ensure_ascii=False, separators=(",", ":")) +
                                 "\n\n").encode("utf-8"))
                            wrote = True
                        if wrote:
                            self.wfile.flush()
                            ping = _time.time() + 15
                        cur = _snap()
                        if cur != last:
                            last = cur
                            self.wfile.write(b"event: change\ndata: {}\n\n")
                            self.wfile.flush()
                            ping = _time.time() + 15
                        elif _time.time() >= ping:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            ping = _time.time() + 15
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            if path in ("/", "/index.html"):
                fp = os.path.join(HERE, "static_web", "index.html")
                return self._send(200, open(fp, "rb").read(), "text/html; charset=utf-8")
            if path == "/legacy":
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            if path.startswith("/assets/"):
                rel = path[len("/assets/"):]
                root = os.path.realpath(os.path.join(HERE, "static_web", "assets"))
                fp = os.path.realpath(os.path.join(root, rel))
                if not fp.startswith(root + os.sep) or not os.path.isfile(fp):
                    return self.send_error(404)
                ext = fp.rsplit(".", 1)[-1].lower()
                ct = {"js": "application/javascript", "css": "text/css", "svg": "image/svg+xml",
                      "png": "image/png", "json": "application/json"}.get(ext, "application/octet-stream")
                return self._send_file(fp, ct, max_age=31536000, immutable=True)
            if path in ("/icon.png", "/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
                fp = os.path.join(HERE, "static", "icon.png")
                if os.path.exists(fp):
                    return self._send(200, open(fp, "rb").read(), "image/png")
            if path == "/jf.png":
                fp = os.path.join(HERE, "static", "jf.png")
                if os.path.exists(fp):
                    return self._send(200, open(fp, "rb").read(), "image/png")
            if path == "/brand.png":
                fp = os.path.join(HERE, "static", "brand.png")
                if os.path.exists(fp):
                    return self._send(200, open(fp, "rb").read(), "image/png")
            if path == "/glass_map.png":
                fp = os.path.join(HERE, "static", "glass_map.png")
                if os.path.exists(fp):
                    return self._send(200, open(fp, "rb").read(), "image/png")
            if path == "/api/poster":
                wid = (q.get("id") or [""])[0]
                if not re.match(r"^[0-9a-fA-F]{6,24}$", wid or ""):
                    return self._send(404, {"ok": False, "error": "bad id"})
                cfg = C.load()
                meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
                fp = ""
                for ext in (".webp", ".jpg", ".png"):
                    cand = f"/data/posters/{wid}{ext}"
                    if os.path.isfile(cand):
                        fp = cand; break
                if not fp:
                    ce = library.catalog_entry(wid) or {}
                    bpath = str(ce.get("path") or "")
                    if bpath:
                        fp, _name = _find_metadata_poster(meta_dir, bpath, ce)
                    if not fp and bpath:
                        for fn in _poster_names(ce):
                            cand = os.path.join(library.builtin_dir(), bpath, fn)
                            if os.path.isfile(cand):
                                fp = cand; break
                if not fp:
                    fp = _builtin_poster_file(wid)
                if fp and os.path.isfile(fp):
                    ct = {"webp": "image/webp", "png": "image/png"}.get(fp.rsplit(".", 1)[-1].lower(), "image/jpeg")
                    if (q.get("v") or [""])[0]:
                        return self._send_file(fp, ct, max_age=31536000, immutable=True)
                    return self._send_file(fp, ct, max_age=86400)
                return self._send(404, {"ok": False, "error": "not found"})
            if path == "/api/notifications":
                return self._send(200, {"ok": True, **notify.snapshot()})
            if path == "/api/recommendations":
                return self._send(200, _recommendations_payload())
            if path == "/api/meta/job":
                snap = dict(metajobs.snapshot())
                labels = dict(snap.get("labels") or {})
                labels["backfill_history"] = "补全历史季度元数据"
                hist = [dict(x) if isinstance(x, dict) else x for x in (snap.get("history") or [])]
                catalog_total = None
                for job in hist:
                    if isinstance(job, dict) and job.get("kind") == "meta_git":
                        job["changelog"] = _meta_job_changelog(job)
                        stored = _meta_job_stored_total_works(job)
                        if stored is None:
                            if catalog_total is None:
                                try:
                                    catalog_total = len(library.catalog())
                                except Exception:      # noqa: BLE001
                                    catalog_total = 0
                            stored = _meta_job_total_works(job, catalog_total)
                        job["total_works"] = stored
                try:
                    bh = backfill_history.status()
                    bcur = bh.get("current")
                    snap["backfill_current"] = bcur if isinstance(bcur, dict) else None
                    bh_jobs = [x for x in (bh.get("history") or []) if isinstance(x, dict)]
                    if isinstance(bcur, dict):
                        bid = str(bcur.get("id") or "")
                        bh_jobs = [x for x in bh_jobs if str(x.get("id") or "") != bid]
                        bh_jobs.insert(0, bcur)
                    superseded = {str(x.get("retry_of") or "") for x in bh_jobs
                                  if str(x.get("retry_of") or "")}
                    for bj in bh_jobs:
                        if str(bj.get("id") or "") in superseded:
                            continue
                        total = int(bj.get("total") or 0)
                        filled = int(bj.get("filled") or 0)
                        targets = []
                        for it in (bj.get("items") or []):
                            if not isinstance(it, dict):
                                continue
                            try:
                                sn = int(it.get("season") or 0)
                            except (TypeError, ValueError):
                                sn = 0
                            disp = str(it.get("display_title") or "").strip()
                            if not disp:
                                title_it = str(it.get("title") or it.get("work_id") or "").strip()
                                label_it = str(it.get("season_label") or "").strip()
                                disp = f"{title_it} {label_it}".strip() if label_it and label_it not in title_it else title_it
                            targets.append({
                                "work_id": str(it.get("work_id") or ""),
                                "title": str(it.get("title") or ""),
                                "display_title": disp,
                                "season": sn,
                                "season_label": str(it.get("season_label") or ""),
                                "status": str(it.get("status") or ""),
                            })
                        last = bj.get("last_item") if isinstance(bj.get("last_item"), dict) else None
                        focus = last or (targets[-1] if targets else None) or {}
                        disp = str(focus.get("display_title") or "").strip()
                        if not disp and focus.get("title"):
                            disp = str(focus.get("title") or "")
                            if focus.get("season_label") and focus["season_label"] not in disp:
                                disp += " " + str(focus["season_label"])
                        base_title = (f"补全 {filled}/{total} 季" if total else "无可补全历史季度")
                        hist.append({
                            "id": bj.get("id"), "kind": "backfill_history",
                            "title": (f"{base_title} · {disp}" if disp else base_title),
                            "work_id": str(focus.get("work_id") or ""),
                            "display_title": disp,
                            "season": int(focus.get("season") or 0),
                            "season_label": str(focus.get("season_label") or ""),
                            "targets": targets,
                            "running": bj.get("status") in ("queued", "running"),
                            "total": total, "done": filled + int(bj.get("skipped") or 0) + int(bj.get("unfillable") or 0) + int(bj.get("failed") or 0),
                            "ok": filled, "fail": int(bj.get("failed") or 0), "skip": int(bj.get("skipped") or 0),
                            "started": bj.get("started") or 0, "ended": bj.get("ended") or 0,
                            "error": bj.get("error") or "",
                        })
                except Exception as exc:
                    log(f"合并历史季度补全记录失败: {str(exc)[:120]}")
                hist.sort(key=lambda j: int((j or {}).get("ended") or (j or {}).get("started") or 0), reverse=True)
                snap["history"] = hist[:24]
                snap["labels"] = labels
                return self._send(200, {"ok": True, **snap})
            if path == "/api/meta/auto":
                return self._send(200, {"ok": True, **meta_auto.snapshot()})
            if path == "/api/meta/backfill_history/status":
                jid = (q.get("job_id") or q.get("id") or [""])[0]
                return self._send(200, backfill_history.status(jid or None))
            if path == "/api/meta/backfill_history/missing":
                return self._send(200, backfill_history.scan_missing(C.load(), log=log))
            if path == "/api/meta/sync":
                return self._send(200, meta_git.status(C.load()))
            if path == "/api/quarters":
                cfg = C.load()
                meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
                return self._send(200, {"ok": True, "quarters": seasons.list_quarters(meta),
                                        "min_year": seasons.MIN_YEAR,
                                        "max_year": time.localtime().tm_year + seasons.MAX_AHEAD})
            if path == "/skill":
                for fp in (os.path.join(HERE, "..", "skills", "anifin", "SKILL.md"),
                           "/app/skills/anifin/SKILL.md"):
                    if os.path.isfile(fp):
                        return self._send(200, open(fp, encoding="utf-8").read(),
                                          "text/markdown; charset=utf-8")
                return self._send(404, {"ok": False, "error": "skill not found"})
            if path == "/api/assistant/status":
                # 无需 key 的状态读取通道：只返回连接状态，不执行任何操作
                cfg = C.load()
                return self._send(200, {"ok": True, **AST.connection_status(cfg)})
            if path == "/api/assistant/connect":
                box = {}

                def _apply_connect(cur):
                    a = dict(cur.get("assistant") or {})
                    akey = str(a.get("key") or "")
                    if not akey:
                        akey = secrets.token_hex(8)
                        a["key"] = akey
                        cur["assistant"] = a
                    box["key"] = akey

                cfg = C.update(_apply_connect)
                akey = box["key"]
                pub = C.public_base(cfg)
                if not pub:
                    _host = str(self.headers.get("Host") or "").strip()
                    _proto = str(self.headers.get("X-Forwarded-Proto") or "https").split(",")[0].strip()
                    if _host:
                        pub = (_proto if _proto in ("http", "https") else "https") + "://" + _host
                pub = pub.rstrip("/")
                pkg = "cloud.lazycat.app.anifin"
                internal = f"http://app.{pkg}.lzcx/mcp?view=default&key={akey}"
                public_mcp = pub + f"/mcp?view=default&key={akey}"
                skill_url = pub + "/skill"
                text = ("连接 Anifin（我的动漫追番库）：MCP " + internal +
                        "（同设备；不通则用 " + public_mcp + "，务必保留 key 参数）。先读取技能 " + skill_url +
                        " 了解工具用法，然后调用 anifin_* 工具管理我的番剧库（状态/搜索/追番/设置/检查更新/助手任务）。"
                        "操作前先 anifin_status 看现状。连接 key：" + akey +
                        "（若用户在 Anifin 里断开连接，此 key 会失效，需让用户重新发送新的连接说明）。")
                return self._send(200, {"ok": True, "mcp_url": internal, "public_mcp": public_mcp,
                                        "skill_url": skill_url, "public_base": pub, "key": akey, "text": text})
            if path == "/api/assistant/disconnect":
                box = {}

                def _apply_disconnect(cur):
                    a = dict(cur.get("assistant") or {})
                    box["old_key"] = str(a.get("key") or "")
                    a["key"] = secrets.token_hex(8)
                    a["connection"] = {"connected": False, "disconnected": True, "last_seen": 0,
                                       "first_at": 0, "client": "", "calls": 0,
                                       "offline_reason": "", "pending_probe": None,
                                       "last_client_report": None,
                                       "disconnected_at": int(time.time())}
                    a["disconnect_notice"] = "用户已在 Anifin 中断开小龙猫连接，旧连接 key 已失效；请让用户重新发送新的 Anifin 连接说明。"
                    cur["assistant"] = a
                    box["a"] = a

                C.update(_apply_disconnect)
                old_key, a = box["old_key"], box["a"]
                log(f"已断开小龙猫连接（旧 key {old_key[:4]}… 已失效）")
                # 如果用户填了小龙猫消息接口，尝试告知一声
                ep = str(a.get("endpoint") or "").strip()
                if ep:
                    try:
                        AST.send_callback(ep, {
                            "text": "用户已在 Anifin 中断开小龙猫连接，旧连接 key 已失效。请等待用户重新发送新的 Anifin 连接说明。",
                            "event": "assistant_disconnected"},
                            timeout=timing.seconds("notify_seconds"))
                    except Exception:
                        pass
                return self._send(200, {"ok": True, "message": "已断开小龙猫连接；重新连接需把新的连接说明发给小龙猫"})
            if path == "/api/assistant/tasks":
                cfg = C.load()
                return self._send(200, {"ok": True, "tasks": cfg.get("assistant_tasks") or [],
                                        "results": cfg.get("assistant_results") or []})
            if path == "/api/builtin/stats":
                bd = library.builtin_dir()
                cats = {c: sum(len([f for f in fs if not MS.is_stat_name(f)])
                               for _, _, fs in os.walk(os.path.join(bd, c)))
                        for c in ("动漫", "电影", "电视剧")}
                cat = os.path.join(bd, "catalog.json.gz")
                return self._send(200, {"ok": True, "dir": bd, "in_image": True,
                                        "work_files": sum(cats.values()), "categories": cats,
                                        "catalog": os.path.exists(cat),
                                        "catalog_size": os.path.getsize(cat) if os.path.exists(cat) else 0,
                                        "builtin_total": len(library.catalog()),
                                        "ignored": C.load().get("ignored_builtin") or []})
            if path == "/api/meta/migrate/status":
                return self._send(200, {"ok": True, "job": MIGRATE_STATE})
            if path == "/api/about":
                return self._send(200, {"ok": True, **_about_payload()})
            if path == "/api/version":
                try:
                    # 以实际服务的 React 入口页为准（含带 hash 的资源名）
                    _fp = os.path.join(HERE, "static_web", "index.html")
                    _st = os.stat(_fp)
                    _v = f"{_st.st_size}-{int(_st.st_mtime)}"
                except Exception:
                    _v = ""
                return self._send(200, {"ok": True, "v": _v})
            if path == "/api/startup":
                return self._send(200, {"ok": True, **_STARTUP})
            if path == "/api/community/status":
                import community as G
                try:
                    return self._send(200, G.status(self.headers.get("X-HC-User-ID")))
                except ValueError as e:
                    return self._send(200, {"ok": False, "error": str(e)})
            if path == "/api/state":
                cfg = C.load()
                try:
                    _s115 = dict((cfg.get("storage") or {}).get("115") or {})
                    if _s115.get("cookies") and not _s115.get("client"):
                        _s115["client"] = v115.client_from_cookies(_s115["cookies"])
                        _st = dict(cfg.get("storage") or {})
                        _st["115"] = _s115
                        cfg = dict(cfg, storage=_st)
                except Exception:
                    pass
                dom = os.environ.get("LAZYCAT_APP_DOMAIN", "")
                jfweb = ("https://" + dom + "/jellyfin/") if dom and os.environ.get("CHASEANIME_JELLYFIN_HINT") else ""
                return self._send(200, {"ok": True, "config": mask(cfg),
                                        "logs": LOGS[-40:], "cwd": os.getcwd(), "jellyfin_web": jfweb,
                                        "jellyfin_admin": (cfg.get("jellyfin") or {}).get("admin_user") or "",
                                        # 管理员密码不通过公开状态接口回显，统一脱敏
                                        "jellyfin_admin_pass": "***已配置***" if ((cfg.get("jellyfin") or {}).get("admin_password") or "") else ""})
            if path == "/api/library":
                if not _LAYOUT_READY.is_set():
                    return self._send(200, {"ok": True, "works": [], "scanning": True})
                cfg = C.load()
                force = (q.get("force") or [""])[0] == "1"
                view = (q.get("view") or [""])[0]
                if view == "home":
                    return self._send(200, _library_home_payload(
                        cfg, quarter=(q.get("quarter") or [""])[0],
                        offset=(q.get("offset") or ["0"])[0],
                        limit=(q.get("limit") or ["24"])[0],
                        sort=(q.get("sort") or ["updated"])[0], force=force))
                if view == "index":
                    return self._send(200, _library_index_payload(
                        cfg, fields=(q.get("fields") or ["map"])[0], force=force))
                return self._send(200, _library_payload_cached(cfg, force=force))
            if path == "/api/work/cast":
                wid = (q.get("id") or [""])[0]
                cfg = C.load()
                w = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid) or library.catalog_entry(wid)
                if not w or w.get("library") != "动漫":
                    return self._send(200, {"ok": True, "actors": []})
                if w.get("actors") and all(a.get("image") for a in w["actors"] if isinstance(a, dict)):
                    return self._send(200, {"ok": True, "actors": w["actors"]})
                try:
                    _root = library._work_root(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, w)
                    _local = library.read_cast(_root)
                    if _local:
                        return self._send(200, {"ok": True, "actors": _local[:20], "source": "local"})
                except Exception:
                    pass
                try:
                    import bgm
                    actors = bgm.cast_for_work(w.get("title") or "", str(w.get("year") or ""),
                                               w.get("original_title") or "")
                    if not actors:
                        actors = w.get("actors") or []
                    return self._send(200, {"ok": True, "actors": actors, "source": "Bangumi"})
                except Exception:
                    return self._send(200, {"ok": False, "error": "演员信息查询失败"})
            if path == "/api/work/danmaku":
                import danmaku
                wid = (q.get("id") or [""])[0]
                try:
                    season = int((q.get("season") or [""])[0])
                    episode = int((q.get("episode") or [""])[0])
                    if season < 1 or episode < 1:
                        raise ValueError()
                except ValueError:
                    return self._send(400, {"ok": False, "error": "季集编号无效"})
                cfg = C.load()
                w = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                if not w:
                    w = library.catalog_entry(wid)
                    if w:
                        w = dict(w, local=False)
                if not w:
                    return self._send(404, {"ok": False, "error": "找不到作品"})
                root = _work_metadata_root(cfg, w)
                data = danmaku.read(root, wid, season, episode)
                return self._send(200 if data else 404, {"ok": bool(data), "danmaku": data})
            if path == "/api/work/sources":
                wid = (q.get("id") or [""])[0]
                cfg = C.load()
                meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
                w = library.get(meta_dir, wid) or library.catalog_entry(wid)
                if not w:
                    return self._send(200, {"ok": False, "error": "找不到作品"})
                import download_sources as _DS
                sources = _DS.sources_for_work(str(wid), meta_dir=meta_dir,
                                               rel_path=w.get("path"), work=w)
                raw_season = (q.get("season") or [""])[0]
                if raw_season:
                    try:
                        want = library.resolve_season_number(w, int(raw_season))
                    except (TypeError, ValueError):
                        want = None
                    if want is not None:
                        sources = [s for s in (sources or [])
                                   if s.get("season") in (None, "") or
                                   int(s.get("season") or 1) == int(want)]
                return self._send(200, {"ok": True, "work_id": str(wid),
                                        "sources": sources or [],
                                        "count": len(sources or [])})
            if path == "/api/work/sources/task":
                tid = (q.get("task_id") or [""])[0]
                wid = (q.get("id") or [""])[0]
                task = source_refresh.get_task(tid) if tid else source_refresh.task_for_work(wid)
                if not task:
                    return self._send(200, {"ok": False, "error": "没有来源刷新任务"})
                return self._send(200, {"ok": True, "task": task})
            if path == "/api/work/verify_episode/status":
                wid = str((q.get("id") or [""])[0])
                try:
                    season = int((q.get("season") or [""])[0])
                    episode = int((q.get("ep") or [""])[0])
                except (TypeError, ValueError):
                    return self._send(400, {"ok": False, "error": "无效的季/集号"})
                cfg = C.load()
                work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                if not work:
                    work = library.catalog_entry(wid)
                if not work:
                    return self._send(404, {"ok": False, "error": "找不到这个作品"})
                import strm_verify
                return self._send(200, {"ok": True, "status": strm_verify.episode_status(
                    work, season, episode)})
            if path == "/api/work":
                wid = (q.get("id") or [""])[0]
                cfg = C.load()
                w = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                if not w:
                    w = library.catalog_entry(wid)
                    if w:
                        w = dict(w)
                        w["local"] = False
                if not w:
                    return self._send(200, {"ok": False, "error": "找不到这个作品"})
                import copy
                w = copy.deepcopy(w)
                if w.get("library") == "动漫":
                    try:
                        _meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
                        _roots = [library._work_root(_meta_dir, w),
                                  os.path.join(ML.BUILTIN_ROOT, str(w.get("path") or "")),
                                  os.path.join(library.BUILTIN_DIR, str(w.get("path") or ""))]
                        _best_cast = []
                        for _root in dict.fromkeys(_roots):
                            try:
                                _local = library.read_cast(_root)
                            except Exception:
                                _local = []
                            if _local and len(_local) >= len(_best_cast):
                                _best_cast = _local
                        if _best_cast:
                            w["actors"] = _best_cast[:20]
                    except Exception:
                        pass
                library.attach_series_fields(w)
                library.attach_season_meta(w)
                try:
                    import re as _re
                    _cat = library.catalog_entry(wid) or {}
                    _cmap = {}
                    for _si, _ss in enumerate(_cat.get("seasons") or []):
                        try:
                            _sn = int(_ss.get("season") if _ss.get("season") is not None else _si + 1)
                        except (TypeError, ValueError):
                            _sn = _si + 1
                        for _ce in (_ss.get("episodes") or _ss.get("eps") or []):
                            if not isinstance(_ce, dict):
                                continue
                            _cn = str(_ce.get("name") or _ce.get("title") or "").strip()
                            try:
                                _cp = int(_ce.get("ep") if _ce.get("ep") is not None else _ce.get("episode") or 0)
                            except (TypeError, ValueError):
                                _cp = 0
                            if _cn:
                                _cmap[(_sn, _cp)] = _cn
                    for _s in w.get("seasons") or []:
                        try:
                            _sn = int(_s.get("season") or 1)
                        except (TypeError, ValueError):
                            _sn = 1
                        for _e in (_s.get("episodes") or _s.get("eps") or []):
                            if not isinstance(_e, dict):
                                continue
                            _nm = str(_e.get("name") or "")
                            if _re.match(r"^.+?\s*[-–—]\s*S\d{1,2}E\d{1,3}$", _nm, _re.I):
                                try:
                                    _epno = int(_e.get("ep") or 0)
                                except (TypeError, ValueError):
                                    _epno = 0
                                _good = _cmap.get((_sn, _epno))
                                _e["name"] = _good if _good else _re.sub(r"\s*[-–—]\s*S\d{1,2}E\d{1,3}$", "", _nm, flags=_re.I).strip()
                except Exception:
                    pass
                w["source_prefs"] = ((cfg.get("source_prefs") or {}).get(str(wid)) or {})
                import platforms
                w["platforms"] = platforms.for_work(w.get("id"))
                try:
                    import download_sources as _DS
                    root = _work_metadata_root(cfg, w)
                    try:
                        _layer_roots = _DS.work_layer_dirs(
                            str(wid), meta_dir=cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT,
                            rel_path=w.get("path"))
                    except Exception:
                        _layer_roots = []
                    sources = _DS.episode_sources(root, work=w, extra_roots=_layer_roots)
                    import danmaku
                    danmaku_files = danmaku.files(root)
                    # Detail is a local read path only: real stream addresses are
                    # already present in the .strm files. Never probe cloud storage.
                    video_map = video_manager.VideoManager(cfg).existing_video_map(w)
                    _dl_src_map = {}
                    try:
                        for _h in reversed(cfg.get("history") or []):
                            if str(_h.get("work") or "") != str(wid) or str(_h.get("status") or "") != "done":
                                continue
                            try:
                                _hk = (int(_h.get("season") or 1), int(_h.get("ep") or 0))
                            except (TypeError, ValueError):
                                continue
                            if _h.get("ep") is None:
                                continue
                            _hname = str(_h.get("name") or _h.get("title") or "")
                            _hgrp = ""
                            try:
                                _hgrp = engine.group_of(_hname) or ""
                            except Exception:
                                pass
                            _hsite = str(_h.get("source") or "")
                            _lab = " · ".join(x for x in (_hsite, _hgrp) if x) or _hname[:80]
                            _lst = _dl_src_map.setdefault(_hk, [])
                            if not any(x.get("label") == _lab for x in _lst):
                                _lst.append({"label": _lab, "title": _hname, "group": _hgrp, "site": _hsite})
                    except Exception:
                        _dl_src_map = {}
                    for s in w.get("seasons") or []:
                        sn = s.get("season")
                        if "episodes" in s:
                            episodes = s["episodes"]
                        else:
                            episodes = s.get("eps") or []
                        for i, e in enumerate(episodes):
                            target = e if isinstance(e, dict) else (
                                dict({"ep": e[0], "name": e[1]}) if isinstance(e, list) and len(e) >= 2 else None)
                            if target is None:
                                continue
                            target.update(sources.get((sn, target.get("ep")), {}))
                            target["has_danmaku"] = (sn, target.get("ep")) in danmaku_files
                            try:
                                info = video_map.get((int(sn or 1), int(target.get("ep") or 0))) or {}
                            except (TypeError, ValueError):
                                info = {}
                            if info:
                                target["video_path"] = info.get("path") or ""
                                target["video_name"] = info.get("name") or ""
                                target["video_size"] = info.get("size") or 0
                            try:
                                _dkey = (int(sn or 1), int(target.get("ep") or 0))
                            except (TypeError, ValueError):
                                _dkey = None
                            _hists = (_dl_src_map.get(_dkey) or []) if _dkey else []
                            if info:
                                _vids = [dict(v) for v in (info.get("videos") or [])]
                                if not _vids:
                                    _vids = [{"name": info.get("name") or "", "size": info.get("size") or 0,
                                              "path": info.get("path") or ""}]
                                _used = set()

                                def _norm_src(x):
                                    return _re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(x or "").lower())
                                for _v in _vids:
                                    _tag = ""
                                    _m = _re.match(r"^S\d{1,2}E\d{1,4}(?:\s*[-–—]\s*(.+?))?(?:\.[^.]+)$",
                                                   str(_v.get("name") or ""), _re.I)
                                    if _m:
                                        _tag = str(_m.group(1) or "").strip()
                                    _best, _best_sc = None, 0
                                    if _tag and _hists:
                                        for _c in _hists:
                                            _tt = _norm_src(_c.get("title") or "")
                                            _sc = sum(1 for _tok in _re.split(r"\s+", _tag)
                                                      if _norm_src(_tok) and _norm_src(_tok) in _tt)
                                            if _sc > _best_sc:
                                                _best, _best_sc = _c, _sc
                                    if not _best and _hists:
                                        _best = next((_c for _c in _hists if _c.get("label") not in _used), None)
                                        if _best is None:
                                            _best = _hists[0]
                                    _v["source_label"] = (_best or {}).get("label") or ""
                                    if _best:
                                        _v["release_title"] = _best.get("title") or ""
                                        _site0 = _best.get("site") or _v["source_label"].split(" · ")[0]
                                        _page0 = _sidecar_page_url(target.get("sources"), _best.get("title") or "", _site0, _best.get("group") or "")
                                        if _page0:
                                            _v["source_page_url"] = _page0
                                        elif str(_site0 or "").strip().lower() != "bilibili":
                                            _v["source_page_url"] = _source_page_url(_site0, _best.get("title") or "")
                                    if _v["source_label"]:
                                        _used.add(_v["source_label"])
                                target["videos"] = _vids
                                target["download_source_label"] = _vids[0].get("source_label") or ""
                                if len(_vids) > 1:
                                    target["video_path"] = _vids[0].get("path") or target.get("video_path") or ""
                            episodes[i] = target
                    # 默认来源按整季字幕组覆盖率选：零散单集高清不能抢占整季完整字幕组
                    try:
                        for _s in (w.get("seasons") or []):
                            _sn = int(_s.get("season") or 1)
                            _eps = _s.get("episodes") or _s.get("eps") or []
                            _items = []
                            for _e in _eps:
                                if not isinstance(_e, dict):
                                    continue
                                for _src in (_e.get("sources") or []):
                                    if isinstance(_src, dict):
                                        _it = dict(_src)
                                        _it["ep"] = _e.get("ep")
                                        _it["season"] = _sn
                                        _items.append(_it)
                            if not _items:
                                continue
                            try:
                                _expected = engine._season_expected_eps(w, _sn)
                            except Exception:
                                _expected = {int(x.get("ep")) for x in _eps if isinstance(x, dict) and x.get("ep")}
                            _chosen, _info = engine.choose_series_source(_items, expected_eps=_expected)
                            if _chosen:
                                _s["default_source_group"] = _chosen
                                for _e in _eps:
                                    if not isinstance(_e, dict):
                                        continue
                                    _srcs = _e.get("sources") or []
                                    _idx = next((_i for _i, _x in enumerate(_srcs)
                                                 if isinstance(_x, dict) and engine._item_group(_x) == _chosen), None)
                                    if _idx is not None:
                                        _e["default_index"] = _idx
                        # 下载来源标签补齐：历史记录缺字幕组/平台时按默认来源补全
                        for _s in (w.get("seasons") or []):
                            _dg = str(_s.get("default_source_group") or "")
                            for _e in (_s.get("episodes") or _s.get("eps") or []):
                                if not isinstance(_e, dict):
                                    continue
                                _vids = _e.get("videos") or []
                                if not _vids:
                                    continue
                                _srcs = _e.get("sources") or []
                                _cand = None
                                for _x in _srcs:
                                    if not isinstance(_x, dict):
                                        continue
                                    try:
                                        _xg = engine._item_group(_x)
                                    except Exception:
                                        _xg = ""
                                    if _dg and _xg == _dg:
                                        _cand = _x
                                        break
                                if _cand is None:
                                    try:
                                        _di = int(_e.get("default_index") or 0)
                                    except (TypeError, ValueError):
                                        _di = 0
                                    if 0 <= _di < len(_srcs) and isinstance(_srcs[_di], dict):
                                        _cand = _srcs[_di]
                                _site = str((_cand or {}).get("source") or "")
                                _grp = _dg
                                if not _grp and _cand:
                                    try:
                                        _grp = engine._item_group(_cand)
                                    except Exception:
                                        _grp = str((_cand.get("quality") or {}).get("group") or _cand.get("group") or "")
                                _fallback = " · ".join(x for x in (_site, _grp) if x)
                                for _v in _vids:
                                    _lab = str(_v.get("source_label") or "").strip()
                                    if not (_lab and " · " in _lab):
                                        if _lab and not _lab.startswith("第") and ".mkv" not in _lab.lower() and _lab != _site:
                                            _newlab = " · ".join(x for x in (_site, _lab) if x)
                                        elif _lab == _site and _grp:
                                            _newlab = " · ".join(x for x in (_site, _grp) if x)
                                        else:
                                            _newlab = _fallback
                                        _v["source_label"] = _newlab or _lab
                                    if not _v.get("source_page_url"):
                                        _site0 = (_v["source_label"].split(" · ")[0] if _v["source_label"] else _site)
                                        _title0 = _v.get("release_title") or ""
                                        if not _title0 and isinstance(_cand, dict):
                                            _title0 = _cand.get("release_title") or _cand.get("title") or ""
                                        _page1 = _sidecar_page_url(_srcs, _title0, _site0, _grp)
                                        if _page1:
                                            _v["source_page_url"] = _page1
                                        elif str(_site0 or "").strip().lower() != "bilibili":
                                            _v["source_page_url"] = _source_page_url(_site0, _title0)
                                _e["download_source_label"] = str(_vids[0].get("source_label") or "")
                    except Exception:
                        pass
                except (OSError, ValueError, TypeError):
                    pass
                # 中文简介覆盖表（离线翻译结果 data/plot_zh.json.gz）
                try:
                    pz = os.path.join(HERE, "data", "plot_zh.json.gz")
                    if os.path.exists(pz):
                        mt = os.path.getmtime(pz)
                        global _PLOT_ZH
                        if _PLOT_ZH.get("mt") != mt:
                            import gzip as _gz
                            _PLOT_ZH = {"mt": mt, "map": json.loads(_gz.open(pz, "rb").read())}
                        zh = (_PLOT_ZH.get("map") or {}).get(str(w.get("id")))
                        if zh:
                            w["plot"] = zh
                except Exception:
                    pass
                try:
                    import translations as _TR
                    w = _TR.apply_work(w)
                except Exception:
                    pass
                w.setdefault("poster", w.get("poster_name") or "")
                _apply_poster_cache(w, cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)
                library.attach_episode_poster_fallback(
                    w, meta_dir=cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)
                try:
                    _root = _work_metadata_root(cfg, w)
                    if _root:
                        for _s in w.get("seasons") or []:
                            for _e in (_s.get("episodes") or _s.get("eps") or []):
                                if isinstance(_e, dict) and _e.get("thumb"):
                                    _tp = os.path.join(_root, str(_e.get("thumb")))
                                    if os.path.isfile(_tp):
                                        _e["thumb_v"] = _file_version(_tp)
                except Exception:
                    pass
                for _s in w.get("seasons") or []:
                    for _e in (_s.get("episodes") or _s.get("eps") or []):
                        if not isinstance(_e, dict):
                            continue
                        _e.pop("_thumb_poster_fallback", None)
                        if _e.get("thumb") and not _e.get("thumb_v"):
                            _e["thumb_v"] = str(w.get("poster_v") or "0")
                return self._send(200, {"ok": True, "work": w})
            if path == "/api/img":
                cfg = C.load()
                rel = (q.get("path") or [""])[0]
                if os.path.splitext(rel)[1].lower() not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                    return self._send(404, {"ok": False, "error": "not found"})
                roots = []
                for base in (cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT,
                             ML.META_ROOT, "/data/meta", library.builtin_dir()):
                    root = os.path.abspath(base)
                    if root not in roots:
                        roots.append(root)
                for root in roots:
                    fp = os.path.abspath(os.path.join(root, rel))
                    if not fp.startswith(root + os.sep):
                        continue
                    rp, rr = os.path.realpath(fp), os.path.realpath(root)
                    if not rp.startswith(rr + os.sep) or not os.path.isfile(rp):
                        continue
                    ctype = {"png": "image/png", "webp": "image/webp",
                             "gif": "image/gif"}.get(rp.rsplit(".", 1)[-1].lower(), "image/jpeg")
                    if (q.get("v") or [""])[0]:
                        return self._send_file(rp, ctype, max_age=31536000, immutable=True)
                    return self._send_file(rp, ctype, max_age=86400)
                return self._send(404, {"ok": False, "error": "not found"})
            if path == "/api/acceleration":
                import acceleration
                cfg = C.load()
                return self._send(200, {"ok": True, "settings": cfg.get("acceleration"),
                    "accounts": [{"id": k, "name": v[0]} for k, v in acceleration.accounts(cfg).items()]})
            if path == "/api/mounts":
                cfg = C.load()
                return self._send(200, {"ok": True,
                                        "mounts": M.visible(cfg),
                                        "types": M.TYPE_LABEL})
            if path == "/api/video-tree":
                try:
                    return self._send(200, {"ok":True, "items":video_store.tree(C.load(), self.headers, (q.get("path") or ["/"])[0])})
                except Exception as e:
                    return self._send(200, {"ok":False, "error":str(e)[:120]})
            if path == "/api/meta/storage/layers":
                return self._send(200, {"ok": True, "layers": [
                    {k: x.get(k) for k in ("id", "label", "path", "description")}
                    for x in meta_storage.layers(C.load())
                ]})
            if path == "/api/meta/storage":
                force = (q.get("force") or [""])[0] in ("1", "true", "yes")
                return self._send(200, meta_storage.analysis(C.load(), force=force))
            if path == "/api/image-cache/summary":
                force = (q.get("force") or [""])[0] in ("1", "true", "yes")
                return self._send(200, meta_storage.image_cache_summary(force=force))
            if path == "/api/image-cache/list":
                def _cache_int(name, default):
                    try:
                        return int((q.get(name) or [""])[0])
                    except (TypeError, ValueError):
                        return default
                offset = _cache_int("offset", 0)
                limit = _cache_int("limit", meta_storage.IMAGE_CACHE_PAGE_SIZE)
                force = (q.get("force") or [""])[0] in ("1", "true", "yes")
                return self._send(200, meta_storage.image_cache_list(
                    offset=offset, limit=limit, force=force))
            if path == "/api/mount/tree":
                cfg = C.load()
                mid = (q.get("id") or [""])[0]
                if mid.startswith("meta:"):
                    try:
                        items = meta_storage.list_children(mid[5:], (q.get("path") or [""])[0], cfg)
                        return self._send(200, {"ok": True, "items": items,
                                                "path": (q.get("path") or [""])[0] or "/"})
                    except Exception as e:
                        return self._send(200, {"ok": False, "error": str(e)[:160]})
                if mid == "lazycat":
                    try:
                        items = lazy_drive.children(self.headers.get("X-HC-User-ID"), (q.get("path") or ["/"])[0])
                        return self._send(200, {"ok": True, "items": items})
                    except (ValueError, OSError) as e:
                        return self._send(200, {"ok": False, "error": str(e) if isinstance(e, ValueError) else "网盘目录不可读"})
                m = M.find(cfg, mid)
                if not m:
                    return self._send(200, {"ok": False, "error": "挂载不存在"})
                try:
                    items = M.list_children(m, (q.get("path") or [""])[0] or None, include_files=True)
                    return self._send(200, {"ok": True, "items": items,
                                            "path": (q.get("path") or [""])[0] or m.get("root") or "/"})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/skip":
                cfg = C.load()
                wid = (q.get("id") or [""])[0]
                w = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                if not w:
                    return self._send(200, {"ok": False, "error": "作品不存在"})
                jf = cfg.get("jellyfin") or {}
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                try:
                    r = jelly.work_segments(jf["url"], jf["api_key"], w.get("title", ""),
                                            w.get("year", ""))
                    return self._send(200, r)
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/downloads":
                cfg = C.load()
                import download_history
                work_index = _download_work_index(cfg)
                if _cleanup_ghost_history(cfg, work_index):
                    cfg = C.load()
                if _heal_existing_video_failures(cfg, work_index):
                    cfg = C.load()
                # 下载记录按真实下载任务展示，不因作品被隐藏/去重而丢记录
                hist = list(cfg.get("history") or [])
                hist.reverse()
                # 拆分后的单季作品：旧 work_id 解析到对应季的新作品，并补齐
                # series_id / season_number / group_key 供前端按作品或系列归档。
                hist = download_history.annotate_history(hist, work_index)
                # B站直下后上传到 115 的记录，其 STRM provider 不能覆盖来源类型。
                for h in hist:
                    if not isinstance(h, dict) or h.get("status") != "done":
                        continue
                    dtype = download_history.existing_bili_download_type(
                        cfg.get("history") or [], h)
                    if dtype:
                        h["download_type"] = dtype
                tasks_raw = download_history.annotate_history(cfg.get("tasks") or [], work_index)
                hist, tasks_view = download_history.completed_view(
                    hist, tasks_raw, keep_active=engine.state_snapshot()["running"])
                # Playback source refreshes are requests before they become
                # downloadable tasks, so include their live/failed state here.
                refresh_rows = []
                try:
                    real_keys = {
                        (str(row.get("work") or ""), str(row.get("season") or 1), str(row.get("ep") or ""))
                        for row in list(tasks_view or []) + list(hist or [])
                        if isinstance(row, dict) and row.get("work") and row.get("ep")
                    }
                    for (wid, season, ep), state in video_manager.VideoManager(cfg).source_refresh_records():
                        if state.get("status") not in ("running", "failed"):
                            continue
                        if (str(wid), str(season), str(ep)) in real_keys:
                            continue
                        row = {"work": str(wid), "work_name": state.get("work_name") or str(wid),
                               "season": int(season), "ep": int(ep),
                               "at": state.get("updated") or int(time.time()),
                               "status": "searching" if state.get("status") == "running" else "failed",
                               "source_refresh": True}
                        if state.get("status") == "running":
                            row["state"] = "正在获取视频来源" + (
                                f"（{state.get('done', 0)}/{state.get('total')}）" if state.get("total") else "")
                        else:
                            row["error"] = state.get("error") or "来源刷新失败"
                        refresh_rows.append(row)
                except Exception:
                    refresh_rows = []
                hist = sorted(refresh_rows + list(hist or []),
                              key=lambda row: float(row.get("at") or row.get("added") or 0), reverse=True)[:200]
                # 下载记录里的 name 只来自下载时的原始文件名，不再从最终 .strm
                # 路径反查或改写；用户事后移动/改名不影响历史记录。
                # 老记录补下载类型：从真实 .strm 指向的 /v/<provider>/ 推断
                for h in hist[:200]:
                    if not isinstance(h, dict) or h.get("status") != "done" or h.get("download_type"):
                        continue
                    sp = str(h.get("strm") or "")
                    try:
                        if sp and os.path.isfile(sp):
                            with open(sp, encoding="utf-8") as f:
                                url = f.read(2048).strip()
                            for provider in ("quark", "115", "local"):
                                if "/v/" + provider + "/" in url:
                                    h["download_type"] = provider
                                    break
                    except (OSError, UnicodeError):
                        pass
                engine_state = engine.state_snapshot()
                return self._send(200, {"ok": True, "tasks": tasks_view,
                                        "history": hist[:200],
                                        "danmu_history": danmu_history.records(),
                                        "engine": {"running": engine_state["running"],
                                                   "last_run": engine_state["last_run"],
                                                   "last_result": engine_state["last_result"]}})
            if path == "/api/engine/status":
                cfg = C.load()
                engine_state = engine.state_snapshot(log_limit=30)
                return self._send(200, {"ok": True, "running": engine_state["running"],
                                        "last_run": engine_state["last_run"],
                                        "last_result": engine_state["last_result"],
                                        "log": engine_state["log"],
                                        "tasks": cfg.get("tasks") or [],
                                        "interval_minutes": (cfg.get("engine") or {}).get("interval_minutes", 120),
                                        "enabled": (cfg.get("engine") or {}).get("enabled", True)})
            if path == "/api/follow":
                cfg = C.load()
                return self._send(200, {"ok": True, "follow": cfg.get("follow") or []})
            if path == "/api/follow/timeline":
                cfg = C.load()
                return self._send(200, _follow_timeline_payload(cfg))
            if path == "/api/channels":
                cfg = C.load()
                _local_channels = (q.get("local") or [""])[0] in ("1", "true", "yes")
                bb = (cfg.get("sources") or {}).get("bilibili") or {}
                chans = []
                chans.append({"id": "bilibili", "name": "哔哩哔哩（大会员）",
                              "available": True,
                              "note": ("已登录哔哩哔哩；追番会结合已启用来源查找资源" if bb.get("cookies")
                                       else "哔哩哔哩可匿名搜索；未登录时画质较低，登录后可下 1080p+/4K"),
                              "recommended": False})
                src = cfg.get("sources") or {}
                for site in source_sites.BUILTIN_SOURCES:
                    sid = site["id"]
                    sc = src.get(sid) or {}
                    if sc.get("enabled", True) is False:
                        continue
                    base = str(sc.get("base_url") or site["url"]).strip().rstrip("/")
                    dom = base.replace("https://", "").replace("http://", "").strip("/")
                    chans.append({"id": sid, "name": f"{site['name']}（{dom}）",
                                  "available": True,
                                  "note": site.get("hint") or "可配置镜像",
                                  "domestic": bool(site.get("domestic")),
                                  "recommended": False})
                for cs in (src.get("custom") or []):
                    if not isinstance(cs, dict) or cs.get("enabled") is False:
                        continue
                    cid = str(cs.get("id") or "").strip()
                    if not cid or not str(cs.get("url") or "").strip():
                        continue
                    chans.append({"id": "src:" + cid, "name": "自定义来源 · " + str(cs.get("name") or cid),
                                  "available": True, "note": str(cs.get("url") or "")[:120],
                                  "recommended": False})
                # 按用户选的作品，统一查询所有已启用来源并用选源分排序，
                # 默认推荐 / 选中最高分渠道，避免让用户面对一个无信息的清单盲选。
                wid = (q.get("id") or [""])[0]
                work = library.catalog_entry(wid) if wid else None
                if not work and wid:
                    work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                if work:
                    title = str(work.get("title") or work.get("name") or "")
                    import engine as _E
                    import download_sources as _DS
                    from concurrent.futures import ThreadPoolExecutor
                    try:
                        _meta_sources = _DS.sources_for_work(wid, meta_dir=(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT),
                                                             rel_path=work.get("path"), work=work)
                    except Exception:
                        _meta_sources = []
                    _filter_season = None
                    _raw_season = (q.get("season") or [""])[0]
                    if _raw_season:
                        try:
                            _filter_season = library.resolve_season_number(work, int(_raw_season))
                        except (TypeError, ValueError):
                            _filter_season = None
                    if _filter_season is not None:
                        def _ms_same_season(ms):
                            sv = ms.get("season")
                            if sv in (None, ""):
                                return True
                            try:
                                return int(sv) == int(_filter_season)
                            except (TypeError, ValueError):
                                return True
                        _meta_sources = [ms for ms in (_meta_sources or [])
                                         if not isinstance(ms, dict) or _ms_same_season(ms)]
                    _meta_by_source = {}
                    for _ms in _meta_sources or []:
                        if isinstance(_ms, dict) and _ms.get("source"):
                            _meta_by_source.setdefault(str(_ms.get("source")), []).append(_ms)
                    _chan_cache_key = (wid
                                       + (("@s%d" % int(_filter_season)) if _filter_season is not None else "")
                                       + ("@bili1" if bb.get("cookies") else "@bili0")
                                       + ("@local1" if _local_channels else ""))
                    cached = None if _local_channels else _CHANNEL_CACHE.get(_chan_cache_key)
                    if cached and time.time() - cached[0] < 300:
                        ranked = [dict(x) for x in cached[1]]
                    else:
                        def _score_channel(c):
                            cid = c["id"]
                            c["score"] = None
                            c["best_title"] = ""
                            if cid == "bilibili":
                                _saved_bili = [x for x in (_meta_by_source.get("bilibili") or [])
                                               if isinstance(x, dict)]
                                _saved_eps = set()
                                for _sb in _saved_bili:
                                    if _sb.get("episode") not in (None, ""):
                                        try:
                                            _saved_eps.add((_sb.get("season") or _filter_season or 1,
                                                            int(_sb.get("episode"))))
                                        except (TypeError, ValueError):
                                            pass
                                _meta_ep_count = len(_saved_eps) or len(_saved_bili)
                                if _local_channels:
                                    if _meta_ep_count:
                                        c["score"] = max(int(x.get("score") or 0) for x in _saved_bili)
                                        c["from_metadata"] = True
                                        c["note"] = "本地已有 %d 条 B站来源" % _meta_ep_count
                                    else:
                                        c["score"] = -1
                                        c["note"] = "本地暂无来源，后台刷新中…"
                                    return
                                try:
                                    eps, _sn = vbili.find_work_episodes(
                                        bb.get("cookies") or "", work, log=lambda *a: None)
                                    _brole, _btarget, _bkind = _E._bili_storage_target(cfg)
                                    if eps:
                                        epno = max(int(k) for k in eps.keys())
                                        c["score"] = 500 if _bkind == "local" else -1
                                        c["live_group_count"] = len(eps)
                                        c["best_title"] = "%s 第%d集" % (title, epno)
                                        if bb.get("cookies"):
                                            c["note"] = "B站官方源 · 找到 %d 集%s" % (
                                                len(eps), "（本地下载优先）" if _bkind == "local" else "（网盘离线时仅作备选）")
                                        else:
                                            c["note"] = "B站官方源 · 找到 %d 集（未登录画质较低，登录可下 1080p+/4K）" % len(eps)
                                    elif _meta_ep_count:
                                        c["score"] = max(int(x.get("score") or 0) for x in _saved_bili)
                                        c["from_metadata"] = True
                                        c["note"] = "B站官方番剧未匹配，元数据已有 %d 集 UP/4K 来源可选" % _meta_ep_count
                                    else:
                                        c["score"] = -1
                                        c["note"] = "B站未找到可用剧集"
                                except Exception as exc:      # noqa: BLE001
                                    if _meta_ep_count:
                                        c["score"] = max(int(x.get("score") or 0) for x in _saved_bili)
                                        c["from_metadata"] = True
                                        c["note"] = "B站官方番剧探测失败，元数据已有 %d 集 UP/4K 来源可选" % _meta_ep_count
                                    else:
                                        c["score"] = -1
                                        c["note"] = "B站探测失败：" + str(exc)[:60]
                                return
                            def _channel_item_ok(item):
                                text = str(item.get("title") or "")
                                if library.is_single_episode_movie(work):
                                    if not library.movie_release_matches(work, text):
                                        return False
                                    ep = _E.parse_ep(text)
                                    if ep is not None and not (ep == 1 or 1900 <= ep <= 2099):
                                        return False
                                    return library.candidate_season_ok(
                                        work, 1, {"title": text})
                                return bool(_E.parse_ep(text))

                            if cid.startswith("src:"):
                                _saved = _meta_by_source.get(cid) or []
                                if _saved:
                                    _best = max(_saved, key=lambda x: (int(x.get("score") or 0), len(str(x.get("release_title") or ""))))
                                    c["score"] = int(_best.get("score") or 0)
                                    c["best_title"] = str(_best.get("release_title") or _best.get("title") or "")
                                    c["note"] = "元数据已有 %d 条来源" % len(_saved)
                                    c["from_metadata"] = True
                                    return
                                if _local_channels:
                                    c["score"] = -1
                                    c["note"] = "本地暂无来源，后台刷新中…"
                                    return
                                try:
                                    cs = next((x for x in (src.get("custom") or [])
                                               if isinstance(x, dict) and ("src:" + str(x.get("id") or "")) == cid), {})
                                    items = _E.rss_search(title, str(cs.get("url") or ""), log=lambda *a: None)
                                except Exception:
                                    items = []
                            else:
                                _saved = _meta_by_source.get(cid) or []
                                if _saved:
                                    _best = max(_saved, key=lambda x: (int(x.get("score") or 0), len(str(x.get("release_title") or ""))))
                                    c["score"] = int(_best.get("score") or 0)
                                    c["best_title"] = str(_best.get("release_title") or _best.get("title") or "")
                                    c["note"] = "元数据已有 %d 条来源" % len(_saved)
                                    c["from_metadata"] = True
                                    return
                                if _local_channels:
                                    c["score"] = -1
                                    c["note"] = "本地暂无来源，后台刷新中…"
                                    return
                                if _meta_sources:
                                    c["score"] = -1
                                    c["note"] = "元数据未记录该渠道来源"
                                    return
                                items = []
                                queries = [title]
                                stripped = re.sub(r"[～〜~][^～〜~]*[～〜~]", " ", title).strip()
                                if stripped and stripped not in queries:
                                    queries.append(stripped)
                                base_q = re.sub(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季期部].*$", "", stripped).strip()
                                if base_q and base_q not in queries:
                                    queries.append(base_q)
                                for q in queries[:2]:
                                    try:
                                        items = _E.search_site(cfg, cid, q, log=lambda *a: None,
                                                               timeout=15,
                                                               retries=1)
                                    except Exception:
                                        items = []
                                    if any(_channel_item_ok(it) for it in (items or [])):
                                        break
                            scored = []
                            for it in items or []:
                                if not _channel_item_ok(it):
                                    continue
                                scored.append((int(_E.score(it.get("title") or "")), it.get("title") or ""))
                            if scored:
                                scored.sort(key=lambda x: (x[0], len(x[1])), reverse=True)
                                c["score"] = scored[0][0]
                                c["best_title"] = scored[0][1]
                                c["note"] = "找到 %d 条资源" % len(scored)
                            else:
                                c["score"] = -1
                                c["note"] = "未找到当前候选"
                        from concurrent.futures import ThreadPoolExecutor, wait
                        pool = ThreadPoolExecutor(max_workers=min(6, max(1, len(chans))))
                        fut_map = {pool.submit(_score_channel, c): c for c in chans}
                        done, _pending = wait(fut_map, timeout=20)
                        for f in done:
                            try:
                                f.result()
                            except Exception as exc:      # noqa: BLE001
                                c = fut_map[f]
                                c["score"] = -1
                                c["note"] = "查询失败：" + str(exc)[:50]
                        for f, c in fut_map.items():
                            if c.get("score") is None:
                                c["score"] = -1
                                c["note"] = "查询超时"
                        pool.shutdown(wait=False)
                        ranked = sorted(chans, key=lambda x: (x.get("score") is not None, x.get("score") or -999,
                                                              x.get("domestic") is True), reverse=True)
                        if not _local_channels:
                            _CHANNEL_CACHE[_chan_cache_key] = (time.time(), ranked)
                    chans = [dict(x) for x in ranked]
                    try:
                        _seasons = list(work.get("seasons") or [])
                        if _filter_season is not None:
                            _matched = []
                            for _si, _se in enumerate(_seasons):
                                if not isinstance(_se, dict):
                                    continue
                                try:
                                    _snx = int(_se.get("season") if _se.get("season") is not None else _si + 1)
                                except (TypeError, ValueError):
                                    _snx = _si + 1
                                if _snx == int(_filter_season):
                                    _matched.append(_se)
                            _seasons = _matched
                        _expected_eps = sum(len(se.get("episodes") or se.get("eps") or []) for se in _seasons)
                        _today = time.strftime("%F")
                        _aired_cnt = 0
                        _has_date = False
                        _future_cnt = 0
                        for se in _seasons:
                            for e in (se.get("episodes") or se.get("eps") or []):
                                if not isinstance(e, dict):
                                    continue
                                d = str(e.get("aired") or "").strip()[:10]
                                if re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                                    _has_date = True
                                    if d <= _today:
                                        _aired_cnt += 1
                                    else:
                                        _future_cnt += 1
                        # 只有元数据明确列出未来播出日期时才按在播集数计算目标。
                        # 完结作品常有部分 episode 缺 aired；仅按日期计数会把 52 集错算成 13 集。
                        _target_eps = (_aired_cnt if (_has_date and _future_cnt and
                                                      0 < _aired_cnt < _expected_eps)
                                       else _expected_eps)
                    except Exception:
                        _expected_eps = 0
                        _target_eps = 0
                    def _summarize_srcs(srcs):
                        groups = {}
                        for s0 in srcs or []:
                            if not isinstance(s0, dict):
                                continue
                            q0 = s0.get("quality") if isinstance(s0.get("quality"), dict) else {}
                            t0 = str(s0.get("release_title") or s0.get("title") or "")
                            gm = re.match(r"\s*[\[【]([^\]】]{1,32})[\]】]", t0)
                            source_name = str(s0.get("source") or "")
                            up = str(q0.get("up") or
                                     ((s0.get("bili_ep") or {}).get("author")
                                      if isinstance(s0.get("bili_ep"), dict) else "") or "").strip()
                            if source_name == "bilibili":
                                gname = "B站"
                            else:
                                gname = str(q0.get("group") or (gm.group(1) if gm else "") or "未命名字幕组")
                            group_key = (gname, up if source_name == "bilibili" else "")
                            selection_key = "|".join((source_name, gname, group_key[1]))
                            row = groups.setdefault(group_key, {"name": gname, "group": gname,
                                                           "source": source_name, "up": group_key[1],
                                                           "selection_key": selection_key,
                                                           "count": 0, "score": 0,
                                                           "res": "", "bit": 0, "hdr": False,
                                                           "codec": "", "best_title": t0,
                                                           "eps": set()})
                            row["count"] += 1
                            if s0.get("episode") is not None:
                                try:
                                    row["eps"].add((int(s0.get("season") or 1), int(s0.get("episode"))))
                                except (TypeError, ValueError):
                                    pass
                            row["score"] = max(row["score"], int(s0.get("score") or 0))
                            low = t0.lower()
                            res = str(q0.get("resolution") or "").lower()
                            if not res:
                                res = "2160p" if ("2160p" in low or "4k" in low) else "1080p" if "1080p" in low else "720p" if "720p" in low else ""
                            if res and (not row["res"] or (res == "2160p" and row["res"] != "2160P")):
                                row["res"] = "2160P" if res in ("2160p", "4k") else res.upper()
                            bit = int(q0.get("bit_depth") or 0) or (10 if ("10bit" in low or "hi10" in low) else 8 if "8bit" in low else 0)
                            row["bit"] = max(row["bit"], bit)
                            row["hdr"] = row["hdr"] or bool(re.search(r"hdr10|hdr|dolby|杜比|dovi|\bdv\b", low))
                            if "bdrip" in low or re.search(r"\bbd\b", low):
                                row["codec"] = row["codec"] or "BDRip"
                            elif "webrip" in low or "web-dl" in low or "webdl" in low:
                                row["codec"] = row["codec"] or "WEB-DL"
                            elif re.search(r"x265|hevc|h\.?265", low):
                                row["codec"] = row["codec"] or "HEVC"
                            elif re.search(r"x264|avc|h\.?264", low):
                                row["codec"] = row["codec"] or "AVC"
                            if not row["best_title"] or len(t0) < len(str(row["best_title"])):
                                row["best_title"] = t0
                        out = []
                        for r0 in groups.values():
                            r0.pop("best_title", None)
                            _eps = r0.pop("eps", set())
                            if _eps:
                                r0["count"] = len(_eps)
                            r0["expected_eps"] = int(_expected_eps or 0)
                            r0["target_eps"] = int(_target_eps or 0)
                            r0["complete"] = (not _target_eps) or (r0["count"] >= _target_eps)
                            out.append(r0)
                        # 完整集数优先；连载中按已播出集数目标。多个残缺项时也先选覆盖最多的，再比选源分。
                        def _gkey(x):
                            tgt = int(x.get("target_eps") or _target_eps or _expected_eps or 0)
                            ratio = (int(x.get("count") or 0) / tgt) if tgt else 1.0
                            return (0 if x.get("complete") else 1, -round(ratio, 4),
                                    -int(x["score"]), -int(x["count"]), str(x["name"]))
                        out.sort(key=_gkey)
                        for _gi, _g in enumerate(out):
                            _g["recommended"] = (_gi == 0)
                        return out
                    if chans:
                        for c in chans:
                            meta_groups = _summarize_srcs(_meta_by_source.get(str(c.get("id"))) or [])
                            if str(c.get("id")) == "bilibili" and c.get("live_group_count"):
                                lc = int(c.get("live_group_count") or 0)
                                tgt = int(_target_eps or 0)
                                c["groups"] = [{
                                    "name": "B站", "count": lc,
                                    "group": "B站", "source": "bilibili", "up": "",
                                    "selection_key": "bilibili|B站|",
                                    "score": int(c.get("score") or 0),
                                    "expected_eps": int(_expected_eps or 0),
                                    "target_eps": tgt,
                                    "complete": (not tgt) or lc >= tgt,
                                }]
                            else:
                                c["groups"] = meta_groups
                            c["expected_eps"] = int(_expected_eps or 0)
                            c["target_eps"] = int(_target_eps or 0)
                        def _chan_rank(c):
                            gs = c.get("groups") or []
                            if gs:
                                g = gs[0]
                                tgt = int(g.get("target_eps") or c.get("target_eps") or 0)
                                cnt = int(g.get("count") or 0)
                                ratio = (cnt / tgt) if tgt else 1.0
                                return (0, 0 if g.get("complete") else 1, -round(ratio, 4),
                                        -int(g.get("score") or 0), -cnt)
                            try:
                                sc = int(c.get("score"))
                            except (TypeError, ValueError):
                                sc = -999
                            return (1, 0 if sc >= 0 else 1, 0.0, -sc, 0)
                        for c in chans:
                            c["recommended"] = False
                        # 按各渠道最佳字幕组排序：完整集数优先，其次覆盖率与选源分；
                        # 推荐第一个可用渠道，而不是固定 chans[0]。
                        chans.sort(key=lambda c: (
                            0 if c.get("available") else 1,
                            _chan_rank(c),
                            0 if c.get("domestic") is True else 1))
                        _rec = next((c for c in chans if c.get("available")), chans[0] if chans else None)
                        if _rec:
                            _rec["recommended"] = True
                else:
                    if not any(c["recommended"] for c in chans) and chans:
                        first = next((c for c in chans if c["available"]), chans[0])
                        first["recommended"] = True
                return self._send(200, {"ok": True, "channels": chans})
            if path == "/api/115/qr/status":
                uid = (q.get("uid") or [""])[0]
                sess = _QR.get(uid)
                if not sess:
                    return self._send(200, {"ok": False, "error": "二维码会话不存在"})
                # 115 的 status 是长轮询（服务端 hold ~30s），直接在这条 HTTP 请求里等
                # 会被懒猫网关 60s 超时掐断 → 后台线程轮询，接口只回最新状态
                if "state" not in sess:
                    sess["state"] = {"ok": True, "state": 0}

                    def _qr_loop(uid=uid, sess=sess):
                        t0 = time.time()
                        while True:
                            if _QR.get(uid, {}).get("cancelled"):
                                _QR[uid]["state"] = {"ok": True, "state": -1, "msg": "已取消扫码"}
                                return
                            if time.time() - t0 > 300:
                                _QR[uid]["state"] = {"ok": True, "state": -1,
                                                      "msg": "二维码会话超时，请重新获取"}
                                return
                            try:
                                r = v115.qr_poll(uid, sess["time"], sess["sign"], sess.get("app", "web"))
                            except Exception as e:      # noqa: BLE001
                                r = {"state": 0, "msg": "状态查询出错: " + str(e)[:80]}
                            if r.get("state") == 2 and r.get("cookies"):
                                def _apply_115_login(cur):
                                    p = M.login_patch(cur, r["cookies"], r.get("client"))
                                    cur["mounts"] = p["mounts"]
                                    cur.setdefault("storage", {})["115"] = p["storage"]["115"]
                                C.update(_apply_115_login)
                                log("115 登录成功 实际登录端=" + str((r.get("client") or {}).get("label") or "")
                                      + " (" + str((r.get("client") or {}).get("ssoent") or "") + ")"
                                      + " 所选=" + str(r.get("requested_app") or "")
                                      + " 匹配=" + str(r.get("matched")))
                                _QR[uid]["state"] = {"ok": True, "state": 2,
                                                       "client": r.get("client") or {},
                                                       "requested_app": r.get("requested_app") or "",
                                                       "matched": r.get("matched")}
                                return
                            if r.get("state") == -1:
                                _QR[uid]["state"] = {"ok": True, **r}
                                return
                            _QR[uid]["state"] = {"ok": True, **r}
                            time.sleep(1)

                    threading.Thread(target=_qr_loop, daemon=True).start()
                return self._send(200, _QR[uid]["state"])
            if path == "/api/quark/status":
                qk = (C.load().get("storage") or {}).get("quark") or {}
                mode = quark_offline.login_mode(qk)
                return self._send(200, {
                    "ok": True, "login_mode": mode,
                    "offline_supported": mode == "web",
                    "client": quark_offline.client_for_record(qk),
                    "error": "" if mode == "web" else (
                        quark_offline.TV_ONLY_ERROR if mode == "tv"
                        else quark_offline.NO_COOKIE_ERROR)})
            if path == "/api/quark/qr/status":
                qt = (q.get("query_token") or [""])[0]
                if not qt or qt not in _QKQ:
                    return self._send(200, {"ok": False, "error": "扫码会话不存在"})
                sess = _QKQ.get(qt)
                mode = "web" if sess is True else str((sess or {}).get("mode") or "web")
                try:
                    if mode == "tv":
                        dev = str((sess or {}).get("device_id") or "")
                        r = vquark.qr_poll(qt, dev)
                    else:
                        r = quark_offline.web_qr_poll(qt)
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": True, "state": 0, "msg": str(e)[:120]})
                if r.get("state") == 2:
                    if mode == "tv":
                        dev = str((sess or {}).get("device_id") or "")
                        client = quark_offline.mark_requested(quark_offline.client_from_account({
                            "access_token": r.get("access_token", ""),
                            "refresh_token": r.get("refresh_token", ""),
                            "device_id": dev}), mode)
                        C.patch({"storage": {"quark": {
                            "cookies": "", "access_token": r.get("access_token", ""),
                            "refresh_token": r.get("refresh_token", ""),
                            "device_id": dev,
                            "enabled": True, "client": client}}})
                        _QKQ.pop(qt, None)
                        log("夸克 TV 端扫码登录成功"
                              " 实际登录端=" + str(client.get("label") or "")
                              + " 所选=" + mode + " 匹配=" + str(client.get("matched")))
                        return self._send(200, {"ok": True, "state": 2, "login_mode": "tv",
                                                "offline_supported": False,
                                                "msg": quark_offline.TV_ONLY_ERROR,
                                                "client": client,
                                                "requested_app": mode,
                                                "matched": client.get("matched")})
                    client = quark_offline.mark_requested(
                        quark_offline.client_from_account({"cookies": r["cookies"]}), mode)
                    def _apply_quark_login(cur):
                        p = M.quark_login_patch(cur, r["cookies"], client)
                        cur["mounts"] = p["mounts"]
                        cur.setdefault("storage", {})["quark"] = p["storage"]["quark"]
                    C.update(_apply_quark_login)
                    _QKQ.pop(qt, None)
                    log("夸克 网页扫码登录成功"
                          " 实际登录端=" + str(client.get("label") or "")
                          + " 所选=" + mode + " 匹配=" + str(client.get("matched")))
                    return self._send(200, {"ok": True, "state": 2, "login_mode": "web",
                                            "offline_supported": True,
                                            "client": client,
                                            "requested_app": mode,
                                            "matched": client.get("matched")})
                return self._send(200, {"ok": True, **r})
            if path == "/api/quark/test":
                qk = (C.load().get("storage") or {}).get("quark") or {}
                client = quark_offline.client_for_record(qk)
                if qk.get("cookies"):
                    try:
                        r = quark_offline.list_entries(qk["cookies"], qk.get("root_fid") or "0",
                                                       page_size=5, page=1)
                        return self._send(200, {"ok": True, "total": r["total"],
                                                "sample": [f.get("name") for f in r["files"]],
                                                "login_mode": "web",
                                                "offline_supported": True,
                                                "client": client})
                    except Exception as e:          # noqa: BLE001
                        return self._send(200, {"ok": False, "error": str(e)[:160],
                                                "login_mode": "web",
                                                "offline_supported": False,
                                                "client": client})
                if not qk.get("access_token") and not qk.get("refresh_token"):
                    return self._send(200, {"ok": False, "error": "未登录夸克",
                                            "login_mode": "",
                                            "offline_supported": False,
                                            "client": client})
                try:
                    r = vquark.list_dir(qk["access_token"], qk.get("device_id") or
                                        "", qk.get("root_fid") or "0", page=1, page_size=5)
                    # TV token 仅供旧版浏览/播放；离线下载必须重新走网页扫码拿 Cookie
                    return self._send(200, {"ok": False,
                                            "error": quark_offline.TV_ONLY_ERROR,
                                            "total": r["total"],
                                            "sample": [f.get("filename") for f in r["files"]],
                                            "offline_supported": False,
                                            "login_mode": "tv",
                                            "client": client})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160],
                                            "login_mode": "tv",
                                            "offline_supported": False,
                                            "client": client})
            if path == "/api/quark/list":
                qk = (C.load().get("storage") or {}).get("quark") or {}
                fid = (q.get("fid") or ["0"])[0]
                try:
                    pg = (q.get("page") or ["1"])[0] or 1
                    if not str(pg).isdigit():
                        return self._send(200, {"ok": False, "error": "page 参数无效"})
                    if qk.get("cookies"):
                        r = quark_offline.list_entries(qk["cookies"], fid, page_size=100,
                                                       page=int(pg))
                        files = [{"filename": f["name"], "fid": f["fid"],
                                  "isdir": 1 if f["is_dir"] else 0, "size": f["size"]}
                                 for f in r["files"]]
                        return self._send(200, {"ok": True, "files": files, "total": r["total"]})
                    if not qk.get("access_token"):
                        return self._send(200, {"ok": False, "error": "未登录夸克"})
                    r = vquark.list_dir(qk["access_token"], qk.get("device_id") or "", fid, page=int(pg))
                    return self._send(200, {"ok": True, **r})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/fs":
                root_ok = ("/data", "/lzcapp/document", "/lzcapp/documents", "/lzcapp")
                want = (q.get("path") or ["/data"])[0]
                want = os.path.normpath(want)
                if not any(want == r or want.startswith(r + "/") for r in root_ok):
                    return self._send(200, {"ok": False, "error": "路径不在允许范围"})
                dirs = []
                try:
                    for n in sorted(os.listdir(want)):
                        fp = os.path.join(want, n)
                        if os.path.isdir(fp) and not os.path.islink(fp):
                            dirs.append(n)
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:120]})
                up = os.path.dirname(want.rstrip("/")) if want not in root_ok else ""
                return self._send(200, {"ok": True, "path": want, "dirs": dirs, "up": up})
            if path == "/api/115/dirs":
                ck = C.load()["storage"]["115"].get("cookies") or ""
                if not ck:
                    return self._send(200, {"ok": False, "error": "未登录 115"})
                cid = (q.get("cid") or ["0"])[0]
                if not str(cid).isdigit():
                    return self._send(200, {"ok": False, "error": "cid 参数无效"})
                try:
                    items = v115.list_dir(ck, cid)
                    dirs = [{"name": x.get("n"), "id": str(x.get("cid"))}
                            for x in items if x.get("cid") and not x.get("fid")]
                    return self._send(200, {"ok": True, "dirs": dirs, "count": len(items)})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/quark/dirs":
                qk = (C.load().get("storage") or {}).get("quark") or {}
                if not qk.get("access_token") and not qk.get("cookies"):
                    return self._send(200, {"ok": False, "error": "未登录夸克"})
                fid = (q.get("fid") or ["0"])[0]
                try:
                    if qk.get("cookies"):
                        r = quark_offline.list_dir(qk["cookies"], fid, page_size=100)
                        dirs = [{"name": f["name"], "id": str(f["fid"])}
                                for f in (r.get("files") or []) if f.get("is_dir")]
                        return self._send(200, {"ok": True, "dirs": dirs})
                    r = vquark.list_dir(qk["access_token"], qk.get("device_id") or "", fid,
                                        page=1, page_size=100)
                    dirs = [{"name": f.get("filename"), "id": str(f.get("fid"))}
                            for f in r["files"] if f.get("isdir") == 1]
                    return self._send(200, {"ok": True, "dirs": dirs})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/bili/nav":
                bb = C.load()["sources"]["bilibili"]
                if not bb.get("cookies"):
                    return self._send(200, {"ok": False, "error": "未登录哔哩哔哩"})
                return self._send(200, vbili.nav(bb["cookies"]))
            if path == "/api/bili/logout":
                C.patch({"sources": {"bilibili": {"cookies": "", "enabled": False}}})
                _clear_channel_cache()
                log("哔哩哔哩 已退出登录")
                return self._send(200, {"ok": True})
            if path == "/api/bili/qr/status":
                key = (q.get("key") or [""])[0]
                if not key:
                    return self._send(200, {"ok": False, "error": "缺少 key"})
                r = vbili.qr_poll(key)
                if r.get("state") == 2:
                    C.patch({"sources": {"bilibili": {"cookies": r["cookies"], "enabled": True}}})
                    _clear_channel_cache()
                    log("哔哩哔哩 登录成功")
                    return self._send(200, {"ok": True, "state": 2})
                return self._send(200, {"ok": True, **r})
            if path == "/api/jellyfin/libraries/fix":
                cfg = C.load(); jf = cfg.get("jellyfin") or {}
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                r = _sync_metadata_libraries()
                return self._send(200, {"ok": "error" not in r, **r})
            if path == "/api/jellyfin/plugins":
                cfg = C.load(); jf = cfg.get("jellyfin") or {}
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                return self._send(200, jelly.list_plugins(jf["url"], jf["api_key"]))
            if path == "/api/jellyfin/libraries/normalize":
                cfg = C.load(); jf = cfg.get("jellyfin") or {}
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                ch = _sync_metadata_libraries()
                return self._send(200, {"ok": True, "changed": ch})
            if path == "/api/jellyfin/server_name":
                cfg = C.load(); jf = cfg.get("jellyfin") or {}
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                return self._send(200, jelly.set_server_name(jf["url"], jf["api_key"], (q.get("name") or ["anifin"])[0]))
            if path == "/api/jellyfin/test":
                cfg = C.load(); jf = cfg["jellyfin"]
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                return self._send(200, jelly.ping(jf["url"], jf["api_key"]))
            if path == "/api/jellyfin/users":
                cfg = C.load(); jf = cfg["jellyfin"]
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                try:
                    r = jelly.list_users(jf["url"], jf["api_key"])
                    if r.get("ok") and (q.get("with_secrets") or ["0"])[0] == "1":
                        admin_user = jf.get("admin_user") or ""
                        admin_pass = jf.get("admin_password") or ""
                        saved = jf.get("user_passwords") or {}
                        for u in (r.get("users") or []):
                            nm = u.get("name") or ""
                            pwd = admin_pass if (admin_user and nm == admin_user) else (saved.get(nm) or "")
                            u["password"] = pwd
                            u["has_password"] = bool(pwd)
                    return self._send(200, r)
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/jellyfin/libraries":
                cfg = C.load(); jf = cfg["jellyfin"]
                return self._send(200, jelly.libraries(jf["url"], jf["api_key"], jf.get("user_id", "")))
            if path == "/api/bgm/search":
                kw = (q.get("q") or [""])[0].strip()
                if not kw:
                    return self._send(200, {"ok": True, "items": []})
                try:
                    return self._send(200, {"ok": True, "items": bgm.search(kw)})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160], "items": []})
            if path == "/api/bgm/subject":
                bid = (q.get("id") or [""])[0].strip()
                if not bid.isdigit():
                    return self._send(200, {"ok": False, "error": "id 必须是数字的 Bangumi 条目 ID"})
                try:
                    return self._send(200, {"ok": True, "subject": bgm.subject(bid), "episodes": bgm.episodes(bid)})
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path.startswith("/api/"):
                return self._send(404, {"ok": False, "error": "no such api"})
            self.send_error(404)
        except Exception as e:                      # noqa: BLE001
            log(f"GET {path} err {e}")
            self._send(500, {"ok": False, "error": str(e)[:200]})

    # ---------- POST ----------
    def do_POST(self):
        p = urllib.parse.urlparse(self.path)
        path = p.path
        q = urllib.parse.parse_qs(p.query, keep_blank_values=True)
        if path.startswith("/jellyfin"):
            return jfproxy.proxy(self)
        if os.environ.get("ANIFIN_OVERLAY_REQUIRED") == "1" and not _LAYOUT_READY.is_set() and path != "/api/clientlog":
            return self._send(503, {"ok": False, "error": "元数据正在初始化，请稍后重试"})
        if path.startswith("/api/community/"):
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send(400, {"ok": False, "error": "请求长度无效"})
            if size > 16 * 1024 * 1024 or size < 0:
                return self._send(413, {"ok": False, "error": "请求过大"})
        body = self._json_body()
        try:
            if path.startswith("/api/community/"):
                import community as G
                uid = self.headers.get("X-HC-User-ID")
                if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
                    return self._send(415, {"ok": False, "error": "需要 JSON 请求"})
                origin = self.headers.get("Origin")
                if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
                    return self._send(403, {"ok": False, "error": "请求来源无效"})
                if not isinstance(body, dict):
                    return self._send(400, {"ok": False, "error": "请求格式无效"})
                try:
                    action = path.rsplit("/", 1)[-1]
                    if action == "configure":
                        if self.headers.get("X-HC-User-Role") != "ADMIN":
                            return self._send(403, {"ok": False, "error": "仅管理员可配置 GitHub 应用"})
                        result = G.configure(body.get("client_id"))
                    elif action == "start":
                        result = G.start(uid)
                    elif action == "poll":
                        result = G.poll(uid, body.get("flow"))
                    elif action == "disconnect":
                        result = G.disconnect(uid)
                    elif action == "star":
                        result = G.star_project(uid)
                    elif action == "star-dismiss":
                        result = G.dismiss_star_prompt(uid)
                    elif action == "bind-mcp":
                        key = (C.load().get("assistant") or {}).get("key") or ""
                        result = G.bind_mcp(uid, key, body.get("enabled") is True)
                    elif action == "read":
                        result = G.read_file(uid, body.get("path"))
                    elif action == "files":
                        result = G.list_work_files(uid, body.get("path"), body.get("work_id"),
                                                   C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
                    elif action == "local":
                        result = G.local_file(uid, body.get("work_id"), body.get("path"),
                                              C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
                    elif action == "draft-pr":
                        result = G.draft_pr(uid, body.get("title"), body.get("description"), body.get("files"),
                                            report=body.get("report"), as_draft=body.get("as_draft") is True)
                    elif action == "draft-issue":
                        _meta_dir = ML.DEFAULT_USER_ROOT
                        if uid:
                            try:
                                _meta_dir = C.load().get("meta_dir") or _meta_dir
                            except Exception:
                                pass
                        result = G.draft_issue(uid, body.get("title"), body.get("description"), report=body.get("report"),
                                               work_id=body.get("work_id"), target=body.get("target"),
                                               meta_dir=_meta_dir)
                    elif action == "auto-pr":
                        result = G.auto_draft_pr(uid, body.get("work_id"),
                                                 C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
                    elif action == "submit":
                        result = G.submit(uid, body.get("draft_id"), body.get("confirm"))
                    else:
                        return self._send(404, {"ok": False, "error": "未知操作"})
                    return self._send(200, result)
                except (ValueError, OSError, KeyError) as e:
                    return self._send(200, {"ok": False, "error": str(e)[:200]})
            if path == "/api/clientlog":
                try:
                    log("CLIENTLOG " + json.dumps(body, ensure_ascii=False)[:600])
                except Exception:
                    pass
                return self._send(200, {"ok": True})
            if path in ("/api/assistant/status", "/api/assistant/client-status"):
                # 无需 key 的状态上报通道：小龙猫可报告自己侧 key 失效/离线/在线，
                # 只影响连接状态展示，不能执行任何工具或修改配置。
                return self._send(200, AST.report_client_status(body))
            if path == "/api/assistant/ping":
                # 设置页滚动到小龙猫区域时调用：主动向已配置的小龙猫消息接口发探测
                return self._send(200, AST.ping_client(body))
            if path == "/mcp":
                import mcp as _MCP
                _ak = str(((C.load().get("assistant") or {}).get("key") or ""))
                _key = (q.get("key") or [""])[0]
                if not _ak:
                    return self._send(200, {"jsonrpc": "2.0", "id": (body or {}).get("id"),
                                            "error": {"code": -32001,
                                                      "message": "Anifin 尚未生成连接 key，请先在 Anifin 设置中连接小龙猫。"}})
                res = _MCP.handle(body, key=_key)
                if res is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._send(200, res)
            if path == "/api/assistant/disconnect":
                box = {}

                def _apply_disconnect(cur):
                    a = dict(cur.get("assistant") or {})
                    box["old_key"] = str(a.get("key") or "")
                    a["key"] = secrets.token_hex(8)
                    a["connection"] = {"connected": False, "disconnected": True, "last_seen": 0,
                                       "first_at": 0, "client": "", "calls": 0,
                                       "offline_reason": "", "pending_probe": None,
                                       "last_client_report": None,
                                       "disconnected_at": int(time.time())}
                    a["disconnect_notice"] = "用户已在 Anifin 中断开小龙猫连接，旧连接 key 已失效；请让用户重新发送新的 Anifin 连接说明。"
                    cur["assistant"] = a
                    box["a"] = a

                C.update(_apply_disconnect)
                old_key, a = box["old_key"], box["a"]
                log(f"已断开小龙猫连接（旧 key {old_key[:4]}… 已失效）")
                ep = str(a.get("endpoint") or "").strip()
                if ep:
                    try:
                        AST.send_callback(ep, {
                            "text": "用户已在 Anifin 中断开小龙猫连接，旧连接 key 已失效。请等待用户重新发送新的 Anifin 连接说明。",
                            "event": "assistant_disconnected"},
                            timeout=timing.seconds("notify_seconds"))
                    except Exception:
                        pass
                return self._send(200, {"ok": True, "message": "已断开小龙猫连接；重新连接需把新的连接说明发给小龙猫"})
            if path == "/api/assistant/test":
                import assistant as _AST
                return self._send(200, _AST.test_connection())
            if path == "/api/recommendations/remove":
                return self._send(200, _remove_recommendation(body.get("id") or body.get("recommendation_id"),
                                                              body.get("work_id")))
            if path == "/api/meta/pause":
                j = metajobs.pause(body.get("job_id"), bool(body.get("paused", True)))
                if not j:
                    return self._send(200, {"ok": False, "error": "当前没有运行中的元数据任务"})
                return self._send(200, {"ok": True, **metajobs.snapshot()})
            if path == "/api/meta/cancel":
                j = metajobs.cancel(body.get("job_id"))
                if not j:
                    return self._send(200, {"ok": False, "error": "当前没有运行中的元数据任务"})
                return self._send(200, {"ok": True, **metajobs.snapshot()})
            if path == "/api/acceleration":
                import acceleration
                if self.headers.get("X-HC-User-Role") != "ADMIN":
                    return self._send(403, {"ok": False, "error": "仅管理员可配置网盘加速"})

                def _apply_accel(cur):
                    cur["acceleration"] = acceleration.options(cur, body)

                try:
                    C.update(_apply_accel)
                except ValueError as e:
                    return self._send(200, {"ok": False, "error": str(e)})
                return self._send(200, {"ok": True})
            if path == "/api/video-directory/create":
                try:
                    created = video_store.create_directory(C.load(), self.headers, body.get("path"), body.get("name"))
                    return self._send(200, {"ok": True, "path": created})
                except (OSError, ValueError, RuntimeError) as e:
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/video-target":
                fallback = bool(body.get("fallback") or body.get("role") == "fallback")
                cfg_now = C.load()
                if fallback and not str(body.get("virtual") or "").strip() and not body.get("mode"):
                    C.patch({"video_fallback_target": None, "video_fallback_dir": ""})
                    return self._send(200, {"ok": True, "target": None})
                try:
                    if body.get("mode") == "115":
                        return self._send(200, {"ok": False, "error": "请从虚拟目录树选择已挂载的 115 目录"})
                    elif "virtual" in body:
                        target = video_store.target(cfg_now, self.headers, body["virtual"])
                    else:
                        target = lazy_drive.configure(self.headers, body) or None
                except Exception as e:
                    return self._send(200, {"ok":False, "error":str(e)[:120]})
                if fallback and not target:
                    return self._send(200, {"ok": False, "error": "请选择备用视频存储目录"})
                if fallback and target == cfg_now.get("video_target"):
                    return self._send(200, {"ok": False, "error": "备用视频存储目录不能与主用目录相同"})
                changes = ({"video_fallback_target": target, "video_fallback_dir": ""} if fallback
                           else {"video_target": target, "video_dir": ""})
                if target and not target.get("mount_id"):
                    root = str(lazy_drive.resolve(target["uid"], target["path"]))
                    if not VL.ensure_video_layout({"video_dir":root}).get("ok"):
                        return self._send(200, {"ok":False, "error":"无法创建视频分类目录"})
                    changes["video_fallback_dir" if fallback else "video_dir"] = root
                if fallback:
                    C.patch(changes)
                    return self._send(200, {"ok":True, "target":target})
                C.patch(changes)
                return self._send(200, {"ok":True, "target":target})
            if path == "/api/config":
                # 只更新传入的字段（cookies 等为 ***已配置*** 时忽略，避免覆盖）
                patch = body.get("config") if isinstance(body.get("config"), dict) else body
                patch = json.loads(json.dumps(patch))
                try:
                    if "timing" in patch:
                        timing.validate(patch["timing"])
                    if "engine" in patch:
                        timing.validate_engine(patch["engine"])
                        patch["engine"].pop("last_daily", None)
                    if "jellyfin_refresh" in patch:
                        timing.validate_jellyfin_refresh(patch["jellyfin_refresh"])
                except ValueError as exc:
                    return self._send(200, {"ok": False, "error": str(exc)})
                if "danmu" in patch:
                    try:
                        import danmu_plugin
                        patch["danmu"] = danmu_plugin.validate_settings(patch["danmu"])
                    except ValueError as exc:
                        return self._send(200, {"ok": False, "error": str(exc)})
                if "stream_mode" in patch and patch["stream_mode"] not in ("proxy", "direct"):
                    return self._send(200, {"ok": False, "error": "无效的视频传输模式"})
                if ("placeholder_hls_ready_mode" in patch
                        and patch["placeholder_hls_ready_mode"] not in C.PLACEHOLDER_HLS_READY_MODES):
                    return self._send(200, {"ok": False, "error": "无效的 HLS 真实就绪处理模式"})
                old_cfg_for_host = C.load()
                old_meta_host = C.user_meta_host(old_cfg_for_host)
                if "user_meta_host" in patch:
                    try:
                        patch["user_meta_host"] = C.normalize_user_meta_host(patch.get("user_meta_host"))
                    except ValueError as exc:
                        return self._send(200, {"ok": False, "error": str(exc)})
                for protected in ("video_target", "video_fallback_target", "video_fallback_dir", "tasks", "mounts", "acceleration"):
                    patch.pop(protected, None)
                # 已移除的评分源凭据与点播模式不再接受写入。
                for legacy in ("bangumi", "tmdb", "omdb", "vod_mode"):
                    patch.pop(legacy, None)
                if os.environ.get("CHASEANIME_JELLYFIN_HINT"):
                    patch.pop("jellyfin", None)
                if "meta_dir" in patch:
                    # 元数据统一为 OverlayFS 合并视图；不再允许另选 user_meta 目录。
                    patch.pop("meta_dir", None)
                if "meta_sync" in patch:
                    ms = patch.get("meta_sync")
                    if not isinstance(ms, dict):
                        return self._send(200, {"ok": False, "error": "无效的元数据同步设置"})
                    if str(ms.get("token", "")).strip() in ("", "***已配置***"):
                        ms.pop("token", None)
                    # 仓库固定为官方地址；Token 只用于旧版自定义仓库。
                    for key in ("repo", "token"):
                        ms.pop(key, None)
                    if "mode" in ms:
                        ms["mode"] = "git"
                    if "branch" in ms:
                        ms["branch"] = str(ms.get("branch") or "").strip() or "master"
                    if "interval_minutes" in ms:
                        try:
                            ms["interval_minutes"] = int(ms.get("interval_minutes"))
                        except (TypeError, ValueError):
                            return self._send(200, {"ok": False, "error": "元数据刷新间隔必须为分钟数"})
                        if not 1 <= ms["interval_minutes"] <= 10080:
                            return self._send(200, {"ok": False, "error": "元数据刷新间隔需在 1–10080 分钟之间"})
                    if "priority" in ms:
                        ms["priority"] = "official"
                    if "mirror" in ms:
                        ms["mirror"] = str(ms.get("mirror") or "github").strip().lower()
                        if ms["mirror"] not in meta_git.MIRROR_IDS:
                            return self._send(200, {"ok": False, "error": "GitHub 加速通道无效"})
                    if "mirror_url" in ms:
                        ms["mirror_url"] = str(ms.get("mirror_url") or "").strip()
                if "video_dir" in patch:
                    _vd = str(patch.get("video_dir") or "").strip()
                    if _vd:
                        _vd = os.path.normpath(os.path.expanduser(_vd))
                        if ML.is_managed_path(_vd):
                            return self._send(200, {"ok": False, "error": "内置/季度元数据目录不能作为视频存储目录"})
                        probe = dict(C.load(), video_dir=_vd)
                        vinfo = VL.ensure_video_layout(probe, log=log)
                        if not vinfo.get("ok"):
                            return self._send(200, {"ok": False, "error": "创建视频存储目录失败：" + str(vinfo.get("error") or "")})
                        patch["video_dir"] = _vd
                    else:
                        # 允许保持未设置；不会自动创建任何默认目录
                        patch["video_dir"] = ""
                for sect in ("115", "quark"):
                    st = (patch.get("storage") or {}).get(sect)
                    if isinstance(st, dict):
                        for f in ("cookies", "token", "access_token", "refresh_token"):
                            if st.get(f) == "***已配置***":
                                st.pop(f, None)
                jf = patch.get("jellyfin") or {}
                if str(jf.get("api_key", "")).strip() in ("", "***已配置***"):
                    jf.pop("api_key", None)
                apw = patch.get("app")
                if isinstance(apw, dict) and str(apw.get("password", "")).strip() in ("", "***已配置***"):
                    apw.pop("password", None)
                hm = patch.get("hermes") or {}
                if hm.get("api_key") == "***已配置***":
                    hm.pop("api_key")
                bb = (patch.get("sources") or {}).get("bilibili")
                if isinstance(bb, dict) and bb.get("cookies") == "***已配置***":
                    bb.pop("cookies", None)
                src = patch.get("sources")
                if isinstance(src, dict):
                    for sk in [x["id"] for x in source_sites.BUILTIN_SOURCES]:
                        sv = src.get(sk)
                        if isinstance(sv, dict):
                            bu = str(sv.get("base_url") or "").strip().rstrip("/")
                            if bu and not bu.startswith(("http://", "https://")):
                                bu = "https://" + bu
                            if bu:
                                sv["base_url"] = bu
                            else:
                                sv.pop("base_url", None)
                    if isinstance(src.get("custom"), list):
                        clean = []
                        seen = set()
                        for cs in src["custom"]:
                            if not isinstance(cs, dict):
                                continue
                            name = str(cs.get("name") or "").strip() or "自定义来源"
                            url = str(cs.get("url") or "").strip()
                            if not url:
                                continue
                            cid = str(cs.get("id") or "").strip() or ("s" + str(int(time.time() * 1000)))
                            while cid in seen:
                                cid += "x"
                            seen.add(cid)
                            clean.append({"id": cid, "name": name[:60], "url": url[:500],
                                          "enabled": cs.get("enabled") is not False})
                        src["custom"] = clean
                cfg = C.patch(patch)
                _clear_channel_cache()
                try:
                    event_checker.config_changed()
                except Exception:                     # noqa: BLE001
                    pass
                danmu_result = None
                if "danmu" in patch:
                    try:
                        import danmu_plugin
                        danmu_result = danmu_plugin.sync_embedded(cfg.get("danmu") or {})
                        if danmu_result.get("embedded") and danmu_result.get("changed"):
                            log("Danmu 插件配置已写入，已请求 Jellyfin 重启加载")
                    except Exception as exc:
                        danmu_result = {"ok": False, "embedded": bool(os.environ.get("CHASEANIME_JELLYFIN_HINT")),
                                        "error": str(exc)[:160]}
                        log("Danmu 插件设置已保存，但同步 Jellyfin 插件失败：" + str(exc)[:120])
                meta_host_updated = None
                if C.user_meta_host(cfg) != old_meta_host:
                    try:
                        import engine as _eng
                        meta_host_updated = _eng.update_user_meta_host(cfg, log=log)
                        log(f"用户元数据 Host 已改为 {C.user_meta_host(cfg)}，更新 {meta_host_updated} 个 .strm")
                    except Exception as exc:              # noqa: BLE001
                        log("更新用户元数据 Host 失败：" + str(exc)[:120])
                        meta_host_updated = -1
                log("配置已保存")
                resp = {"ok": True, "config": mask(cfg)}
                if meta_host_updated is not None:
                    resp["user_meta_host_updated"] = meta_host_updated
                if danmu_result is not None:
                    resp["danmu"] = danmu_result
                return self._send(200, resp)
            if path in ("/api/meta/backfill_history/start", "/api/meta/backfill_history/retry"):
                cfg = C.load()
                is_retry = path.endswith("/retry") or bool(body.get("retry"))
                retry_of = str(body.get("job_id") or body.get("retry_of") or "") or None
                kwargs = {"background": True, "log": log}
                work_id = str(body.get("work_id") or body.get("id") or "").strip()
                if work_id:
                    kwargs["work_ids"] = [work_id]
                if is_retry:
                    kwargs.update(retry=True, retry_of=retry_of)
                r = backfill_history.start(cfg, **kwargs)
                if not r.get("ok"):
                    return self._send(200, r)
                return self._send(200, {"ok": True, "started": True, **r})
            if path in ("/api/meta/sync/probe", "/api/onboarding/probe-mirror"):
                cfg = C.load()
                ms = meta_git.settings(cfg)
                try:
                    return self._send(200, meta_git.probe_mirrors(
                        ms.get("repo") or "", timeout=6))
                except meta_git.GitError as exc:
                    return self._send(200, {"ok": False, "error": str(exc)})
            if path == "/api/meta/sync/branches":
                cfg = C.load()
                ms = meta_git.settings(cfg)
                branch = str(body.get("branch") or ms.get("branch") or "").strip()
                mirror = str(body.get("mirror") or ms.get("mirror") or "github").strip().lower()
                mirror_url = str(body.get("mirror_url") or ms.get("mirror_url") or "").strip()
                try:
                    return self._send(200, meta_git.list_branches(
                        ms.get("repo") or "", branch=branch, primary=mirror, mirror_url=mirror_url))
                except meta_git.GitError as exc:
                    return self._send(200, {"ok": False, "error": str(exc)})
            if path == "/api/meta/sync/check":
                if meta_git._running.is_set():
                    return self._send(200, {"ok": True, "started": False, "busy": True})
                def _msg():
                    r = meta_git.check_once(C.load(), log=log)
                    log(f"手动元数据 git 检查：{r}")
                    if r.get("ok"):
                        _after_meta_git_update(r)
                threading.Thread(target=_msg, daemon=True).start()
                return self._send(200, {"ok": True, "started": True})
            if path == "/api/115/qr":
                app = body.get("app") or "web"
                r = v115.qr_start(app)
                _QR[r["uid"]] = {"time": r["time"], "sign": r["sign"], "app": r.get("app", "web")}
                return self._send(200, {"ok": True, **r})
            if path == "/api/115/qr/cancel":
                uid = str(body.get("uid") or "")
                sess = _QR.get(uid)
                if sess:
                    sess["cancelled"] = True
                    if sess.get("state", {}).get("state") != 2:
                        sess["state"] = {"ok": True, "state": -1, "msg": "已取消扫码"}
                return self._send(200, {"ok": True})
            if path == "/api/quark/qr":
                method = str(body.get("method") or body.get("mode") or "web").lower()
                if method not in ("web", "tv"):
                    return self._send(200, {"ok": False, "error": "登录方式只支持 web / tv"})
                if method == "tv":
                    try:
                        dev = vquark.new_device_id()
                        r = vquark.qr_start(dev)
                    except Exception as e:          # noqa: BLE001
                        return self._send(200, {"ok": False, "error": str(e)[:160]})
                    qt = r.get("query_token") or ""
                    _QKQ[qt] = {"mode": "tv", "device_id": dev}
                    return self._send(200, {"ok": True, "query_token": qt,
                                            "mode": "tv", "login_mode": "tv",
                                            "offline_supported": False,
                                            "qr_url": "",
                                            "qr_data": r.get("qr_data", ""),
                                            "qr_png": vquark.qr_png(r.get("qr_data", ""))})
                try:
                    r = quark_offline.web_qr_start()
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
                _QKQ[r["token"]] = {"mode": "web"}
                return self._send(200, {"ok": True, "query_token": r["token"],
                                        "mode": "web", "login_mode": "web",
                                        "offline_supported": True,
                                        "qr_url": r.get("url", ""),
                                        "qr_data": r.get("qr_data", ""),
                                        "qr_png": r.get("qr_png", "")})
            if path == "/api/bili/qr":
                r = vbili.qr_start()
                return self._send(200, {"ok": True, **r})
            if path == "/api/engine/run":
                _only_work = str(body.get("work_id") or "").strip() or None
                _only_season = body.get("season")
                try:
                    _only_season = int(_only_season) if _only_season is not None else None
                except (TypeError, ValueError):
                    _only_season = None
                event_checker.check_requested(reason="manual", work_id=_only_work,
                                              season=_only_season)
                return self._send(200, {"ok": True, "started": True})
            if path in ("/api/mount/remove", "/api/mount/update") and body.get("id") == "lazycat":
                return self._send(200, {"ok": False, "error": "懒猫网盘是固定挂载"})
            if path == "/api/mount/add":
                cfg = C.load()
                r = M.add(cfg, body)
                if not r.get("ok"):
                    return self._send(200, r)
                added_mount = r["mount"]
                box = {}

                def _apply_mount_add(cur):
                    ms = list(cur.get("mounts") or [])
                    if not any(x.get("id") == added_mount.get("id") for x in ms):
                        ms.append(added_mount)
                    cur["mounts"] = ms
                    if video_store.rebind_targets(cur):
                        box["rebound"] = True

                cfg = C.update(_apply_mount_add)
                if box.get("rebound"):
                    log("重新挂载后已更新视频目录/任务的 mount_id")
                log(f"新增挂载 {body.get('name')} ({body.get('type')})")
                return self._send(200, {"ok": True, "mount": M.masked(added_mount),
                                        "mounts": M.visible(cfg)})
            if path == "/api/mount/update":
                box = {}

                def _apply_mount_update(cur):
                    ms = cur.get("mounts") or []
                    m = next((x for x in ms if x.get("id") == body.get("id")), None)
                    if not m:
                        box["err"] = "挂载不存在"
                        return
                    if "name" in body:
                        if error := M.name_error(body["name"]):
                            box["err"] = error
                            return
                        body["name"] = body["name"].strip()
                    for k in ("name", "root", "video_dir", "video_dir_path"):
                        if k in body:
                            m[k] = body[k]
                    box["m"] = m

                C.update(_apply_mount_update)
                if box.get("err"):
                    return self._send(200, {"ok": False, "error": box["err"]})
                return self._send(200, {"ok": True, "mount": M.masked(box["m"])})
            if path == "/api/mount/test":
                if body.get("type") == "local":
                    try:
                        lazy_drive.check(self.headers.get("X-HC-USER-TICKET"))
                        return self._send(200, {"ok": True})
                    except ValueError as e:
                        return self._send(200, {"ok": False, "error": str(e)})
                tb = dict(M.find(C.load(), body["id"]) or body) if body.get("id") else dict(body)
                if tb.get("type") == "quark" and not tb.get("access_token") and not tb.get("cookies"):
                    qk = (C.load().get("storage") or {}).get("quark") or {}
                    for k in ("access_token", "device_id", "cookies"):
                        if qk.get(k):
                            tb[k] = qk[k]
                return self._send(200, M.test_conn(tb))
            if path == "/api/mount/remove":
                mid = body.get("id")

                def _apply_mount_remove(cur):
                    cur["mounts"] = [x for x in (cur.get("mounts") or [])
                                     if x.get("id") != mid]

                cfg = C.update(_apply_mount_remove)
                return self._send(200, {"ok": True, "mounts": M.visible(cfg)})
            if path == "/api/follow/start":
                cfg = C.load()
                if _follow_error := follow_ops.follow_preflight(cfg):
                    return self._send(200, {"ok": False, "error": _follow_error})
                f = cfg.get("follow") or []
                wid = str(body.get("id") or "")
                chans = body.get("channels") or []
                if not wid:
                    return self._send(200, {"ok": False, "error": "缺 id"})
                # meta 季度元数据 -> 复制到 user meta（不移动），已有同名作品时忽略并给用户发报错通知
                try:
                    fr = follow_ops.start_follow(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid,
                                                 title=body.get("name") or "", follow_existing=f)
                    if not fr.get("ok"):
                        return self._send(200, {"ok": False, "error": fr.get("error") or "追番失败"})
                except Exception as _fe:            # noqa: BLE001
                    log(f"追番元数据引用异常 {str(_fe)[:160]}")
                _w0 = None
                try:
                    _w0 = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                except Exception:
                    _w0 = None
                _all_sns = []
                for _si, _ss in enumerate((_w0 or {}).get("seasons") or []):
                    try:
                        _sn = int(_ss.get("season") if isinstance(_ss, dict) and _ss.get("season") is not None else _si + 1)
                    except (TypeError, ValueError):
                        _sn = _si + 1
                    if _sn not in _all_sns:
                        _all_sns.append(_sn)
                if not _all_sns:
                    _all_sns = [1]
                _start_state = {"chosen": "", "was_existing": False}

                def _apply_follow_start(cur):
                    cf = cur.get("follow") or []
                    rec = next((x for x in cf if str(x.get("id")) == wid), None)
                    _start_state["was_existing"] = rec is not None
                    if rec:
                        rec["channels"] = list(dict.fromkeys((rec.get("channels") or []) + chans))
                        _struct_sns = library.structural_season_numbers(_w0 or {})
                        if len(_struct_sns) == 1:
                            rec["seasons"] = list(_struct_sns)
                        if body.get("include_history"):
                            rec["baseline_ep"] = 0
                            rec["seasons"] = list(_all_sns)
                            rec["season_baselines"] = {str(x): 0 for x in _all_sns}
                        elif not rec.get("seasons"):
                            rec["seasons"] = follow_ops._default_follow_seasons(cur, _w0 or {})
                    else:
                        base_ep = 0
                        if not body.get("include_history"):
                            try:
                                if _w0:
                                    _thr = ((cur.get("engine") or {}).get("follow_history_threshold") or 30)
                                    base_ep = engine.follow_baseline_ep(_w0, threshold=_thr)
                            except Exception as _be:              # noqa: BLE001
                                log(f"追番基线计算失败 {wid}: {str(_be)[:120]}")
                        rec = {"id": wid, "name": body.get("name") or "", "channels": chans,
                               "added": int(time.time()), "baseline_ep": base_ep,
                               "seasons": list(_all_sns) if body.get("include_history")
                               else follow_ops._default_follow_seasons(cur, _w0 or {})}
                        if body.get("include_history"):
                            rec["season_baselines"] = {str(x): 0 for x in _all_sns}
                        cf.append(rec)
                    # 追番一定带一个已选来源：用户没选时由后端按候选选默认并持久化。
                    try:
                        _sns = list(rec.get("seasons") or [1])
                        try:
                            _sraw = int(body.get("season") or (max(_sns) if _sns else 1))
                        except (TypeError, ValueError):
                            _sraw = max(_sns) if _sns else 1
                        _sseason = library.resolve_season_number(_w0 or {}, _sraw)
                        _sg = dict(rec.get("source_groups") or {}) if isinstance(rec.get("source_groups"), dict) else {}
                        _explicit = str(body.get("group") or body.get("source_group") or "").strip()
                        _chosen = _explicit or str(library.follow_season_value(_sg, _w0 or {}, _sseason)
                                                  or rec.get("source_group") or "").strip()
                        _sp_now = cur.get("source_prefs") or {}
                        _wp_old = _sp_now.get(wid) or {}
                        _old_pref = library.follow_season_value(_wp_old, _w0 or {}, _sseason)
                        if not _chosen and isinstance(_old_pref, dict):
                            _chosen = str(_old_pref.get("group") or "").strip()
                        if not _chosen:
                            _chosen = _default_follow_source_group(cur, _w0 or {}, _sseason)
                        if _chosen:
                            _start_state["chosen"] = _chosen
                            _keys = library.follow_season_keys(_w0 or {}, _sseason)
                            _up = str(body.get("up") or
                                      (_old_pref.get("up") if isinstance(_old_pref, dict) and "up" not in body else "") or "").strip()
                            _up_map = dict(rec.get("source_ups") or {}) if isinstance(rec.get("source_ups"), dict) else {}
                            for _k in _keys:
                                _sg[_k] = _chosen
                                if _up:
                                    _up_map[_k] = _up
                                elif "up" in body:
                                    _up_map.pop(_k, None)
                            rec["source_groups"] = _sg
                            if _up_map:
                                rec["source_ups"] = _up_map
                            else:
                                rec.pop("source_ups", None)
                            if len(_sns) <= 1:
                                rec["source_group"] = _chosen
                            _sp = str(body.get("source") or "").strip()
                            if not _sp:
                                _sp = str((_old_pref.get("source") if isinstance(_old_pref, dict) else "") or "")
                            _prefs = dict(_sp_now)
                            _wp = dict(_wp_old) if isinstance(_wp_old, dict) else {}
                            for _k in _keys:
                                _pref = {"source": _sp, "group": _chosen}
                                if _up:
                                    _pref["up"] = _up
                                _wp[_k] = _pref
                            _prefs[wid] = _wp
                            cur["source_prefs"] = _prefs
                    except Exception as _de:
                        log(f"追番默认来源保存失败: {str(_de)[:120]}")
                    cur["follow"] = cf

                cfg = C.update(_apply_follow_start)
                f = cfg.get("follow") or []
                _chosen_saved = _start_state["chosen"]
                ex = _start_state["was_existing"]
                _sr_task = _queue_follow_source_refresh(wid, _w0)
                follow_ops.schedule_user_library_refresh(log=log)
                _rec_now = next((x for x in f if str(x.get("id")) == wid), None)
                if body.get("include_history"):
                    try:
                        _seed_pending_downloads(C.load(), _w0, wid, _all_sns,
                                                source="follow", chosen_group=_chosen_saved)
                    except Exception as _se:
                        log(f"预置下载记录失败 {wid}: {str(_se)[:120]}")
                elif _rec_now is not None and not ex:
                    # 短番默认会补历史：按已选来源/sidecar 落 queued 占位，下载页立刻有反馈。
                    try:
                        _thr = int((cfg.get("engine") or {}).get("follow_history_threshold") or 30)
                        try:
                            _bl = engine.follow_baseline_seasons(_w0 or {}, threshold=_thr)
                        except Exception:
                            _bl = {}
                        _seed_sns = list(_rec_now.get("seasons") or [1])
                        _after = {}
                        for _sn_i in _seed_sns:
                            try:
                                _after[str(_sn_i)] = engine._follow_base_ep(
                                    _rec_now, _w0 or {}, _sn_i, _bl)
                            except Exception:
                                _after[str(_sn_i)] = 0
                        _seed_pending_downloads(
                            C.load(), _w0, wid, _seed_sns,
                            after=_after, source="follow", chosen_group=_chosen_saved)
                    except Exception as _se:
                        log(f"预置追番下载记录失败 {wid}: {str(_se)[:120]}")
                event_checker.follow_changed("start", wid, channels=list(chans or []))
                log(f"开始追番 {body.get('name') or wid} 渠道={chans}")
                atask = None
                try:
                    cfg2 = C.load()
                    if (cfg2.get("assistant") or {}).get("pick_source"):
                        import assistant as _AST
                        nm = body.get("name") or wid
                        atask, _sent = _AST.enqueue(
                            "pick_source",
                            f"为《{nm}》挑选最佳片源",
                            f"作品 id={wid}，已开始追番，渠道={chans}。请用 anifin_search / anifin_work 查看候选，"
                            f"比较画质/字幕/来源后用 anifin_source_decision 提交最佳片源建议。",
                            {"work_id": wid, "name": nm})
                except Exception as _e:
                    log(f"assistant enqueue err {str(_e)[:120]}")
                # 已连接小龙猫且这部作品有英文/缺中文元数据 → 交给小龙猫翻译
                try:
                    cfg3 = C.load()
                    conn = ((cfg3.get("assistant") or {}).get("connection") or {})
                    if conn.get("connected") and not conn.get("disconnected"):
                        import translations as _TR
                        import assistant as _AST
                        w_t = library.get(cfg3.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                        if w_t and _TR.work_missing(w_t):
                            nm = body.get("name") or w_t.get("title") or wid
                            atask, _sent = _AST.enqueue(
                                "translate_metadata",
                                f"请把《{nm}》的元数据翻译成中文",
                                f"作品 id={wid} 的简介/分集还是英文或缺少中文。请调用 anifin_translations_pending(work_id=\"{wid}\") 拉取待翻译内容，"
                                f"翻译后用 anifin_translation_save(work_id=\"{wid}\", plot=..., episodes=[{{season,ep,plot,name}}]) 写回中文。",
                                {"work_id": wid, "name": nm})
                except Exception as _te:
                    log(f"translation enqueue err {str(_te)[:120]}")
                _sr_payload = {"ok": True, "follow": f, "assistant_task": atask}
                if isinstance(_sr_task, dict) and _sr_task.get("task_id"):
                    _sr_payload["source_refresh"] = _sr_task
                    _sr_payload["source_task_id"] = _sr_task.get("task_id")
                return self._send(200, _sr_payload)
            if path == "/api/follow/season_download":
                cfg = C.load()
                if _follow_error := follow_ops.follow_preflight(cfg):
                    return self._send(200, {"ok": False, "error": _follow_error})
                f = cfg.get("follow") or []
                wid = str(body.get("id") or "")
                try:
                    season = int(body.get("season") or 1)
                except (TypeError, ValueError):
                    season = 1
                if not wid or season < 1:
                    return self._send(200, {"ok": False, "error": "参数无效"})
                work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid) or library.catalog_entry(wid)
                if not work:
                    return self._send(200, {"ok": False, "error": "找不到作品"})
                # 拆分后的单季作品：真实季号（如第二季=2）统一落到结构季号 1
                season = library.resolve_season_number(work, season)
                _sd_box = {}

                def _apply_season_download(cur):
                    cf = cur.get("follow") or []
                    ex = next((x for x in cf if str(x.get("id")) == wid), None)
                    if not ex:
                        ex = {"id": wid, "name": work.get("title") or "", "channels": ["mikan"],
                              "added": int(time.time()), "seasons": [season]}
                        cf.append(ex)
                        try:
                            follow_ops.ensure_follow_source(cur, ex, work, season=season)
                        except Exception:
                            pass
                    ss = []
                    for x in ex.get("seasons") or []:
                        try:
                            ss.append(int(x))
                        except (TypeError, ValueError):
                            pass
                    if len(library.structural_season_numbers(work)) == 1:
                        ss = [season]
                    elif season not in ss:
                        ss.append(season)
                    ex["seasons"] = sorted(set(ss))
                    sb = ex.get("season_baselines") if isinstance(ex.get("season_baselines"), dict) else {}
                    for _k in library.follow_season_keys(work, season):
                        sb[_k] = 0
                    ex["season_baselines"] = sb
                    cur["follow"] = cf
                    _sd_box["ex"] = ex

                if not next((x for x in f if str(x.get("id")) == wid), None):
                    try:
                        fr = follow_ops.start_follow(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid,
                                                     title=work.get("title") or "", follow_existing=f)
                        if not fr.get("ok"):
                            return self._send(200, {"ok": False, "error": fr.get("error") or "追番失败"})
                    except Exception as _fe:          # noqa: BLE001
                        log(f"下载本季追番初始化异常 {str(_fe)[:120]}")
                C.update(_apply_season_download)
                ex = _sd_box["ex"]
                _sr_task = _queue_follow_source_refresh(wid, work)
                follow_ops.schedule_user_library_refresh(log=log)
                try:
                    _grp = ""
                    if isinstance(ex.get("source_groups"), dict):
                        _grp = str(library.follow_season_value(ex["source_groups"], work, season) or "")
                    if not _grp:
                        _grp = str(ex.get("source_group") or "")
                    _seed_pending_downloads(C.load(), work, wid, [season],
                                            source="season_download", chosen_group=_grp)
                except Exception as _se:
                    log(f"预置下载记录失败 {wid}: {str(_se)[:120]}")
                event_checker.follow_changed("season_download", wid, season=season)
                log(f"检查本季更新：{work.get('title') or wid} 第{season}季")
                _sr_payload = {"ok": True, "id": wid, "season": season}
                if isinstance(_sr_task, dict) and _sr_task.get("task_id"):
                    _sr_payload["source_refresh"] = _sr_task
                    _sr_payload["source_task_id"] = _sr_task.get("task_id")
                return self._send(200, _sr_payload)
            if path == "/api/follow/source_pref":
                cfg = C.load()
                wid = str(body.get("id") or "")
                try:
                    season = int(body.get("season") or 1)
                except (TypeError, ValueError):
                    season = 1
                group = str(body.get("group") or "").strip()
                source = str(body.get("source") or "").strip()
                up = str(body.get("up") or "").strip()
                if not group:
                    return self._send(200, {"ok": False, "error": "缺少字幕组"})
                work = None
                if wid:
                    try:
                        work = (library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                                or library.catalog_entry(wid))
                    except Exception:
                        work = None
                # 拆分后的单季作品：真实季号（如第二季=2）写入结构季号 1，同时同步真实季号 key
                season = library.resolve_season_number(work or {}, season)
                keys = library.follow_season_keys(work or {}, season)
                box = {}

                def _apply_source_pref(cur):
                    prefs = dict(cur.get("source_prefs") or {})
                    wp = dict(prefs.get(wid) or {})
                    old_pref = library.follow_season_value(wp, work or {}, season)
                    selected_up = up if "up" in body else (
                        str(old_pref.get("up") or "") if isinstance(old_pref, dict) else "")
                    for key in keys:
                        pref = {"source": source, "group": group}
                        if selected_up:
                            pref["up"] = selected_up
                        wp[key] = pref
                    prefs[wid] = wp
                    cur["source_prefs"] = prefs
                    cf = cur.get("follow") or []
                    it = next((x for x in cf if str(x.get("id")) == wid), None)
                    if not it:
                        box["pending"] = True
                        return
                    sg = dict(it.get("source_groups") or {})
                    for key in keys:
                        sg[key] = group
                    it["source_groups"] = sg
                    sp = dict(it.get("source_platforms") or {})
                    for key in keys:
                        sp[key] = source
                    it["source_platforms"] = sp
                    su = dict(it.get("source_ups") or {}) if isinstance(it.get("source_ups"), dict) else {}
                    for key in keys:
                        if selected_up:
                            su[key] = selected_up
                        elif "up" in body:
                            su.pop(key, None)
                    if su:
                        it["source_ups"] = su
                    else:
                        it.pop("source_ups", None)
                    if len(library.structural_season_numbers(work or {}) or [1]) <= 1 and len(it.get("seasons") or [1]) <= 1:
                        it["source_group"] = group
                    cur["follow"] = cf

                C.update(_apply_source_pref)
                if box.get("pending"):
                    # 未追番也可以先设默认来源，追番后自动应用
                    return self._send(200, {"ok": True, "pending_follow": True,
                                            "source": source, "group": group, "season": season})
                return self._send(200, {"ok": True, "source": source, "group": group, "season": season})
            if path == "/api/follow/update":
                box = {}

                def _apply_follow_update(cur):
                    cf = cur.get("follow") or []
                    it = next((x for x in cf if str(x.get("id")) == str(body.get("id"))), None)
                    if not it:
                        box["err"] = "找不到追番"
                        return
                    if "interval_minutes" in body:
                        try:
                            iv = int(body.get("interval_minutes") or 0)
                        except Exception:
                            iv = 0
                        if iv > 0:
                            it["interval_minutes"] = iv
                        else:
                            it.pop("interval_minutes", None)
                    if "channels" in body and isinstance(body.get("channels"), list):
                        it["channels"] = body["channels"]
                    cur["follow"] = cf
                    box["it"] = it

                cfg = C.update(_apply_follow_update)
                if box.get("err"):
                    return self._send(200, {"ok": False, "error": box["err"]})
                event_checker.follow_changed("update", str(box["it"].get("id") or ""))
                return self._send(200, {"ok": True, "follow": cfg.get("follow") or []})
            if path == "/api/follow/history":
                cfg = C.load()
                wid = str(body.get("id") or "")
                # 多季/拆分记录按季存 baseline：全部清零，否则引擎优先读 season_baselines 会忽略 baseline_ep=0
                work = None
                if wid:
                    try:
                        work = (library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                                or library.catalog_entry(wid))
                    except Exception:
                        work = None
                box = {}

                def _apply_follow_history(cur):
                    cf = cur.get("follow") or []
                    it = next((x for x in cf if str(x.get("id")) == str(body.get("id"))), None)
                    if not it:
                        box["err"] = "请先开始追番，再添加历史记录"
                        return
                    it["baseline_ep"] = 0
                    it["last_check"] = 0
                    sb = it.get("season_baselines") if isinstance(it.get("season_baselines"), dict) else {}
                    _keys = set(sb.keys())
                    for x in (library.structural_season_numbers(work or {}) or []):
                        _keys.add(str(int(x)))
                    for x in (it.get("seasons") or []):
                        try:
                            _keys.add(str(int(x)))
                        except (TypeError, ValueError):
                            pass
                    if _keys:
                        it["season_baselines"] = {k: 0 for k in _keys}
                    cur["follow"] = cf
                    box["it"] = it

                cfg = C.update(_apply_follow_history)
                if box.get("err"):
                    return self._send(200, {"ok": False, "error": box["err"]})
                event_checker.follow_changed("history", wid)
                log(f"手动添加历史记录：{box['it'].get('name') or body.get('id')}")
                return self._send(200, {"ok": True, "follow": cfg.get("follow") or []})
            if path == "/api/follow/channel/add":
                wid = str(body.get("id") or "")
                ch = body.get("channel") or ""
                box = {}

                def _apply_follow_channel(cur):
                    cf = cur.get("follow") or []
                    it = next((x for x in cf if str(x.get("id")) == wid), None)
                    if not it or not ch:
                        box["err"] = "找不到追番或渠道为空"
                        return
                    it["channels"] = list(dict.fromkeys((it.get("channels") or []) + [ch]))
                    cur["follow"] = cf
                    box["it"] = it

                cfg = C.update(_apply_follow_channel)
                if box.get("err"):
                    return self._send(200, {"ok": False, "error": box["err"]})
                event_checker.follow_changed("channel", wid)
                log(f"追番 {box['it'].get('name') or wid} 追加渠道 {ch}")
                return self._send(200, {"ok": True, "follow": cfg.get("follow") or []})
            if path == "/api/jellyfin/users/create":
                cfg = C.load(); jf = cfg["jellyfin"]
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                try:
                    r = jelly.create_user(jf["url"], jf["api_key"],
                                          body.get("name") or "", body.get("password") or "")
                    if r.get("ok"):
                        try:
                            nm = (r.get("user") or {}).get("name") or (body.get("name") or "").strip()
                            pwd = body.get("password") or ""
                            if nm and pwd:
                                def _save_user_pw(cur):
                                    jf_cur = cur.setdefault("jellyfin", {})
                                    ups = dict(jf_cur.get("user_passwords") or {})
                                    ups[nm] = pwd
                                    jf_cur["user_passwords"] = ups

                                C.update(_save_user_pw)
                        except Exception:
                            pass
                        try:
                            import jf_libraries
                            names = [x[0] for x in jf_libraries.plan(
                                cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)]
                            jf_libraries.order_views(jf["url"], jf["api_key"], names)
                        except Exception:
                            pass
                        log(f"Jellyfin 新建用户 {body.get('name')}")
                    return self._send(200, r)
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/jellyfin/users/delete":
                cfg = C.load(); jf = cfg["jellyfin"]
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                try:
                    r = jelly.delete_user(jf["url"], jf["api_key"], body.get("id") or "")
                    if r.get("ok"):
                        log(f"Jellyfin 删除用户 {body.get('name') or body.get('id')}")
                    return self._send(200, r)
                except Exception as e:              # noqa: BLE001
                    return self._send(200, {"ok": False, "error": str(e)[:160]})
            if path == "/api/jellyfin/segments/scan":
                cfg = C.load(); jf = cfg.get("jellyfin") or {}
                if not (jf.get("url") and jf.get("api_key")):
                    return self._send(200, {"ok": False, "error": "未配置 Jellyfin"})
                t = jelly.task_by_key(jf["url"], jf["api_key"], "MediaSegments")
                if not t:
                    return self._send(200, {"ok": False, "error": "找不到媒体分段扫描任务"})
                r = jelly.run_task(jf["url"], jf["api_key"], t["Id"])
                log(f"触发媒体分段扫描 {t.get('Name')} → {r}")
                return self._send(200, {"ok": r.get("ok"), "task": t.get("Name"), **r})
            if path == "/api/jellyfin/refresh":
                cfg = C.load(); jf = cfg["jellyfin"]
                return self._send(200, jelly.refresh_all(jf["url"], jf["api_key"]))
            if path == "/api/follow":
                cfg = C.load()
                f = cfg.get("follow") or []
                item = body.get("item") or body
                if item.get("id") and not any(str(x.get("id")) == str(item["id"]) for x in f):
                    if _follow_error := follow_ops.follow_preflight(cfg):
                        return self._send(200, {"ok": False, "error": _follow_error})

                def _apply_follow_upsert(cur):
                    cf = cur.get("follow") or []
                    if item.get("id") and not any(str(x.get("id")) == str(item["id"]) for x in cf):
                        cf.append(item)
                    cur["follow"] = cf

                cfg = C.update(_apply_follow_upsert)
                follow_ops.schedule_user_library_refresh(log=log)
                if item.get("id"):
                    event_checker.follow_changed("update", str(item["id"]))
                return self._send(200, {"ok": True, "follow": cfg.get("follow") or []})
            if path == "/api/follow/remove":
                wid = str(body.get("id") or "")
                box = {}

                def _apply_follow_remove(cur):
                    old = cur.get("follow") or []
                    box["removed"] = next((x for x in old
                                           if str((x or {}).get("id")) == wid), {})
                    cur["follow"] = [x for x in old if str(x.get("id")) != wid]

                cfg = C.update(_apply_follow_remove)
                removed = box.get("removed") or {}
                event_checker.follow_changed("remove", wid)
                follow_ops.cancel_favorite_transfer(wid)
                if wid:
                    try:
                        follow_ops.notify_follow_removed(
                            wid, log=log, rel=str((removed or {}).get("path") or ""))
                    except Exception as exc:              # noqa: BLE001
                        log(f"移除追番局部刷新失败：{str(exc)[:120]}")
                follow_ops.schedule_user_library_refresh(log=log)
                return self._send(200, {"ok": True, "follow": cfg.get("follow") or []})
            if path == "/api/notifications/read":
                if body.get("all"):
                    notify.mark_read(all_=True)
                else:
                    ids = body.get("ids") or ([body.get("id")] if body.get("id") else [])
                    notify.mark_read(ids=ids)
                return self._send(200, {"ok": True, **notify.snapshot()})
            if path == "/api/builtin/ignore":
                wid = str(body.get("id") or "").strip()
                if not wid:
                    return self._send(200, {"ok": False, "error": "缺 id"})
                box = {}

                def _apply_ignored(cur):
                    ig = list(cur.get("ignored_builtin") or [])
                    if body.get("ignore", True):
                        if wid not in ig:
                            ig.append(wid)
                    else:
                        ig = [x for x in ig if x != wid]
                    cur["ignored_builtin"] = ig
                    box["ig"] = ig

                C.update(_apply_ignored)
                return self._send(200, {"ok": True, "ignored": box["ig"]})
            if path == "/api/notify/channels/add":
                typ = str(body.get("type") or "").strip()
                if typ not in ("webhook", "bark", "telegram"):
                    return self._send(200, {"ok": False, "error": "不支持的类型"})
                ch = {"id": "ch_" + str(int(time.time() * 1000)), "type": typ}
                if typ in ("webhook", "bark"):
                    ch["url"] = str(body.get("url") or "").strip()
                    if not ch["url"]:
                        return self._send(200, {"ok": False, "error": "请填写地址"})
                else:
                    ch["token"] = str(body.get("token") or "").strip()
                    ch["chat"] = str(body.get("chat") or "").strip()
                    if not (ch["token"] and ch["chat"]):
                        return self._send(200, {"ok": False, "error": "请填写 token 和 chat id"})
                box = {}

                def _apply_channel_add(cur):
                    ncfg = cur.get("notify") or {}
                    chans = list(ncfg.get("channels") or []) + [ch]
                    ncfg["enabled"] = True
                    ncfg["channels"] = chans
                    cur["notify"] = ncfg
                    box["chans"] = chans

                C.update(_apply_channel_add)
                return self._send(200, {"ok": True, "channels": box["chans"]})
            if path == "/api/notify/channels/remove":
                cid = str(body.get("id") or "")
                box = {}

                def _apply_channel_remove(cur):
                    ncfg = cur.get("notify") or {}
                    chans = [x for x in (ncfg.get("channels") or []) if x.get("id") != cid]
                    ncfg["channels"] = chans
                    cur["notify"] = ncfg
                    box["chans"] = chans

                C.update(_apply_channel_remove)
                return self._send(200, {"ok": True, "channels": box["chans"]})
            if path == "/api/meta/migrate":
                src = str(body.get("from") or "").strip()
                dst = str(body.get("to") or "").strip()
                if dst and ML.is_managed_path(dst):
                    return self._send(200, {"ok": False, "error": "内置元数据目录（/data/builtin_meta）不能作为目标目录"})
                if not src or not dst or src == dst:
                    return self._send(200, {"ok": False, "error": "源/目标目录无效"})
                if not os.path.isdir(src):
                    return self._send(200, {"ok": False, "error": "源目录不存在"})
                if MIGRATE_STATE.get("running"):
                    return self._send(200, {"ok": False, "error": "已有复制任务在运行"})
                def _copy_bg():
                    import shutil as _sh
                    MIGRATE_STATE.update(running=True, from_=src, to=dst, copied=0, error="", done=False)
                    try:
                        os.makedirs(dst, exist_ok=True)
                        for root, dirs, files in os.walk(src):
                            rel = os.path.relpath(root, src)
                            tdir = dst if rel == "." else os.path.join(dst, rel)
                            os.makedirs(tdir, exist_ok=True)
                            for f in files:
                                if f == ".chaseanime_library_cache.json":
                                    continue
                                sp = os.path.join(root, f)
                                dp = os.path.join(tdir, f)
                                try:
                                    if os.path.exists(dp) and os.path.getsize(dp) == os.path.getsize(sp):
                                        continue
                                    _sh.copy2(sp, dp)
                                    MIGRATE_STATE["copied"] = MIGRATE_STATE.get("copied", 0) + 1
                                except Exception:
                                    pass
                        MIGRATE_STATE["done"] = True
                    except Exception as e:
                        MIGRATE_STATE["error"] = str(e)[:200]
                    finally:
                        MIGRATE_STATE["running"] = False
                threading.Thread(target=_copy_bg, daemon=True).start()
                return self._send(200, {"ok": True, "started": True, "from": src, "to": dst})
            if path == "/api/notifications/test":
                delivery = {}
                r = notify.push("测试通知", "这是一条来自 Anifin 的测试通知", kind="test", delivery=delivery)
                return self._send(200, {"ok": all(delivery.values()), "entry": r, "delivery": delivery})
            if path == "/api/meta/refresh_batch":
                ids = body.get("ids") or []
                if not isinstance(ids, list) or not ids:
                    return self._send(200, {"ok": False, "error": "缺少 ids"})
                cfg = C.load(); meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
                newjob = metajobs.start("batch_refresh", f"历史季度元数据（{len(ids)} 部）", total=len(ids))
                if not newjob:
                    return self._send(200, {"ok": False, "error": "已有元数据任务在运行，请稍后"})
                jid = newjob["id"]

                def _bbg():
                    try:
                        allw = library.scan(meta)
                        byid = {str(x.get("id")): x for x in allw}
                        for wid in ids:
                            if not metajobs.check(jid):
                                break
                            w = byid.get(str(wid))
                            if not w or not w.get("path"):
                                metajobs.add_result(jid, (w or {}).get("title") or str(wid), "skip", "无本地目录")
                                continue
                            root = meta if os.path.isdir(os.path.join(meta, w["path"])) else ML.META_ROOT
                            st, note = meta_refresh.refresh_work(ML.USER_LAYER_ROOT, w["path"], log=log,
                                                                 fallback_dir=ML.META_ROOT)
                            metajobs.add_result(jid, w.get("title") or str(wid), st, note)
                        metajobs.finish(jid, error="已取消" if metajobs.was_cancelled(jid) else "")
                        ML.request_view_reload(wait=True, log=log)
                        try:
                            library.invalidate()
                        except Exception:
                            pass
                        try:
                            import jf_refresh
                            jf_refresh.flush_now("meta_refresh_batch")
                        except Exception:
                            pass
                    except Exception as e:          # noqa: BLE001
                        metajobs.finish(jid, error=str(e)[:200])

                threading.Thread(target=_bbg, daemon=True).start()
                return self._send(200, {"ok": True, "started": True})
            if path == "/api/work/sources/refresh":
                wid = str(body.get("id") or body.get("work_id") or "")
                if not wid:
                    return self._send(200, {"ok": False, "error": "缺 id"})
                season = body.get("season")
                try:
                    season = int(season) if season not in (None, "") else None
                except (TypeError, ValueError):
                    season = None
                r = source_refresh.start_refresh(wid, season=season, log=log)
                return self._send(200, r)
            if path == "/api/work/verify_episode":
                wid = str(body.get("id") or body.get("work_id") or "")
                try:
                    season = int(body.get("season") or 1)
                    episode = int(body.get("ep") or body.get("episode") or 0)
                except (TypeError, ValueError):
                    return self._send(400, {"ok": False, "error": "无效的季/集号"})
                cfg = C.load()
                work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid)
                if not work:
                    work = library.catalog_entry(wid)
                if not work:
                    return self._send(404, {"ok": False, "error": "找不到这个作品"})
                import strm_verify
                started = strm_verify.request_episode(cfg, work, season, episode)
                return self._send(200, {"ok": True, "started": started,
                                        "status": strm_verify.episode_status(work, season, episode)})
            if path == "/api/work/download_source":
                cfg = C.load()
                wid = str(body.get("id") or "")
                try:
                    season = int(body.get("season") or 1)
                except (TypeError, ValueError):
                    season = 1
                r = video_manager.VideoManager(cfg).download_source_season(
                    wid, season=season,
                    source=str(body.get("source") or ""), group=str(body.get("group") or ""), log=log)
                if r.get("ok"):
                    event_checker.download_requested("download_source", work_id=wid,
                                                     season=season, follow_check=False)
                return self._send(200, r)
            if path == "/api/work/download_episode":
                cfg = C.load()
                wid = str(body.get("id") or "")
                try:
                    season = int(body.get("season") or 1)
                    episode = int(body.get("ep") or 1)
                except (TypeError, ValueError):
                    return self._send(400, {"ok": False, "error": "无效的集号"})
                if body.get("retry"):
                    r = video_manager.VideoManager(cfg).retry_failed_download(
                        wid, season=season, episode=episode, log=log,
                        work_index=_download_work_index(cfg))
                else:
                    r = video_manager.VideoManager(cfg).enqueue_trial_episode(
                        wid, season=season, episode=episode, log=log, trial=False)
                if r.get("ok") and not r.get("refreshing"):
                    event_checker.download_requested("download_episode", work_id=wid,
                                                     season=season, ep=episode,
                                                     follow_check=False)
                return self._send(200, r)
            if path == "/api/work/complete_season":
                cfg = C.load()
                wid = str(body.get("id") or "")
                try:
                    season = int(body.get("season") or 1)
                except (TypeError, ValueError):
                    season = 1
                work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid) or library.catalog_entry(wid)
                if not work:
                    return self._send(200, {"ok": False, "error": "找不到作品"})
                eps = []
                for s0 in work.get("seasons") or []:
                    if int(s0.get("season") or 1) != season:
                        continue
                    for e0 in s0.get("episodes") or s0.get("eps") or []:
                        try:
                            eps.append(int(e0.get("ep") if isinstance(e0, dict) else e0))
                        except (TypeError, ValueError):
                            pass
                if not eps:
                    eps = [1]
                result = video_manager.VideoManager(cfg).enqueue_trial_season(
                    wid, season=season, episodes=sorted(set(eps)), log=log)
                if result.get("queued"):
                    event_checker.download_requested("complete_season", work_id=wid,
                                                     season=season, follow_check=False)
                return self._send(200, result)
            if path == "/api/meta/refresh_work":
                wid = str(body.get("id") or "")
                cfg = C.load()
                meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
                w = next((x for x in library.scan(meta) if str(x.get("id")) == wid), None)
                if not w or not w.get("path"):
                    return self._send(200, {"ok": False, "error": "找不到该作品（没有本地目录）"})
                job = metajobs.start("work_refresh", w.get("title") or wid, total=1)
                if not job:
                    return self._send(200, {"ok": False, "error": "已有元数据任务在运行，请稍后"})
                jid = job["id"]

                def _wbg():
                    try:
                        root = meta if os.path.isdir(os.path.join(meta, w["path"])) else ML.META_ROOT
                        st, note = meta_refresh.refresh_work(ML.USER_LAYER_ROOT, w["path"], log=log,
                                                             fallback_dir=ML.META_ROOT)
                        metajobs.add_result(jid, w.get("title") or wid, st, note)
                        metajobs.finish(jid, error="" if st == "ok" else note)
                        ML.request_view_reload(wait=True, log=log)
                        try:
                            library.invalidate()
                        except Exception:
                            pass
                        if st == "ok":
                            try:
                                import jf_refresh
                                jf_refresh.flush_now("meta_refresh")
                            except Exception:
                                pass
                        log(f"单部元数据刷新 {w.get('title')}: {st} {note}")
                    except Exception as e:          # noqa: BLE001
                        metajobs.finish(jid, error=str(e)[:200])

                threading.Thread(target=_wbg, daemon=True).start()
                return self._send(200, {"ok": True, "started": True})
            if path.startswith("/api/"):
                return self._send(404, {"ok": False, "error": "no such api"})
            self.send_error(404)
        except Exception as e:                      # noqa: BLE001
            log(f"POST {path} err {e}")
            self._send(500, {"ok": False, "error": str(e)[:200]})

    def do_HEAD(self):
        if self.path.startswith("/v/signed/"):
            return self.do_GET()
        if self.path.startswith("/v/local/"):
            return self.do_GET()
        if self.path.startswith("/v/placeholder/"):
            return self.do_GET()
        if self.path.startswith("/v/test302/"):
            return self.do_GET()
        if self.path.startswith("/v/"):
            return proxy.handle_request(self, urllib.parse.urlparse(self.path).path[3:])
        if self.path.startswith("/jellyfin"):
            return jfproxy.proxy(self)
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html", "/icon.png", "/favicon.ico", "/api/state"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if path in ("/", "/index.html")
                             else ("image/png" if path in ("/icon.png", "/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png")
                                   else "application/json; charset=utf-8"))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(404)

    def do_PUT(self):
        if self.path.startswith("/jellyfin"):
            return jfproxy.proxy(self)
        self.send_error(404)

    def do_DELETE(self):
        if self.path.startswith("/jellyfin"):
            return jfproxy.proxy(self)
        self.send_error(404)

    def log_message(self, *a):
        pass


def _wait_jellyfin(url, timeout=300):
    """等 Jellyfin 某地址可用"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            return jelly.public_info(url)
        except Exception:
            time.sleep(4)
    return None


_JF_SETUP_DONE = threading.Event()
_LAYOUT_READY = threading.Event()
_STARTUP = {"state": "initializing", "error": ""}


def _find_jellyfin_base(hint, timeout=60):
    """快速双向探测：JF 可能在根路径（BaseUrl 为空）或 /jellyfin（BaseUrl=/jellyfin）"""
    hint = hint.rstrip("/")
    cands = [hint + "/jellyfin", hint] if not hint.endswith("/jellyfin") else [hint]
    t0 = time.time()
    while time.time() - t0 < timeout:
        for cand in cands:
            try:
                info = jelly.public_info(cand)
                if isinstance(info, dict) and info.get("Version"):
                    return cand, info
            except Exception:
                pass
        time.sleep(1)
    return cands[-1], None


def jelly_autosetup():
    """全托管内嵌 Jellyfin：自动初始化（向导/管理员/BaseUrl=/jellyfin/媒体库）"""
    hint = os.environ.get("CHASEANIME_JELLYFIN_HINT", "").strip()
    if not hint:
        _JF_SETUP_DONE.set()
        return
    for attempt in range(5):
        try:
            _jelly_autosetup_inner(hint)
            break
        except Exception as e:                  # noqa: BLE001
            log(f"内嵌 Jellyfin 自动初始化失败，第 {attempt + 1} 次 {str(e)[:120]}")
            if attempt < 4:
                time.sleep(15)
    _JF_SETUP_DONE.set()


def _jelly_autosetup_inner(hint):
    hint = hint.rstrip("/")
    base, info = _find_jellyfin_base(hint, timeout=timing.seconds("startup_seconds"))
    jfproxy.set_upstream_base(base)
    log(f"内嵌 Jellyfin 探测 base={base} wizard={None if info is None else info.get('StartupWizardCompleted')}")
    wiz_ok = True
    if info is not None and not info.get("StartupWizardCompleted"):
        cfg = C.load()
        jf = cfg.get("jellyfin") or {}
        admin = jf.get("admin_user") or "anifin"
        pwd = jf.get("admin_password") or secrets.token_urlsafe(9)
        try:
            r = jelly.setup_wizard(base, ui_culture="zh-CN", country="CN", language="zh",
                                   admin_name=admin, admin_password=pwd)
            wiz_ok = bool(r.get("ok"))
            C.patch({"jellyfin": {"admin_user": admin, "admin_password": pwd}})
            log(f"内嵌 Jellyfin 初始化完成 管理员={admin} 结果={r}")
        except Exception as e:                  # noqa: BLE001
            wiz_ok = False
            log(f"内嵌 Jellyfin 初始化失败 {str(e)[:120]}")

    # 1.5) 把配置里的 jellyfin.url 对齐到实际可用的 base；不再动态改 BaseUrl（改完需重启容器才生效，会打断）
    cfg_u = C.load()
    cur_u = str((cfg_u.get("jellyfin") or {}).get("url") or "").rstrip("/")
    if base and cur_u.rstrip("/") != base.rstrip("/"):
        C.patch({"jellyfin": {"url": base}})
        log(f"jellyfin.url 对齐为 {base}")
    jf_u = (C.load().get("jellyfin") or {})
    key = jf_u.get("api_key") or ""
    # 首次启动通过 Jellyfin 自身的 API 创建密钥，避免并发写入其 SQLite 数据库。
    if not key or not jelly.ping(base, key).get("ok"):
        key = ""
        for attempt in range(12):
            auth = jelly.authenticate(base, jf_u.get("admin_user") or "anifin",
                                     jf_u.get("admin_password") or "")
            if auth.get("ok") and auth.get("token"):
                result = jelly.ensure_api_key(base, auth["token"])
                if result.get("ok"):
                    key = result["key"]
                    C.patch({"jellyfin": {"api_key": key}})
                    log("Jellyfin Anifin API Key 已就绪")
                    break
            time.sleep(5)
        if not key:
            raise RuntimeError("无法通过 Jellyfin API 获取 Anifin 密钥，请检查管理员登录")

    admin_ready = False
    # 2) 确保管理员账号与密码可用（持久化卷里已有用户但 app 配置丢了密码时，用 API Key 重置）
    failures = []
    try:
        jf2 = C.load().get("jellyfin") or {}
        admin_u = jf2.get("admin_user") or "anifin"
        admin_p = jf2.get("admin_password") or ""
        ok_auth = False
        if admin_p:
            r_a = jelly.authenticate(base, admin_u, admin_p)
            ok_auth = bool(r_a.get("ok"))
        admin_ready = ok_auth
        if not ok_auth and key:
            newp = admin_p or secrets.token_urlsafe(9)
            r_e = jelly.ensure_admin(base, key, admin_u, newp)
            if r_e.get("ok"):
                admin_ready = True
                C.patch({"jellyfin": {"admin_user": admin_u, "admin_password": newp}})
                log(f"内嵌 Jellyfin 管理员已就绪: {admin_u} (重置={r_e.get('reset')} 新建={r_e.get('created')})")
            else:
                log(f"内嵌 Jellyfin 管理员修复失败 {str(r_e)[:120]}")
    except Exception as e:                          # noqa: BLE001
        log(f"管理员检查异常 {str(e)[:100]}")

    # 2.1) 若首次向导仍未标记完成（如 Startup/User 时序失败但管理员已由 API 建好），补一个 Complete
    try:
        info2 = jelly.public_info(base)
        if admin_ready and not (info2 or {}).get("StartupWizardCompleted"):
            r_c = jelly.complete_wizard(base)
            log(f"内嵌 Jellyfin 补全向导 Complete → {r_c}")
    except Exception as e:                          # noqa: BLE001
        log(f"补全向导异常 {str(e)[:100]}")

    # 2.1) 关闭内嵌 Jellyfin 所有用户的服务端转码（与自建实例一致，只直出视频流）
    try:
        r_t = jelly.disable_transcoding(base, key)
        log(f"内嵌 Jellyfin 禁用转码 → {r_t}")
    except Exception as e:                          # noqa: BLE001
        log(f"禁用 Jellyfin 转码异常 {str(e)[:100]}")

    # 2.5) 服务器名字统一为应用名 anifin
    try:
        jf2 = (C.load().get("jellyfin") or {})
        if jf2.get("url") and jf2.get("api_key"):
            r = jelly.set_server_name(jf2["url"], jf2["api_key"], "anifin")
            log(f"设置 Jellyfin ServerName=anifin → {r}")
    except Exception as e:                        # noqa: BLE001
        log(f"设置 ServerName 失败 {str(e)[:80]}")

    # 3) 建媒体库
    try:
        cfg = C.load()
        jf = cfg.get("jellyfin") or {}
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        jf_url, jf_key = jf.get("url") or "", jf.get("api_key") or ""
        if jf_url and jf_key:
            _sync_metadata_libraries()
    except Exception as e:                      # noqa: BLE001
        log(f"建库异常 {str(e)[:80]}")
        failures.append("媒体库")
    if failures:
        raise RuntimeError("媒体库初始化失败 " + ", ".join(failures))


def sync_builtin_meta_visible():
    """初始化三个元数据目录：共享卷内建副本、/data/meta 季度软链、user meta 三级目录。"""
    try:
        cfg = C.load()
        r = ML.ensure_layout(cfg, log=log)
        vl = VL.ensure_video_layout(cfg, log=log)
        library.revalidate(r.get("user_root") or (cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT))
        log(f"元数据目录布局就绪 user_meta={r.get('user_root')} builtin={r.get('builtin')} meta={r.get('meta_error') or 'ok'}")
        log(f"视频存储目录布局 {'未设置' if not vl.get('configured') else ('就绪' if vl.get('ok') else '失败')} root={vl.get('root') or '(未设置)'} cats={','.join(vl.get('categories') or [])}")
        return bool(r.get("builtin", {}).get("ok") and not r.get("meta_error"))
    except Exception as e:                          # noqa: BLE001
        log(f"初始化元数据目录失败 {str(e)[:160]}")
        return False


def _startup_jelly_refresh_succeeded(result):
    """A running scan already satisfies startup; an unknown state does not."""
    result = result if isinstance(result, dict) else {}
    return bool(result.get("ok"))


def initialize_background():
    # HTTP 服务先启动，元数据服务可能仍在复制内建数据。
    if os.environ.get("ANIFIN_STANDALONE") != "1":
        try:
            r = meta_git.ensure_image_base(log=log)
            if r.get("reset"):
                log("检测到镜像元数据基座变化，已重置官方增量层")
        except Exception as e:                      # noqa: BLE001
            log(f"检查元数据 git 基座失败: {str(e)[:120]}")
    marker = os.path.join("/data/.anifin-overlay", ".indexed-" + os.environ.get("ANIFIN_BUILTIN_VERSION", os.path.basename(ML.BUILTIN_ROOT)))
    needs_refresh = not os.path.isfile(marker)
    while not sync_builtin_meta_visible():
        _STARTUP.update(state="retrying", error="元数据准备失败，正在重试")
        time.sleep(2)
    _STARTUP.update(state="ready", error="")
    _LAYOUT_READY.set()
    def _cleanup_history_bg():
        try:
            cfg0 = C.load()
            n = _cleanup_ghost_history(cfg0, _download_work_index(cfg0))
            if n:
                log(f"启动清理幽灵下载记录：{n} 条")
        except Exception as exc:                  # noqa: BLE001
            log(f"清理幽灵下载记录失败：{str(exc)[:100]}")
    def _prewarm_library():
        try:
            _library_home_payload(C.load())
        except Exception:
            pass
    def _prewarm_quarters():
        try:
            seasons.list_quarters(C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT)
        except Exception:
            pass
    try:
        threading.Thread(target=_cleanup_history_bg, daemon=True).start()
    except Exception:
        pass
    try:
        threading.Thread(target=_prewarm_library, daemon=True).start()
    except Exception:
        pass
    try:
        threading.Thread(target=_prewarm_quarters, daemon=True).start()
    except Exception:
        pass
    try:
        placeholder.hls_prewarm_async()
    except Exception as exc:                          # noqa: BLE001
        log(f"启动 HLS 提示分片预热失败: {str(exc)[:120]}")
    try:
        threading.Thread(target=meta_storage.image_cache_summary, daemon=True).start()
    except Exception:
        pass
    # 详情页零网盘（B09）：.strm 核验只在这里的后台 worker + 定时 sweep 里跑。
    try:
        import strm_verify
        strm_verify.start(log_fn=log)
    except Exception as exc:                          # noqa: BLE001
        log(f"启动 .strm 核验后台任务失败：{str(exc)[:120]}")
    try:
        event_checker.start(log=log)
    except Exception as exc:                          # noqa: BLE001
        log(f"事件检查器启动失败：{str(exc)[:120]}")
    # 内嵌 Jellyfin 由同一容器并发启动；先等待并完成初始化，避免首次启动时
    # 127.0.0.1:8096 Connection refused。
    jelly_autosetup()
    if needs_refresh:
        jf = C.load().get("jellyfin") or {}
        if jf.get("url") and jf.get("api_key"):
            for attempt in range(5):
                try:
                    result = jelly.refresh_all(jf["url"], jf["api_key"])
                    if not _startup_jelly_refresh_succeeded(result):
                        log("元数据已准备，但 Jellyfin 刷新未确认成功："
                            + str(result.get("reason") or result.get("error") or "unknown")[:100])
                        if attempt < 4:
                            time.sleep(5)
                        continue
                    log("元数据准备完成，Jellyfin 刷新已请求或已有扫描运行")
                    try:
                        with open(marker, "w", encoding="utf-8") as f:
                            f.write("ready")
                    except OSError as e:
                        log(f"保存媒体库刷新标记失败: {e}")
                    break
                except Exception as e:
                    log(f"元数据就绪后刷新 Jellyfin 失败: {str(e)[:100]}")
                    time.sleep(5)

def main():
    port = int(os.environ.get("CHASEANIME_PORT", "8787"))
    server = ThreadingHTTPServer(("0.0.0.0", port), H)
    log(f"anifin 启动 → http://0.0.0.0:{port}")
    threading.Thread(target=initialize_background, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
