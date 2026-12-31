"""Background per-work source refresh tasks.

User actions (opening the detail source panel, opening/starting follow, the
manual refresh button) POST /api/work/sources/refresh.  The endpoint returns
immediately with a task id; a worker thread queries each enabled source
(Bilibili + built-in RSS sites + custom RSS sources), records progress
(total/done/current/errors), merges candidates into per-episode sidecars in
the writable metadata upper layer, and publishes progress events consumed by
/api/events SSE.  Read endpoints (/api/work, /api/work/sources) stay local.
"""
from __future__ import annotations

import copy
import datetime as dt
import difflib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid

import config as C
import download_sources as DS
import engine
import library
import meta_layout as ML
import source_sites
import vbili

_LOCK = threading.RLock()
_COND = threading.Condition(_LOCK)
_TASKS = {}
_ACTIVE_BY_WORK = {}
_LATEST_BY_WORK = {}
_EVENTS = []
_EVENT_SEQ = 0
_MAX_TASKS = 64
_MAX_EVENTS = 200

_TRUSTED_GROUPS = (
    "lolihouse", "喵萌", "豌豆", "桜都", "樱都", "nekomoe", "ani", "千夏", "幻樱",
    "极影", "dmg", "cass", "caso", "vcb", "dbd", "ai-raws", "shr", "诸神",
    "天月", "雪飘", "白月", "星空", "花语", "轻之国度", "漫猫", "爱恋", "kita",
    "北宇治", "sweetsub", "霜庭", "动漫国", "天使动漫", "haruhana", "mce",
    "记录", "loli", "7³acg", "xy-sub", "comicat", "sakurato", "subsplease",
)
_BATCH_TOKENS = ("合集", "全集", "总集篇", "總集篇", "Fin")
_T2S = str.maketrans({
    "牆": "墙", "葉": "叶", "國": "国", "騎": "骑", "樹": "树", "雙": "双",
    "語": "语", "簡": "简", "體": "体", "內": "内", "異": "异", "轉": "转",
    "聖": "圣", "隱": "隐", "瞞": "瞒", "稱": "称", "號": "号", "劍": "剑",
    "龍": "龙", "門": "门", "夢": "梦", "樂": "乐", "園": "园", "劇": "剧",
    "場": "场", "傷": "伤", "戰": "战", "記": "记", "錄": "录", "戀": "恋",
    "愛": "爱", "與": "与", "這": "这", "來": "来", "遠": "远", "裡": "里",
    "為": "为", "於": "于", "從": "从", "們": "们", "個": "个", "會": "会",
    "說": "说", "對": "对", "錯": "错", "過": "过", "還": "还", "無": "无",
    "敵": "敌", "殺": "杀", "擊": "击", "頭": "头", "髮": "发", "東": "东",
    "車": "车", "話": "话", "電": "电", "視": "视", "聽": "听", "聲": "声",
    "區": "区", "間": "间", "時": "时", "節": "节", "實": "实", "際": "际",
    "線": "线", "組": "组", "緣": "缘", "狀": "状", "現": "现", "萬": "万",
    "歲": "岁", "醫": "医", "藥": "药", "術": "术", "師": "师", "學": "学",
    "邊": "边", "達": "达", "進": "进", "運": "运", "選": "选", "連": "连",
    "遊": "游", "製": "制", "產": "产", "業": "业", "鳥": "鸟", "魚": "鱼",
    "風": "风", "雲": "云", "飛": "飞", "點": "点", "傳": "传", "統": "统",
    "續": "续", "終": "终", "結": "结", "純": "纯", "級": "级", "約": "约",
    "紅": "红", "綠": "绿", "藍": "蓝", "銀": "银", "鐵": "铁", "鋼": "钢",
    "長": "长", "開": "开", "關": "关", "陰": "阴", "陽": "阳", "靈": "灵",
    "響": "响", "頁": "页", "顯": "显", "類": "类", "動": "动", "裝": "装",
    "補": "补", "觸": "触", "認": "认", "識": "识", "證": "证", "讚": "赞",
    "賞": "赏", "價": "价", "質": "质", "購": "购", "買": "买", "賣": "卖",
    "讀": "读", "寫": "写", "畫": "画", "貓": "猫", "豬": "猪", "馬": "马",
    "雞": "鸡", "鴨": "鸭", "蟲": "虫", "貝": "贝", "發": "发", "滅": "灭",
    "燒": "烧", "熱": "热", "燈": "灯", "營": "营", "爭": "争", "權": "权",
    "勝": "胜", "負": "负", "敗": "败", "鬥": "斗", "勢": "势", "勵": "励",
    "勸": "劝", "戲": "戏", "觀": "观", "覺": "觉", "親": "亲", "絕": "绝",
    "讓": "让", "樣": "样",
})


