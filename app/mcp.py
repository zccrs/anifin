"""Anifin MCP server（Streamable HTTP / JSON-RPC 2.0，无状态）。

挂载点：POST /mcp
支持方法：initialize / tools/list / tools/call / ping
"""
import datetime
import gzip
import json
import os
import threading
import time
import urllib.parse
import uuid

import config as C
import engine
import event_checker
import video_manager
import jelly
import library
import notify
import seasons
import video_store
import meta_layout as ML

HERE = os.path.dirname(os.path.abspath(__file__))
_PLOT_ZH = {"mt": 0, "map": {}}
PROTO = "2025-03-26"


def _log(msg):
    print("[mcp] %s" % msg, flush=True)


def _meta():
    return C.load().get("meta_dir") or ML.DEFAULT_USER_ROOT


def _plot_zh():
    p = os.path.join(HERE, "data", "plot_zh.json.gz")
    if not os.path.exists(p):
        return {}
    try:
        mt = os.path.getmtime(p)
        if _PLOT_ZH.get("mt") != mt:
            _PLOT_ZH["mt"] = mt
            _PLOT_ZH["map"] = json.loads(gzip.open(p, "rb").read())
    except Exception:
        pass
    return _PLOT_ZH.get("map") or {}


def _light(w):
    return {"id": w.get("id"), "title": w.get("title"), "year": w.get("year"),
            "rating": w.get("rating"), "episodes": w.get("episodes"),
            "library": w.get("library"), "local": bool(w.get("local")),
            "has_poster": bool(w.get("has_poster") or w.get("poster")),
            "quality": w.get("quality") or [], "groups": w.get("groups") or []}


def _merge_engine_save(before, after):
    try:
        cur = C.load()
        changed = {k: v for k, v in after.items()
                   if k not in ("follow", "tasks", "history") and before.get(k) != v}
        for k in ("follow", "tasks", "history"):
            if before.get(k) != after.get(k):
                cur[k] = after.get(k)
        cur.update(changed)
        C.save(cur)
    except Exception as e:  # noqa: BLE001
        _log("merge save err %s" % str(e)[:120])


def _translation_stats(works):
    try:
        import translations as TR
        return TR.stats(works)
    except Exception as e:                          # noqa: BLE001
        return {"error": str(e)[:120]}


# ---------------- 观看历史 / 小龙猫推荐 ----------------
_WATCH_TTL_SECONDS = 300
# 注意顺序：/media/anif/user-library/ 这类具体层必须先于通用的 /media/anif/
_WATCH_PATH_PREFIXES = ("/media/anif/meta-view/", "/media/anif/quarter-library/",
                        "/media/anif/meta/", "/media/anif/user_meta/",
                        "/media/anif/user-meta/", "/media/anif/user-library/",
                        "/media/anif/builtin_meta/", "/media/anif/", "/data/meta-view/",
                        "/data/quarter-library/", "/data/meta/", "/data/user-library/",
                        "/data/user_meta/", "/data/")
_WATCH_TICKS_PER_MINUTE = 600000000.0
_WATCH_RUNTIME_BUDGET = 24
_WATCH_RUNTIME_WORKERS = 6
_WATCH_RUNTIME_TIMEOUT = 8
_WATCH_RUNTIME_RETRY = 86400


def _watch_share_enabled(cfg=None):
    cfg = cfg if cfg is not None else C.load()
    return (cfg.get("assistant") or {}).get("share_watch_history") is not False


def _watch_denied():
    return {"ok": False, "shared": False,
            "error": "用户未允许共享观看历史/观看时长/偏好给小龙猫，请在 Anifin 设置 → 小龙猫联动中开启「允许小龙猫读取我的观看历史与偏好」"}


def _int_ticks(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _ticks_minutes(ticks):
    return _int_ticks(ticks) / _WATCH_TICKS_PER_MINUTE


def _parse_watch_ts(value):
    s = str(value or "").strip()
    if not s:
        return 0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def _ts_watch_iso(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts), tz=datetime.timezone.utc).isoformat()
    except Exception:
        return ""


def _watch_rel_path(path):
    p = str(path or "").replace("\\", "/")
    for pref in _WATCH_PATH_PREFIXES:
        if p.startswith(pref):
            rel = p[len(pref):].strip("/")
            if "quarter-library" in pref:
                try:
                    import jf_libraries
                    rel = jf_libraries.quarter_rel_to_real(rel)
                except Exception:
                    pass
            return rel
    if "/media/anif/" in p:
        rel = p.split("/media/anif/", 1)[1].strip("/")
        if rel.startswith("quarter-library/"):
            try:
                import jf_libraries
                rel = jf_libraries.quarter_rel_to_real(rel[len("quarter-library/"):])
            except Exception:
                pass
        return rel
    return ""


def _watch_works(cfg):
    meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        works, _ = library.merged(meta)
    except Exception:
        try:
            works = library.catalog()
        except Exception:
            works = []
    by_path = {}
    for w in works or []:
        if not isinstance(w, dict):
            continue
        p = str(w.get("path") or "").strip("/")
        if p:
            by_path[p] = w
    # 用户在首页忽略/隐藏（ignored_builtin）的作品不在 merged 里，但真实观看记录仍要能对上作品
    try:
        local, _ = library.ensure(meta)
        for w in local or []:
            if not isinstance(w, dict):
                continue
            p = str(w.get("path") or "").strip("/")
            if p and p not in by_path:
                by_path[p] = w
    except Exception:
        pass
    entries = list(by_path.items())
    entries.sort(key=lambda x: len(x[0]), reverse=True)
    return entries


def _watch_match_work(entries, path):
    rel = _watch_rel_path(path)
    if not rel:
        return None
    for p, w in entries:
        if rel == p or rel.startswith(p + "/"):
            return w
    return None


def _jf_users(base, token):
    code, data = jelly._req(base.rstrip("/") + "/Users", token)
    if code and int(code) >= 400:
        raise RuntimeError("媒体服务用户列表返回 HTTP %s" % code)
    return [u for u in (data or []) if isinstance(u, dict) and u.get("Id")]


def _pick_watch_user(base, token, cfg, requested=""):
    users = _jf_users(base, token)
    if not users:
        raise RuntimeError("没有可用的媒体服务用户")
    req = str(requested or "").strip()
    if req:
        for u in users:
            if str(u.get("Id")) == req or str(u.get("Name")) == req:
                return str(u.get("Id")), str(u.get("Name") or "")
    jf = cfg.get("jellyfin") or {}
    prefer = str(jf.get("user_id") or jf.get("admin_user") or "").strip()
    if prefer:
        for u in users:
            if str(u.get("Id")) == prefer or str(u.get("Name")) == prefer:
                return str(u.get("Id")), str(u.get("Name") or "")
    for u in users:
        if ((u.get("Policy") or {}).get("IsAdministrator")):
            return str(u.get("Id")), str(u.get("Name") or "")
    return str(users[0].get("Id")), str(users[0].get("Name") or "")


