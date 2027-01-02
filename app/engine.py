"""追番下载引擎：找源（蜜柑 / Nyaa）→ 懒猫下载器或 115 离线下载 → 生成 strm → 刷 Jellyfin"""
import timing
import config as C
import base64, copy, datetime, email.utils, hashlib, json, os, re, threading, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

import library
import source_sites
import cloud_gate
import download_sources as DS
import video_store
import v115
import lazy_drive
import videolayout as VL
import vbili
import meta_layout as ML
import task_state as TS
import download_history
import notify
import video_manager

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ChaseAnime/1.0"
VIDEO_EXT = (".mkv", ".mp4", ".ts", ".avi", ".m2ts", ".mov", ".flv", ".wmv")

STATE = {"running": False, "last_run": 0, "last_result": None, "log": []}
# Follow scans and playback passes may overlap, but two passes of the same kind
# must not mutate their snapshots at the same time.  Config merges and per
# episode submissions have narrower locks so network/115/ffmpeg work never
# holds a process-wide lock.
RUN_LOCK = threading.RLock()  # compatibility name: serializes routine scans
PLAYBACK_LOCK = threading.RLock()
_STATE_LOCK = threading.RLock()
_SAVE_LOCK = threading.RLock()
_EPISODE_GUARD = threading.Lock()
_EPISODE_INFLIGHT = set()
_TASK_INFLIGHT = set()
_RUN_TLS = threading.local()
_ACTIVE_RUNS = 0


def _claim_episode(work_id, season, episode):
    key = (str(work_id or ""), str(season or "1"), str(episode or ""))
    with _EPISODE_GUARD:
        if key in _EPISODE_INFLIGHT or any(task_key[:3] == key for task_key in _TASK_INFLIGHT):
            return False
        if getattr(_RUN_TLS, "defer_episode_release", False):
            try:
                persisted = C.load().get("tasks") or []
                if any(str(t.get("work") or "") == key[0]
                       and str(t.get("season") or "1") == key[1]
                       and str(t.get("ep") or "") == key[2]
                       and str(t.get("status") or "").lower()
                       not in ("failed", "cancelled", "canceled", "done", "completed", "error")
                       for t in persisted if isinstance(t, dict)):
                    return False
            except Exception:
                pass
        _EPISODE_INFLIGHT.add(key)
        claims = getattr(_RUN_TLS, "episode_claims", None)
        if claims is None:
            claims = _RUN_TLS.episode_claims = []
        claims.append(key)
        return True


def _release_episode_claims():
    claims = getattr(_RUN_TLS, "episode_claims", ())
    if claims:
        with _EPISODE_GUARD:
            for key in claims:
                _EPISODE_INFLIGHT.discard(key)
        claims.clear()


def _claim_task(task):
    key = (str(task.get("work") or ""), str(task.get("season") or "1"),
           str(task.get("ep") or ""),
           str(task.get("hash") or task.get("cloud_hash") or task.get("bili_job")
               or task.get("downloader_id") or ""))
    with _EPISODE_GUARD:
        # Task hashes/IDs can differ across snapshots for the same episode.
        # Reserve the episode identity as well as the full task identity so
        # only one worker can process or submit it at a time.
        if (key in _TASK_INFLIGHT
                or key[:3] in _EPISODE_INFLIGHT
                or any(task_key[:3] == key[:3] for task_key in _TASK_INFLIGHT)):
            return False
        _TASK_INFLIGHT.add(key)
        claims = getattr(_RUN_TLS, "task_claims", None)
        if claims is None:
            claims = _RUN_TLS.task_claims = []
        claims.append(key)
        return True


def _release_task_claims():
    claims = getattr(_RUN_TLS, "task_claims", ())
    if claims:
        with _EPISODE_GUARD:
            for key in claims:
                _TASK_INFLIGHT.discard(key)
        claims.clear()


def _playback_waiting():
    try:
        import event_checker
        return event_checker.playback_request_pending()
    except Exception:
        return False


def _byte_count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _log(msg):
    line = f"[{time.strftime('%F %T')}] {msg}"
    with _STATE_LOCK:
        STATE["log"].append(line)
        del STATE["log"][:-100]
    print(line, flush=True)


def state_snapshot(log_limit=None):
    """Return a consistent, detached view of engine status for API readers."""
    with _STATE_LOCK:
        log = list(STATE["log"])
        if log_limit is not None:
            log = log[-max(0, int(log_limit)):]
        return {"running": bool(STATE["running"]),
                "last_run": int(STATE["last_run"] or 0),
                "last_result": copy.deepcopy(STATE.get("last_result")),
                "log": log}


def _record_result(result, timestamp=None):
    with _STATE_LOCK:
        STATE["last_run"] = int(time.time() if timestamp is None else timestamp)
        STATE["last_result"] = copy.deepcopy(result)
        return STATE["last_run"]


def _done_notify_title(work, task):
    return video_manager.VideoManager.done_notify_title(work, task)


def _get(url, timeout=None, headers=None, retries=3):
    """带重试：蜜柑/nyaa 偶发 SSL EOF / 连接重置，不重试会误判“没找到发布源”"""
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    last = None
    for i in range(retries):
        try:
            rq = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(rq, timeout=timeout or timing.seconds("network_seconds")).read()
        except Exception as e:                      # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise last


# ---------------- 种子 / infohash ----------------
def _bdecode(data, i=0):
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        out, i = [], i + 1
        while data[i:i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out, i = {}, i + 1
        while data[i:i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1:j + 1 + n], j + 1 + n
    raise ValueError("bad bencode")


def infohash_of_torrent(raw: bytes) -> str:
    """从 .torrent 字节算 btih（sha1 of bencoded info dict）"""
    try:
        # 找到 info 字典的原始字节范围
        i = raw.index(b"4:info") + 6
        depth, j = 0, i
        if raw[j:j + 1] == b"d":
            depth, j = 1, j + 1
            while depth > 0:
                ch = raw[j:j + 1]
                if ch == b"d" or ch == b"l":
                    depth += 1
                    j += 1
                elif ch == b"e":
                    depth -= 1
                    j += 1
                elif ch == b"i":
                    j = raw.index(b"e", j) + 1
                elif ch.isdigit():
                    k = raw.index(b":", j)
                    n = int(raw[j:k])
                    j = k + 1 + n
                else:
                    return ""
        info_bytes = raw[i:j]
        return hashlib.sha1(info_bytes).hexdigest()
    except Exception:
        try:
            d, _ = _bdecode(raw)
            info = d.get(b"info")
            if isinstance(info, dict):
                return hashlib.sha1(b"d" + b"".join(
                    _bencode(k) + _bencode(v) for k, v in sorted(info.items())) + b"e").hexdigest()
        except Exception:
            pass
        return ""


def _bencode(v):
    if isinstance(v, int):
        return b"i" + str(v).encode() + b"e"
    if isinstance(v, bytes):
        return str(len(v)).encode() + b":" + v
    if isinstance(v, str):
        b = v.encode()
        return str(len(b)).encode() + b":" + b
    if isinstance(v, list):
        return b"l" + b"".join(_bencode(x) for x in v) + b"e"
    if isinstance(v, dict):
        return b"d" + b"".join(_bencode(k) + _bencode(x) for k, x in sorted(v.items())) + b"e"
    return b""


# ---------------- 解析标题 ----------------
BATCH_TOKENS = ("合集", "全集", "总集篇", "總集篇", "Fin")


def parse_batch_range(title):
    """Return (a, b) for an explicit episode range; None means whole season."""
    t = str(title or "")
    t_clean = re.sub(r"(?i)\b(?:season|s)\s*\d{1,2}\s*[-~]\s*\d{1,3}\b", " ", t)
    m = re.search(r"S\d+E(\d{1,3})\s*[-~]\s*E?(\d{1,3})", t_clean, re.I)
    if not m:
        m = re.search(r"(?<![0-9])(\d{1,3})\s*[-~]\s*(\d{1,3})(?![0-9])", t_clean)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if 1 <= a < b <= 300:
            return a, b
    return None


def is_batch_title(title):
    t = str(title or "")
    if parse_batch_range(t):
        return True
    return any(x in t for x in BATCH_TOKENS)


def _normalize_range(value):
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            a, b = int(value[0]), int(value[1])
        except (TypeError, ValueError):
            return None
        return [a, b] if 0 < a <= b else None
    return None


def _batch_info(it):
    """Return (True, range_or_None) for a batch candidate, else None."""
    if not isinstance(it, dict):
        return None
    if it.get("batch") is True:
        return True, _normalize_range(it.get("episode_range"))
    if it.get("batch") is False:
        return None
    if "episode_range" in it and it.get("ep") in (None, "") and it.get("episode") in (None, ""):
        return True, _normalize_range(it.get("episode_range"))
    if it.get("ep") not in (None, "") or it.get("episode") not in (None, ""):
        return None
    title = str(it.get("release_title") or it.get("title") or "")
    if title and is_batch_title(title):
        return True, parse_batch_range(title)
    return None


def is_batch_item(it):
    return _batch_info(it) is not None


def _as_batch_item(it):
    info = _batch_info(it)
    if not info:
        return it
    out = dict(it)
    out["batch"] = True
    out["episode_range"] = info[1]
    if out.get("release_title") in (None, ""):
        out["release_title"] = out.get("title") or ""
    if out.get("title") in (None, ""):
        out["title"] = out.get("release_title") or ""
    out.pop("episode", None)
    out.pop("ep", None)
    return out


def parse_ep(title: str):
    """从发布标题里猜集号；仅用于单集匹配，合集标题在此路径一律拒绝。"""
    if is_batch_title(title):
        return None
    m = re.search(r"S\d+E(\d+)", title, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"第\s*(\d{1,4})\s*[话集話]", title)
    if m:
        return int(m.group(1))
    m = re.search(r"[-–—]\s*(\d{1,4})\s*(?:[\[\(（]|$)", title)
    if m:
        return int(m.group(1))
    # 蜜柑常见多语言标题：`番名 05|ロメリア... 05❘Romelia... 05(1080P)`
    m = re.search(r"(?:^|[\s\]】])(\d{1,4})(?=\s*[|｜❘])", title)
    if m:
        return int(m.group(1))
    # 常见 `番名 12 [1080P]` / `番名 12 (1080P)` / `番名 12`
    m = re.search(r"\s(\d{1,4})\s*(?=[\[\(（【]|$)", title)
    if m:
        return int(m.group(1))
    ms = re.findall(r"[\[\(（【](\d{1,4})[\]\)）】]", title)
    for x in reversed(ms):
        n = int(x)
        if 1 <= n <= 400:
            return n
    return None


QUAL_ORDER = ["2160p", "4K", "1080p", "1080P", "720p", "BDRip", "WebRip", "WEB-DL",
              "Hi10", "10bit", "HEVC", "x265", "AVC", "x264", "FLAC", "AAC"]


def score(title: str):
    """质量打分：分辨率 >> 10bit/编码 > 字幕等"""
    low = title.lower()
    sc = 0
    if "2160p" in low or "4k" in low:
        sc += 100
    if "1080p" in low:
        sc += 60
    if "720p" in low:
        sc += 10
    if "10bit" in low or "hi10" in low or "ma10" in low:
        sc += 15
    if "hevc" in low or "x265" in low:
        sc += 8
    if "bdrip" in low:
        sc += 20
    elif "webrip" in low or "web-dl" in low or "webdl" in low:
        sc += 12
    if "简" in title or "繁" in title or "中字" in title or "内嵌" in title or "内封" in title:
        sc += 10
    if "双语" in title or "简日" in title or "简繁" in title:
        sc += 4
    return sc


def _item_episode(it):
    if is_batch_item(it):
        return None
    ep = it.get("ep")
    if ep is None:
        ep = parse_ep(str(it.get("title") or it.get("release_title") or ""))
    try:
        return int(ep) if ep is not None else None
    except (TypeError, ValueError):
        return None


def _item_group(it) -> str:
    if str(it.get("source") or "") == "bilibili":
        return "B站"
    q = it.get("quality")
    g = q.get("group") if isinstance(q, dict) else ""
    if not g:
        t = str(it.get("release_title") or it.get("title") or "")
        m = re.match(r"[\[【]([^\]】]{1,64})[\]】]", t)
        if m:
            g = m.group(1)
        elif "/" in t:
            g = t.split("/", 1)[0].strip()[:64]
    if not g:
        g = "source:" + str(it.get("source") or "unknown")
    return re.sub(r"\s+", " ", str(g)).strip() or "source:unknown"


def _item_up(it) -> str:
    q = it.get("quality") if isinstance(it, dict) else None
    up = q.get("up") if isinstance(q, dict) else ""
    bili_ep = it.get("bili_ep") if isinstance(it, dict) else None
    return str(up or (bili_ep.get("author") if isinstance(bili_ep, dict) else "") or "").strip()


def _filter_follow_source_up(items, source, up):
    """Apply a saved UP preference to Bilibili candidates; legacy empty prefs keep old behavior."""
    target = str(up or "").strip()
    if str(source or "") != "bilibili" or not target:
        return items
    norm = _norm_group_name(target)
    return [it for it in (items or [])
            if str(it.get("source") or "") != "bilibili" or _norm_group_name(_item_up(it)) == norm]


def _item_score(it) -> float:
    sc = it.get("score")
    if sc is None:
        sc = score(str(it.get("release_title") or it.get("title") or ""))
    try:
        return float(sc)
    except (TypeError, ValueError):
        return 0.0


def _season_expected_eps(work, season):
    """已播出集号集合：已完结番=整季；连载中=只算已经播出的集，未播的不扣分。"""
    season = library.resolve_season_number(work or {}, season)
    all_eps = []
    released = []
    undated = []
    future = False
    today = time.strftime("%F")
    for sn in (work.get("seasons") or []):
        try:
            if int(sn.get("season") or 1) != int(season):
                continue
        except (TypeError, ValueError):
            continue
        for e in (sn.get("episodes") or sn.get("eps") or []):
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or 0)
            except (TypeError, ValueError):
                continue
            if ep <= 0:
                continue
            all_eps.append(ep)
            aired = str(e.get("aired") or "")[:10]
            if not aired:
                undated.append(ep)
            elif aired > today:
                future = True
            else:
                released.append(ep)
    if future:
        return set(released)
    if released or undated:
        return set(released) | set(undated)
    return set(all_eps)