def _noop_log(*_args, **_kwargs):
    return None


def _snapshot_locked(task):
    return copy.deepcopy(task)


def _publish_locked(task):
    global _EVENT_SEQ
    _EVENT_SEQ += 1
    payload = _snapshot_locked(task)
    payload["seq"] = _EVENT_SEQ
    # Keep the sequence on the stored task too, so the polling endpoint can
    # be ordered against the same SSE updates.
    task["seq"] = _EVENT_SEQ
    _EVENTS.append(payload)
    del _EVENTS[:-_MAX_EVENTS]
    _COND.notify_all()
    return payload


def _update(task_id, **fields):
    with _LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return None
        task.update(fields)
        _publish_locked(task)
        return _snapshot_locked(task)


def latest_seq():
    with _LOCK:
        return _EVENT_SEQ


def events_after(seq):
    try:
        seq = int(seq or 0)
    except (TypeError, ValueError):
        seq = 0
    with _LOCK:
        return [copy.deepcopy(ev) for ev in _EVENTS if int(ev.get("seq") or 0) > seq]


def latest_event():
    with _LOCK:
        return copy.deepcopy(_EVENTS[-1]) if _EVENTS else None


def get_task(task_id):
    with _LOCK:
        task = _TASKS.get(str(task_id or ""))
        return _snapshot_locked(task) if task else None


def task_for_work(wid):
    wid = str(wid or "")
    with _LOCK:
        tid = _ACTIVE_BY_WORK.get(wid) or _LATEST_BY_WORK.get(wid)
        task = _TASKS.get(tid) if tid else None
        return _snapshot_locked(task) if task else None


def reset_state():
    """Clear in-memory tasks/events (tests only)."""
    global _EVENT_SEQ
    with _LOCK:
        _TASKS.clear()
        _ACTIVE_BY_WORK.clear()
        _LATEST_BY_WORK.clear()
        _EVENTS.clear()
        _EVENT_SEQ = 0


