#!/usr/bin/env python3
"""从本机小雅 Emby 给缺失的本地分集剧照补图（优先小雅，之后再去在线 TMDB 补齐）。
- 小雅图库路径排除 /media/cat（那是我们自己的媒体库镜像，本身缺图）
- 用标题搜索 Series → 校验集数/季号/图片数 → 下载 Primary 原图 → WebP 原尺寸(quality 80)
阶段: match / download / all
"""
import argparse
import concurrent.futures as cf
import gzip
import io
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
CACHE = f"{BM}/xiaoya_matches.json"
KEY_FILE = "/lzcapp/document/小龙猫放文件/xiaoya_emby_key.txt"
API = "http://192.168.3.2:6908"
K = open(KEY_FILE).read().strip()

_lock = threading.Lock()


def get_json(path, timeout=15):
    rq = urllib.request.Request(API + path, headers={"X-Emby-Token": K})
    with urllib.request.urlopen(rq, timeout=timeout) as r:
        return json.loads(r.read())


def strip_title(t):
    out = [t]
    b = re.sub(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季期部].*$", "", t).strip()
    if b and b != t:
        out.append(b)
    b2 = re.sub(r"\s*[（(].*?[）)]\s*", " ", b).strip()
    if b2 and b2 not in out:
        out.append(b2)
    return out


CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def guess_season(title):
    t = str(title or "")
    m = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*[季期部]", t)
    if m:
        v = m.group(1)
        if v.isdigit():
            return int(v)
        if len(v) == 1:
            return CN_NUM.get(v, 1)
        if "十" in v:
            a, b = v.split("十", 1)
            return CN_NUM.get(a, 1) * 10 + (CN_NUM.get(b, 0) if b else 0)
    m = re.search(r"(?:Season|S)\s*(\d+)", t, re.I)
    if m:
        return int(m.group(1))
    return 1


def is_local_thumb(wid, th):
    return bool(th) and f"{wid}-S" not in th


def work_missing(w):
    wid = w["id"]
    out = []
    for s in w.get("seasons") or []:
        sn = s.get("season") or 1
        for e in s.get("episodes") or []:
            if not is_local_thumb(wid, str(e.get("thumb") or "")):
                out.append((sn, int(e["ep"])))
    return out


def pick_candidate(work, cands):
    """在候选 Series 中选匹配的一季（排除 cat 镜像，要求集数与图覆盖好）"""
    wid = work["id"]
    all_eps = [(s.get("season") or 1, int(e["ep"]), e)
               for s in (work.get("seasons") or []) for e in (s.get("episodes") or [])]
    miss_keys = set((s, e) for s, e, _ in all_eps
                    if not is_local_thumb(wid, str(_.get("thumb") or "")))
    if not miss_keys:
        return None
    our_total = len(all_eps)
    gsn = guess_season(work.get("title"))
    best = None
    for c in cands:
        path = str(c.get("Path") or "")
        if path.startswith("/media/cat") or "/media/cat/" in path:
            continue
        sid = c.get("Id")
        try:
            eps = get_json(f"/Shows/{sid}/Episodes?Fields=Path,ParentIndexNumber,IndexNumber").get("Items") or []
        except Exception:
            continue
        if not eps:
            continue
        # 目标季组：ParentIndexNumber 等于猜的季号；否则若候选只有一季则所有
        parents = set(int(e.get("ParentIndexNumber") or 0) for e in eps)
        use_parent = gsn if gsn in parents else (min(parents) if parents else 1)
        group = [e for e in eps if int(e.get("ParentIndexNumber") or 0) == use_parent]
        by_ep = {}
        for e in group:
            try:
                by_ep[int(e.get("IndexNumber"))] = e
            except Exception:
                pass
        def eid_of(sn, ep, e):
            return e.get("Id")
        # 匹配缺失集
        match = {}
        for sn, ep, e in all_eps:
            if (sn, ep) in miss_keys:
                xe = by_ep.get(ep)
                if not xe:
                    continue
                has_img = bool((xe.get("ImageTags") or {}).get("Primary"))
                if has_img:
                    match[f"{sn}:{ep}"] = {"id": xe.get("Id"), "name": xe.get("Name"),
                                           "parent": xe.get("ParentIndexNumber"),
                                           "idx": xe.get("IndexNumber")}
        count = len(group)
        exact = (count == our_total)
        # 如果我们的作品一季但小雅单季集数不一样，仍允许但严格匹配缺失集数接近
        score = (1 if exact else 0, len(match), -abs(count - our_total), len(eps))
        if match and (exact or len(match) >= max(1, int(len(miss_keys) * 0.6))):
            rec = {"series_id": sid, "series_name": c.get("Name"), "series_path": path,
                   "parent": use_parent, "count": count, "our_total": our_total,
                   "images": sum(1 for x in eps if (x.get("ImageTags") or {}).get("Primary")),
                   "match": match, "score": list(score)}
            if best is None or tuple(rec["score"]) > tuple(best["score"]):
                best = rec
    return best