def _jf_watch_pages(base, token, uid, endpoint="", extra=None, page_size=200, max_pages=25):
    root = base.rstrip("/") + "/Users/" + urllib.parse.quote(str(uid))
    suffix = "/" + endpoint.strip("/") if endpoint else "/Items"
    q0 = {
        "Recursive": "true", "IncludeItemTypes": "Episode,Movie",
        "Fields": "Path,RunTimeTicks,SeriesName,SeriesId,ParentIndexNumber,IndexNumber,ProviderIds,Genres,ProductionYear",
        "EnableImages": "false", "EnableTotalRecordCount": "false",
        "EnableUserData": "true", "Limit": page_size,
    }
    if extra:
        q0.update(extra)
    out = []
    start = 0
    for _ in range(max_pages):
        q = dict(q0, StartIndex=start)
        code, data = jelly._req(f"{root}{suffix}?{urllib.parse.urlencode(q)}", token)
        if code and int(code) >= 400:
            raise RuntimeError("媒体服务观看历史返回 HTTP %s" % code)
        items = (data or {}).get("Items") if isinstance(data, dict) else None
        if not items:
            break
        out.extend(x for x in items if isinstance(x, dict))
        if len(items) < page_size:
            break
        start += len(items)
    return out


def _watch_runtime_cache_file():
    cfgp = str(getattr(C, "CFG_PATH", "") or os.environ.get("CHASEANIME_CFG", "/data/config.json"))
    return os.path.join(os.path.dirname(cfgp) or "/data", "watch_runtime_cache.json")