def start_refresh(wid, season=None, log=None):
    """Start (or reuse) a background source refresh for *wid*.

    Returns immediately with a task id; the network work runs in a worker
    thread.  Concurrent requests for the same work reuse the active task.
    """
    wid = str(wid or "")
    if not wid:
        return {"ok": False, "error": "缺 id"}
    try:
        season = int(season) if season not in (None, "") else None
    except (TypeError, ValueError):
        season = None
    with _LOCK:
        active_id = _ACTIVE_BY_WORK.get(wid)
        active = _TASKS.get(active_id) if active_id else None
        if active and active.get("running"):
            active["reused_count"] = int(active.get("reused_count") or 0) + 1
            return {"ok": True, "task_id": active_id, "reused": True,
                    "task": _snapshot_locked(active)}
        task_id = "sr-%d-%s" % (int(time.time() * 1000), uuid.uuid4().hex[:6])
        task = {
            "task_id": task_id,
            "id": task_id,
            "work_id": wid,
            "season": season,
            "status": "running",
            "running": True,
            "total": 0,
            "done": 0,
            "current": "",
            "sources": [],
            "errors": [],
            "updated": 0,
            "episodes": 0,
            "error": "",
            "started_at": int(time.time()),
            "finished_at": 0,
        }
        _TASKS[task_id] = task
        _ACTIVE_BY_WORK[wid] = task_id
        _LATEST_BY_WORK[wid] = task_id
        # Bound memory: drop oldest completed tasks.
        if len(_TASKS) > _MAX_TASKS:
            for old_id, old in list(_TASKS.items()):
                if old_id != task_id and not old.get("running"):
                    _TASKS.pop(old_id, None)
                    if len(_TASKS) <= _MAX_TASKS:
                        break
        _publish_locked(task)
    try:
        threading.Thread(target=_run_task, args=(task_id, wid, log or _noop_log),
                         name=f"source-refresh-{wid}", daemon=True).start()
    except Exception as exc:                                  # noqa: BLE001
        _finish_failed(task_id, wid, f"启动刷新线程失败：{str(exc)[:120]}")
    with _LOCK:
        task = _TASKS.get(task_id) or {}
        return {"ok": True, "task_id": task_id, "reused": False,
                "task": _snapshot_locked(task) if task else None}


def _finish_failed(task_id, wid, error):
    with _LOCK:
        task = _TASKS.get(task_id)
        if task:
            task["status"] = "failed"
            task["running"] = False
            task["error"] = error
            task["errors"] = list(task.get("errors") or []) + [error]
            task["finished_at"] = int(time.time())
            _publish_locked(task)
        if _ACTIVE_BY_WORK.get(str(wid)) == task_id:
            _ACTIVE_BY_WORK.pop(str(wid), None)


def _plan_sources(cfg):
    out = []
    # Bilibili is a first-class source in /api/channels and follow flows; its
    # config only carries login state, so always attempt it during refresh.
    out.append({"id": "bilibili", "name": "哔哩哔哩", "kind": "bilibili"})
    for site in source_sites.BUILTIN_SOURCES:
        sid = site["id"]
        if engine.source_enabled(cfg, sid):
            out.append({"id": sid, "name": site["name"], "kind": site.get("kind")})
    for cs in ((cfg.get("sources") or {}).get("custom") or []):
        if not isinstance(cs, dict) or cs.get("enabled") is False:
            continue
        cid = str(cs.get("id") or cs.get("name") or "").strip()
        url = str(cs.get("url") or "").strip()
        if cid and url:
            out.append({"id": "src:" + cid,
                        "name": "自定义来源 · " + str(cs.get("name") or cid)[:20],
                        "kind": "rss", "url": url})
    return out