def match_work(w):
    wid = w["id"]
    missing = work_missing(w)
    if not missing:
        return wid, None
    cands = []
    seen = set()
    qs = list(strip_title(w.get("title") or ""))
    up = w.get("_xq") or ""
    for q in qs:
        try:
            d = get_json("/Items?SearchTerm=" + urllib.parse.quote(q) +
                         "&IncludeItemTypes=Series&Recursive=true&Limit=20&Fields=Path,ProductionYear")
        except Exception:
            continue
        for it in d.get("Items") or []:
            iid = it.get("Id")
            if iid and iid not in seen:
                seen.add(iid); cands.append(it)
    # 先试非 /media/cat 的候选；如果全是 cat 也可以交给 pick（会过滤）
    best = pick_candidate(w, cands) if cands else None
    if best is None:
        # 小雅自己的库(115/每日更新)可能用不同季命名：尝试只取主标题再搜一次
        import re as _re
        core = _re.split(r"[\s\-—~～:：!！?？、,，/]", qs[0])[0]
        if core and core not in qs:
            try:
                d = get_json("/Items?SearchTerm=" + urllib.parse.quote(core) +
                             "&IncludeItemTypes=Series&Recursive=true&Limit=20&Fields=Path,ProductionYear")
                for it in d.get("Items") or []:
                    iid = it.get("Id")
                    if iid and iid not in seen:
                        seen.add(iid); cands.append(it)
                best = pick_candidate(w, cands) if cands else None
            except Exception:
                pass
    return wid, best


def phase_match(limit=None):
    works = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    cache = json.load(open(CACHE, encoding="utf-8")) if os.path.exists(CACHE) else {}
    todo = []
    for w in works:
        wid = w["id"]
        if (cache.get(wid) or {}).get("match"):
            continue
        if work_missing(w):
            todo.append(w)
    print("xiaoya match todo", len(todo), flush=True)
    if limit:
        todo = todo[:limit]
    n = 0
    with cf.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(match_work, w): w for w in todo}
        for fut in cf.as_completed(futs):
            wid, best = fut.result()
            cache[wid] = best or {}
            n += 1
            if n % 10 == 0:
                with _lock:
                    json.dump(cache, open(CACHE + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
                    os.replace(CACHE + ".tmp", CACHE)
                print("matched", n, "/", len(todo), "hits", sum(1 for v in cache.values() if v.get("match")), flush=True)
    json.dump(cache, open(CACHE + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(CACHE + ".tmp", CACHE)
    print("XIAOYA MATCH DONE entries", len(cache), "hits", sum(1 for v in cache.values() if v.get("match")), flush=True)


def _dl_one(task):
    ep_id, dst, wid, sn, ep = task
    if os.path.exists(dst) and os.path.getsize(dst) > 1000:
        return True
    try:
        rq = urllib.request.Request(f"{API}/Items/{ep_id}/Images/Primary", headers={"X-Emby-Token": K})
        with urllib.request.urlopen(rq, timeout=20) as r:
            data = r.read()
        if len(data) < 500:
            return False
        im = Image.open(io.BytesIO(data)).convert("RGB")
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        im.save(dst, "WEBP", quality=80, method=4)
        im.close()
        return True
    except Exception:
        return False


def phase_download(limit=None):
    works = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    cache = json.load(open(CACHE, encoding="utf-8")) if os.path.exists(CACHE) else {}
    tasks = []
    mapping = []
    for w in works:
        wid = w["id"]
        rec = cache.get(wid) or {}
        if not rec.get("match"):
            continue
        path = w.get("path")
        if not path:
            continue
        for s in w.get("seasons") or []:
            sn = s.get("season") or 1
            for e in s.get("episodes") or []:
                ep = int(e["ep"])
                key = f"{sn}:{ep}"
                m = rec["match"].get(key)
                if not m:
                    continue
                # 本地已有的不动
                if is_local_thumb(wid, str(e.get("thumb") or "")):
                    continue
                rel = f"Season {int(sn):02d}/{wid}-S{int(sn):02d}E{ep:02d}-xy.webp"
                dst = os.path.join(BM, path, rel)
                if not os.path.exists(dst):
                    tasks.append((m["id"], dst, wid, sn, ep))
                mapping.append((e, rel))
    print("xiaoya thumbs to download", len(tasks), flush=True)
    ok = done = 0
    with cf.ThreadPoolExecutor(max_workers=24) as ex:
        futs = [ex.submit(_dl_one, t) for t in tasks]
        for fut in cf.as_completed(futs):
            done += 1
            if fut.result():
                ok += 1
            if done % 200 == 0:
                print("xy dl", done, "/", len(tasks), "ok", ok, flush=True)
    # 重新按 work 校验文件存在后写路径
    for w in works:
        wid = w["id"]
        path = w.get("path") or ""
        for s in w.get("seasons") or []:
            sn = s.get("season") or 1
            for e in s.get("episodes") or []:
                ep = int(e["ep"])
                rel = f"Season {int(sn):02d}/{wid}-S{int(sn):02d}E{ep:02d}-xy.webp"
                if os.path.exists(os.path.join(BM, path, rel)) and not is_local_thumb(wid, str(e.get("thumb") or "")):
                    e["thumb"] = rel
    raw = json.dumps({"count": len(works), "works": works}, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print("XIAOYA DOWNLOAD DONE", ok, "/", len(tasks), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("phase")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    lim = a.limit or None
    if a.phase == "match":
        phase_match(lim)
    elif a.phase == "download":
        phase_download(lim)
    elif a.phase == "all":
        phase_match(lim)
        phase_download(lim)