def choose_series_source(items, preferred="", expected_eps=None):
    """按整季候选覆盖率选一个统一来源；不完整的零散高清资源降权。"""
    groups = {}
    exp = set(int(x) for x in (expected_eps or []) if str(x).strip())
    all_eps = set(exp)
    for it in items:
        # B站官方直下 is a follow fallback, not an offlineable default source.
        if str(it.get("source") or "").lower() == "bilibili" or it.get("direct"):
            continue
        ep = _item_episode(it)
        if not ep:
            continue
        all_eps.add(ep)
        g = _item_group(it)
        sc = _item_score(it)
        b = groups.setdefault(g, {})
        if ep not in b or sc > b[ep][0]:
            b[ep] = (sc, it)
    if not groups:
        return "", {"groups": 0, "total": 0, "coverage": 0, "avg": 0.0, "full": False}
    total = len(all_eps)
    pref = str(preferred or "").strip().lower()
    rows = []
    for g, eps in groups.items():
        cov = len([e for e in eps if e in all_eps])
        avg = sum(v[0] for v in eps.values()) / max(1, len(eps))
        full = cov == total
        prefer_full = bool(pref) and g.strip().lower() == pref and full
        rows.append(((1 if prefer_full else 0, 1 if full else 0,
                      (cov / total if total else 0.0), avg), g, cov, avg, full))
    rows.sort(key=lambda x: x[0], reverse=True)
    _, g, cov, avg, full = rows[0]
    return g, {"groups": len(groups), "total": total, "coverage": cov,
               "avg": avg, "full": full}


def _norm_group_name(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _match_group_name(items, name):
    """把保存的字幕组名匹配回当前候选里的实际写法；不存在则原样返回。"""
    target = _norm_group_name(name)
    if not target:
        return ""
    for it in items or []:
        g = _item_group(it)
        if _norm_group_name(g) == target:
            return g
    return str(name or "").strip()


def _pub_timestamp(value):
    """解析 RSS/sidecar 里的发布时间（ISO 或 RFC2822），返回 epoch 秒。"""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", text):
            dt = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
        else:
            dt = email.utils.parsedate_to_datetime(text)
        if not dt:
            return 0.0
        if dt.tzinfo is None:
            return time.mktime(dt.timetuple())
        return float(dt.timestamp())
    except Exception:
        return 0.0


def detect_follow_source_lag(items, chosen_group, expected_eps=None, have=None,
                             base_ep=0, threshold_days=7, now_ts=None):
    """已选来源缺少、但其他来源已发布且已满 threshold_days 的新集。

    只统计追番新增集（> base_ep，且本地尚未有）。返回每集最快来源与滞后天数。
    """
    if not chosen_group:
        return []
    try:
        base_ep = int(base_ep or 0)
    except (TypeError, ValueError):
        base_ep = 0
    have_set = set()
    for x in (have or []):
        try:
            have_set.add(int(x))
        except (TypeError, ValueError):
            pass
    by_ep = {}
    required = set()
    for x in (expected_eps or []):
        try:
            required.add(int(x))
        except (TypeError, ValueError):
            pass
    for it in items or []:
        ep = _item_episode(it)
        if not ep:
            continue
        by_ep.setdefault(int(ep), {}).setdefault(_item_group(it), []).append(it)
        required.add(int(ep))
    now = time.time() if now_ts is None else float(now_ts)
    out = []
    for ep in sorted(required):
        if ep <= base_ep or ep in have_set:
            continue
        groups = by_ep.get(ep) or {}
        if not groups:
            continue
        if any(_norm_group_name(g) == _norm_group_name(chosen_group) for g in groups):
            continue
        fastest = None
        for g, its in groups.items():
            if _norm_group_name(g) == _norm_group_name(chosen_group):
                continue
            for it in its:
                ts = _pub_timestamp(it.get("pub") or it.get("published") or it.get("updated"))
                if ts > 0 and (fastest is None or ts < fastest[0]):
                    fastest = (ts, g)
        if not fastest:
            continue
        age_days = (now - fastest[0]) / 86400.0
        if age_days >= float(threshold_days):
            out.append({"ep": ep, "chosen_group": chosen_group,
                        "fastest_group": fastest[1], "fastest_pub_ts": fastest[0],
                        "lag_days": round(age_days, 1)})
    return out


def _season_episode_numbers(work, season):
    season = library.resolve_season_number(work or {}, season)
    out = []
    for sn in (work or {}).get("seasons") or []:
        if not isinstance(sn, dict):
            continue
        try:
            if int(sn.get("season") or 1) != int(season):
                continue
        except (TypeError, ValueError):
            continue
        for e in sn.get("episodes") or sn.get("eps") or []:
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or 0)
            except (TypeError, ValueError):
                continue
            if ep > 0 and ep not in out:
                out.append(ep)
    return sorted(out)


def _normalize_season_items(items, work, season):
    """把绝对集号（多季作品总集编号）换算为本季集号，并丢弃超出本季的条目。"""
    season = library.resolve_season_number(work or {}, season)
    seasons = work.get("seasons") or []
    structural = []
    before = 0
    total = 0
    for sn in seasons:
        if not isinstance(sn, dict):
            continue
        try:
            n = int(sn.get("season") or 1)
        except (TypeError, ValueError):
            continue
        if n not in structural:
            structural.append(n)
        cnt = len(sn.get("episodes") or sn.get("eps") or [])
        if n < int(season):
            before += cnt
        elif n == int(season):
            total = cnt
    if before == 0 and len(structural) == 1:
        # 拆分后的单季作品只保留本季目录；发布组使用系列连续编号时，
        # 需加上系列前作集数（如第二季 E13 对应发布编号 27 = 14 + 13）。
        try:
            before = int(library.series_prior_episode_count(work or {}, season) or 0)
        except Exception:
            before = 0
    valid = set(_season_episode_numbers(work, season))
    if not valid and total:
        valid = set(range(1, total + 1))
    movie_single = False
    try:
        movie_single = bool(library.is_movie_work(work) and len(valid) == 1)
    except Exception:                                         # noqa: BLE001
        movie_single = False
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        try:
            if not library.candidate_season_ok(work, season, it):
                continue
        except Exception:                                     # noqa: BLE001
            pass
        if movie_single:
            title = str(it.get("release_title") or it.get("title") or "")
            if not library.movie_release_matches(work, title):
                continue
        if is_batch_item(it):
            out.append(_as_batch_item(it))
            continue
        if movie_single:
            ep = _item_episode(it)
            if ep is not None and 1900 <= ep <= 2099:
                ep = None
            if ep is None or ep == next(iter(valid)):
                item = dict(it)
                item["ep"] = next(iter(valid))
                item["season"] = season
                out.append(item)
                continue
            # Explicit non-1 episode number falls through to validation below.
        ep = _item_episode(it)
        if not ep:
            continue
        if valid and ep not in valid:
            mapped = ep - before
            if mapped in valid:
                it = dict(it)
                it["ep"] = mapped
            else:
                continue
        out.append(it)
    return out


def batch_episodes_for(it, work, season):
    """Resolve a batch candidate to concrete episodes (null range = whole season)."""
    info = _batch_info(it)
    if not info:
        return []
    all_eps = _season_episode_numbers(work, season)
    if not all_eps:
        all_eps = sorted(_season_expected_eps(work, season))
    rng = info[1]
    if rng is None:
        return list(all_eps)
    if all_eps:
        return [ep for ep in all_eps if rng[0] <= ep <= rng[1]]
    return list(range(rng[0], rng[1] + 1))


def item_covers_episode(it, ep, work=None, season=None):
    info = _batch_info(it)
    if not info:
        return False
    rng = info[1]
    try:
        ep = int(ep)
    except (TypeError, ValueError):
        return False
    if rng is None:
        if work is not None and season is not None:
            eps = _season_episode_numbers(work, season)
            if eps:
                return ep in eps
        return True
    return rng[0] <= ep <= rng[1]


FOLLOW_BATCH_MIN_SCORE = 300


def batch_covers_whole_season(it, work=None, season=None, expected_eps=None):
    """True when a batch candidate covers the entire season (null range = whole season)."""
    info = _batch_info(it)
    if not info:
        return False
    rng = info[1]
    if rng is None:
        return True
    eps = set()
    for x in expected_eps or []:
        try:
            if int(x) > 0:
                eps.add(int(x))
        except (TypeError, ValueError):
            pass
    if not eps and work is not None and season is not None:
        eps = set(_season_episode_numbers(work, season))
    if not eps:
        return False
    return all(rng[0] <= ep <= rng[1] for ep in eps)


def batch_quality_ok(it):
    """Quality gate for follow-mode whole-season batch recommendations."""
    q = it.get("quality")
    q = q if isinstance(q, dict) else {}
    res = str(q.get("resolution") or "").strip().lower()
    title = str(it.get("release_title") or it.get("title") or "")
    low = title.lower()
    explicit_hi = "2160p" in low or "4k" in low or "1080p" in low or res in ("2160p", "4k", "1080p")
    explicit_lo = (not explicit_hi) and ("720p" in low or "480p" in low or res in ("720p", "480p"))
    if explicit_lo:
        return False
    if explicit_hi:
        return True
    return _item_score(it) >= FOLLOW_BATCH_MIN_SCORE


def pick_follow_batch(items, work=None, season=None, expected_eps=None, group=""):
    """Pick a quality-approved whole-season batch for follow-mode downloading."""
    pref = _norm_group_name(group)
    cands = []
    for it in items or []:
        if not is_batch_item(it):
            continue
        if pref and _norm_group_name(_item_group(it)) != pref:
            continue
        if not batch_covers_whole_season(it, work=work, season=season,
                                         expected_eps=expected_eps):
            continue
        if not batch_quality_ok(it):
            continue
        cands.append(_as_batch_item(it))
    if not cands:
        return None
    return max(cands, key=lambda x: (_item_score(x), _byte_count(x.get("size"))))


def choose_follow_source_group(items, preferred="", expected_eps=None, work=None, season=None):
    """Follow source selection: recommend a qualifying whole-season batch first."""
    batch = pick_follow_batch(items, work=work, season=season,
                              expected_eps=expected_eps, group=preferred)
    if batch:
        eps = set()
        for x in expected_eps or []:
            try:
                if int(x) > 0:
                    eps.add(int(x))
            except (TypeError, ValueError):
                pass
        if not eps and work is not None and season is not None:
            eps = set(_season_episode_numbers(work, season))
        total = len(eps)
        return _item_group(batch), {"groups": 1, "total": total, "coverage": total,
                                    "avg": _item_score(batch), "full": total > 0,
                                    "batch": True}
    return choose_series_source(items, preferred, expected_eps=expected_eps)


def pick_batch_item(items, episode=None, work=None, season=None, preferred_group=""):
    """Pick the highest-scored batch candidate covering episode."""
    cands = []
    for it in items or []:
        if not is_batch_item(it):
            continue
        if episode is not None and not item_covers_episode(it, episode, work, season):
            continue
        cands.append(_as_batch_item(it))
    if not cands:
        return None
    pref = _norm_group_name(preferred_group)

    def _rank(it):
        gmatch = 1 if pref and _norm_group_name(_item_group(it)) == pref else 0
        return (gmatch, _item_score(it), _byte_count(it.get("size")))

    return max(cands, key=_rank)