def _run_task(task_id, wid, log):
    try:
        cfg = C.load()
        meta_dir = cfg.get("meta_dir") or ML.DEFAULT_USER_ROOT
        work = library.get(meta_dir, wid) or library.catalog_entry(wid)
        if not work:
            raise ValueError("找不到作品")
        work = copy.deepcopy(work)
        jobs = _plan_sources(cfg)
        with _LOCK:
            task = _TASKS.get(task_id)
            if not task:
                return
            task["total"] = len(jobs)
            task["sources"] = [{"id": j["id"], "name": j["name"],
                                "status": "pending", "count": 0, "error": ""}
                               for j in jobs]
            _publish_locked(task)
        per_source = {}
        bili_rows = []
        errors = []
        for idx, job in enumerate(jobs):
            with _LOCK:
                task = _TASKS.get(task_id)
                if not task:
                    return
                task["current"] = job["name"]
                if idx < len(task["sources"]):
                    task["sources"][idx]["status"] = "running"
                _publish_locked(task)
            src_count = 0
            src_errors = []
            try:
                if job["id"] == "bilibili":
                    res = _fetch_bilibili(cfg, work, log)
                    bili_rows = res.get("rows") or []
                    src_count = int(res.get("count") or 0)
                    src_errors = list(res.get("errors") or [])
                else:
                    res = _fetch_rss_source(cfg, work, job, log)
                    per_source[job["id"]] = res
                    src_count = int(res.get("count") or 0)
                    src_errors = list(res.get("errors") or [])
            except Exception as exc:                          # noqa: BLE001
                src_errors = [str(exc)[:140]]
            for err in src_errors[:3]:
                text = str(err)
                errors.append(text if text.startswith(job["name"]) else f"{job['name']}: {text}")
            with _LOCK:
                task = _TASKS.get(task_id)
                if not task:
                    return
                task["done"] = idx + 1
                if idx < len(task["sources"]):
                    srow = task["sources"][idx]
                    srow["status"] = "failed" if (src_errors and not src_count) else "done"
                    srow["count"] = src_count
                    srow["error"] = "; ".join(str(x) for x in src_errors[:2])[:200]
                task["errors"] = errors[-20:]
                _publish_locked(task)

        updated = 0
        episodes = 0
        rel_path = str(work.get("path") or "")
        if rel_path:
            if bili_rows:
                try:
                    count = DS.persist_ugc_bili_sources(wid, meta_dir, rel_path, bili_rows)
                    if count:
                        updated += len(bili_rows)
                        episodes += len({(int(r.get("season") or 1),
                                          int(r.get("episode") or r.get("ep") or 0))
                                         for r in bili_rows})
                except Exception as exc:                      # noqa: BLE001
                    errors.append(f"B站来源落盘失败: {str(exc)[:120]}")
            try:
                rss_updated, rss_eps = _persist_rss(work, meta_dir, rel_path, per_source)
                updated += int(rss_updated or 0)
                episodes += int(rss_eps or 0)
            except Exception as exc:                          # noqa: BLE001
                errors.append(f"来源落盘失败: {str(exc)[:120]}")
        with _LOCK:
            task = _TASKS.get(task_id)
            if not task:
                return
            task["updated"] = updated
            task["episodes"] = episodes
            task["errors"] = errors[-20:]
            failed_all = bool(jobs) and all(
                s.get("status") == "failed" for s in (task.get("sources") or []))
            if failed_all and not updated:
                task["status"] = "failed"
                task["error"] = "所有来源刷新失败"
            else:
                task["status"] = "done"
            task["running"] = False
            task["finished_at"] = int(time.time())
            _publish_locked(task)
    except Exception as exc:                                  # noqa: BLE001
        log(f"来源后台刷新失败 {wid}: {str(exc)[:160]}")
        _finish_failed(task_id, wid, str(exc)[:200])
    finally:
        with _LOCK:
            if _ACTIVE_BY_WORK.get(str(wid)) == task_id:
                _ACTIVE_BY_WORK.pop(str(wid), None)
            _COND.notify_all()


# ---------------- source adapters ----------------

def _search_source(cfg, src, query, log):
    if src.get("kind") == "rss" and src.get("url"):
        return engine.rss_search(query, src["url"], log=log or _noop_log,
                                 label=src.get("name") or "自定义来源",
                                 timeout=15, retries=1)
    return engine.search_site(cfg, src["id"], query, log=log or _noop_log,
                              timeout=15, retries=1)


def _fetch_bilibili(cfg, work, log):
    cookies = (((cfg.get("sources") or {}).get("bilibili") or {}).get("cookies") or "")
    found, errors = vbili.collect_for_work(work, cookies=cookies, log=log)
    rows = []
    for (sn, ep), candidates in (found or {}).items():
        for cand in candidates or []:
            if not isinstance(cand, dict):
                continue
            be = cand.get("bili_ep") if isinstance(cand.get("bili_ep"), dict) else {}
            if str(cand.get("source") or "").lower() != "bilibili":
                continue
            if not be.get("bvid") or int(be.get("ep_id") or 0):
                continue
            row = dict(cand)
            row["season"] = int(sn or 1)
            row["episode"] = int(ep)
            rows.append(row)
    rows = _dedupe_candidates(rows)
    return {"rows": rows, "count": len(rows), "errors": list(errors or [])}