def _load_watch_runtime_cache():
    try:
        with open(_watch_runtime_cache_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_watch_runtime_cache(data):
    try:
        p = _watch_runtime_cache_file()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:
        pass


def _jf_item_runtime(base, token, uid, item_id):
    """单条 PlaybackInfo 取真实时长（.strm 在列表接口常缺 RunTimeTicks）。"""
    try:
        url = "%s/Items/%s/PlaybackInfo?UserId=%s" % (
            base.rstrip("/"), urllib.parse.quote(str(item_id)), urllib.parse.quote(str(uid)))
        code, info = jelly._req(url, token, timeout=_WATCH_RUNTIME_TIMEOUT)
    except Exception:
        return 0
    if code and int(code) >= 400:
        return 0
    for ms in ((info or {}).get("MediaSources") or []):
        if isinstance(ms, dict):
            t = _int_ticks(ms.get("RunTimeTicks"))
            if t > 0:
                return t
    return _int_ticks((info or {}).get("RunTimeTicks"))


def _watch_fill_runtime(base, token, uid, items):
    """播放过的条目若缺 RunTimeTicks，按需调 PlaybackInfo 补全时长（带本地缓存与条数上限）。"""
    cache = _load_watch_runtime_cache()
    now = int(time.time())
    todo = []
    for it in items or []:
        if not isinstance(it, dict) or _int_ticks(it.get("RunTimeTicks")) > 0:
            continue
        ud = it.get("UserData")
        if not isinstance(ud, dict):
            ud = {}
        played = bool(ud.get("Played")) or _int_ticks(ud.get("PlayCount")) > 0
        iid = str(it.get("Id") or "")
        if not played or not iid:
            continue
        rec = cache.get(iid) if isinstance(cache.get(iid), dict) else None
        if rec:
            t = _int_ticks(rec.get("ticks"))
            if t > 0:
                it["RunTimeTicks"] = t
                continue
            if now - int(rec.get("ts") or 0) < _WATCH_RUNTIME_RETRY:
                continue
        todo.append(iid)
    if not todo:
        return items
    changed = False
    target = todo[:_WATCH_RUNTIME_BUDGET]
    try:
        import concurrent.futures as _cf
        with _cf.ThreadPoolExecutor(max_workers=_WATCH_RUNTIME_WORKERS) as ex:
            futs = {ex.submit(_jf_item_runtime, base, token, uid, iid): iid for iid in target}
            for fut in _cf.as_completed(futs):
                iid = futs[fut]
                try:
                    t = _int_ticks(fut.result())
                except Exception:
                    t = 0
                cache[iid] = {"ticks": t, "ts": now}
                changed = True
    except Exception as exc:                        # noqa: BLE001
        _log("watch runtime fill failed: %s" % str(exc)[:120])
    if changed:
        if len(cache) > 4000:
            keep = sorted(cache.items(), key=lambda kv: -int((kv[1] or {}).get("ts") or 0))[:3000]
            cache = dict(keep)
        _save_watch_runtime_cache(cache)
    for it in items or []:
        if isinstance(it, dict) and _int_ticks(it.get("RunTimeTicks")) <= 0:
            rec = cache.get(str(it.get("Id") or ""))
            if isinstance(rec, dict) and _int_ticks(rec.get("ticks")) > 0:
                it["RunTimeTicks"] = _int_ticks(rec.get("ticks"))
    return items


def _jf_watch_raw(base, token, uid):
    played = _jf_watch_pages(base, token, uid, extra={"Filters": "IsPlayed"})
    try:
        resume = _jf_watch_pages(base, token, uid, endpoint="Items/Resume",
                                 extra={"MediaTypes": "Video"})
    except Exception:
        resume = []
    merged = {}
    for it in list(played) + list(resume):
        iid = str(it.get("Id") or it.get("Path") or "")
        if not iid:
            continue
        cur = merged.get(iid)
        ud = it.get("UserData") or {}
        is_played = bool(ud.get("Played")) or _int_ticks(ud.get("PlayCount")) > 0
        if cur is None:
            merged[iid] = it
            continue
        cud = cur.get("UserData") or {}
        cur_played = bool(cud.get("Played")) or _int_ticks(cud.get("PlayCount")) > 0
        if is_played and not cur_played:
            merged[iid] = it
        elif is_played == cur_played:
            if _parse_watch_ts(ud.get("LastPlayedDate")) > _parse_watch_ts(cud.get("LastPlayedDate")):
                merged[iid] = it
    out = list(merged.values())
    return _watch_fill_runtime(base, token, uid, out)


def _watch_aggregate(raw_items, entries):
    groups = {}
    for it in raw_items or []:
        if not isinstance(it, dict):
            continue
        usr = it.get("UserData")
        ud: dict = usr if isinstance(usr, dict) else {}
        played = bool(ud.get("Played")) or _int_ticks(ud.get("PlayCount")) > 0
        pos_ticks = _int_ticks(ud.get("PlaybackPositionTicks"))
        if not played and pos_ticks <= 0:
            continue
        runtime_ticks = _int_ticks(it.get("RunTimeTicks"))
        if played:
            mins = _ticks_minutes(runtime_ticks) if runtime_ticks > 0 else 0.0
        else:
            mins = _ticks_minutes(pos_ticks)
        if mins <= 0 and not played:
            continue
        last_raw = str(ud.get("LastPlayedDate") or "")
        last_ts = _parse_watch_ts(last_raw)
        w = _watch_match_work(entries, it.get("Path") or "")
        wid = str(w.get("id") or "") if w else ""
        is_movie = (str(w.get("library") or "") == "电影") if w else (str(it.get("Type") or "") == "Movie")
        if wid:
            key = "w:" + wid
        elif it.get("SeriesId"):
            key = "s:" + str(it.get("SeriesId"))
        else:
            key = "i:" + str(it.get("Id") or it.get("Path") or "")
        title = ((w.get("title") if w else "") or it.get("SeriesName") or it.get("Name") or
                 it.get("OriginalTitle") or key)
        g = groups.get(key)
        if g is None:
            year = (w.get("year") if w else "") or it.get("ProductionYear") or ""
            g = {
                "key": key, "id": wid, "work_id": wid, "title": str(title),
                "type": "movie" if is_movie else "series",
                "library": str((w.get("library") if w else "") or ("电影" if is_movie else "电视剧")),
                "year": str(year or ""),
                "rating": w.get("rating") if w else "",
                "genres": list((w.get("genres") if w else None) or it.get("Genres") or []),
                "has_poster": bool(w.get("has_poster")) if w else False,
                "minutes": 0.0, "played_minutes": 0.0, "progress_minutes": 0.0,
                "watched_episodes": 0, "in_progress_episodes": 0,
                "in_progress": False, "last_played": "", "last_played_ts": 0,
            }
            groups[key] = g
        else:
            if not g.get("id") and wid:
                g["id"] = g["work_id"] = wid
            if not g.get("genres") and it.get("Genres"):
                g["genres"] = list(it.get("Genres") or [])
        if played:
            g["played_minutes"] += mins
            g["watched_episodes"] += 1
        else:
            g["progress_minutes"] += mins
            g["in_progress_episodes"] += 1
            g["in_progress"] = True
        if last_ts >= int(g.get("last_played_ts") or 0):
            g["last_played_ts"] = last_ts
            if last_raw:
                g["last_played"] = last_raw
    out = []
    for g in groups.values():
        g["played_minutes"] = round(float(g.get("played_minutes") or 0), 1)
        g["progress_minutes"] = round(float(g.get("progress_minutes") or 0), 1)
        g["minutes"] = round(float(g["played_minutes"]) + float(g["progress_minutes"]), 1)
        if not g.get("last_played") and g.get("last_played_ts"):
            g["last_played"] = _ts_watch_iso(g["last_played_ts"])
        g["in_progress"] = bool(g.get("in_progress_episodes"))
        out.append(g)
    out.sort(key=lambda x: (-int(x.get("last_played_ts") or 0), -float(x.get("minutes") or 0),
                            str(x.get("title") or "")))
    return out


def _watch_preferences(items):
    genre_w, genre_c, lib_w, lib_c, years = {}, {}, {}, {}, {}
    for x in items or []:
        if not isinstance(x, dict):
            continue
        mins = float(x.get("minutes") or 0)
        weight = mins if mins > 0 else 1.0
        for g in x.get("genres") or []:
            name = str(g or "").strip()
            if not name:
                continue
            genre_w[name] = genre_w.get(name, 0.0) + weight
            genre_c[name] = genre_c.get(name, 0) + 1
        lib = str(x.get("library") or "").strip()
        if lib:
            lib_w[lib] = lib_w.get(lib, 0.0) + weight
            lib_c[lib] = lib_c.get(lib, 0) + 1
        yr = str(x.get("year") or "").strip()
        if yr:
            years[yr] = years.get(yr, 0.0) + weight
    top_genres = [{"name": k, "minutes": round(genre_w[k], 1), "works": genre_c[k]}
                  for k in sorted(genre_w, key=lambda k: (-genre_w[k], -genre_c[k], k))[:10]]
    top_libs = [{"name": k, "minutes": round(lib_w[k], 1), "works": lib_c[k]}
                for k in sorted(lib_w, key=lambda k: (-lib_w[k], -lib_c[k], k))[:5]]
    top_years = [k for k in sorted(years, key=lambda k: (-years[k], k))[:5]]
    recent = sorted(items or [], key=lambda x: -int(x.get("last_played_ts") or 0))[:10]
    most = sorted(items or [], key=lambda x: -float(x.get("minutes") or 0))[:5]
    return {
        "top_genres": top_genres,
        "top_libraries": top_libs,
        "top_years": top_years,
        "recent_titles": [str(x.get("title") or "") for x in recent if x.get("title")],
        "most_watched": [{"title": str(x.get("title") or ""), "minutes": x.get("minutes") or 0}
                         for x in most if x.get("title")],
    }


def collect_watch_history(cfg=None, user_id=None):
    """从媒体服务采集观看历史与时长；不可用时回退到本地缓存（source=local）。"""
    cfg = cfg if cfg is not None else C.load()
    if not _watch_share_enabled(cfg):
        return _watch_denied()
    now = int(time.time())
    prev = cfg.get("watch_history") if isinstance(cfg.get("watch_history"), dict) else {}
    req = str(user_id or "").strip()
    if str(prev.get("requested_user") or "") != req:
        # 缓存是给另一个媒体用户采集的，不能拿来当本次结果/回退
        prev = {}
    jf = cfg.get("jellyfin") or {}
    base = str(jf.get("url") or "").strip().rstrip("/")
    token = str(jf.get("api_key") or "").strip()
    warning = ""
    if base and token:
        try:
            uid, uname = _pick_watch_user(base, token, cfg, requested=user_id or "")
            raw = _jf_watch_raw(base, token, uid)
            entries = _watch_works(cfg)
            items = _watch_aggregate(raw, entries)
            prefs = _watch_preferences(items)
            snap = {
                "updated_at": now,
                "source": "jellyfin",
                "user": uname,
                "requested_user": req,
                "items": items,
                "total_minutes": round(sum(float(x.get("minutes") or 0) for x in items), 1),
                "watched_episodes": sum(int(x.get("watched_episodes") or 0) for x in items),
                "in_progress_episodes": sum(int(x.get("in_progress_episodes") or 0) for x in items),
                "watched_works": len(items),
                "preferences": prefs,
            }
            try:
                C.patch({"watch_history": snap})
            except Exception:
                pass
            return {"ok": True, "shared": True, **snap}
        except Exception as exc:                    # noqa: BLE001
            warning = "媒体服务观看历史获取失败，已使用本地缓存：" + str(exc)[:120]
            _log("watch history fetch failed: %s" % str(exc)[:160])
    else:
        warning = "媒体服务未配置，暂无媒体服务观看历史" + ("，已使用本地缓存" if prev.get("items") else "")
    items = [x for x in (prev.get("items") or []) if isinstance(x, dict)]
    prefs = prev.get("preferences") if isinstance(prev.get("preferences"), dict) else _watch_preferences(items)
    out = {
        "ok": True, "shared": True, "source": "local",
        "updated_at": int(prev.get("updated_at") or 0),
        "cached_source": str(prev.get("source") or ""),
        "items": items,
        "total_minutes": round(sum(float(x.get("minutes") or 0) for x in items), 1),
        "watched_episodes": sum(int(x.get("watched_episodes") or 0) for x in items),
        "in_progress_episodes": sum(int(x.get("in_progress_episodes") or 0) for x in items),
        "watched_works": len(items),
        "preferences": prefs,
    }
    if prev.get("user"):
        out["user"] = prev.get("user")
    if warning:
        out["warning"] = warning
    return out


def t_watch_history(a=None):
    """小龙猫读取用户观看历史（已看哪些剧、各看了多少分钟）与偏好。"""
    a = a or {}
    cfg = C.load()
    if not _watch_share_enabled(cfg):
        return _watch_denied()
    cache = cfg.get("watch_history") if isinstance(cfg.get("watch_history"), dict) else {}
    now = time.time()
    req = str(a.get("user_id") or "").strip()
    updated = float(cache.get("updated_at") or 0)
    fresh = (updated > 0 and (now - updated) < _WATCH_TTL_SECONDS and
             str(cache.get("requested_user") or "") == req)
    if a.get("refresh") or not fresh:
        data = collect_watch_history(cfg, user_id=req or None)
    else:
        data = {"ok": True, "shared": True, **cache}
    if not data.get("ok"):
        return data
    try:
        limit = int(a.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))
    items = list(data.get("items") or [])
    out = {k: v for k, v in data.items() if k not in ("items", "requested_user")}
    out["items"] = items[:limit]
    out["count"] = len(out["items"])
    out["total_count"] = len(items)
    out.setdefault("watched_works", len(items))
    out["total_minutes"] = round(sum(float(x.get("minutes") or 0) for x in items), 1)
    return out