def _items_from_sidecars(side, season_filter=None):
    out = []
    seen_batches = set()
    for src in list(side or []):
        if not isinstance(src, dict):
            continue
        sn = src.get("season")
        if season_filter is not None and sn is not None:
            try:
                if int(sn) != int(season_filter):
                    continue
            except (TypeError, ValueError):
                pass
        title = src.get("release_title") or src.get("title") or ""
        batch_info = _batch_info(src)
        if batch_info is not None:
            item = {
                "title": title,
                "release_title": title,
                "torrent": src.get("magnet") or src.get("torrent_url") or src.get("torrent") or "",
                "torrent_url": src.get("torrent_url") or "",
                "torrent_b64": src.get("torrent_b64") or "",
                "magnet": src.get("magnet") or "",
                "infohash": src.get("infohash") or "",
                "size": src.get("size") or 0,
                "season": sn if sn not in (None, "") else (1 if season_filter is not None else None),
                "source": src.get("source") or "",
                "quality": src.get("quality"),
                "score": src.get("score"),
                "pub": src.get("pub") or src.get("published") or src.get("updated") or "",
                "batch": True,
                "episode_range": batch_info[1],
            }
            key = (item.get("season"), item.get("source"), item.get("release_title"),
                   item.get("magnet") or item.get("torrent_url") or item.get("infohash"),
                   tuple(item["episode_range"]) if item.get("episode_range") else None)
            if key in seen_batches:
                continue
            seen_batches.add(key)
            out.append(item)
            continue
        ep = src.get("episode") if src.get("episode") is not None else src.get("ep")
        if ep is None:
            ep = parse_ep(str(src.get("release_title") or src.get("title") or ""))
        if ep is None:
            continue
        out.append({
            "title": title,
            "torrent": src.get("magnet") or src.get("torrent_url") or src.get("torrent") or "",
            "torrent_url": src.get("torrent_url") or "",
            "torrent_b64": src.get("torrent_b64") or "",
            "magnet": src.get("magnet") or "",
            "infohash": src.get("infohash") or "",
            "size": src.get("size") or 0,
            "ep": int(ep),
            "season": sn,
            "source": src.get("source") or "",
            "quality": src.get("quality"),
            "score": src.get("score"),
            "pub": src.get("pub") or src.get("published") or src.get("updated") or "",
            "page_url": src.get("page_url") or "",
            "direct": bool(src.get("direct")),
            "remaster": bool(src.get("remaster")),
            "bili_ep": src.get("bili_ep") if isinstance(src.get("bili_ep"), dict) else None,
        })
    return out


def group_of(title: str) -> str:
    m = re.match(r"[\[【]([^\]】]{1,24})[\]】]", title)
    if m:
        return m.group(1)
    if "/" in title:
        return title.split("/")[0][:24].strip()
    return ""


# ---------------- 源 ----------------
def _magnet_infohash(url):
    m = re.search(r"xt=urn:btih:([0-9A-Za-z]+)", str(url or ""))
    if not m:
        return ""
    h = m.group(1)
    if len(h) == 32:
        try:
            h = base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return h.lower() if len(h) == 40 and re.fullmatch(r"[0-9a-fA-F]{40}", h) else ""


def _rss_items(xml_bytes):
    try:
        root = ET.fromstring(xml_bytes)
    except Exception:
        return []
    out = []
    for it in root.iter("item"):
        t = (it.findtext("title") or "").strip()
        enc = it.find("enclosure")
        torrent = enc.get("url") if enc is not None else ""
        infohash = ""
        for child in it:
            if child.tag.endswith("infoHash") and child.text:
                infohash = child.text.strip()
        if torrent.startswith("magnet:") and not infohash:
            infohash = _magnet_infohash(torrent)
        link = (it.findtext("link") or "").strip()
        if link.endswith(".torrent") and not torrent:
            torrent = link
        if torrent.startswith("magnet:") and not infohash:
            infohash = _magnet_infohash(torrent)
        pub = (it.findtext("pubDate") or "").strip()
        if not pub:
            chp = next((c for c in it.iter() if c.tag.endswith("pubDate") and c.text), None)
            if chp is not None:
                pub = chp.text.strip()
        size = 0
        if enc is not None:
            try:
                size = int(str(enc.get("length") or "0").strip() or 0)
            except Exception:
                size = 0
        for c in it.iter():
            if c.tag.endswith("contentLength") and c.text and not size:
                try:
                    size = int(c.text.strip())
                except Exception:
                    pass
        out.append({"title": t, "torrent": torrent, "infohash": infohash, "pub": pub, "size": size})
    # Atom 使用命名空间、entry 和带 href 的 link。
    for entry in (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] == "entry"):
        fields = {e.tag.rsplit("}", 1)[-1]: (e.text or "").strip() for e in entry}
        links = [e for e in entry if e.tag.rsplit("}", 1)[-1] == "link"]
        torrent = ""
        for link in links:
            href = link.get("href") or ""
            if link.get("rel") == "enclosure" or href.startswith("magnet:") or href.endswith(".torrent"):
                torrent = href
                break
        ih = fields.get("infoHash") or fields.get("infohash") or _magnet_infohash(torrent)
        out.append({"title": fields.get("title", ""), "torrent": torrent, "infohash": ih,
                    "pub": fields.get("published") or fields.get("updated") or "", "size": 0})
    return out


def _source_cfg(cfg, key):
    src = (cfg.get("sources") or {}).get(key) or {}
    return src if isinstance(src, dict) else {}


def source_base(cfg, key, default):
    v = _source_cfg(cfg, key)
    base = str(v.get("base_url") or "").strip().rstrip("/")
    return base or default


def source_enabled(cfg, key, default=True):
    v = _source_cfg(cfg, key)
    return bool(v.get("enabled", default))


def mikan_search(name, log=_log, base_url="https://mikanime.tv", timeout=None, retries=3):
    base = (base_url or "https://mikanime.tv").rstrip("/")
    q = urllib.parse.quote(name)
    url = base + "/RSS/Search?searchstr=" + q
    try:
        items = _rss_items(_get(url, timeout=timeout or timing.seconds("search_seconds"), retries=retries))
        # Mikan RSS 搜索最多只返回最近 100 条；当番剧集数/字幕组较多时，
        # 更早的集会被挤出列表，导致“缺集”。通过搜索结果页找到 bangumiId，
        # 再取该条目完整的 RSS，把被截断的条目补回来。
        if len(items) >= 80:
            try:
                html = _get(base + "/Home/Search?searchstr=" + q,
                            timeout=timeout or timing.seconds("search_seconds"), retries=retries).decode("utf-8", "ignore")
                ids = []
                for bid in re.findall(r"/Home/Bangumi/(\d+)", html):
                    if bid not in ids:
                        ids.append(bid)
                seen = {(str(x.get("title") or ""), str(x.get("link") or ""), str(x.get("torrent") or "")) for x in items}
                for bid in ids[:3]:
                    try:
                        extra = _rss_items(_get(base + "/RSS/Bangumi?bangumiId=" + bid,
                                                timeout=timeout or timing.seconds("search_seconds"), retries=retries))
                    except Exception:
                        continue
                    for it in extra:
                        key = (str(it.get("title") or ""), str(it.get("link") or ""), str(it.get("torrent") or ""))
                        if key not in seen:
                            seen.add(key)
                            items.append(it)
            except Exception:
                pass
        return items
    except Exception as e:                          # noqa: BLE001
        log(f"蜜柑搜索失败 {name}: {str(e)[:60]}")
        return []


def nyaa_search(name, log=_log, base_url="https://nyaa.si", timeout=None, retries=3):
    base = (base_url or "https://nyaa.si").rstrip("/")
    # c=1_0 = 全部动画分类；c=1_2 仅英文翻译，会漏掉中文/生肉发布。
    url = base + "/?page=rss&q=" + urllib.parse.quote(name) + "&c=1_0"
    try:
        return _rss_items(_get(url, timeout=timeout or timing.seconds("search_seconds"), retries=retries))
    except Exception as e:                          # noqa: BLE001
        log(f"Nyaa 搜索失败 {name}: {str(e)[:60]}")
        return []


def dmhy_search(name, log=_log, base_url="https://www.dmhy.org", timeout=None, retries=3):
    base = (base_url or "https://www.dmhy.org").rstrip("/")
    url = base + "/topics/rss/rss.xml?keyword=" + urllib.parse.quote(name)
    try:
        return _rss_items(_get(url, timeout=timeout or timing.seconds("search_seconds"), retries=retries))
    except Exception as e:                          # noqa: BLE001
        log(f"动漫花园搜索失败 {name}: {str(e)[:60]}")
        return []


def acg_rip_search(name, log=_log, base_url="https://acg.rip", timeout=None, retries=3):
    base = (base_url or "https://acg.rip").rstrip("/")
    url = base + "/.xml?term=" + urllib.parse.quote(name)
    try:
        return _rss_items(_get(url, timeout=timeout or timing.seconds("search_seconds"), retries=retries))
    except Exception as e:                          # noqa: BLE001
        log(f"ACG.RIP 搜索失败 {name}: {str(e)[:60]}")
        return []


def rss_search(name, url_tpl, log=_log, label="自定义 RSS", timeout=None, retries=3):
    """通用 RSS/Atom 搜索源：url_tpl 用 {query} 占位；没有占位则自动追加 q= 参数。"""
    q = urllib.parse.quote(name)
    tpl = str(url_tpl or "").strip()
    if not tpl:
        return []
    if "{query}" in tpl:
        url = tpl.replace("{query}", q)
    else:
        url = tpl + ("&" if "?" in tpl else "?") + "q=" + q
    try:
        return _rss_items(_get(url, timeout=timeout or timing.seconds("search_seconds"), retries=retries))
    except Exception as e:                          # noqa: BLE001
        log(f"{label} 搜索失败 {name}: {str(e)[:60]}")
        return []


def search_site(cfg, sid, name, log=_log, timeout=None, retries=3):
    site = source_sites.by_id(sid)
    if not site:
        return []
    base = source_base(cfg, sid, site["url"])
    kind = site.get("kind")
    if kind == "mikan":
        return mikan_search(name, log=log, base_url=base, timeout=timeout, retries=retries)
    if kind == "dmhy":
        return dmhy_search(name, log=log, base_url=base, timeout=timeout, retries=retries)
    if kind == "acg_rip":
        return acg_rip_search(name, log=log, base_url=base, timeout=timeout, retries=retries)
    if kind == "nyaa":
        return nyaa_search(name, log=log, base_url=base, timeout=timeout, retries=retries)
    return []


def collect_sources(cfg, name, chans, log=_log, timeout=None):
    """按用户渠道选择并发查询内置来源与自定义 RSS 来源。

    交互式点播/追番搜索默认每次站点访问最多 15 秒、1 次尝试，避免慢站拖住用户。
    非交互任务（GitHub Actions 元数据抓取）走独立脚本，不使用这里的超时。
    """
    search_timeout = int(timeout or 15)
    search_retries = 1
    chans = list(chans or [])
    all_sources = not chans
    mounts = any(str(c).startswith("mount:") for c in chans)
    jobs = []
    for site in source_sites.BUILTIN_SOURCES:
        sid = site["id"]
        if not source_enabled(cfg, sid):
            continue
        include = (all_sources or sid in chans or
                   (sid in ("mikan_cn", "mikan") and
                    ("mikan" in chans or "bilibili" in chans or mounts)))
        if include:
            jobs.append((site["name"], lambda _sid=sid: search_site(cfg, _sid, name, log=log, timeout=search_timeout, retries=search_retries)))
    for cs in ((cfg.get("sources") or {}).get("custom") or []):
        if not isinstance(cs, dict) or cs.get("enabled") is False:
            continue
        cid = str(cs.get("id") or cs.get("name") or "").strip()
        tpl = str(cs.get("url") or "").strip()
        if not cid or not tpl:
            continue
        if all_sources or ("src:" + cid) in chans or cid in chans:
            label = "自定义源 " + str(cs.get("name") or cid)[:20]
            jobs.append((label, lambda _tpl=tpl, _label=label: rss_search(name, _tpl, log=log, label=_label, timeout=search_timeout, retries=search_retries)))
    if not jobs:
        return []
    out = []
    with ThreadPoolExecutor(max_workers=min(6, len(jobs))) as pool:
        futures = [pool.submit(fn) for _, fn in jobs]
        for (label, _), fut in zip(jobs, futures):
            try:
                got = fut.result()
            except Exception as e:                  # noqa: BLE001
                log(f"{label} 搜索异常: {str(e)[:60]}")
                got = []
            if got:
                log(f"来源 {label}: {len(got)} 条")
            out.extend(got)
    return out


# ---------------- 115 离线 ----------------
def _client(cookies):
    import v115
    return v115.client(cookies)


def _magnet(infohash, name):
    dn = urllib.parse.quote(name)
    return f"magnet:?xt=urn:btih:{infohash}&dn={dn}"


def _resolve_infohash(item):
    """解析条目 infohash：优先直接用，其次磁力，再下 .torrent 或解 base64 种子。"""
    if item.get("infohash"):
        return str(item["infohash"]).lower()
    if item.get("magnet"):
        ih = _magnet_infohash(item.get("magnet"))
        if ih:
            return ih
    if item.get("torrent_b64"):
        try:
            raw = base64.b64decode(item["torrent_b64"])
            ih = infohash_of_torrent(raw)
            if ih:
                return ih
        except Exception:
            pass
    torrent = item.get("torrent") or item.get("torrent_url") or ""
    if torrent.startswith("magnet:"):
        return _magnet_infohash(torrent)
    if torrent:
        try:
            raw = _get(torrent, timeout=timing.seconds("search_seconds"))
            return infohash_of_torrent(raw)
        except Exception:
            return ""
    return ""