def _fetch_rss_source(cfg, work, src, log):
    queries = _alias_titles(work)
    if not queries:
        return {"singles": {}, "batches": [], "count": 0, "errors": []}
    items = []
    seen = set()
    errors = []
    for query in queries[:3]:
        try:
            got = _search_source(cfg, src, query, log) or []
        except Exception as exc:                              # noqa: BLE001
            errors.append(f"{src['name']}: {str(exc)[:100]}")
            continue
        for item in got:
            if not isinstance(item, dict):
                continue
            key = (str(item.get("title") or ""),
                   str(item.get("torrent") or item.get("link") or ""))
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
    singles = {}
    batches = []
    for item in items:
        title = str(item.get("title") or "").strip()
        if not title or not _title_relevant(work, title, item.get("pub") or ""):
            continue
        pub = str(item.get("pub") or "")
        if _is_batch(title):
            season = _release_season(work, title)
            if season is None:
                continue
            cand = _candidate_from_item(src, item, None, batch=True,
                                        ep_range=_parse_range(title), season=season)
            if cand:
                batches.append(cand)
            continue
        ep = engine.parse_ep(title)
        if not ep or ep < 1:
            continue
        mapped = _resolve_release(work, title, ep, pub)
        if not mapped:
            continue
        season, ep2 = mapped
        cand = _candidate_from_item(src, item, ep2, season=season)
        if cand:
            singles.setdefault((season, ep2), []).append(cand)
    count = 0
    for key in list(singles):
        singles[key] = _dedupe_candidates(singles[key])
        count += len(singles[key])
    batches = _dedupe_candidates(batches)
    count += len(batches)
    return {"singles": singles, "batches": batches, "count": count, "errors": errors}


# ---------------- persistence ----------------

def _source_key(cand):
    bili = cand.get("bili_ep") if isinstance(cand.get("bili_ep"), dict) else {}
    rng = cand.get("episode_range")
    def norm(value):
        return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(value or "").lower())
    ih = str(cand.get("infohash") or "").lower()
    magnet = str(cand.get("magnet") or cand.get("torrent") or "")
    if not ih and magnet.startswith("magnet:"):
        ih = engine.infohash_of_url(magnet)
    torrent = str(cand.get("torrent_url") or (cand.get("torrent") if not magnet.startswith("magnet:") else "") or "").strip().rstrip("/")
    title = norm(cand.get("release_title") or cand.get("title") or "")
    identity = "ih:" + ih if ih else ("torrent:" + torrent.lower() if torrent else "title:" + title)
    group = norm(cand.get("group") or engine.group_of(cand.get("release_title") or cand.get("title") or ""))
    scope = (group, bool(cand.get("batch")),
             tuple(rng) if isinstance(rng, (list, tuple)) else None)
    return scope + (identity,), scope + (("title:" + title) if title else identity,)


def _dedupe_candidates(items):
    out, seen = [], {}
    for cand in items or []:
        if not isinstance(cand, dict):
            continue
        keys = _source_key(cand)
        match = next((seen[key] for key in keys if key in seen), None)
        if match is not None:
            merged = out[match]
            for field, value in cand.items():
                if merged.get(field) in (None, "") and value not in (None, ""):
                    merged[field] = value
            for key in keys:
                seen.setdefault(key, match)
            continue
        idx = len(out)
        out.append(dict(cand))
        for key in keys:
            seen.setdefault(key, idx)
    return out


def _batch_covers(batch, season, ep):
    try:
        if int(batch.get("season") or 1) != int(season):
            return False
    except (TypeError, ValueError):
        return False
    rng = batch.get("episode_range")
    if isinstance(rng, (list, tuple)) and len(rng) >= 2:
        try:
            return int(rng[0]) <= int(ep) <= int(rng[1])
        except (TypeError, ValueError):
            return False
    return True