def _norm_title_for_match(value):
    s = str(value or "").strip().lower()
    for ch in " \t\u3000·・-—_:：,，。.!！?？/\\'\"“”‘’()（）[]【】～~":
        s = s.replace(ch, "")
    return s


def _resolve_recommend_work(cfg, wid="", title=""):
    meta = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    wid = str(wid or "").strip()
    title = str(title or "").strip()
    if wid:
        try:
            w = library.get(meta, wid) or library.catalog_entry(wid)
        except Exception:
            w = None
        if w:
            return w
    if title:
        try:
            works, _ = library.merged(meta)
        except Exception:
            try:
                works = library.catalog()
            except Exception:
                works = []
        nt = _norm_title_for_match(title)
        if nt:
            exact = [w for w in works if isinstance(w, dict) and _norm_title_for_match(w.get("title")) == nt]
            if exact:
                return exact[0]
            contains = [w for w in works if isinstance(w, dict) and nt in _norm_title_for_match(w.get("title"))]
            if len(contains) >= 1:
                return contains[0]
    return None


def t_recommend(a=None):
    """小龙猫向首页轮播推荐一部作品，并附带推荐理由。"""
    a = a or {}
    cfg = C.load()
    reason = str(a.get("reason") or a.get("recommendation_reason") or a.get("why") or a.get("note") or "").strip()
    if not reason:
        return {"ok": False, "error": "请提供推荐理由 reason（首页点击推荐作品时会展示给用户）"}
    wid = str(a.get("id") or a.get("work_id") or "").strip()
    title = str(a.get("title") or a.get("name") or "").strip()
    work = _resolve_recommend_work(cfg, wid, title)
    if not work:
        return {"ok": False, "error": "媒体库中找不到推荐作品，请用 anifin_search 确认作品 id 或标题"}
    wid = str(work.get("id") or wid)
    title = str(work.get("title") or title or wid)
    recs = [x for x in (cfg.get("assistant_recommendations") or []) if isinstance(x, dict)]
    now = int(time.time())
    item = None
    for x in recs:
        if str(x.get("work_id") or "") == wid:
            item = x
            x["title"] = title
            x["reason"] = reason[:1000]
            x["source"] = "小龙猫"
            x["updated_at"] = now
            if not x.get("id"):
                x["id"] = "rec_" + uuid.uuid4().hex[:10]
            if not x.get("created_at"):
                x["created_at"] = now
            break
    if item is None:
        item = {"id": "rec_" + uuid.uuid4().hex[:10], "work_id": wid, "title": title,
                "reason": reason[:1000], "source": "小龙猫",
                "created_at": now, "updated_at": now}
        recs.insert(0, item)
    recs = recs[:30]
    C.patch({"assistant_recommendations": recs})
    return {"ok": True, "item": item, "count": len(recs),
            "note": "已加入首页轮播；不受当前季度筛选限制，用户点击可查看推荐理由"}


def t_recommendations(a=None):
    recs = [x for x in (C.load().get("assistant_recommendations") or []) if isinstance(x, dict)]
    return {"ok": True, "count": len(recs), "items": recs}


def t_recommend_remove(a=None):
    a = a or {}
    rid = str(a.get("id") or a.get("recommendation_id") or "").strip()
    wid = str(a.get("work_id") or "").strip()
    if not rid and not wid:
        return {"ok": False, "error": "需要推荐 id 或 work_id"}
    recs = [x for x in (C.load().get("assistant_recommendations") or []) if isinstance(x, dict)]
    kept = []
    removed = 0
    for x in recs:
        match = (rid and (str(x.get("id") or "") == rid or str(x.get("work_id") or "") == rid)) or \
                (wid and str(x.get("work_id") or "") == wid)
        if match:
            removed += 1
        else:
            kept.append(x)
    if removed:
        C.patch({"assistant_recommendations": kept})
    return {"ok": True, "removed": removed, "count": len(kept)}


# ---------------- tools ----------------
def t_status(a=None):
    cfg = C.load()
    engine_state = engine.state_snapshot()
    works, scanning = library.merged(_meta())
    local = sum(1 for w in works if w.get("local"))
    return {"ok": True, "works": len(works), "local": local, "catalog": len(works) - local,
            "quarters": len(seasons.list_quarters(_meta())),
            "following": len(cfg.get("follow") or []),
            "scanning": scanning,
            "engine": {"running": engine_state["running"], "last_run": engine_state["last_run"],
                       "last_result": engine_state["last_result"]},
            "translations": _translation_stats(works),
            "public_url": cfg.get("public_base") or ""}


def t_search(a):
    kw = str((a or {}).get("keyword") or "").strip().lower()
    qtr = str((a or {}).get("quarter") or "").strip()
    kind = str((a or {}).get("kind") or "").strip().lower()
    limit = int((a or {}).get("limit") or 20)
    works, _ = library.merged(_meta())
    kind_libs = {"movie": ("电影",), "tv": ("电视剧",), "anime": ("动漫", "新番点播")}

    def inq(w):
        if not qtr:
            return True
        path = str(w.get("path") or "")
        return qtr.lower() in path.lower()

    def inkind(w):
        if not kind or kind == "video":
            return True
        libs = kind_libs.get(kind)
        if not libs:
            return True
        lib = str(w.get("library") or (str(w.get("path") or "").split("/", 1)[0]))
        return lib in libs

    out = []
    for w in works:
        if kw and kw not in str(w.get("title") or "").lower():
            continue
        if not inq(w) or not inkind(w):
            continue
        out.append(_light(w))
        if len(out) >= limit:
            break
    return {"ok": True, "count": len(out), "items": out}