def offline_add(cookies, name, infohash, log=_log):
    c = _client(cookies)
    r = v115.call(cookies, c, "clouddownload_task_add_url",
                  {"url": _magnet(infohash, name)})
    ok = isinstance(r, dict) and (r.get("state") or r.get("errno") == 0 or r.get("data"))
    if not ok:
        log(f"离线添加失败 {name[:40]}: {str(r)[:120]}")
    else:
        log(f"已加入 115 离线：{name[:60]}")
    return bool(ok)


def offline_add_url(cookies, name, url, log=_log):
    """把任意 115 离线支持的链接（magnet/ed2k/HTTP）加入离线下载"""
    try:
        c = _client(cookies)
        r = v115.call(cookies, c, "clouddownload_task_add_url", {"url": url})
        ok = isinstance(r, dict) and (r.get("state") or r.get("errno") == 0 or r.get("data"))
        if not ok:
            log(f"离线添加失败 {name[:40]}: {str(r)[:120]}")
        else:
            log(f"已加入 115 离线：{name[:60]}")
        return bool(ok)
    except Exception as e:                        # noqa: BLE001
        if cloud_gate.is_transient_error(e):
            raise
        log(f"离线添加异常 {name[:30]}: {str(e)[:120]}")
        return False


def infohash_of_url(url):
    m = re.search(r"xt=urn:btih:([0-9A-Za-z]+)", str(url or ""))
    if not m:
        return ""
    h = m.group(1)
    if len(h) == 40 and re.fullmatch(r"[0-9a-fA-F]{40}", h):
        return h.lower()
    if len(h) == 32:
        try:
            import base64
            return base64.b32decode(h.upper()).hex()
        except Exception:
            return ""
    return ""


def offline_tasks(cookies):
    try:
        c = _client(cookies)
        r = v115.call(cookies, c, "clouddownload_task_list",
                      {"page": 1, "page_size": 50}) or {}
        return r.get("tasks") or []
    except Exception:
        return []


def offline_dir_cid(cookies):
    try:
        c = _client(cookies)
        r = v115.call(cookies, c, "clouddownload_downpath") or {}
        dirs = (r.get("data") or {})
        if isinstance(dirs, dict):
            dirs = dirs.get("list") or dirs.get("paths") or []
        for d in dirs or []:
            if str(d.get("is_selected")) == "1":
                return str(d.get("file_id") or d.get("cid") or "")
    except Exception:
        pass
    return ""


def _find_file_fid(cookies, dir_cid, name_hint, depth=0):
    """在离线下载目录里递归找名字相似的视频文件"""
    import v115
    try:
        items = v115.list_dir(cookies, dir_cid)
    except Exception:
        return None
    key = re.sub(r"\W+", "", name_hint.lower())[:24]
    for it in items:
        n = it.get("n") or ""
        if it.get("fid") and n.lower().endswith(VIDEO_EXT):
            if key and re.sub(r"\W+", "", n.lower())[:24] == key:
                return {"fid": str(it["fid"]), "name": n, "size": it.get("s")}
    if depth < 2:
        for it in items:
            if it.get("cid") and not it.get("fid"):
                got = _find_file_fid(cookies, str(it["cid"]), name_hint, depth + 1)
                if got:
                    return got
    return None


def locate_downloaded(cookies, task, expected=None):
    """离线任务完成后定位实际视频文件：任务 file_id 就是本次下载目录。

    115 每个离线任务都有唯一的 file_id；完成后目录里只要出现视频文件就直接
    取用，不再按发布文件名猜集号（发布名格式千变万化，匹配会误失败）。
    只有目录里出现多个视频时才尝试用集号挑唯一匹配。
    """
    import placeholder
    tid = str(task.get("file_id") or task.get("delete_file_id") or "")
    if tid:
        for depth in range(2):
            try:
                items = __import__("v115").list_dir(cookies, tid)
            except Exception:
                break
            # 115 对已失效/已移动的 file_id 可能回根目录；不要把根目录当任务目录
            if depth == 0 and any(str(it.get("n") or "") in ("云下载", "最近接收") for it in items):
                break
            vids = [it for it in items if it.get("fid") and str(it.get("n", "")).lower().endswith(VIDEO_EXT)]
            if vids:
                ep = (expected or {}).get("ep")
                season = (expected or {}).get("season") or 1
                movie = (expected or {}).get("library") == "电影"
                if len(vids) == 1 or movie:
                    v = vids[0]
                else:
                    matches = [v for v in vids if ep is not None and
                               placeholder.episode_from_name(v.get("n"), season) == int(ep)]
                    if len(matches) != 1:
                        return None
                    v = matches[0]
                return {"fid": str(v["fid"]), "pc": str(v.get("pc") or ""), "name": v.get("n") or "",
                        "size": v.get("s")}
            subs = [it for it in items if it.get("cid") and not it.get("fid")]
            if not subs:
                break
            tid = str(subs[0]["cid"])
    # 文件已被移动到视频目录（或离线目录失效）时，看目标目录已有视频
    return None


def _cookies_for(cfg, chans, default_cookies):
    """渠道里有 mount:<id> 且该挂载是 115 → 用它的 cookies；否则用默认 115"""
    for c in chans:
        c = str(c)
        if c.startswith("mount:"):
            mid = c.split(":", 1)[1]
            for m in (cfg.get("mounts") or []):
                if m.get("id") == mid and m.get("type") == "115" and m.get("cookies"):
                    return m["cookies"]
    return default_cookies


# ---------------- 主流程 ----------------
def _have_episodes(meta_dir, wid):
    w = library.get(meta_dir, wid)
    if not w:
        return set(), None
    eps = set()
    for s in w.get("seasons") or []:
        for e in s.get("episodes") or []:
            # 只有真实存在 strm 的分集才算已拥有（内置目录合并进来的分集没有 file）
            if not e.get("file"):
                continue
            try:
                eps.add(int(e["ep"]))
            except Exception:
                pass
    return eps, w