def _batch_eps(batch, work, season):
    eps = engine.batch_episodes_for(batch, work, season) or []
    return [int(ep) for ep in eps if int(ep) > 0]


def _write_json_atomic(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sources.", suffix=".tmp",
                               dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = 0o644
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _persist_rss(work, meta_dir, rel_path, per_source):
    if not per_source:
        return 0, 0
    wid = str(work.get("id") or "")
    visible_dirs = DS._work_dirs(wid, meta_dir=meta_dir, rel_path=rel_path)
    visible_root = visible_dirs[0] if visible_dirs else os.path.join(meta_dir, rel_path)
    writable_root = os.path.join(ML.writable_meta_root(meta_dir), str(rel_path or ""))
    side_index = {}
    ep_stem_rel = {}
    if os.path.isdir(visible_root):
        for directory, dirs, files in os.walk(visible_root, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if name.endswith(".sources.json"):
                    path = os.path.join(directory, name)
                    try:
                        with open(path, encoding="utf-8") as fh:
                            obj = json.load(fh)
                        sn = int(obj.get("season") or 1)
                        raw_ep = obj.get("episode") if obj.get("episode") is not None else obj.get("ep")
                        ep = int(raw_ep or 0)
                    except (OSError, ValueError, TypeError, AttributeError):
                        continue
                    if ep <= 0:
                        continue
                    rel = os.path.relpath(path, visible_root)
                    entry = side_index.setdefault((sn, ep), {"rels": [], "sources": []})
                    if rel not in entry["rels"]:
                        entry["rels"].append(rel)
                    entry["sources"].extend(x for x in (obj.get("sources") or [])
                                             if isinstance(x, dict))
                elif name.endswith((".nfo", ".strm")):
                    m = re.search(r"S(\d{1,2})E(\d{1,3})", name, re.I)
                    if not m:
                        continue
                    sn, ep = int(m.group(1)), int(m.group(2))
                    stem = os.path.splitext(name)[0]
                    rel = os.path.relpath(os.path.join(directory, stem + ".sources.json"),
                                          visible_root)
                    ep_stem_rel.setdefault((sn, ep), rel)
    touched = set()
    for data in per_source.values():
        for key in (data.get("singles") or {}):
            touched.add(key)
        for batch in (data.get("batches") or []):
            try:
                sn = int(batch.get("season") or 1)
            except (TypeError, ValueError):
                continue
            for ep in _batch_eps(batch, work, sn):
                touched.add((sn, ep))
    if not touched:
        return 0, 0
    merged_rows = 0
    written_eps = 0
    for sn, ep in sorted(touched):
        existing = side_index.get((sn, ep)) or {"rels": [], "sources": []}
        sources = list(existing["sources"])
        touched_sources = False
        for sid, data in per_source.items():
            new_singles = (data.get("singles") or {}).get((sn, ep), [])
            new_batches = [b for b in (data.get("batches") or [])
                           if _batch_covers(b, sn, ep)]
            if not new_singles and not new_batches:
                continue
            touched_sources = True
            sources = [s for s in sources if str(s.get("source") or "") != sid]
            sources.extend(new_singles)
            sources.extend(new_batches)
        if not touched_sources:
            continue
        sources = _dedupe_candidates(sources)
        if not sources:
            continue
        rels = existing["rels"]
        if not rels:
            stem_rel = ep_stem_rel.get((sn, ep))
            rels = [stem_rel] if stem_rel else [f"Season {sn:02d}/S{sn:02d}E{ep:02d}.sources.json"]
        payload = {
            "schema": 1,
            "work_id": wid,
            "title": str(work.get("title") or ""),
            "year": str(work.get("year") or ""),
            "tmdb": str(work.get("tmdb") or ""),
            "path": rel_path,
            "season": int(sn),
            "episode": int(ep),
            "default_index": 0,
            "sources": sources,
        }
        for rel in rels:
            target = os.path.join(writable_root, rel)
            _write_json_atomic(target, payload)
        written_eps += 1
    for data in per_source.values():
        merged_rows += int(data.get("count") or 0)
    return merged_rows, written_eps


# ---------------- title / candidate helpers ----------------

def _norm_title(text):
    s = str(text or "").translate(_T2S).lower()
    s = s.replace("：", ":").replace("（", "(").replace("）", ")")
    s = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", s)
    return re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff]+", "", s)


def _norm_title_loose(text):
    s = str(text or "").translate(_T2S).lower()
    s = s.replace("：", ":").replace("（", "(").replace("）", ")")
    s = re.sub(r"[\[\]【】()（）]", " ", s)
    return re.sub(r"[^\w\u3040-\u30ff\u4e00-\u9fff]+", "", s)


def _alias_titles(work):
    out = []
    for key in ("title", "originaltitle", "original_title", "name"):
        val = str(work.get(key) or "").strip()
        if val and val not in out:
            out.append(val)
    for val in list(out):
        base = re.sub(
            r"\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[季部期]|Season\s*\d+|S\d+|Part\s*\d+).*$",
            "", val, flags=re.I).strip()
        if base and base not in out:
            out.append(base)
    return out[:4]


def _season_of(title):
    t = str(title or "")
    m = re.search(r"第\s*([0-9一二三四五六七八九十]+)\s*[季期部]", t)
    if m:
        s = m.group(1)
        zh = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        return int(s) if s.isdigit() else zh.get(s)
    m = re.search(r"\bS(\d{1,2})E\d{1,3}\b", t, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?:season|s)\s*(\d{1,2})\b", t, re.I)
    return int(m.group(1)) if m else None


def _release_variants(title):
    t = str(title or "")
    out = [t]
    for part in re.split(r"\s*/\s*", t):
        if part.strip():
            out.append(part.strip())
    stripped = re.sub(r"^\s*(?:[\[【][^\]】]{1,24}[\]】]\s*)+", "", t)
    if stripped and stripped != t:
        out.append(stripped)
    return out


def _title_relevant(work, release_title, pub=""):
    rel = str(release_title or "")
    nrel = _norm_title(rel)
    loose = _norm_title_loose(rel)
    if not nrel and not loose:
        return False
    aliases = [_norm_title(x) for x in _alias_titles(work) if _norm_title(x)]
    if not aliases:
        return False
    ws = _season_of(work.get("title") or "")
    rs = _season_of(rel)
    if ws is not None and rs is not None and ws != rs:
        return False
    best = 0.0
    for a in aliases:
        if nrel and (a in nrel or nrel in a):
            return True
        if loose and len(a) >= 2 and (a in loose or (len(loose) >= 4 and loose in a)):
            return True
        for variant in _release_variants(rel):
            nv = _norm_title(variant)
            if not nv:
                continue
            if a in nv or nv in a:
                return True
            best = max(best, difflib.SequenceMatcher(None, a, nv).ratio())
    return best >= 0.52


def _parse_range(title):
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


def _is_batch(title):
    t = str(title or "")
    return bool(_parse_range(t)) or any(x in t for x in _BATCH_TOKENS)


def _quality_info(title):
    t = str(title or "")
    low = t.lower()
    sc = 0
    q = {}
    if "2160p" in low or "4k" in low:
        sc += 1000
        q["resolution"] = "2160p"
    elif "1080p" in low or "1080" in low:
        sc += 500
        q["resolution"] = "1080p"
    elif "720p" in low:
        sc += 150
        q["resolution"] = "720p"
    elif "480p" in low:
        sc += 30
        q["resolution"] = "480p"
    if any(x in low for x in ("10bit", "hi10", "ma10")):
        sc += 160
        q["bit_depth"] = 10
    elif "8bit" in low:
        q["bit_depth"] = 8
    if "hevc" in low or "x265" in low or "h.265" in low:
        sc += 25
        q["video_codec"] = "HEVC"
    elif "avc" in low or "x264" in low or "h.264" in low:
        q["video_codec"] = "AVC"
    if "bdrip" in low or "bd-rip" in low or re.search(r"\bbd\b", low):
        sc += 80
        q["media"] = "BDRip"
    elif "webrip" in low or "web-dl" in low or "webdl" in low or "web dl" in low:
        sc += 50
        q["media"] = "WEB-DL"
    if any(x in t for x in ("简", "繁", "中字", "中文字幕", "简体", "繁体", "内嵌", "内封")):
        sc += 70
        q["subtitles"] = "中文"
    if any(x in t for x in ("双语", "双語", "简日", "繁日", "简繁", "繁简")):
        sc += 20
    if "4k" in low and any(x in t for x in ("修复", "修復", "重制", "重製", "remaster")):
        sc += 300
    m = re.match(r"\s*[\[【]([^\]】]{1,32})[\]】]", t)
    if m:
        grp = m.group(1)
        q["group"] = grp
        if any(g in grp.lower() for g in _TRUSTED_GROUPS):
            sc += 50
    return sc, q


def _candidate_from_item(source, item, ep, batch=False, ep_range=None, season=1):
    title = str(item.get("title") or "").strip()
    if not title:
        return None
    torrent = str(item.get("torrent") or "").strip()
    infohash = str(item.get("infohash") or "").strip()
    magnet = torrent if torrent.startswith("magnet:") else ""
    if not magnet and infohash:
        dn = urllib.parse.quote(title[:80])
        magnet = f"magnet:?xt=urn:btih:{infohash}&dn={dn}"
    if not magnet and torrent and not torrent.startswith("http"):
        return None
    if not magnet and not (torrent.startswith("http://") or torrent.startswith("https://")):
        return None
    score, quality = _quality_info(title)
    try:
        size = int(item.get("size")) if item.get("size") else 0
    except (TypeError, ValueError):
        size = 0
    out = {
        "source": source["id"],
        "season": int(season or 1),
        "release_title": title,
        "magnet": magnet,
        "infohash": infohash,
        "torrent_url": "" if magnet else torrent,
        "size": size,
        "pub": str(item.get("pub") or ""),
        "score": score,
        "quality": quality,
    }
    if batch:
        out["batch"] = True
        out["episode_range"] = list(ep_range) if ep_range else None
    else:
        out["episode"] = int(ep)
    return out


def _structural_seasons(work):
    try:
        seasons = library.structural_season_numbers(work) or []
    except Exception:                                         # noqa: BLE001
        seasons = []
    if not seasons:
        seasons = []
        for ix, row in enumerate(work.get("seasons") or []):
            if not isinstance(row, dict):
                continue
            try:
                sn = int(row.get("season") if row.get("season") is not None else ix + 1)
            except (TypeError, ValueError):
                sn = ix + 1
            if sn not in seasons:
                seasons.append(sn)
    return seasons or [1]


def _release_season(work, title):
    structural = _structural_seasons(work)
    rel_season = _season_of(title)
    if rel_season is not None:
        try:
            cand = library.resolve_season_number(work, rel_season)
        except Exception:                                     # noqa: BLE001
            cand = rel_season
        if cand in structural:
            return cand
        if rel_season in structural:
            return rel_season
        return None
    if len(structural) == 1:
        return structural[0]
    declared = _season_of(work.get("title") or "")
    if declared:
        try:
            cand = library.resolve_season_number(work, declared)
        except Exception:                                     # noqa: BLE001
            cand = declared
        if cand in structural:
            return cand
    return None


def _resolve_release(work, title, ep, pub=""):
    season = _release_season(work, title)
    if season is None:
        return None
    item = {"ep": int(ep), "season": int(season), "title": "candidate"}
    try:
        normalized = engine._normalize_season_items([item], work, season)
    except Exception:                                         # noqa: BLE001
        normalized = [item]
    if not normalized:
        return None
    mapped = int(normalized[0].get("ep") or 0)
    if mapped <= 0:
        return None
    return season, mapped