def t_quarters(a=None):
    return {"ok": True, "quarters": seasons.list_quarters(_meta())}


def t_work(a):
    wid = str((a or {}).get("id") or "").strip()
    if not wid:
        return {"ok": False, "error": "缺 id"}
    w = library.get(_meta(), wid)
    if not w:
        w = library.catalog_entry(wid)
        if w:
            w = dict(w)
            w["local"] = False
    if not w:
        return {"ok": False, "error": "找不到这个作品"}
    zh = _plot_zh().get(wid)
    if zh:
        w["plot"] = zh
    try:
        import translations as _TR
        w = _TR.apply_work(w)
    except Exception:
        pass
    d = _light(w)
    d["plot"] = (w.get("plot") or "")[:600]
    d["tmdb"] = w.get("tmdb")
    d["seasons"] = [{"season": s.get("season"), "eps": len(s.get("episodes") or s.get("eps") or [])}
                    for s in (w.get("seasons") or [])]
    d["followed"] = any(str(x.get("id")) == wid for x in (C.load().get("follow") or []))
    return {"ok": True, "work": d}


def t_follow_list(a=None):
    return {"ok": True, "follow": C.load().get("follow") or []}


def t_follow_start(a):
    a = a or {}
    cfg = C.load()
    import follow_ops
    if error := follow_ops.follow_preflight(cfg):
        return {"ok": False, "error": error}
    f = cfg.get("follow") or []
    wid = str(a.get("id") or "").strip()
    if not wid:
        return {"ok": False, "error": "缺 id"}
    result = follow_ops.start_follow(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, wid,
                                    title=a.get("name") or "", follow_existing=f)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error") or "追番失败"}
    chans = a.get("channels") or ["mikan"]
    if isinstance(chans, str):
        chans = [chans]
    ex = next((x for x in f if str(x.get("id")) == wid), None)
    w = library.get(_meta(), wid) or library.catalog_entry(wid) or {}
    if ex:
        ex["channels"] = list(dict.fromkeys((ex.get("channels") or []) + list(chans)))
    else:
        name = a.get("name") or w.get("title") or wid
        ex = {"id": wid, "name": name, "channels": list(chans), "added": int(time.time())}
        f.append(ex)
    try:
        follow_ops.ensure_follow_source(cfg, ex, w, season=a.get("season"),
                                        explicit=str(a.get("group") or ""),
                                        source=str(a.get("source") or ""))
    except Exception:
        pass
    C.patch({"follow": f, "source_prefs": cfg.get("source_prefs") or {}})
    follow_ops.schedule_user_library_refresh(log=_log)
    try:
        event_checker.follow_changed("add", wid, source="mcp")
    except Exception:
        pass
    warning = video_store.target_error(cfg)
    return {"ok": True, "follow": f, **({"warning": warning + "，配置后才会下载新视频"} if warning else {})}


def t_follow_remove(a):
    wid = str((a or {}).get("id") or "").strip()
    cfg = C.load()
    import follow_ops
    f = [x for x in (cfg.get("follow") or []) if str(x.get("id")) != wid]
    C.patch({"follow": f})
    follow_ops.schedule_user_library_refresh(log=_log)
    try:
        event_checker.follow_changed("remove", wid, source="mcp")
    except Exception:
        pass
    return {"ok": True, "follow": f}


def t_check_updates(a=None):
    if engine.state_snapshot()["running"]:
        return {"ok": True, "started": False, "note": "引擎正在运行中"}
    try:
        event_checker.check_requested(reason="mcp_check")
    except Exception as exc:  # noqa: BLE001
        _log("check request err %s" % str(exc)[:160])
        return {"ok": False, "error": str(exc)[:160]}
    return {"ok": True, "started": True, "note": "已开始检查更新（事件驱动，新集下载完成会写入通知）"}


def t_engine_status(a=None):
    cfg = C.load()
    engine_state = engine.state_snapshot(log_limit=20)
    return {"ok": True, "running": engine_state["running"], "last_run": engine_state["last_run"],
            "last_result": engine_state["last_result"],
            "log": engine_state["log"],
            "tasks": cfg.get("tasks") or [],
            "enabled": (cfg.get("engine") or {}).get("enabled", True),
            "interval_minutes": (cfg.get("engine") or {}).get("interval_minutes", 120)}


def t_notifications(a):
    a = a or {}
    lim = int(a.get("limit") or 20)
    snap = notify.snapshot()
    items = snap.get("items") or []
    if a.get("unread_only"):
        items = [x for x in items if not x.get("read")]
    return {"ok": True, "unread": snap.get("unread", 0), "items": items[:lim]}


def t_downloads(a=None):
    cfg = C.load()
    hist = list(cfg.get("history") or [])
    hist.reverse()
    return {"ok": True, "tasks": cfg.get("tasks") or [], "history": hist[:30]}


def t_video_download(a):
    """通用视频下载：电影/电视剧/动漫/其他，任意 magnet/ed2k/HTTP 链接按视频目录使用懒猫下载器或 115 离线下载。"""
    cfg = C.load()
    r = video_manager.VideoManager(cfg).add_video_download(a or {})
    if r.get("ok") and not r.get("duplicate"):
        C.patch({"tasks": cfg.get("tasks") or []})
        try:
            tk = r.get("task") or {}
            event_checker.download_requested(
                "mcp_video_download", work_id=tk.get("work") or (a or {}).get("work_id") or "",
                season=tk.get("season") or (a or {}).get("season"),
                ep=tk.get("ep") or (a or {}).get("episode"), follow_check=True)
        except Exception as exc:  # noqa: BLE001
            _log("download request err %s" % str(exc)[:160])
    return r


def t_settings_get(a=None):
    import assistant as AST
    cfg = C.load()
    return {"ok": True, "config": AST._mask_objs(cfg)}


_SAFE_SET_KEYS = ("public_base", "meta_dir", "quality", "notify", "assistant",
                  "engine")


def t_settings_set(a):
    a = a or {}
    patch = a.get("patch") if isinstance(a.get("patch"), dict) else a
    patch = {k: v for k, v in patch.items() if k in _SAFE_SET_KEYS}
    if not patch:
        return {"ok": False, "error": "没有可修改的字段，仅支持：" + ", ".join(_SAFE_SET_KEYS)}

    def _scrub(v):
        if isinstance(v, dict):
            return {k: _scrub(x) for k, x in v.items()
                    if not (isinstance(x, str) and x == "***已配置***")}
        return v
    patch = _scrub(patch)
    C.patch(patch)
    import assistant as AST
    return {"ok": True, "updated": list(patch.keys()), "config": AST._mask_objs(C.load())}