def _have_by_season(meta_dir, wid):
    """按季统计已下载到本地/网盘的集号，避免第2季E01被误当成第1季E01。"""
    w = library.get(meta_dir, wid) or library.catalog_entry(wid)
    if not w:
        return {}, None
    out = {}
    for si, s in enumerate(w.get("seasons") or []):
        try:
            sn = int(s.get("season") if s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        eps = set()
        for e in s.get("episodes") or []:
            if not e.get("file"):
                continue
            try:
                eps.add(int(e["ep"]))
            except Exception:
                pass
        out[sn] = eps
    return out, w


def follow_baseline_ep(work, now=None, threshold=30):
    """默认追番基线：短番（总集数小于阈值，默认 30）直接下载历史；达到阈值的番只下载加入追番之后的集。
    有分集播出日期时以当前日期截断；没有日期时以元数据里已知的最后一集为基线。"""
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        threshold = 30
    if threshold < 1:
        threshold = 1
    today = time.strftime("%Y-%m-%d", time.localtime(now)) if now else time.strftime("%Y-%m-%d")
    dated = []
    all_eps = []
    total_keys = set()
    for si, s in enumerate((work or {}).get("seasons") or []):
        sn = s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1
        for e in (s.get("episodes") or []) if isinstance(s, dict) else []:
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or e.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if ep <= 0:
                continue
            all_eps.append(ep)
            try:
                total_keys.add((int(sn), ep))
            except (TypeError, ValueError):
                total_keys.add((si + 1, ep))
            aired = str(e.get("aired") or e.get("airdate") or e.get("air_date") or "")[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}$", aired):
                dated.append((aired, ep))
    total_eps = len(total_keys)
    if 0 < total_eps < threshold:
        # 短番（总集数小于阈值）默认把已有历史一起下载
        return 0
    if dated:
        aired_now = [ep for d, ep in dated if d <= today]
        return max(aired_now) if aired_now else 0
    return max(all_eps) if all_eps else 0


def follow_baseline_seasons(work, now=None, threshold=30):
    """按季返回追番基线：短番全季从 0 开始；达到阈值的番各季只下载已播之后的新集。"""
    try:
        threshold = int(threshold)
    except (TypeError, ValueError):
        threshold = 30
    if threshold < 1:
        threshold = 1
    today = time.strftime("%Y-%m-%d", time.localtime(now)) if now else time.strftime("%Y-%m-%d")
    seasons = {}
    total_keys = set()
    for si, s in enumerate((work or {}).get("seasons") or []):
        try:
            sn = int(s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1)
        except (TypeError, ValueError):
            sn = si + 1
        info = seasons.setdefault(sn, {"eps": [], "dated": []})
        for e in (s.get("episodes") or []) if isinstance(s, dict) else []:
            if not isinstance(e, dict):
                continue
            try:
                ep = int(e.get("ep") or e.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if ep <= 0:
                continue
            info["eps"].append(ep)
            total_keys.add((sn, ep))
            aired = str(e.get("aired") or e.get("airdate") or e.get("air_date") or "")[:10]
            if re.match(r"^\d{4}-\d{2}-\d{2}$", aired):
                info["dated"].append((aired, ep))
    total_eps = len(total_keys)
    if 0 < total_eps < threshold:
        return {sn: 0 for sn in seasons}
    out = {}
    for sn, info in seasons.items():
        dated = info["dated"]
        if dated:
            aired_now = [ep for d, ep in dated if d <= today]
            out[sn] = max(aired_now) if aired_now else 0
        else:
            out[sn] = max(info["eps"]) if info["eps"] else 0
    return out


def _follow_base_ep(follow, work, season, baselines=None):
    """追番本季基线：season_baselines（结构/真实季号）优先，其次单季 baseline_ep，最后自动基线。"""
    follow = follow if isinstance(follow, dict) else {}
    try:
        val = library.follow_season_value(follow.get("season_baselines") or {}, work, season)
        if val is not None:
            return int(val or 0)
    except (TypeError, ValueError):
        pass
    try:
        nums = library.structural_season_numbers(work or {})
        if len(nums) == 1 and "baseline_ep" in follow:
            return int(follow.get("baseline_ep") or 0)
    except (TypeError, ValueError):
        pass
    try:
        return int((baselines or {}).get(season, 0) or 0)
    except (TypeError, ValueError):
        return 0


def _stream_base(cfg):
    return C.stream_base(cfg)


def user_meta_roots(cfg):
    """用户元数据（已下载视频的 .strm）所在的真实可写目录。"""
    roots = []
    seen = set()

    def add(path):
        if not path:
            return
        rp = os.path.realpath(str(path))
        if rp not in seen and os.path.isdir(rp):
            seen.add(rp)
            roots.append(rp)

    add(getattr(ML, "USER_LAYER_ROOT", ""))
    # 独立部署（无 OverlayFS）或非 mount 模式：真实已下载 .strm 就在 meta_dir 里
    if os.environ.get("ANIFIN_STANDALONE") == "1" or not os.path.ismount(ML.META_ROOT):
        add(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT)
    return roots


def update_user_meta_host(cfg, log=_log, roots=None):
    """用户修改「用户元数据 Host」后，重写用户元数据里已下载视频的 .strm。

    只处理真实视频 URL（115/quark/local/signed），不碰占位 /v/placeholder/ URL，
    也不会在启动时自动运行（没有启动检查/迁移）。
    """
    import tempfile
    import urllib.parse as _up

    new = (_stream_base(cfg) or "").rstrip("/")
    if not new:
        return 0
    try:
        target = _up.urlsplit(new)
    except ValueError:
        return 0
    if not target.netloc:
        return 0
    video_prefixes = ("/v/115/", "/v/quark/", "/v/local/", "/v/signed/")
    scan_roots = roots if roots is not None else user_meta_roots(cfg)
    count = 0
    done_resolved = set()
    for root in scan_roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for fn in filenames:
                if not fn.lower().endswith(".strm"):
                    continue
                path = os.path.join(dirpath, fn)
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    real = os.path.realpath(path)
                    if real in done_resolved:
                        continue
                    done_resolved.add(real)
                    with open(path, "r", encoding="utf-8") as f:
                        content = f.read(8193)
                    text = content.strip()
                    if len(content) > 8192 or not text or "\n" in text:
                        continue
                    u = _up.urlsplit(text)
                    if u.scheme not in ("http", "https") or u.query or u.fragment:
                        continue
                    if not any(u.path.startswith(p) for p in video_prefixes):
                        continue
                    if u.netloc.lower() == target.netloc.lower() and u.scheme.lower() == target.scheme.lower():
                        continue
                    mode = os.stat(path, follow_symlinks=False).st_mode & 0o777
                    tmp = None
                    try:
                        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                                         dir=dirpath, delete=False) as fh:
                            tmp = fh.name
                            fh.write(new + u.path)
                        os.chmod(tmp, mode)
                        os.replace(tmp, path)
                        count += 1
                        try:
                            import jf_refresh
                            jf_refresh.notify_path(path, reason="strm_host")
                        except Exception:           # noqa: BLE001
                            pass
                    except OSError as e:
                        log(f"用户元数据 Host 更新失败 {str(e)[:100]}")
                    finally:
                        if tmp and os.path.exists(tmp):
                            try:
                                os.unlink(tmp)
                            except OSError:
                                pass
                except (OSError, UnicodeError) as e:
                    log(f"用户元数据 Host 更新失败 {str(e)[:100]}")
    if count:
        log(f"已更新 {count} 个用户元数据 .strm 地址 -> {target.netloc}")
    return count


def _norm_variant_tag(value):
    return video_manager._norm_variant_tag(value)


def _strm_variant_from_fname(fname, movie=False, base_std=""):
    return video_manager._strm_variant_from_fname(fname, movie=movie, base_std=base_std)


def _strm_item_variant(name, movie=False, base_std=""):
    return video_manager._strm_item_variant(name, movie=movie, base_std=base_std)


def _write_strm(cfg, work, title, fid, fname="", provider="115", season_number=None, episode=None):
    return video_manager.VideoManager(cfg, log=_log).write_strm(
        work, title, fid, fname=fname, provider=provider,
        season_number=season_number, episode=episode)



def _bili_local_target(cfg):
    """B站直下只需本地可写视频目录（懒猫网盘）。"""
    for role, target in _video_targets(cfg):
        if not target.get("mount_id") and target.get("uid") and target.get("path"):
            return role, target
    return "", None


def _bili_dest_path(target, work, season, ep, source_title=""):
    import lazy_drive
    import videolayout as VL
    root = lazy_drive.resolve(target["uid"], target["path"])
    layout = VL.layout_work(work)
    variant = VL.version_from_title(source_title) if source_title else ""
    if not variant:
        variant = "B站"
    path = VL.target_path({"video_dir": str(root)}, layout, season, ep, ".mp4", variant=variant)
    cat = VL._category(layout)
    name = VL.movie_folder_name(layout) if cat == "电影" else VL.series_folder_name(layout)
    existing = VL.find_existing_folder(os.path.join(str(root), cat), name)
    if existing and existing != name:
        rel_parts = os.path.relpath(path, root).split(os.sep)
        if len(rel_parts) >= 2 and rel_parts[1] == name:
            rel_parts[1] = existing
            path = os.path.join(str(root), *rel_parts)
    rel = os.path.relpath(path, root)
    return path, rel


def _bili_storage_target(cfg):
    """B站直下支持本地视频目录（懒猫网盘）与 115 挂载目录。"""
    for role, target in _video_targets(cfg):
        if not target.get("mount_id") and target.get("uid") and target.get("path"):
            return role, target, "local"
        if target.get("mount_id"):
            typ = target.get("type") or video_store.mount_type(cfg, target["mount_id"])
            if typ == "115" and target.get("cid"):
                return role, target, "115"
    return "", None, ""


def _bili_115_plan(work, season, ep, source_title=""):
    import videolayout as VL
    layout = VL.layout_work(work)
    # Keep B站 direct downloads consistent with torrent downloads: the source tag
    # prevents different encodes from colliding in the same episode slot.
    variant = VL.version_from_title(source_title) if source_title else "B站"
    if not variant:
        variant = "B站"
    path = VL.target_path({"video_dir": "/virtual"}, layout, season, ep, ".mp4", variant=variant)
    rel = os.path.relpath(path, "/virtual").replace(os.sep, "/")
    parts = rel.split("/")
    return parts[:-1], parts[-1]


def _bili_final_filename(work, season, ep, variant):
    import videolayout as VL
    layout = VL.layout_work(work)
    path = VL.target_path({"video_dir": "/virtual"}, layout, season, ep,
                          ".mp4", variant=variant or "B站官方")
    return os.path.basename(path)


def repair_bili_history_name(cfg, work_id, season, episode, log=_log):
    """Recompute and apply the tagged name for one completed B站 115 record."""
    history = cfg.get("history") if isinstance(cfg.get("history"), list) else []
    record = next((h for h in reversed(history)
                   if isinstance(h, dict) and str(h.get("work") or "") == str(work_id)
                   and int(h.get("season") or 1) == int(season or 1)
                   and int(h.get("ep") or 0) == int(episode or 0)
                   and h.get("status") == "done"
                   and (h.get("bili_job") or h.get("download_type") == "bili_115")), None)
    if not record:
        raise ValueError("找不到已完成的 B站 115 下载记录")
    meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
    work = library.get(meta_dir, work_id)
    if not work:
        raise ValueError("找不到作品元数据")
    vm = video_manager.VideoManager(cfg, log=log)
    strm_path = str(record.get("strm") or "")
    stream_ref = vm.parse_strm_file(strm_path) if strm_path else {}
    full_fid = str(stream_ref.get("fid") or record.get("bili_fid") or "")
    if stream_ref.get("provider") != "115" or not full_fid:
        raise ValueError("完成记录没有指向有效的 115 STRM")
    mount_id = str(record.get("bili_mount_id") or
                   (full_fid.split("~", 1)[0] if "~" in full_fid else ""))
    fid = full_fid.split("~", 1)[-1]
    root_cid = str(record.get("bili_cid") or "")
    parts = record.get("bili_dir_parts") or []
    if not mount_id or not root_cid:
        raise ValueError("完成记录缺少 115 挂载/目录信息")
    cookies = ((cfg.get("sources") or {}).get("bilibili") or {}).get("cookies") or ""
    epinfo = record.get("bili_ep") if isinstance(record.get("bili_ep"), dict) else {}
    if not epinfo:
        eps, _season_info = vbili.find_work_episodes(cookies, work, log=log)
        epinfo = eps.get(int(episode or 0)) or {}
    if not epinfo:
        raise ValueError("完成记录缺少 B站分集信息")
    stream = vbili.playurl(cookies, epinfo.get("ep_id") or 0,
                           epinfo.get("cid") or 0, bvid=epinfo.get("bvid") or "",
                           page=epinfo.get("page") or 1)
    variant = vbili.stream_variant(stream)
    wanted = _bili_final_filename(work, season, episode, variant)
    target = {"mount_id": mount_id, "cid": root_cid}
    adapter = vm.cloud_adapter(target, "115")
    parent = root_cid
    for part in parts:
        entries = adapter.entries(parent)
        entry = next((x for x in entries
                      if x.get("dir") and x.get("name") == str(part)), None)
        if entry is None:
            entry = next((x for x in entries
                          if x.get("dir") and VL.folder_matches(x.get("name"), str(part))), None)
        if not entry:
            raise ValueError("115 视频目录不存在：" + str(part))
        parent = str(entry.get("id") or "")
    entries = adapter.entries(parent)
    current = next((x for x in entries if str(x.get("id") or "") == fid and not x.get("dir")), None)
    if not current:
        raise ValueError("115 目录中找不到 STRM 指向的 fid")
    if any(x.get("name") == wanted and str(x.get("id") or "") != fid for x in entries):
        base, ext = os.path.splitext(wanted)
        n = 2
        while any(x.get("name") == f"{base} v{n}{ext}" and str(x.get("id") or "") != fid
                  for x in entries):
            n += 1
        wanted = f"{base} v{n}{ext}"
    if current.get("name") != wanted:
        adapter.rename(fid, wanted)
    dst = _write_strm(cfg, work, record.get("title") or work.get("title") or "",
                      mount_id + "~" + fid, wanted, "115", season, episode)
    record.update({"bili_filename": wanted, "bili_variant": variant,
                   "strm": dst or strm_path, "name": wanted})

    def _apply_repair(cur):
        hist = cur.get("history")
        if not isinstance(hist, list):
            return
        target = None
        for h in reversed(hist):
            if not isinstance(h, dict):
                continue
            if (str(h.get("work") or "") == str(work_id)
                    and int(h.get("season") or 1) == int(season or 1)
                    and int(h.get("ep") or 0) == int(episode or 0)
                    and h.get("status") == "done"
                    and (h.get("bili_job") or h.get("download_type") == "bili_115")):
                target = h
                break
        if target is not None:
            for key in ("bili_filename", "bili_variant", "strm", "name"):
                if key in record:
                    target[key] = record[key]

    C.update(_apply_repair)
    return {"ok": True, "filename": wanted, "variant": variant,
            "fid": fid, "strm": dst or strm_path}


def _bili_temp_path(job_id):
    import tempfile
    base = "/data/.anifin-bili-tmp" if os.path.isdir("/data") else tempfile.gettempdir()
    return os.path.join(base, str(job_id) + ".mp4")


def _bili_upload_115(cfg, mount_id, root_cid, parts, local_path, filename, log=_log):
    import v115
    cookie = video_store.cookies(cfg, mount_id)
    client = v115.client(cookie)
    cid = str(root_cid)
    for part in parts or []:
        children = v115.list_dir(cookie, cid)
        # 规范目录优先；只有规范目录不存在时才复用旧 {tmdb-ID} 目录。
        child = next((x for x in children
                      if (x.get("n") or x.get("name")) == part
                      and not x.get("fid")), None)
        if child is None:
            child = next((x for x in children
                          if VL.folder_matches(x.get("n") or x.get("name"), part)
                          and not x.get("fid")), None)
        if child:
            cid = str(child.get("cid") or child.get("fid") or "")
        else:
            made = v115.call(cookie, client, "fs_mkdir", part, pid=cid)
            if not made.get("state") or not made.get("cid"):
                raise ValueError("115 创建目录失败：" + str(part))
            cid = str(made.get("cid") or "")
        if not cid.isdigit() or cid == "0":
            raise ValueError("115 目录无效")
    # -1 asks the client to upload the whole file as one request. Use a bounded
    # multipart size so larger B站 encodes don't sit in a single opaque upload.
    r = v115.call(cookie, client, "upload_file",
                  local_path, pid=cid, filename=filename, partsize=10 * 1024 * 1024)
    data = (r.get("data") or {}) if isinstance(r, dict) else {}
    fid = str(data.get("file_id") or data.get("fid") or data.get("id") or "")
    if not (isinstance(r, dict) and r.get("state")) or not fid:
        raise ValueError("115 上传失败：" + str((r or {}).get("message") if isinstance(r, dict) else r)[:80])
    if log:
        log(f"B站直下已上传 115：{filename}")
    return fid


def _bili_start_job(cfg, tk, cookies, log=_log):
    jid = tk.get("bili_job") or ""
    epinfo = tk.get("bili_ep")
    dest = tk.get("bili_dest") or ""
    if not jid or not epinfo or not dest or not cookies:
        return
    kind = tk.get("bili_kind") or "local"
    if kind == "115":
        def _upload(path, stream=None, variant="", _tk=tk):
            work = library.get(cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT, _tk.get("work")) or _tk.get("layout") or {}
            # Use the actual downloaded stream's measured resolution/codec/bit
            # depth. The plan-time title often has no quality fields for B站.
            variant = variant or "B站官方 中字"
            fname = _bili_final_filename(work, _tk.get("season"), _tk.get("ep"), variant)
            _tk["bili_filename"] = fname
            _tk["bili_variant"] = variant
            return _bili_upload_115(cfg, _tk["bili_mount_id"], _tk["bili_cid"],
                                    _tk.get("bili_dir_parts") or [], path,
                                    fname, log=log)
        vbili.start_job(jid, cookies, epinfo, dest, log=log, upload=_upload)
    else:
        vbili.start_job(jid, cookies, epinfo, dest, log=log)


def _video_targets(cfg):
    out = []
    for role, key in (("primary", "video_target"), ("fallback", "video_fallback_target")):
        target = cfg.get(key)
        if isinstance(target, dict) and target:
            out.append((role, video_store.resolve_target(cfg, target)))
    return out


def _submit_target(cfg, target, url):
    return video_store.submit(cfg, target, url) if target.get("mount_id") else lazy_drive.submit(target, url)


def _submit_video_target(cfg, url, log=_log):
    """Submit to the primary storage target, then fall back to the backup target."""
    targets = _video_targets(cfg)
    if not targets:
        raise ValueError("请配置视频存储目录")
    errors = []
    transient = None
    for role, target in targets:
        try:
            local = _submit_target(cfg, target, url)
            local["storage_role"] = role
            if role == "fallback":
                if errors:
                    local["primary_error"] = "；".join(errors)[:240]
                log("主用视频存储目录不可用，已改用备用视频存储目录")
            return local
        except Exception as exc:                  # noqa: BLE001
            if transient is None and cloud_gate.is_transient_error(exc):
                transient = exc
            errors.append(str(exc)[:120])
            if role == "primary":
                log("主用视频存储目录提交失败：" + str(exc)[:140])
    if transient is not None:
        raise transient
    raise ValueError("视频存储目录不可用：" + (errors[0] if errors else "提交失败"))


def _task_source_url(task):
    url = str(task.get("source_url") or task.get("url") or "").strip()
    if url:
        return url
    ih = str(task.get("hash") or "").strip()
    return "magnet:?xt=urn:btih:" + ih if ih else ""


def _submit_video_fallback(cfg, task, log=_log, primary_error=""):
    """Retry a failed primary task on the configured backup target once."""
    if primary_error:
        task["primary_error"] = str(primary_error)[:240]
    if task.get("storage_role") == "fallback" or task.get("using_fallback"):
        return ""
    backup = cfg.get("video_fallback_target")
    if not isinstance(backup, dict) or not backup or backup == cfg.get("video_target"):
        return ""
    url = _task_source_url(task)
    if not url:
        return ""
    try:
        local = _submit_target(cfg, backup, url)
    except Exception as exc:                      # noqa: BLE001
        log("备用视频存储目录提交失败：" + str(exc)[:140])
        task["fallback_error"] = str(exc)[:120]
        return ""
    for key in ("cloud_destination", "cloud_hash", "downloader_id", "destination",
                "submitted_ns", "preexisting_sources", "status", "progress", "progress_text",
                "retrieved", "_transfers",
                "_staged_items", "_legacy_staged", "_normalizing", "_115_check_at",
                "_115_ready_since", "_quark_check_at", "_quark_ready_since",
                "error", "fallback_error", "retries", "retry_after",
                "last_transient_error", "submit_pending"):
        task.pop(key, None)
    task.update(local)
    task["storage_role"] = "fallback"
    task["using_fallback"] = True
    if not task.get("layout"):
        try:
            task["layout"] = VL.work_for(task.get("title", ""), task.get("library", "电影"),
                                          task.get("year", ""), task.get("tmdb", ""))
        except Exception:
            pass
    log("主用视频存储目录下载失败，已切换到备用目录：" + str(task.get("title", ""))[:50])
    return "cloud" if local.get("cloud_destination") else "local"


def cleanup_stale_tmp(base=None, max_age_seconds=None, cfg=None, tasks=None):
    """Delete orphaned Bilibili temp downloads.

    With ``cfg``/``tasks`` (production path) every entry not referenced by an
    in-progress B站 115 upload task is removed regardless of age.  Passing
    ``max_age_seconds`` without cfg keeps the legacy age-filtered behavior.
    """
    import time as _time
    base = base or "/data/.anifin-bili-tmp"
    if not os.path.isdir(base):
        return 0
    keep = set()
    if cfg is not None or tasks is not None:
        task_list = list(tasks if tasks is not None else ((cfg or {}).get("tasks") or []))
        for task in task_list:
            if not isinstance(task, dict):
                continue
            if str(task.get("status") or "").strip().lower() in (
                    "failed", "cancelled", "canceled", "done", "completed", "error"):
                continue
            if str(task.get("bili_kind") or "") != "115":
                continue
            dest = str(task.get("bili_dest") or "")
            if not dest:
                continue
            name = os.path.basename(dest)
            keep.add(name)
            keep.add(name + ".part.mp4")
    now = _time.time()
    removed = 0
    for name in os.listdir(base):
        if name in keep:
            continue
        path = os.path.join(base, name)
        try:
            st = os.stat(path)
            if max_age_seconds is not None and cfg is None and tasks is None:
                if now - st.st_mtime <= max_age_seconds:
                    continue
            if os.path.isfile(path) or os.path.islink(path):
                os.unlink(path)
            else:
                import shutil
                shutil.rmtree(path, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def _task_dedupe_match(cfg, ih, url, wid, season, ep):
    return video_manager.VideoManager(cfg).task_dedupe_match(ih, url, wid, season, ep)

def add_video_download(cfg, args, log=_log):
    return video_manager.VideoManager(cfg, log=log).add_video_download(args)



def download_source_season(cfg, wid, season=1, source="", group="", log=_log):
    return video_manager.VideoManager(cfg, log=log).download_source_season(
        wid, season=season, source=source, group=group)

def enqueue_trial_episode(cfg, wid, season=1, episode=1, log=_log, trial=True):
    return video_manager.VideoManager(cfg, log=log).enqueue_trial_episode(
        wid, season=season, episode=episode, trial=trial)

def save_engine_changes(before, after):
    with _SAVE_LOCK:
        return _save_engine_changes(before, after)


def _save_engine_changes(before, after):
    """Merge engine changes back into current config without clobbering unrelated edits."""
    changed = {k: v for k, v in after.items()
               if k not in ("follow", "tasks", "history") and before.get(k) != v}
    def _tkey(t):
        return (str(t.get("work") or ""), str(t.get("season") or ""), str(t.get("ep") or ""),
                str(t.get("hash") or t.get("cloud_hash") or t.get("downloader_id") or ""))
    def _merge_into(cur):
        if before.get("follow") != after.get("follow"):
            missing = object()

            def _merge_field(base_v, aft_v, cur_v):
                if base_v == aft_v:
                    return cur_v
                # 字段（或嵌套子键）在引擎运行期间被用户删除：保留删除，不用旧快照写回
                if cur_v is missing and base_v is not missing:
                    return missing
                if isinstance(base_v, dict) and isinstance(aft_v, dict) and isinstance(cur_v, dict):
                    merged_dict = dict(cur_v)
                    for key, value in aft_v.items():
                        mv = _merge_field(base_v.get(key, missing), value,
                                          cur_v.get(key, missing))
                        if mv is missing:
                            merged_dict.pop(key, None)
                        else:
                            merged_dict[key] = mv
                    return merged_dict
                return aft_v

            def _fid(x):
                return str((x or {}).get("id") or "") if isinstance(x, dict) else ""
            before_by_id = {_fid(x): x for x in (before.get("follow") or []) if _fid(x)}
            after_by_id = {_fid(x): x for x in (after.get("follow") or []) if _fid(x)}
            merged = []
            seen = set()
            for rec in (cur.get("follow") or []):
                wid = _fid(rec)
                if not wid:
                    merged.append(rec)
                    continue
                if wid not in before_by_id:
                    # 引擎运行期间新增的追番，保留
                    merged.append(rec)
                    seen.add(wid)
                    continue
                if wid not in after_by_id:
                    # 引擎删除了该追番
                    seen.add(wid)
                    continue
                base = before_by_id.get(wid) or {}
                aft = after_by_id.get(wid) or {}
                updated = dict(rec) if isinstance(rec, dict) else rec
                if isinstance(updated, dict):
                    for k, v in aft.items():
                        mv = _merge_field(base.get(k, missing), v, rec.get(k, missing))
                        if mv is missing:
                            updated.pop(k, None)
                        else:
                            updated[k] = mv
                merged.append(updated)
                seen.add(wid)
            for rec in (after.get("follow") or []):
                wid = _fid(rec)
                if wid and wid not in seen and wid not in before_by_id:
                    merged.append(rec)
                    seen.add(wid)
            cur["follow"] = merged
        if before.get("tasks") != after.get("tasks"):
            before_tasks = {_tkey(t): t for t in (before.get("tasks") or [])}
            after_tasks = {_tkey(t): t for t in (after.get("tasks") or [])}
            merged_tasks = {_tkey(t): t for t in (cur.get("tasks") or [])}
            # Apply only this run's additions, removals and updates. Preserve
            # concurrent changes to entries untouched by this snapshot.
            for key in before_tasks.keys() | after_tasks.keys():
                if before_tasks.get(key) == after_tasks.get(key):
                    continue
                if key not in after_tasks:
                    merged_tasks.pop(key, None)
                else:
                    old = before_tasks.get(key)
                    new = after_tasks[key]
                    current = merged_tasks.get(key)
                    if old is not None and current is None:
                        # A concurrent lane or user removed this task. Keep the
                        # removal instead of restoring it from this snapshot.
                        continue
                    if isinstance(old, dict) and isinstance(new, dict) and isinstance(current, dict):
                        updated = dict(current)
                        for field in old.keys() | new.keys():
                            if old.get(field) == new.get(field) and (field in old) == (field in new):
                                continue
                            if field not in new:
                                updated.pop(field, None)
                            else:
                                updated[field] = new[field]
                        merged_tasks[key] = updated
                    else:
                        merged_tasks[key] = new
            cur["tasks"] = list(merged_tasks.values())
        if before.get("history") != after.get("history"):
            after_hist = list(after.get("history") or [])
            sset = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in after_hist}
            bset = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in (before.get("history") or [])}
            for x in (cur.get("history") or []):
                sx = json.dumps(x, sort_keys=True, ensure_ascii=False)
                if sx not in bset and sx not in sset:
                    after_hist.append(x); sset.add(sx)
            cur["history"] = after_hist[-300:]
        cur.update(changed)
    C.update(_merge_into)


