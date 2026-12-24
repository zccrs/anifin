"""自动检查连载中番剧的在线元数据，把新播出集同步到本地元数据目录。

- 覆盖所有能识别的连载作品（不只当前季度，也不要求用户追番）：最近播出过、或位于近几个季度的作品。
- 优先用 TMDB 网页（有中文简介/分集标题/剧照），失败或无 TMDB id 时回退 Bangumi API。
- 新集写成 nfo + 占位 strm，写入 meta-view（OverlayFS 上层）和已存在的 user_meta 副本；不覆盖已有集。
"""
import html
import importlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import config as C
import library
import meta_layout as ML
import placeholder as PH

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
_STATE_LOCK = threading.Lock()
STATE_PATH = os.path.join(os.path.dirname(os.environ.get("CHASEANIME_CFG", "/data/config.json") or "/data"),
                          "auto_meta_state.json")
_WORK_LOCK = threading.Lock()

_AUTOMATION_MODULES = {}
_AUTO_PATH_READY = False


def _automation_dirs():
    """Candidate dirs containing the shared ``builtin_meta/automation`` core."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.environ.get("ANIFIN_AUTOMATION_DIR", "").strip(),
                  os.path.join(os.path.dirname(here), "builtin_meta", "automation"),
                  os.path.join(here, "builtin_meta", "automation"),
                  os.path.join(str(ML.BUILTIN_ROOT or ""), "automation"),
                  "/app/builtin_meta/automation",
                  "/data/builtin_meta/automation",
                  "/data/meta-official/current/automation"]
    out, seen = [], set()
    for path in candidates:
        if not path:
            continue
        path = os.path.abspath(path)
        if path in seen or not os.path.isdir(path):
            continue
        seen.add(path)
        out.append(path)
    return out


def automation_module(name):
    """Import a shared automation module so local refresh reuses CI logic."""
    if name in _AUTOMATION_MODULES:
        return _AUTOMATION_MODULES[name]
    dirs = _automation_dirs()
    if not dirs:
        return None
    for d in reversed(dirs):
        if d not in sys.path:
            sys.path.insert(0, d)
    try:
        mod = importlib.import_module(name)
    except Exception:                                   # noqa: BLE001
        return None
    mod_file = getattr(mod, "__file__", "") or ""
    if not any(os.path.abspath(mod_file).startswith(d + os.sep) for d in dirs):
        # A different module with the same name was already imported.
        return None
    _AUTOMATION_MODULES[name] = mod
    return mod


def automation_status():
    return {"available": automation_module("meta_core") is not None,
            "dirs": _automation_dirs()}


# ---------------------------------------------------------------------------
# Events (event-driven follow/metadata refresh)
# ---------------------------------------------------------------------------
_EVENT_LOCK = threading.Lock()
_EVENT_WAKE = threading.Event()
_EVENTS = []
_EXTERNAL_EVENT = False
_LISTENERS = []
_FOLLOW_REFRESHER = None


def notify_event(kind, internal=False, **data):
    """Record an event and wake the refresh loop."""
    global _EXTERNAL_EVENT
    event = {"kind": str(kind), "at": time.time(), **data}
    with _EVENT_LOCK:
        _EVENTS.append(event)
        if len(_EVENTS) > 100:
            del _EVENTS[:-100]
        if not internal:
            _EXTERNAL_EVENT = True
        _EVENT_WAKE.set()
    for fn in list(_LISTENERS):
        try:
            fn(event)
        except Exception:                               # noqa: BLE001
            pass
    return event


def trigger_refresh(reason="manual", **data):
    """External trigger: wake the loop and schedule a metadata pass."""
    return notify_event("refresh_requested", internal=False, reason=reason, **data)


def register_listener(fn):
    if callable(fn) and fn not in _LISTENERS:
        _LISTENERS.append(fn)


def set_follow_refresher(fn):
    global _FOLLOW_REFRESHER
    _FOLLOW_REFRESHER = fn if callable(fn) else None


def recent_events(limit=20):
    with _EVENT_LOCK:
        return list(_EVENTS[-max(1, int(limit)):])


def _consume_external_event():
    global _EXTERNAL_EVENT
    with _EVENT_LOCK:
        value = _EXTERNAL_EVENT
        _EXTERNAL_EVENT = False
        _EVENT_WAKE.clear()
    return value


def wait_for_event(timeout, stop_event=None):
    """Wait for an external trigger; returns True when one was consumed."""
    timeout = max(0.0, float(timeout))
    if stop_event is not None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if stop_event.is_set():
                return False
            if _EVENT_WAKE.wait(min(0.5, max(0.01, deadline - time.time()))):
                return _consume_external_event()
        return _consume_external_event()
    return _EVENT_WAKE.wait(timeout) and _consume_external_event()


def _video_version():
    try:
        import video_events
        return video_events.version()
    except Exception:                                   # noqa: BLE001
        return None


def _write_meta_marker():
    try:
        marker = os.path.join(os.path.dirname(STATE_PATH), "meta_changed.marker")
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
    except Exception:                                   # noqa: BLE001
        pass


def trigger_follow_refresh(reason, log=None, **data):
    """Ask the app/follow pipeline to refresh after metadata or video events."""
    _write_meta_marker()
    notify_event("follow_refresh", internal=True, reason=str(reason), **data)
    fn = _FOLLOW_REFRESHER
    if fn is not None:
        try:
            return fn(reason=reason, **data)
        except Exception as exc:                       # noqa: BLE001
            if log:
                log(f"追番刷新触发失败：{str(exc)[:120]}")
            return None
    try:
        import follow_ops
        return follow_ops.refresh_user_library(log=log)
    except Exception:                                   # noqa: BLE001
        return None


def _state_load():
    try:
        d = json.load(open(STATE_PATH, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _state_save(d):
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def snapshot():
    return _state_load()


def _http_text(url, timeout=20):
    hdr = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
           "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6", "Referer": "https://www.themoviedb.org/"}
    rq = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _http_bytes(url, timeout=20):
    hdr = {"User-Agent": UA, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
           "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6", "Referer": "https://www.themoviedb.org/"}
    rq = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return r.read()


def _strip_tags(x):
    x = re.sub(r"<br\s*/?>", "\n", x or "", flags=re.I)
    x = re.sub(r"<[^>]+>", "", x)
    return html.unescape(x).strip()


def _norm_date(value):
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(value or ""))
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""


def _rating(v):
    try:
        n = float(v or 0) / 10
        return (f"{n:.1f}".rstrip("0").rstrip(".")) if n > 0 else ""
    except Exception:
        return ""


def parse_tmdb_season(html_text, season):
    out = []
    for part in (html_text or "").split('<div class="card" ')[1:]:
        me = re.search(r'data-episode-number="(\d+)"', part)
        if not me:
            continue
        ep = int(me.group(1))
        mt = re.search(r'<div class="episode_title">.*?<h3[^>]*>\s*<a[^>]*>(.*?)</a>', part, re.S)
        mo = re.search(r'<div class="overview">\s*<p>(.*?)</p>', part, re.S)
        md = re.search(r'<span class="date">([^<]*)</span>', part)
        mr = re.search(r'episode_rating_[^>]*>.*?star[^>]*></span>\s*(\d+)', part, re.S)
        img = ""
        for im in re.finditer(r"<img[^>]+>", part):
            tag = im.group(0)
            if "backdrop" not in tag or "no_image_holder" in tag:
                continue
            ms = re.search(r'src="([^"]+)"', tag)
            if not ms:
                continue
            u = ms.group(1).strip()
            if re.match(r"^https://(?:media|image)\.themoviedb\.org/t/p/[^\s\"']+\.(?:jpg|jpeg|png|webp)$", u):
                img = u
                break
        out.append({"season": int(season), "ep": ep,
                    "name": _strip_tags(mt.group(1)) if mt else f"第{ep}集",
                    "plot": _strip_tags(mo.group(1)) if mo else "",
                    "aired": _norm_date(md.group(1)) if md else "",
                    "rating": _rating(mr.group(1)) if mr else "", "img": img})
    d = {x["ep"]: x for x in out}
    return [d[k] for k in sorted(d)]


def _tmdb_fetch(work):
    tid = str(work.get("tmdb") or "").strip()
    if not tid.isdigit():
        return []
    sns = sorted(set(library.season_numbers(work) or [1]) | {1})
    rows = []
    for sn in sns:
        try:
            page = _http_text(f"https://www.themoviedb.org/tv/{tid}/season/{sn}?language=zh-CN")
        except Exception:
            continue
        if 'class="card"' not in page:
            continue
        got = parse_tmdb_season(page, sn)
        if got:
            rows.extend(got)
    return rows


def _bgm_subject_id(work, meta_refresh):
    """TMDB→Bangumi 高置信度唯一映射优先，否则回退带阈值的标题搜索。"""
    try:
        sid, _why = meta_refresh.resolve_bangumi_id(work.get("tmdb"))
    except Exception:
        sid = ""
    if sid:
        try:
            return int(sid)
        except (TypeError, ValueError):
            pass
    title = str(work.get("title") or work.get("name") or "")
    best, score = meta_refresh.match(title, str(work.get("year") or ""))
    if not best or score < 2:
        return None
    return best.get("id")


def _bgm_fetch(work):
    """Bangumi 兜底：只返回分集号/标题/播出日期（无简介/剧照）。"""
    try:
        import bgm
        import meta_refresh
        sid = _bgm_subject_id(work, meta_refresh)
        if not sid:
            return []
        eps = bgm.episodes(sid)
    except Exception:
        return []
    out = []
    for e in eps or []:
        try:
            ep = int(float(e.get("sort") or 50))
        except (TypeError, ValueError):
            continue
        if ep > 50:
            continue
        out.append({"season": int(work.get("seasons", [{}])[0].get("season") or 1), "ep": ep,
                    "name": str(e.get("name") or f"第{ep}集"), "plot": "",
                    "aired": _norm_date(e.get("airdate")), "rating": "", "img": ""})
    return out


def _ep_rows(work):
    rows = []
    for s in work.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        eps = s.get("episodes")
        if eps is None:
            eps = []
            for x in s.get("eps") or []:
                if isinstance(x, dict):
                    eps.append(x)
                elif isinstance(x, (list, tuple)) and len(x) >= 2:
                    eps.append({"ep": x[0], "name": x[1]})
        sn = int(s.get("season") or 1)
        for e in eps:
            if isinstance(e, dict):
                rows.append({"sn": sn, "ep": int(e.get("ep") or 0),
                             "name": str(e.get("name") or ""),
                             "aired": _norm_date(e.get("aired")), "raw": e})
    return rows


def _latest_date(rows):
    ds = [r["aired"] for r in rows if r.get("aired")]
    return max(ds) if ds else ""


def _recent_quarters(today, n=4):
    y, m = int(today[:4]), int(today[5:7])
    idx = (y * 4) + (0 if m <= 3 else 1 if m <= 6 else 2 if m <= 9 else 3)
    out = []
    for i in range(n):
        v = idx - i
        yy, q = divmod(v, 4)
        out.append(f"{yy}年-{('冬季番', '春季番', '夏季番', '秋季番')[q]}")
    return out


def is_candidate(work, today, recent_days=60):
    rows = _ep_rows(work)
    latest = _latest_date(rows)
    if latest:
        y, m, d = (int(x) for x in today.split("-"))
        ly, lm, ld = (int(x) for x in latest.split("-"))
        import datetime
        delta = (datetime.date(y, m, d) - datetime.date(ly, lm, ld)).days
        if 0 <= delta <= int(recent_days):
            return True
    qs = library.work_quarters(work)
    recent = _recent_quarters(today, 4)
    return any(q in recent for q in qs)


def _sanitize(name):
    return re.sub(r'[\\/:*?"<>|]', "_", str(name or "")).strip()[:150] or "未命名"


def _write_episode(root, work, sn, ep, item, cfg, save_thumb=True):
    root = str(root)
    if not root or not os.path.isdir(root):
        return []
    sdir = os.path.join(root, f"Season {int(sn):02d}")
    os.makedirs(sdir, exist_ok=True)
    base = _sanitize(work.get("title") or "未命名") + f" - S{int(sn):02d}E{int(ep):02d}"
    nfo = os.path.join(sdir, base + ".nfo")
    strm = os.path.join(sdir, base + ".strm")
    made = []
    if not os.path.exists(nfo):
        body = ('<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n<episodedetails>\n'
                f'  <plot>{html.escape(str(item.get("plot") or ""))}</plot>\n'
                f'  <title>{html.escape(str(item.get("name") or ""))}</title>\n'
                f'  <rating>{html.escape(str(item.get("rating") or ""))}</rating>\n'
                f'  <year>{html.escape(str(work.get("year") or ""))}</year>\n'
                f'  <showtitle>{html.escape(str(work.get("title") or ""))}</showtitle>\n'
                f'  <episode>{int(ep)}</episode>\n  <season>{int(sn)}</season>\n'
                f'  <aired>{html.escape(str(item.get("aired") or ""))}</aired>\n'
                '  <fileinfo><streamdetails /></fileinfo>\n</episodedetails>\n')
        with open(nfo, "w", encoding="utf-8") as f:
            f.write(body)
        made.append(nfo)
    if not os.path.exists(strm):
        try:
            url = PH.make_url(cfg, work.get("id") or "", sn, ep)
        except Exception:
            import placeholder as _PH
            url = _PH.make_url(cfg, work.get("id") or "", sn, ep)
        with open(strm, "w", encoding="utf-8") as f:
            f.write(url)
        made.append(strm)
    if save_thumb and item.get("img"):
        tpath = os.path.join(sdir, base + "-thumb.jpg")
        if not os.path.exists(tpath):
            try:
                raw = _http_bytes(item["img"])
                if len(raw) > 300:
                    with open(tpath, "wb") as f:
                        f.write(raw)
                    made.append(tpath)
            except Exception:
                pass
    return made


def _local_episode_provenance(entries, source, license):
    """Record locally fetched episode metadata under ``LOCAL_ROOT/provenance``."""
    if not entries:
        return
    with _WORK_LOCK:
        try:
            root = str(ML.LOCAL_ROOT or "")
            if not root:
                return
            rel = os.path.join("provenance", "local_episodes.json")
            path = os.path.join(root, rel)
            base = {}
            if os.path.isfile(path):
                try:
                    loaded = json.load(open(path, encoding="utf-8"))
                    if isinstance(loaded, dict):
                        base = loaded
                except (OSError, ValueError):
                    base = {}
            rows, index = [], {}
            for row in base.get("entries") or []:
                if not isinstance(row, dict):
                    continue
                key = (str(row.get("path") or ""), str(row.get("season") or ""),
                       str(row.get("episode") or ""))
                if key not in index:
                    index[key] = len(rows)
                    rows.append(row)
            for row in entries:
                key = (str(row.get("path") or ""), str(row.get("season") or ""),
                       str(row.get("episode") or ""))
                if key in index:
                    rows[index[key]] = row
                else:
                    index[key] = len(rows)
                    rows.append(row)
            doc = {"schema": 1, "kind": "local_episodes", "source": source,
                   "license": license, "updated": time.strftime("%Y-%m-%d"),
                   "count": len(rows), "entries": rows}
            tmp = path + ".tmp"
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False, sort_keys=True, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except Exception:                               # noqa: BLE001
            pass


def sync_work(work, cfg, today=None, log=None, save_thumb=True):
    """检查一部作品，必要时写入新集元数据；返回新增集数。"""
    today = today or time.strftime("%Y-%m-%d")
    rows = _ep_rows(work)
    if not rows:
        return 0
    latest = _latest_date(rows)
    if not latest:
        return 0
    src = _tmdb_fetch(work)
    src_kind = "tmdb"
    if not src:
        src = _bgm_fetch(work)
        src_kind = "bangumi"
    if not src:
        return 0
    # 已有日期或 (season,ep) 集合
    have_dates = {r["aired"] for r in rows if r.get("aired")}
    have_keys = {(r["sn"], r["ep"]) for r in rows}
    matched = {}
    for x in src:
        for r in rows:
            if r.get("aired") and r["aired"] == x.get("aired"):
                matched[(x["season"], x["ep"])] = (r["sn"], r["ep"])
                break
    # 新增：源数据中晚于本地最后日期、且已播出的集
    new_rows = [x for x in src if x.get("aired") and latest < x["aired"] <= today
                and x["aired"] not in have_dates]
    if not new_rows:
        return 0
    new_rows.sort(key=lambda x: (x["season"], x["ep"]))
    roots = []
    rel = str(work.get("path") or "")
    # 自动补集属于“本地自更新层”，直接写 backing 目录（绕开合并视图，
    # 不进入用户追番层，也不会覆盖用户下载写入的 strm/NFO）。
    view_root = os.path.join(ML.META_ROOT, rel) if rel else ""
    if view_root and os.path.isdir(view_root):
        try:
            local_root = ML.local_work_root(rel, create=True)
            if local_root and os.path.realpath(local_root) not in [os.path.realpath(x) for x in roots]:
                roots.append(local_root)
        except OSError:
            pass
    if not roots:
        return 0
    added = 0
    prov_rows = []
    # 按源顺序确定目标本地季号/集号
    all_src = sorted(src, key=lambda x: (x["season"], x["ep"]))
    last_sn = max([r["sn"] for r in rows] or [1])
    last_ep_by_sn = {}
    for r in rows:
        last_ep_by_sn[r["sn"]] = max(last_ep_by_sn.get(r["sn"], 0), r["ep"])
    taken_keys = set(have_keys)
    for x in new_rows:
        idx = next((i for i, y in enumerate(all_src)
                    if (y["season"], y["ep"]) == (x["season"], x["ep"])), -1)
        target = None
        for j in range(idx - 1, -1, -1):
            prev = all_src[j]
            m = matched.get((prev["season"], prev["ep"]))
            if m:
                target = (m[0], m[1] + (idx - j))
                break
        if not target:
            # 没有前序匹配：沿用该源季对应的本地季（若有），否则最后一季
            same = [m for (ss, _), m in matched.items() if ss == x["season"]]
            sn_t = same[-1][0] if same else last_sn
            target = (sn_t, last_ep_by_sn.get(sn_t, 0) + 1)
        sn, ep = target
        if (sn, ep) in taken_keys:
            # 冲突时向后顺延
            while (sn, ep) in taken_keys:
                ep += 1
        taken_keys.add((sn, ep))
        last_ep_by_sn[sn] = max(last_ep_by_sn.get(sn, 0), ep)
        made_any = []
        for rp in roots:
            made_any.extend(_write_episode(rp, work, sn, ep, x, cfg, save_thumb=save_thumb))
        if made_any:
            added += 1
            nfo_made = next((x for x in made_any if str(x).endswith(".nfo")), "")
            if nfo_made:
                try:
                    prov_rows.append({
                        "path": os.path.relpath(nfo_made, ML.LOCAL_ROOT),
                        "work_id": str(work.get("id") or ""),
                        "title": str(work.get("title") or ""),
                        "season": int(sn), "episode": int(ep),
                        "aired": str(x.get("aired") or ""),
                        "source": src_kind,
                        "license": ("TMDB API Terms of Use" if src_kind == "tmdb"
                                    else "CC BY-SA 3.0"),
                    })
                except (OSError, ValueError):
                    pass
            # 同步更新内存中的 work，便于连续多集映射
            s = next((ss for ss in work.get("seasons") or [] if int(ss.get("season") or 1) == sn), None)
            if s is None:
                s = {"season": sn, "episodes": []}
                work.setdefault("seasons", []).append(s)
            s.setdefault("episodes", []).append({"ep": ep, "name": x.get("name"), "plot": x.get("plot"),
                                                "aired": x.get("aired"), "rating": x.get("rating"),
                                                "thumb": ""})
            rows.append({"sn": sn, "ep": ep, "name": x.get("name"), "aired": x.get("aired")})
            have_dates.add(x.get("aired"))
            if log:
                log(f"元数据自动更新：{work.get('title')} S{sn:02d}E{ep:02d}（{x.get('aired')}）")
    if added:
        # 单部测试/直接 caller：写入本地层 backing 后标记库缓存失效；
        # 批量 run_once 会在全部写完后统一重挂载一次视图。
        try:
            library.invalidate()
        except Exception:
            pass
        if prov_rows:
            _local_episode_provenance(
                prov_rows, src_kind,
                "TMDB API Terms of Use" if src_kind == "tmdb" else "CC BY-SA 3.0")
        notify_event("episodes_added", internal=True,
                     work_id=str(work.get("id") or ""),
                     title=str(work.get("title") or ""), added=added)
    return added


def _airing_document():
    """Read airing.json via the shared automation core (with fallback)."""
    explicit = (os.environ.get("CHASEANIME_AIRING_FILE")
                or os.environ.get("ANIFIN_AIRING_FILE") or "").strip()
    core = automation_module("meta_core")
    roots = [ML.BUILTIN_ROOT, ML.META_ROOT]
    if core is not None:
        for root in roots:
            if not root:
                continue
            try:
                data = core.load_airing(root, explicit or None)
            except Exception:                           # noqa: BLE001
                data = None
            if isinstance(data, dict):
                return data
    candidates = []
    if explicit:
        candidates.append(explicit)
    for root in roots:
        if root:
            candidates.append(os.path.join(str(root), "airing.json"))
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            data = json.load(open(path, encoding="utf-8"))
        except Exception:                               # noqa: BLE001
            continue
        if isinstance(data, dict) and isinstance(data.get("works"), list):
            return data
    return None


def airing_works():
    """Works listed in airing.json, or None when the file is unavailable."""
    data = _airing_document()
    if data is None:
        return None
    return [w for w in data.get("works") or [] if isinstance(w, dict) and w.get("id")]


def airing_ids():
    works = airing_works()
    if works is None:
        return None
    return {str(w.get("id")) for w in works}


def local_extras_enabled(cfg):
    raw = os.environ.get("ANIFIN_LOCAL_EXTRAS", "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    am = (cfg or {}).get("auto_meta") if isinstance(cfg, dict) else None
    if isinstance(am, dict):
        extra = am.get("extras")
        if isinstance(extra, dict):
            return bool(extra.get("enabled", True))
        if extra is False:
            return False
    return True


def refresh_local_extras(works, all_works, cfg, today=None, log=None):
    """Refresh sources/danmaku/cast/platforms into the local layer only."""
    mod = automation_module("local_refresh")
    core = automation_module("meta_core")
    if mod is None or core is None:
        return {"ok": False, "skipped": "automation-unavailable", "files": 0}
    am = (cfg or {}).get("auto_meta") if isinstance(cfg, dict) else {}
    if not isinstance(am, dict):
        am = {}
    extra_cfg = am.get("extras") if isinstance(am.get("extras"), dict) else {}
    limits = {
        "sources": extra_cfg.get("sources_limit", 4),
        "cast": extra_cfg.get("cast_limit", 4),
        "danmaku": extra_cfg.get("danmaku_limit", 2),
    }
    try:
        os.makedirs(ML.LOCAL_ROOT, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"local-root:{str(exc)[:60]}", "files": 0}
    try:
        writes, stats = mod.refresh_local(
            ML.LOCAL_ROOT, ML.META_ROOT, works or [], all_works=all_works,
            builtin_root=ML.BUILTIN_ROOT, now=int(time.time()), limits=limits)
    except Exception as exc:                            # noqa: BLE001
        if log:
            log(f"本地元数据增量刷新失败：{type(exc).__name__}: {str(exc)[:120]}")
        return {"ok": False, "error": type(exc).__name__, "files": 0}
    files = 0
    if writes:
        try:
            core.apply_writes(ML.LOCAL_ROOT, writes)
        except Exception as exc:                        # noqa: BLE001
            if log:
                log(f"写入本地元数据层失败：{type(exc).__name__}: {str(exc)[:120]}")
            return {"ok": False, "error": type(exc).__name__, "files": 0}
        files = len([p for p in writes
                     if not str(p).startswith(("automation/", "provenance/"))])
        try:
            library.invalidate()
        except Exception:
            pass
    return {"ok": True, "files": files, "stats": stats}


def airing_notify_enabled(cfg):
    """新番开播通知开关：默认开启，auto_meta.airing_notify=false 可关闭。"""
    am = (cfg or {}).get("auto_meta") if isinstance(cfg, dict) else None
    if isinstance(am, dict):
        return bool(am.get("airing_notify", True))
    return True


def _airing_notify_days(cfg):
    am = (cfg or {}).get("auto_meta") if isinstance(cfg, dict) else None
    try:
        days = int((am or {}).get("airing_notify_recent_days", 3))
    except (TypeError, ValueError):
        days = 3
    return max(0, min(days, 30))


def _premiere_entries(work):
    """每季的首集（最小集号且已定档）：用于识别新番/新季开播。"""
    out = []
    by_season = {}
    for r in _ep_rows(work):
        if not r.get("aired"):
            continue
        cur = by_season.get(r["sn"])
        if cur is None or r["ep"] < cur["ep"]:
            by_season[r["sn"]] = r
    for sn in sorted(by_season):
        r = by_season[sn]
        out.append({"sn": sn, "ep": r["ep"], "aired": r["aired"],
                    "name": r.get("name") or ""})
    return out


def notify_airing_premieres(works, cfg=None, today=None, log=None):
    """元数据发现新番/新季开播时推送通知；按 work/season/episode 去重持久化。"""
    if not airing_notify_enabled(cfg if cfg is not None else C.load()):
        return []
    import datetime
    today = today or time.strftime("%Y-%m-%d")
    try:
        y, m, d = (int(x) for x in today.split("-"))
        today_date = datetime.date(y, m, d)
    except (TypeError, ValueError):
        return []
    days = _airing_notify_days(cfg if cfg is not None else C.load())
    notified = []
    pending = []
    with _STATE_LOCK:
        st = _state_load()
        seen = st.get("airing_notified")
        if not isinstance(seen, dict):
            seen = {}
        cutoff = today_date - datetime.timedelta(days=365)
        for key, val in list(seen.items()):
            aired = _norm_date((val or {}).get("aired") if isinstance(val, dict) else "")
            if aired:
                try:
                    ay, am, ad = (int(x) for x in aired.split("-"))
                    if datetime.date(ay, am, ad) < cutoff:
                        seen.pop(key, None)
                except (TypeError, ValueError):
                    pass
        for work in works or []:
            if not isinstance(work, dict):
                continue
            wid = str(work.get("id") or "")
            title = str(work.get("title") or work.get("name") or "")
            if not wid or not title:
                continue
            for item in _premiere_entries(work):
                aired = item["aired"]
                try:
                    ay, am, ad = (int(x) for x in aired.split("-"))
                    delta = (today_date - datetime.date(ay, am, ad)).days
                except (TypeError, ValueError):
                    continue
                if not (0 <= delta <= days):
                    continue
                key = f"{wid}:{item['sn']}:{item['ep']}"
                if key in seen:
                    continue
                pending.append((key, work, title, item, aired))
        for key, work, title, item, aired in pending:
            try:
                import notify
                ep = int(item["ep"])
                sn = int(item["sn"])
                body = f"{title} 第{sn}季第{ep}集已开播（{aired}）"
                if item.get("name"):
                    body = f"{title} S{sn:02d}E{ep:02d} 已开播（{aired}）：{item['name']}"
                notify.push(f"新番开播：{title}", body, kind="airing_premiere",
                            extra={"work_id": str(work.get("id") or ""), "season": sn,
                                   "episode": ep, "aired": aired})
            except Exception as exc:                    # noqa: BLE001
                if log:
                    log(f"新番开播通知失败：{title}（{str(exc)[:80]}）")
                continue
            seen[key] = {"aired": aired, "title": title,
                         "at": int(time.time())}
            notified.append({"work_id": str(work.get("id") or ""), "title": title,
                             "season": item["sn"], "episode": item["ep"], "aired": aired})
            if log:
                log(f"新番开播通知：{title} S{int(item['sn']):02d}E{int(item['ep']):02d}（{aired}）")
        if notified:
            st["airing_notified"] = seen
            _state_save(st)
    return notified


def run_once(cfg=None, log=None, workers=4, recent_days=60, save_thumb=True):
    cfg = cfg or C.load()
    if not (cfg.get("auto_meta") or {}).get("enabled", True):
        return {"ok": True, "skipped": True, "added": 0}
    today = time.strftime("%Y-%m-%d")
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    try:
        works, _ = library.merged(meta_dir)
    except Exception:
        works = library.catalog()
    # 本地刷新与在线协作任务保持同一份“在播/未完结”清单，不再按近4季度猜测。
    ids = airing_ids()
    if ids is not None:
        cand = [w for w in works if str(w.get("id")) in ids]
    else:
        cand = [w for w in works if is_candidate(w, today, recent_days)]
    added_total = 0
    errors = []
    checked = 0

    def task(w):
        try:
            return w, sync_work(w, cfg, today=today, log=log, save_thumb=save_thumb), ""
        except Exception as exc:                 # noqa: BLE001
            return w, 0, str(exc)[:120]

    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        for w, n, err in ex.map(task, cand):
            checked += 1
            added_total += n or 0
            if err:
                errors.append((w.get("title"), err))
    airing_notified = []
    if cand:
        try:
            airing_notified = notify_airing_premieres(cand, cfg, today=today, log=log)
        except Exception as exc:                 # noqa: BLE001
            if log:
                log(f"新番开播通知异常：{str(exc)[:120]}")
    extras = {"ok": True, "files": 0, "skipped": "disabled"}
    if local_extras_enabled(cfg) and cand:
        extras = refresh_local_extras(cand, works, cfg, today=today, log=log)
    if added_total or extras.get("files"):
        # 写入本地自更新层 backing 后重挂载 OverlayFS，让合并视图立即看到新集。
        ML.request_view_reload(wait=True, log=log)
        try:
            library.invalidate()
        except Exception:
            pass
    if added_total or extras.get("files"):
        _write_meta_marker()
        trigger_follow_refresh("episodes_added" if added_total else "local_extras",
                               log=log, added=added_total,
                               files=extras.get("files") or 0)
    with _STATE_LOCK:
        st = _state_load()
        st.update(last_run=int(time.time()), last_day=today, checked=checked,
                  added=added_total, candidates=len(cand),
                  airing_notified=len(airing_notified),
                  extras={k: v for k, v in extras.items() if k != "stats"},
                  errors=errors[:20], updated_at=time.strftime("%F %T"))
        _state_save(st)
    if log:
        log(f"元数据自动检查完成：候选 {len(cand)} 部，新增 {added_total} 集" +
            (f"，增量文件 {extras.get('files')} 个" if extras.get("files") else "") +
            (f"，开播通知 {len(airing_notified)} 条" if airing_notified else "") +
            (f"，失败 {len(errors)} 部" if errors else ""))
    return {"ok": True, "checked": checked, "candidates": len(cand), "added": added_total,
            "airing_notified": airing_notified,
            "extras": extras, "errors": errors[:20], "last_day": today}


def loop(log=None, stop_event=None):
    """后台循环：定期检查；元数据新增集/视频就绪事件会立即唤醒。"""
    initial = float(os.environ.get("CHASEANIME_AUTO_META_INITIAL_DELAY") or 45)
    if wait_for_event(initial, stop_event):
        pass
    last_run = 0.0
    last_video = _video_version()
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            cfg = C.load()
            ms = cfg.get("meta_sync") or {}
            auto = cfg.get("auto_meta") or {}
            mode_ok = (str(ms.get("mode") or "local") != "git"
                       and bool(auto.get("enabled", True)))
            iv = max(300, int(auto.get("interval_minutes") or 180) * 60)
            now = time.time()
            video_now = _video_version()
            if last_video is not None and video_now is not None and video_now != last_video:
                last_video = video_now
                notify_event("video_ready", internal=True, version=video_now)
                trigger_follow_refresh("video_ready", log=log)
            external = _consume_external_event()
            due = last_run == 0.0 or (now - last_run >= iv)
            if mode_ok and (due or external):
                r = run_once(cfg, log=log, workers=4)
                last_run = time.time()
                if r.get("added") or (r.get("extras") or {}).get("files"):
                    jf = cfg.get("jellyfin") or {}
                    if jf.get("url") and jf.get("api_key"):
                        try:
                            import jelly
                            jelly.refresh_all(jf["url"], jf["api_key"])
                        except Exception:
                            pass
            elif not mode_ok:
                last_run = last_run or time.time()
            if mode_ok:
                target = (last_run or time.time()) + iv
                wait_s = max(1.0, min(iv, target - time.time()))
            else:
                wait_s = 30.0
            # 分片等待以便及时感知 video_events 版本变化。
            if wait_for_event(min(wait_s, 15.0), stop_event):
                last_run = 0.0
        except Exception as exc:                 # noqa: BLE001
            if log:
                log(f"元数据自动检查异常：{str(exc)[:160]}")
            last_run = time.time()