def t_logs(a=None):
    cfg = C.load()
    engine_state = engine.state_snapshot(log_limit=40)
    return {"ok": True,
            "engine": {"running": engine_state["running"], "last_run": engine_state["last_run"],
                       "last_result": engine_state["last_result"], "log": engine_state["log"]},
            "tasks": cfg.get("tasks") or [],
            "history": (cfg.get("history") or [])[:20],
            "notifications": (cfg.get("notifications") or [])[:15],
            "meta_job": cfg.get("meta_job") or {}}


def t_assistant_tasks(a=None):
    a = a or {}
    cfg = C.load()
    tasks = list(cfg.get("assistant_tasks") or [])
    if a.get("pending_only"):
        tasks = [x for x in tasks if x.get("status") != "done"]
    lim = int(a.get("limit") or 30)
    import assistant as AST
    return {"ok": True, "tasks": tasks[:lim], "results": (cfg.get("assistant_results") or [])[:lim],
            "settings": AST._mask_objs(cfg.get("assistant") or {})}


def t_assistant_task_done(a):
    a = a or {}
    tid = str(a.get("id") or "").strip()
    if not tid:
        return {"ok": False, "error": "缺 id"}
    import assistant as AST
    t = AST.task_done(tid, a.get("result"))
    return {"ok": bool(t), "task": t}


def t_source_decision(a):
    a = a or {}
    if not (a.get("work_id") and (a.get("source") or a.get("channel"))):
        return {"ok": False, "error": "需要 work_id 与 source/channel"}
    import assistant as AST
    item = AST.record_result("source_decision", a)
    cfg = C.load()
    for t in cfg.get("assistant_tasks") or []:
        if t.get("type") == "pick_source" and str(t.get("work_id")) == str(a.get("work_id")) and t.get("status") != "done":
            AST.task_done(t["id"], a)
            break
    try:
        import notify
        notify.push("小龙猫选源建议：" + str(a.get("title") or a.get("work_id")),
                    "渠道=" + str(a.get("channel") or "-") + " 来源=" + str(a.get("source") or "-") +
                    ("\n" + str(a.get("note")) if a.get("note") else ""), kind="assistant")
    except Exception:
        pass
    return {"ok": True, "result": item}


def t_translations_pending(a=None):
    """小龙猫拉取待翻译的元数据（英文简介/分集），按作品分组。"""
    a = a or {}
    import translations as TR
    wid = str(a.get("work_id") or a.get("id") or "").strip()
    limit = int(a.get("limit") or a.get("limit_works") or 8)
    max_eps = int(a.get("max_eps") or 40)
    works, _ = library.merged(_meta())
    items = TR.pending(works, wid=wid, limit_works=max(1, min(limit, 30)), max_eps=max(1, min(max_eps, 100)))
    return {"ok": True, "count": len(items), "items": items, "stats": TR.stats(works)}


def t_translation_save(a=None):
    """小龙猫提交中文翻译（作品简介 / 分集简介 / 标题）。"""
    a = a or {}
    import translations as TR
    wid = str(a.get("work_id") or a.get("id") or "").strip()
    r = TR.save_work(wid, plot=a.get("plot"), episodes=a.get("episodes"),
                     title=a.get("title"), source="assistant")
    try:
        _log(f"translation saved work={wid} ok={r.get('ok')}")
    except Exception:
        pass
    return r


def _community_call(name, args, key):
    import community as G
    try:
        try:
            _allow = (C.load().get("assistant") or {}).get("allow_github")
        except Exception:
            _allow = None
        if _allow is False:
            return {"ok": False, "error": "用户未允许小龙猫使用 GitHub 账号提交贡献，请在 Anifin 设置→小龙猫联动中开启授权"}
        uid = G.mcp_uid(key)
        if name == "anifin_community_read":
            return G.read_file(uid, args.get("path"), hashed=True)
        if name in ("anifin_community_draft_pr", "anifin_community_draft_issue") and not args.get("report"):
            raise ValueError("请提供详细纠错报告及公开来源或证据图片")
        if name == "anifin_community_draft_pr":
            return G.draft_pr(uid, args.get("title"), args.get("description"), args.get("files"), hashed=True,
                              report=args.get("report"), as_draft=args.get("as_draft") is True)
        if name == "anifin_community_draft_issue":
            return G.draft_issue(uid, args.get("title"), args.get("description"), hashed=True, report=args.get("report"))
        if name == "anifin_community_submit":
            return G.submit(uid, args.get("draft_id"), args.get("confirm"), hashed=True)
        return {"ok": False, "error": "未知贡献操作"}
    except (ValueError, OSError, KeyError) as e:
        return {"ok": False, "error": str(e)[:200]}


_REPORT_SCHEMA = {"type": "object", "properties": {
    "category": {"type": "string", "enum": ["poster", "work", "episode", "source", "other"]},
    "target": {"type": "string"}, "actual": {"type": "string"}, "expected": {"type": "string"},
    "sources": {"type": "array", "items": {"type": "string"}},
    "evidence": {"type": "array", "items": {"type": "object", "properties": {
        "name": {"type": "string"}, "content": {"type": "string", "description": "图片的 base64"}},
        "required": ["name", "content"]}}},
    "required": ["category", "target", "actual", "expected"]}

_COMMUNITY_TOOLS = [
    {"name": "anifin_community_read", "description": "读取元数据仓库文件，获得内容和 SHA。路径为 分类/季度或年份/作品/文件。",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "anifin_community_draft_pr", "description": "预览元数据 PR 草稿，不会发布。先读取文件获得 sha，新文件 sha 为 null。仅提交用户确认的内容。",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string"}, "description": {"type": "string"}, "report": _REPORT_SCHEMA,
         "as_draft": {"type": "boolean"},
         "files": {"type": "array", "items": {"type": "object", "properties": {
             "path": {"type": "string"}, "sha": {"type": ["string", "null"]},
             "content": {"type": "string"}, "encoding": {"type": "string", "enum": ["utf-8", "base64"]}},
             "required": ["path", "sha", "content"]}}}, "required": ["title", "description", "files", "report"]}},
    {"name": "anifin_community_draft_issue", "description": "生成元数据错误报告草稿，不会发布。",
     "inputSchema": {"type": "object", "properties": {"title": {"type": "string"},
         "description": {"type": "string"}, "report": _REPORT_SCHEMA}, "required": ["title", "description", "report"]}},
    {"name": "anifin_community_submit", "description": "发布已预览的草稿到 GitHub。必须先向用户展示内容并取得明确同意。",
     "inputSchema": {"type": "object", "properties": {"draft_id": {"type": "string"},
         "confirm": {"type": "boolean"}}, "required": ["draft_id", "confirm"]}},
]