def run_and_save(log=_log, jf_refresh=None, force=False, follow_check=True, playback_only=False,
                 only_work=None, only_season=None):
    lock = PLAYBACK_LOCK if playback_only else RUN_LOCK
    with lock:
        _RUN_TLS.defer_episode_release = True
        try:
            return _run_and_save(log, jf_refresh, force, follow_check, playback_only,
                                 only_work=only_work, only_season=only_season)
        finally:
            _RUN_TLS.defer_episode_release = False
            _release_episode_claims()
            _release_task_claims()


def _run_and_save(log, jf_refresh, force, follow_check, playback_only,
                  only_work=None, only_season=None):
    cfg0 = C.load()
    before = json.loads(json.dumps(cfg0))
    r = run(cfg0, log=log, jf_refresh=jf_refresh, force=force, follow_check=follow_check,
            playback_only=playback_only, only_work=only_work, only_season=only_season)
    try:
        save_engine_changes(before, cfg0)
    except Exception as exc:
        try:
            log(f"引擎结果保存失败：{str(exc)[:120]}")
        except Exception:
            pass
    return r


def run(cfg, log=_log, jf_refresh=None, force=False, follow_check=True, playback_only=False,
        only_work=None, only_season=None):
    global _ACTIVE_RUNS
    # A playback-only pass has a separate lane from routine scans. Repeated
    # playback requests remain serialized so their task snapshots cannot race.
    lock = PLAYBACK_LOCK if playback_only else RUN_LOCK
    with lock:
        with _STATE_LOCK:
            _ACTIVE_RUNS += 1
            STATE["running"] = True
        try:
            return _run_impl(cfg, log=log, jf_refresh=jf_refresh, force=force,
                             follow_check=follow_check, playback_only=playback_only,
                             only_work=only_work, only_season=only_season)
        finally:
            with _STATE_LOCK:
                _ACTIVE_RUNS = max(0, _ACTIVE_RUNS - 1)
                STATE["running"] = bool(_ACTIVE_RUNS)
            if not getattr(_RUN_TLS, "defer_episode_release", False):
                _release_episode_claims()
                _release_task_claims()