TOOLS = [
    {"name": "anifin_status",
     "description": "Anifin 追番应用的总体状态：媒体库作品数、追番数、引擎运行情况",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_search",
     "description": "按关键词/季度/类型搜索 Anifin 媒体库（动漫、电影、电视剧都支持）",
     "inputSchema": {"type": "object", "properties": {
         "keyword": {"type": "string", "description": "标题关键词（可空）"},
         "quarter": {"type": "string", "description": "季度，如 2026年-秋季番（可空）"},
         "kind": {"type": "string", "description": "类型过滤：movie/tv/anime/video（可空=全部）"},
         "limit": {"type": "integer", "description": "最多返回条数，默认20"}}}},
    {"name": "anifin_quarters",
     "description": "列出 Anifin 媒体库里的所有季度（含元数据目录里的季度）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_work",
     "description": "查看某部番剧详情（简介、评分、集数、是否已追番）。id 可先用 anifin_search 得到",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "anifin_follow_list",
     "description": "列出当前正在追的番剧（含追番渠道）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_follow_start",
     "description": "开始追某部番剧（可指定渠道，默认 mikan）",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "作品 id"},
         "name": {"type": "string", "description": "作品名（可空，会自动查）"},
         "channels": {"type": "array", "items": {"type": "string"},
                      "description": "渠道 id 列表，如 [\"mikan\"] / [\"nyaa\"] / [\"bilibili\"]"}},
         "required": ["id"]}},
    {"name": "anifin_follow_remove",
     "description": "取消追番（不会删除已下载文件）",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "anifin_check_updates",
     "description": "立即触发一次追番检查更新（后台运行）。下载完成会产生通知",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_engine_status",
     "description": "查看追番下载引擎状态、最近日志和任务",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_notifications",
     "description": "查看 Anifin 通知（新集下载完成等），可只看未读",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer"}, "unread_only": {"type": "boolean"}}}},
    {"name": "anifin_downloads",
     "description": "查看下载任务与历史记录",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_video_download",
     "description": "下载电影/电视剧/动漫/其他视频资源：传入标题与下载链接（magnet/ed2k/HTTP，需下载器支持），应用会按视频目录使用懒猫下载器或 115 离线下载、自动创建元数据目录/NFO，完成后写 strm 入库并通知。电视剧/动漫多集请每集调用一次并传 season/episode。",
     "inputSchema": {"type": "object", "properties": {
         "title": {"type": "string", "description": "作品标题"},
         "kind": {"type": "string", "description": "类型：movie / tv / anime / video（默认 video）"},
         "url": {"type": "string", "description": "下载链接：magnet / ed2k / HTTP"},
         "name": {"type": "string", "description": "离线任务名/发布名（可空，默认用标题）"},
         "year": {"type": "string", "description": "年份（可空）"},
         "season": {"type": "integer", "description": "季号（电视剧/动漫，可空默认1）"},
         "episode": {"type": "integer", "description": "集号（电视剧/动漫，可空默认1）"},
         "tmdb": {"type": "string", "description": "TMDB id（可空）"},
         "plot": {"type": "string", "description": "简介（可空）"},
         "library": {"type": "string", "description": "入库分类 电影/电视剧/动漫（可空按 kind 推断）"}},
         "required": ["title", "url"]}},
    {"name": "anifin_settings_get",
     "description": "读取 Anifin 当前设置（敏感字段脱敏）",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_settings_set",
     "description": "修改 Anifin 设置（仅白名单字段：public_base/meta_dir/quality/notify/assistant/engine；传 {\"patch\":{...}} 或直接键值）",
     "inputSchema": {"type": "object", "properties": {"patch": {"type": "object", "description": "要修改的字段对象"}}}},
    {"name": "anifin_logs",
     "description": "查看引擎运行日志、任务/历史、通知与元数据任务状态，用于排查故障",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_assistant_tasks",
     "description": "查看 Anifin 请求小龙猫处理的待办任务（如追番选源、下载质检）与历史结果",
     "inputSchema": {"type": "object", "properties": {
         "pending_only": {"type": "boolean"}, "limit": {"type": "integer"}}}},
    {"name": "anifin_assistant_task_done",
     "description": "把某个小龙猫任务标记为已完成（可带 result 摘要）",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}, "result": {}}, "required": ["id"]}},
    {"name": "anifin_source_decision",
     "description": "小龙猫提交追番选源结果：推荐渠道/片源与说明（会记录并通知用户）",
     "inputSchema": {"type": "object", "properties": {
         "work_id": {"type": "string"}, "title": {"type": "string"},
         "channel": {"type": "string"}, "source": {"type": "string"},
         "note": {"type": "string"}, "episode": {"type": "string"}}, "required": ["work_id", "source"]}},
    {"name": "anifin_watch_history",
     "description": "读取用户观看历史清单（已看哪些剧/电影、各看了多少分钟、最近观看与偏好），数据来自内置媒体服务（Jellyfin）或本地缓存。用户开启设置→小龙猫联动的观看历史共享后，Anifin 还会在已连接的回调地址推送经 Anifin Jellyfin 代理确认成功的播放事件；关闭时拒绝读取且停止推送。",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "最多返回作品数，默认 50，最大 200"},
         "refresh": {"type": "boolean", "description": "true=立即从媒体服务重新采集；默认使用 5 分钟内缓存"},
         "user_id": {"type": "string", "description": "指定媒体服务用户（可空，默认管理员用户）"}}}},
    {"name": "anifin_recommend",
     "description": "向 Anifin 首页轮播推荐一部媒体库作品，必须附推荐理由。生成个性化推荐前先结合近期 anifin_playback 回调和 anifin_watch_history；推荐作品不受当前首页季度筛选限制，会标注“来自小龙猫推荐”，用户点击可查看理由。",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "作品 id（可先用 anifin_search 得到）"},
         "work_id": {"type": "string", "description": "同 id"},
         "title": {"type": "string", "description": "作品标题（无 id 时可按标题匹配）"},
         "reason": {"type": "string", "description": "推荐理由（必填，结合用户观看偏好/作品看点说明）"}},
         "required": ["reason"]}},
    {"name": "anifin_recommendations",
     "description": "查看当前已设置的小龙猫推荐作品及推荐理由",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "anifin_recommend_remove",
     "description": "移除一条小龙猫推荐（按推荐 id 或作品 id）",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "推荐记录 id（可空）"},
         "work_id": {"type": "string", "description": "作品 id（可空）"}}}},
    {"name": "anifin_translations_pending",
     "description": "获取仍缺中文翻译的元数据（作品简介 / 分集简介与标题，原文可能是英文）。小龙猫用此工具拉取待翻译内容，逐条翻译后用 anifin_translation_save 写回。",
     "inputSchema": {"type": "object", "properties": {
         "work_id": {"type": "string", "description": "只取某部作品（可空=按顺序取待翻译作品）"},
         "limit": {"type": "integer", "description": "最多返回几部作品，默认 8"},
         "max_eps": {"type": "integer", "description": "每部作品最多返回多少条待翻译分集，默认 40"}}}},
    {"name": "anifin_translation_save",
     "description": "提交中文翻译并保存到 Anifin 翻译覆盖层（不修改内建元数据，不写作品目录）。",
     "inputSchema": {"type": "object", "properties": {
         "work_id": {"type": "string", "description": "作品 id"},
         "plot": {"type": "string", "description": "作品中文简介（可空）"},
         "title": {"type": "string", "description": "作品中文标题（可空）"},
         "episodes": {"type": "array", "description": "分集翻译列表：[{season?, ep, plot?, name?}]",
                      "items": {"type": "object", "properties": {
                          "season": {"type": "integer"}, "ep": {"type": "integer"},
                          "episode": {"type": "integer"},
                          "plot": {"type": "string"}, "name": {"type": "string"}}}}},
     "required": ["work_id"]}},
]