def _run_impl(cfg, log=_log, jf_refresh=None, force=False, follow_check=True, playback_only=False,
              only_work=None, only_season=None):
    """执行一轮：1) 收尾已完成的离线任务 2) 给追番找缺集并下离线
    force=False 时按每个追番自己的 interval_minutes 判定是否到期（到期才查）"""
    try:
        video_store.rebind_targets(cfg)
        try:
            cleanup_stale_tmp(cfg=cfg, tasks=cfg.get("tasks"))
        except Exception:
            pass
        try:
            video_store.sweep_cloud_temp_if_due(cfg, log=log)
        except Exception:
            pass
        try:
            TS.load(cfg)
        except Exception:
            pass
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        cookies = ((cfg.get("storage") or {}).get("115") or {}).get("cookies") or ""
        tasks = cfg.get("tasks") or []
        deferred = []
        if playback_only:
            import video_events
            deferred = [t for t in tasks if not video_events.requested(t)]
            tasks = [t for t in tasks if video_events.requested(t)]
            if not tasks:
                return {"ok": True, "queued": 0, "done": 0, "works": 0, "failed": 0}
        claimed_tasks = []
        for task in tasks:
            if _claim_task(task):
                claimed_tasks.append(task)
            else:
                deferred.append(task)
        tasks = claimed_tasks
        if not tasks and playback_only:
            return {"ok": True, "queued": 0, "done": 0, "works": 0, "failed": 0}
        hist = cfg.get("history")
        if not isinstance(hist, list):
            hist = []
        result = {"queued": 0, "done": 0, "works": 0, "failed": 0}
        vm = video_manager.VideoManager(cfg, log=log)

        def _record(entry):
            vm.record_history(hist, entry)

        def _fail_searching(wid, season, err):
            changed = False
            for h in hist[-200:]:
                if (str(h.get("work") or "") == str(wid)
                        and str(h.get("season") or "1") == str(season)
                        and str(h.get("status") or "") == "searching"):
                    try:
                        TS.record_transition(h, "failed", now=int(time.time()), strict=False,
                                             sync_status=False, error=err)
                    except Exception:
                        pass
                    h.update({"status": "failed", "error": err, "at": int(time.time()),
                              "stage": err})
                    changed = True
            return changed

        # ---- 1) 收尾（由下载管理者执行验证/整理/写 strm/记录/通知） ----
        submit_tasks = [t for t in tasks if t.get("submit_pending")]
        tasks = [t for t in tasks if not t.get("submit_pending")]
        if submit_tasks:
            tasks.extend(vm.process_submit_pending_tasks(
                submit_tasks, result, _record))
        cloud_tasks = [t for t in tasks if t.get("cloud_destination")]
        tasks = [t for t in tasks if not t.get("cloud_destination")]
        cloud_pending, cloud_requeued = vm.process_cloud_tasks(
            cloud_tasks, meta_dir, result, _record)
        tasks.extend(cloud_requeued)
        direct_tasks = [t for t in tasks if t.get("bili")]
        tasks = [t for t in tasks if not t.get("bili")]
        direct_pending = vm.process_direct_tasks(
            direct_tasks, meta_dir, result, _record)
        tasks.extend(direct_pending)
        local_tasks = [t for t in tasks if t.get("downloader_id")]
        tasks = [t for t in tasks if not t.get("downloader_id")]
        local_tasks, local_cloud = vm.process_local_tasks(
            local_tasks, meta_dir, result, _record)
        cloud_pending.extend(local_cloud)
        if cookies and tasks:
            tasks = vm.process_legacy_tasks(
                tasks, cookies, meta_dir, result, _record)
        tasks.extend(local_tasks)
        tasks.extend(cloud_pending)
        # ---- 2) 找缺集 ----
        # Step 1 may have moved/renamed files in the cloud target; drop any
        # directory listings cached during task completion before prechecking
        # missing episodes in this run.
        try:
            vm.clear_cloud_list_cache()
        except Exception:
            pass
        destination_error = video_store.target_error(cfg, live=True) if follow_check and cfg.get("follow") else ""
        if destination_error:
            log("跳过本轮新视频下载：" + destination_error)
        now = int(time.time())
        gdef = int(((cfg.get("engine") or {}).get("interval_minutes") or
                    timing.DEFAULT_FOLLOW_INTERVAL_MINUTES))
        follow_items = (cfg.get("follow") or []) if follow_check and not destination_error else []
        for f in follow_items:
            # An event-checker playback request cannot run concurrently with
            # this pass. Yield between works so the worker can start it before
            # continuing the routine follow scan.
            if not playback_only:
                if _playback_waiting():
                    log("追番巡检让位：有待处理的点播请求")
                    break
            wid = str(f.get("id") or "")
            name = f.get("name") or ""
            if not wid or not name:
                continue
            if only_work and wid != str(only_work):
                continue
            iv = int(f.get("interval_minutes") or gdef) * 60
            last = int(f.get("last_check") or 0)
            if not force and last and (now - last) < iv:
                continue
            f["last_check"] = now
            have_map, work = _have_by_season(meta_dir, wid)
            if work is None:
                log(f"追番 {name}: 媒体库里找不到该作品，跳过")
                continue
            result["works"] += 1
            chans = f.get("channels") or []
            bb = ((cfg.get("sources") or {}).get("bilibili") or {})
            if chans and "bilibili" in chans and not bb.get("cookies"):
                log(f"追番 {name}: 未登录哔哩哔哩，B站源使用匿名搜索/较低画质，登录可下 1080p+/4K")
            season_nums = []
            for si, s in enumerate(work.get("seasons") or []):
                try:
                    sn = int(s.get("season") if isinstance(s, dict) and s.get("season") is not None else si + 1)
                except (TypeError, ValueError):
                    sn = si + 1
                if sn not in season_nums:
                    season_nums.append(sn)
            if not season_nums:
                season_nums = [1]
            season_main = max(season_nums)
            _thr = int((cfg.get("engine") or {}).get("follow_history_threshold") or 30)
            try:
                baselines = follow_baseline_seasons(work, threshold=_thr)
            except Exception as _be:
                log(f"追番 {name}: 计算历史基线失败：{str(_be)[:100]}")
                baselines = {sn: 0 for sn in season_nums}
            side_all = DS.sources_for_work(wid, meta_dir=meta_dir, rel_path=work.get("path"),
                                           work=work)
            _fseasons = f.get("seasons")
            if isinstance(_fseasons, list) and _fseasons:
                active_seasons = []
                for _x in _fseasons:
                    try:
                        _sn = int(_x)
                    except (TypeError, ValueError):
                        continue
                    if _sn in season_nums and _sn not in active_seasons:
                        active_seasons.append(_sn)
                if season_main not in active_seasons:
                    active_seasons.append(season_main)
            else:
                active_seasons = [season_main]
            if only_season is not None:
                try:
                    _only_sn = int(only_season)
                    active_seasons = [x for x in active_seasons if int(x) == _only_sn] or [_only_sn]
                except (TypeError, ValueError):
                    pass
            for season in active_seasons:
                have = have_map.get(season, set())
                base_ep = _follow_base_ep(f, work, season, baselines)
                items = _items_from_sidecars(side_all, season_filter=season)
                if not (chans and "bilibili" in chans):
                    items = [x for x in items if not x.get("direct")]
                # 元数据 sidecar 缺失/不完整时不能只依赖它，运行时也自行搜索补齐
                _side_eps = set()
                for _it in (items or []):
                    try:
                        _ep0 = _item_episode(_it)
                        if _ep0:
                            _side_eps.add(int(_ep0))
                    except Exception:
                        pass
                try:
                    _exp_eps = set(int(x) for x in _season_expected_eps(work, season))
                except Exception:
                    _exp_eps = set()
                _need_missing = [x for x in _exp_eps if x not in _side_eps and x not in have and x > base_ep]
                if items:
                    log(f"追番 {name}: 使用元数据候选源（{len(items)} 条，{season} 季）")
                if not items or _need_missing:
                    try:
                        _extra = collect_sources(cfg, name, chans, log=log) or []
                    except Exception as _ce:
                        log(f"追番 {name}: 运行时补搜来源失败：{str(_ce)[:100]}")
                        _extra = []
                    if _extra:
                        log(f"追番 {name}: 运行时补搜到 {len(_extra)} 条（元数据缺 {len(_need_missing)} 集）")
                        items = list(items or []) + list(_extra)
                    elif not items:
                        items = []
                if not playback_only and _playback_waiting():
                    log(f"追番巡检在来源查询后让位：{name}")
                    break
                items = list(items or [])
                if chans and "bilibili" in chans and season == season_main:
                    _bili_ck = bb.get("cookies") or ""
                    try:
                        bili_eps, _biseason = vbili.find_work_episodes(_bili_ck, work, log=log)
                    except Exception as exc:
                        log(f"追番 {name}: B站直下探测失败：{str(exc)[:120]}")
                        bili_eps = {}
                    if not playback_only and _playback_waiting():
                        log(f"追番巡检在 B 站查询后让位：{name}")
                        break
                    # 网盘离线优先；本地目录时 B 站官方源可提高优先级
                    _brole, _btarget, _bkind = _bili_storage_target(cfg)
                    _bili_primary = (_bkind == "local")
                    _remaster = {}
                    if bili_eps:
                        try:
                            _durs = {int(k): int(v.get("duration_ms") or 0)
                                     for k, v in bili_eps.items() if int(k) not in have}
                            _remaster = vbili.find_remaster_videos(_bili_ck, name, _durs, log=log)
                        except Exception as exc:
                            log(f"追番 {name}: B站4K重制探测失败：{str(exc)[:100]}")
                    if not _bili_primary and not _remaster and bili_eps:
                        log(f"追番 {name}: B站官方源仅作备选（网盘离线优先）")
                    for _bep, _binfo in _remaster.items():
                        if _bep in have:
                            continue
                        items.append({"title": f"{name} 4K - S{season:02d}E{int(_bep):02d}", "ep": _bep,
                                      "season": season, "direct": True, "bili_ep": _binfo, "score": -1,
                                      "remaster": True, "source": "bilibili"})
                    for _bep, _binfo in (bili_eps or {}).items():
                        if _bep in have or _bep in _remaster:
                            continue
                        items.append({"title": f"{name} - S{season:02d}E{int(_bep):02d}", "ep": _bep,
                                      "season": season, "direct": True, "bili_ep": _binfo,
                                      # B站不能离线，始终低于网盘来源；只作为追番兜底。
                                      "score": -1,
                                      "remaster": False, "source": "bilibili"})
                if not items:
                    log(f"追番 {name}: 第{season}季没找到发布源")
                    _fail_searching(wid, season, "未找到片源")
                    continue
                items = _normalize_season_items(items, work, season)
                expected = _season_expected_eps(work, season)
                pref = ""
                pref_up = ""
                pref_source = ""
                if isinstance(f.get("source_groups"), dict):
                    pref = str(library.follow_season_value(f["source_groups"], work, season) or "")
                if isinstance(f.get("source_ups"), dict):
                    pref_up = str(library.follow_season_value(f["source_ups"], work, season) or "")
                if isinstance(f.get("source_platforms"), dict):
                    pref_source = str(library.follow_season_value(f["source_platforms"], work, season) or "")
                if not pref and len(season_nums) == 1:
                    pref = str(f.get("source_group") or "")
                if not pref:
                    _wp = (cfg.get("source_prefs") or {}).get(wid) or {}
                    _pv = library.follow_season_value(_wp, work, season)
                    pref = str((_pv.get("group") if isinstance(_pv, dict) else "") or "")
                    if isinstance(_pv, dict):
                        pref_up = pref_up or str(_pv.get("up") or "")
                        pref_source = pref_source or str(_pv.get("source") or "")
                had_pref = bool(pref)
                if pref_up:
                    # The follow dialog exposes UP-specific Bilibili rows; honor that choice
                    # when polling, while old records without source_ups keep legacy behavior.
                    items = _filter_follow_source_up(items, pref_source or "bilibili", pref_up)
                _ginfo = {}
                _follow_batch = None
                if pref:
                    # 加入追番时已经选过来源：后续新集固定沿用，不再按完整度/评分重新选源。
                    chosen_group = _match_group_name(items, pref)
                    _follow_batch = pick_follow_batch(
                        items, work=work, season=season, expected_eps=expected,
                        group=chosen_group)
                else:
                    _follow_batch = pick_follow_batch(
                        items, work=work, season=season, expected_eps=expected)
                    if _follow_batch:
                        chosen_group = _item_group(_follow_batch)
                        _eps_n = len(expected or _season_episode_numbers(work, season) or [])
                        _ginfo = {"groups": 1, "total": _eps_n, "coverage": _eps_n,
                                  "avg": _item_score(_follow_batch), "full": _eps_n > 0,
                                  "batch": True}
                    else:
                        chosen_group, _ginfo = vm.select_source(items, "", expected_eps=expected)
                    if chosen_group:
                        if len(season_nums) == 1:
                            f["source_group"] = chosen_group
                        _sg_keys = library.follow_season_keys(work, season)
                        _sg_map = f.get("source_groups") if isinstance(f.get("source_groups"), dict) else {}
                        for _sgk in _sg_keys:
                            _sg_map[_sgk] = chosen_group
                        f["source_groups"] = _sg_map
                        log(f"追番 {name}: 第{season}季首次选源 {chosen_group}（覆盖 {_ginfo.get('coverage')}/{_ginfo.get('total')} 集"
                            f"{'，完整' if _ginfo.get('full') else '，不完整'}"
                            f"{'，整季合集优先' if _follow_batch else ''}）")
                if chosen_group and had_pref:
                    _exp_set = set(int(x) for x in (expected or []) if str(x).strip())
                    _ch_eps = set()
                    for _it in items:
                        if _norm_group_name(_item_group(_it)) == _norm_group_name(chosen_group):
                            _e = _item_episode(_it)
                            if _e:
                                _ch_eps.add(int(_e))
                    log(f"追番 {name}: 第{season}季沿用已选来源 {chosen_group}（覆盖 {len(_ch_eps & _exp_set)}/{len(_exp_set)} 集）")
                    # 已选来源落后最快来源满 7 天 → 通知用户（每集只通知一次）
                    try:
                        _lags = detect_follow_source_lag(
                            items, chosen_group, expected_eps=expected, have=have,
                            base_ep=base_ep, threshold_days=7)
                    except Exception:
                        _lags = []
                    if _lags:
                        _ln = f.get("lag_notified")
                        if not isinstance(_ln, dict):
                            _ln = {}
                        _sn_key = str(season)
                        _seen = _ln.get(_sn_key)
                        if not isinstance(_seen, dict):
                            _seen = {}
                        _fresh = [x for x in _lags if str(x.get("ep")) not in _seen]
                        if _fresh:
                            _eps_txt = "、".join("第%d集" % int(x["ep"]) for x in _fresh[:8])
                            if len(_fresh) > 8:
                                _eps_txt += " 等 %d 集" % len(_fresh)
                            _f0 = _fresh[0]
                            notify.push(
                                f"追番来源更新偏慢：{name}",
                                f"《{name}》第{season}季 {_eps_txt} 在已选来源「{chosen_group}」仍未更新；"
                                f"最快的「{_f0['fastest_group']}」已提前 {_f0['lag_days']} 天（≥7 天）。"
                                f"可在追番页更换来源，或继续等待。",
                                kind="source_lag",
                                extra={"work_id": wid, "season": season,
                                       "chosen_group": chosen_group,
                                       "fastest_group": _f0["fastest_group"],
                                       "episodes": [int(x["ep"]) for x in _fresh]})
                            for x in _fresh:
                                _seen[str(int(x["ep"]))] = time.strftime("%F")
                            _ln[_sn_key] = _seen
                            f["lag_notified"] = _ln
                best = {}
                for it in items:
                    ep = _item_episode(it)
                    if not ep or ep in have or ep <= base_ep:
                        continue
                    if chosen_group and _item_group(it) != chosen_group:
                        continue
                    sc = _item_score(it)
                    if ep not in best or sc > best[ep][1]:
                        best[ep] = (it, sc)
                batch_queue = []
                _need_pool = expected or set(_season_episode_numbers(work, season))
                _new_eps = sorted(
                    ep for ep in _need_pool if ep not in have and ep > base_ep)
                if _follow_batch and _new_eps:
                    batch_queue = [(_new_eps[0], _follow_batch)]
                    best = {}
                    log(f"追番 {name}: 第{season}季优先整季合集 {chosen_group or _item_group(_follow_batch)}"
                        f"（{_follow_batch.get('episode_range') or '整季'}）")
                elif items:
                    _uncovered = sorted(ep for ep in _new_eps if ep not in best)
                    _picked_batch = set()
                    for _ep in _uncovered:
                        _bc = pick_batch_item(items, episode=_ep, work=work, season=season,
                                              preferred_group=chosen_group)
                        if not _bc:
                            continue
                        _bih = _resolve_infohash(_bc)
                        if not _bih or _bih in _picked_batch:
                            continue
                        _picked_batch.add(_bih)
                        batch_queue.append((_ep, _bc))
                    # Direct B站 is considered only after all offline single
                    # and batch candidates have failed to cover the episode.
                    _batch_eps = set()
                    for _anchor, _bc in batch_queue:
                        _batch_eps.update(batch_episodes_for(_bc, work, season) or [_anchor])
                    for _ep in _uncovered:
                        if _ep in _batch_eps:
                            continue
                        _direct = [it for it in items if it.get("direct")
                                   and str(it.get("source") or "").lower() == "bilibili"
                                   and _item_episode(it) == _ep]
                        if _direct:
                            _picked = max(_direct, key=_item_score)
                            best[_ep] = (_picked, _item_score(_picked))
                if not best and not batch_queue:
                    log(f"追番 {name}: 第{season}季没有新集")
                    _fail_searching(wid, season, "未找到片源")
                    continue
                queue = [(ep, best[ep][0]) for ep in sorted(best)] + batch_queue
                for ep, it in queue:
                    if not playback_only and _playback_waiting():
                        log(f"追番巡检在单集边界让位：{name} S{season}")
                        break
                    if not _claim_episode(wid, season, ep):
                        log(f"追番/点播 S{season}E{ep} 已由另一条执行通道处理，跳过重复提交")
                        continue
                    sc = _item_score(it)
                    _is_batch = is_batch_item(it)
                    _batch_extra = ({"batch": True,
                                     "episode_range": it.get("episode_range"),
                                     "batch_episodes": batch_episodes_for(it, work, season)}
                                    if _is_batch else {})
                    try:
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or name or ""),
                                 "status": "queued", "stage": "已找到片源，准备下载",
                                 "source": str(it.get("source") or ""),
                                 "source_url": str(it.get("url") or it.get("magnet") or ""),
                                 **_batch_extra})
                    except Exception:
                        pass
                    if cfg.get("video_target") or cfg.get("video_fallback_target"):
                        try:
                            _exists, linked = vm.check_existing_video(
                                work, season, ep,
                                it, source_size=it.get("size"))
                            if _exists:
                                log(f"追番 {name} S{season}E{ep}：目标目录已有视频，跳过下载")
                                if linked:
                                    provider = str(linked.get("provider") or "115")
                                    fid = ((str(linked.get("mount_id") or "") + "~"
                                            if linked.get("mount_id") else "")
                                           + str(linked.get("pc") or linked.get("fid") or ""))
                                    dst = _write_strm(cfg, work, work.get("title") or name, fid,
                                                      linked["name"], provider, season, ep)
                                    if dst:
                                        log(f"追番 {name} S{season}E{ep}：已把现有视频写入播放地址 {linked['name']}")
                                        # 总是把本集最新状态落成 done（同一集仅保留一条记录）；
                                        # 否则先前写入的 queued 占位会永远停在“准备下载”。
                                        _record({"work": wid, "season": season, "ep": ep,
                                                 "title": linked["name"], "name": linked["name"],
                                                 "size_bytes": linked.get("size"),
                                                 "status": "done", "stage": "目标目录已有视频",
                                                 "preexisting": True, "strm": dst})
                                continue
                        except (ValueError, OSError, RuntimeError) as exc:
                            if cloud_gate.is_transient_error(exc):
                                log("检查视频目录瞬态失败，继续排队下载：" + str(exc)[:120])
                            else:
                                log("检查视频目录失败：" + str(exc)[:120])
                                result["failed"] += 1
                                continue
                    if it.get("direct"):
                        brole, btarget, bkind = _bili_storage_target(cfg)
                        if not btarget:
                            log("B站直下需要配置本地或 115 视频存储目录")
                            continue
                        job_id = f"bili-{wid}-{season}-{ep}"
                        extra = {"bili_kind": bkind}
                        if bkind == "local":
                            try:
                                bdest, brel = _bili_dest_path(btarget, work, season, ep, it)
                            except Exception as exc:
                                log(f"追番 {name}: B站直下目标路径无效：{str(exc)[:120]}")
                                result["failed"] += 1
                                continue
                            if os.path.isfile(bdest) and os.path.getsize(bdest) > 0:
                                import videolayout as _VL
                                _base_variant = _VL.version_from_title(it) or "B站"
                                _layout = _VL.layout_work(work)
                                _suffix = 2
                                while os.path.isfile(bdest):
                                    _variant = f"{_base_variant} v{_suffix}"
                                    bdest = _VL.target_path(
                                        {"video_dir": str(btarget.get("path") or "")}, _layout,
                                        season, ep, ".mp4", variant=_variant)
                                    _suffix += 1
                                brel = os.path.relpath(bdest, str(btarget.get("path") or ""))
                                log(f"追番 {name} S{season}E{ep}：来源大小不匹配，保留已有文件并下载到新版本名")
                            extra.update({"bili_dest": bdest, "bili_dest_rel": brel, "bili_uid": btarget["uid"],
                                          "bili_filename": os.path.basename(brel)})
                        else:
                            parts, fname = _bili_115_plan(work, season, ep, it)
                            bdest = _bili_temp_path(job_id)
                            extra.update({"bili_dest": bdest, "bili_cid": str(btarget.get("cid") or ""),
                                          "bili_mount_id": btarget.get("mount_id") or "",
                                          "bili_dir_parts": parts, "bili_filename": fname})
                        if any(t.get("bili_job") == job_id for t in tasks):
                            continue
                        _biep = it["bili_ep"]
                        _surl = (f"https://www.bilibili.com/video/{_biep.get('bvid')}"
                                 if _biep.get("bvid") else
                                 f"https://www.bilibili.com/bangumi/play/ep{_biep.get('ep_id')}")
                        tk = {"bili": True, "bili_job": job_id, "bili_ep": _biep, "bili_hash": job_id,
                              "title": it.get("title", ""),
                              "original_name": str(it.get("title") or ""),
                              "work": wid, "rel": work["path"],
                              "library": work.get("library", "动漫"), "season": season, "ep": ep,
                              "layout": VL.layout_work(work),
                              "source_url": _surl, "bili_remaster": bool(it.get("remaster")),
                              "added": int(time.time())}
                        tk.update(extra)
                        try:
                            _bili_start_job(cfg, tk, bb.get("cookies") or "", log=log)
                        except Exception as exc:
                            log(f"追番 {name}: B站直下启动失败：{str(exc)[:120]}")
                            result["failed"] += 1
                            _record({"work": wid, "season": season, "ep": ep,
                                     "title": str(it.get("title") or ""), "status": "failed",
                                     "error": str(exc)[:160]})
                            continue
                        TS.init_record(tk, "queued", now=tk.get("added"))
                        tasks.append(tk)
                        result["queued"] += 1
                        _tag = "B站4K重制首选" if it.get("remaster") else ("B站官方源优先" if _bili_primary else "B站官方源备选")
                        log(f"追番 {name}: 已开始 {_tag} S{season:02d}E{ep:02d}")
                        continue
                    ih = _resolve_infohash(it)
                    if not ih:
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "片源没有可用哈希"})
                        continue
                    if any(t.get("hash") == ih for t in tasks):
                        continue
                    if (cfg.get("video_target") or cfg.get("video_fallback_target")) and not any(str(c).startswith("mount:") and
                            any(m["id"] == c[6:] and m["type"] == "115" for m in cfg.get("mounts", [])) for c in chans):
                        url = "magnet:?xt=urn:btih:" + ih
                        try:
                            local = _submit_video_target(cfg, url, log=log)
                        except Exception as exc:           # noqa: BLE001
                            if cloud_gate.is_transient_error(exc):
                                _tk = TS.init_record(dict(
                                    hash=ih, title=it.get("title", ""), work=wid,
                                    layout={k: work.get(k) for k in ("title", "year", "tmdb", "library")},
                                    rel=work["path"], library=work.get("library", "动漫"),
                                    season=season, ep=ep, added=int(time.time()),
                                    source_url=url, submit_pending=True, **_batch_extra),
                                    "queued")
                                _provider, _account = vm.video_target_account(exc)
                                if TS.defer_transient(_tk, exc, provider=_provider,
                                                      account=_account):
                                    log(f"追番 {name}: 视频目录提交瞬态失败，{_tk.get('progress_text')}")
                                    tasks.append(_tk)
                                    result["queued"] += 1
                                else:
                                    _record({"work": wid, "season": season, "ep": ep,
                                             "title": str(it.get("title") or ""), "status": "failed",
                                             "error": TS.transient_failure_error(_tk, exc)})
                                continue
                            log("视频目录提交失败：" + str(exc)[:140])
                            result["failed"] += 1
                            _record({"work": wid, "season": season, "ep": ep,
                                     "title": it.get("title", ""), "status": "failed",
                                     "error": str(exc)[:160]})
                            continue
                        tasks.append(TS.init_record(dict(
                            local, hash=ih, title=it.get("title", ""), work=wid,
                            layout={k: work.get(k) for k in ("title", "year", "tmdb", "library")},
                            rel=work["path"], library=work.get("library", "动漫"),
                            season=season, ep=ep, added=int(time.time()), source_url=url,
                            **_batch_extra),
                            "queued"))
                        result["queued"] += 1
                        continue
                    chan_cookies = _cookies_for(cfg, chans, cookies)
                    if not chan_cookies:
                        log(f"追番 {name}: 配置的渠道没有可用的 115 账号，无法离线")
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "没有可用的 115 账号"})
                        continue
                    _offline_exc = None
                    try:
                        _offline_ok = offline_add(
                            chan_cookies, it.get("title", ""), ih, log=log)
                    except Exception as _oe:           # noqa: BLE001
                        _offline_ok = False
                        _offline_exc = _oe
                    if _offline_ok:
                        tasks.append(TS.init_record({
                            "hash": ih, "title": it.get("title", ""), "work": wid,
                            "rel": work.get("path"), "library": work.get("library", "动漫"),
                            "season": season, "ep": ep, "added": int(time.time()),
                            **_batch_extra}, "queued"))
                        result["queued"] += 1
                    elif _offline_exc is not None and cloud_gate.is_transient_error(_offline_exc):
                        _otk = TS.init_record({
                            "hash": ih, "title": it.get("title", ""), "work": wid,
                            "rel": work.get("path"), "library": work.get("library", "动漫"),
                            "season": season, "ep": ep, "added": int(time.time()),
                            "offline_add_pending": True, **_batch_extra}, "queued")
                        _account = cloud_gate.account_key("115", chan_cookies)
                        if TS.defer_transient(_otk, _offline_exc, provider="115",
                                              account=_account):
                            log(f"追番 {name}: 115 离线提交瞬态失败，{_otk.get('progress_text')}")
                            tasks.append(_otk)
                            result["queued"] += 1
                        else:
                            _err = TS.transient_failure_error(_otk, _offline_exc)
                            _record({"work": wid, "season": season, "ep": ep,
                                     "title": str(it.get("title") or ""), "status": "failed",
                                     "error": _err})
                    elif _offline_exc is not None:
                        log(f"追番 {name}: 115 离线提交失败：{str(_offline_exc)[:120]}")
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "115 离线提交失败"})
                    else:
                        _record({"work": wid, "season": season, "ep": ep,
                                 "title": str(it.get("title") or ""), "status": "failed",
                                 "error": "115 离线提交失败"})
                _fail_searching(wid, season, "未找到片源")

        # 引擎本轮未处理的搜索占位（如未配置视频目录）也要落明确失败状态
        for _h in hist[-200:]:
            if str(_h.get("status") or "") == "searching":
                _h.update({"status": "failed", "error": "未配置视频存储目录或未找到片源",
                           "stage": "未配置视频存储目录或未找到片源", "at": int(time.time())})

        last_run = _record_result(result)
        cfg["tasks"] = tasks + deferred
        cfg["history"] = hist
        try:
            TS.cleanup(cfg, now=last_run, max_history=TS.DEFAULT_MAX_HISTORY,
                       failed_ttl=None)
        except Exception:
            pass
        if not playback_only or result["done"] or result["failed"]:
            log(f"引擎一轮结束 {result}，待收尾任务 {len(tasks)}")
        if result["done"] and jf_refresh:
            try:
                jf_refresh()
            except Exception:
                pass
        return {"ok": True, **result}
    except Exception as e:                          # noqa: BLE001
        log(f"引擎异常 {str(e)[:160]}")
        return {"ok": False, "error": str(e)[:200]}
    finally:
        pass