DISPATCH = {
    "anifin_status": t_status,
    "anifin_search": t_search,
    "anifin_quarters": t_quarters,
    "anifin_work": t_work,
    "anifin_follow_list": t_follow_list,
    "anifin_follow_start": t_follow_start,
    "anifin_follow_remove": t_follow_remove,
    "anifin_check_updates": t_check_updates,
    "anifin_engine_status": t_engine_status,
    "anifin_notifications": t_notifications,
    "anifin_downloads": t_downloads,
    "anifin_video_download": t_video_download,
    "anifin_settings_get": t_settings_get,
    "anifin_settings_set": t_settings_set,
    "anifin_logs": t_logs,
    "anifin_assistant_tasks": t_assistant_tasks,
    "anifin_assistant_task_done": t_assistant_task_done,
    "anifin_source_decision": t_source_decision,
    "anifin_watch_history": t_watch_history,
    "anifin_recommend": t_recommend,
    "anifin_recommendations": t_recommendations,
    "anifin_recommend_remove": t_recommend_remove,
    "anifin_translations_pending": t_translations_pending,
    "anifin_translation_save": t_translation_save,
}


for _tool in _COMMUNITY_TOOLS:
    _name = _tool["name"]
    DISPATCH[_name] = lambda args, key=None, name=_name: _community_call(name, args, key)


def _connection_gate(rpc, key=None):
    """断开后只允许携带新 key 的连接重新接入；错误 key 一律拒绝（通知也不豁免）。"""
    try:
        cfg = C.load()
        a = cfg.get("assistant") or {}
        conn = a.get("connection") or {}
        akey = str(a.get("key") or "")
        key = str(key or "")
        if akey and key != akey:
            # 错误/缺失 key 的探测只拒绝本次请求，不能把已经有效的连接状态改成失效
            return "Anifin 连接 key 无效或已失效，请让用户重新复制并发送新的 Anifin 连接说明。"
        if conn.get("disconnected") and (not akey or key != akey):
            return "用户已在 Anifin 中断开小龙猫连接。请告知用户重新发送新的 Anifin 连接说明（含新 key）后再继续操作。"
    except Exception:
        return ""
    return ""


def _touch_connection(rpc, key=None):
    """记录小龙猫（任意 MCP 客户端）连接活动，用于设置页显示连接/在线状态。"""
    try:
        method = rpc.get("method")
        params = rpc.get("params") or {}
        cfg = C.load()
        a = dict(cfg.get("assistant") or {})
        client = ""
        if method == "initialize" and isinstance(params, dict):
            ci = params.get("clientInfo") or {}
            client = (str(ci.get("name") or "") + (" " + str(ci.get("version")) if ci.get("version") else "")).strip()
            # Only the authenticated initialize handshake may set the server's
            # outbound callback URL. The keyless client-status endpoint is for
            # liveness reports and must not be able to redirect server POSTs.
            akey = str(a.get("key") or "")
            if akey and str(key or "") == akey:
                callback = next((ci[k] for k in ("webhook", "callback_url", "callbackUrl", "endpoint") if k in ci), None)
                if callback is None:
                    callback = next((params[k] for k in ("webhook", "callback_url", "callbackUrl", "endpoint") if k in params), None)
                if callback is not None:
                    import assistant as AST
                    if AST.save_callback_endpoint(callback):
                        a["endpoint"] = str(callback or "").strip()[:2048]
        conn = dict(a.get("connection") or {})
        akey = str(a.get("key") or "")
        # 只有带有效 key 的 MCP 调用才算小龙猫回应；通知也不能绕过 key 校验
        if not akey or str(key or "") != akey:
            return
        now = int(time.time())
        prev = int(conn.get("last_seen") or 0)
        changed = False
        if conn.get("disconnected"):
            conn["disconnected"] = False
            conn["disconnected_at"] = 0
            conn["connected"] = True
            conn["first_at"] = now
            changed = True
        if not conn.get("connected"):
            conn["connected"] = True
            if not conn.get("first_at"):
                conn["first_at"] = now
            changed = True
        # 任意带有效 key 的 MCP 调用都是小龙猫的回应：清除待回应探测并恢复在线
        if conn.get("offline_reason"):
            conn["offline_reason"] = ""; changed = True
        if conn.get("pending_probe"):
            conn["pending_probe"] = None; changed = True
        if client and conn.get("client") != client:
            conn["client"] = client; changed = True
        if now - prev >= 5:
            conn["last_seen"] = now
            conn["calls"] = int(conn.get("calls") or 0) + 1
            changed = True
        if changed:
            a["connection"] = conn
            C.patch({"assistant": a})
    except Exception:
        pass


def handle(rpc, key=None):
    """处理一条 JSON-RPC 请求；返回 dict（响应）或 None（通知无需响应）。"""
    if isinstance(rpc, dict):
        gate = _connection_gate(rpc, key)
        if gate:
            method = rpc.get("method") or ""
            if method.startswith("notifications/"):
                return None
            return {"jsonrpc": "2.0", "id": rpc.get("id"),
                    "error": {"code": -32001, "message": gate}}
        _touch_connection(rpc, key)
    if not isinstance(rpc, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    rid = rpc.get("id")
    method = rpc.get("method") or ""
    params = rpc.get("params") or {}
    if method.startswith("notifications/"):
        return None
    try:
        if method == "initialize":
            res = {"protocolVersion": PROTO,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "anifin", "version": "1.0.0"}}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": TOOLS + _COMMUNITY_TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            fn = DISPATCH.get(name)
            if not fn:
                res = {"content": [{"type": "text", "text": json.dumps(
                    {"ok": False, "error": "unknown tool " + str(name)}, ensure_ascii=False)}],
                    "isError": True}
            else:
                out = fn(args, key) if name in {t["name"] for t in _COMMUNITY_TOOLS} else fn(args)
                res = {"content": [{"type": "text",
                                    "text": json.dumps(out, ensure_ascii=False)}],
                       "isError": False if out.get("ok", True) else True}
        elif method == "resources/list":
            res = {"resources": []}
        elif method == "prompts/list":
            res = {"prompts": []}
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": "Method not found: " + method}}
        return {"jsonrpc": "2.0", "id": rid, "result": res}
    except Exception as e:  # noqa: BLE001
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32603, "message": str(e)[:300]}}
