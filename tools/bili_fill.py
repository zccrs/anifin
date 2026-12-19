#!/usr/bin/env python3
"""在线兜底：用 B 站番剧搜索的每集封面补缺失分集剧照（480 原图分辨率 WebP，不缩放）。
只处理仍无剧照的集；搜索请求低速（1 req/s 级），图片下载并发适中。"""
import argparse
import concurrent.futures as cf
import gzip
import http.cookiejar
import io
import json
import os
import re
import threading
import time

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
CACHE = f"{BM}/bili_matches.json"
COOKIE = "/home/abc/.bili-cookies.txt"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36"
_lock = threading.Lock()


def make_session():
    import requests
    cj = http.cookiejar.MozillaCookieJar(COOKIE)
    cj.load(ignore_discard=True, ignore_expires=True)
    s = requests.Session()
    s.cookies = cj
    s.headers.update({"User-Agent": UA, "Referer": "https://search.bilibili.com/"})
    return s


_SEARCH_SESS = None


def search_bili(q):
    global _SEARCH_SESS
    if _SEARCH_SESS is None:
        _SEARCH_SESS = make_session()
    url = "https://api.bilibili.com/x/web-interface/search/type"
    r = _SEARCH_SESS.get(url, params={"search_type": "media_bangumi", "keyword": q, "page": 1}, timeout=20)
    d = r.json()
    if d.get("code") != 0:
        return []
    return (d.get("data") or {}).get("result") or []


def strip_em(t):
    return re.sub(r"<[^>]+>", "", t or "").strip()


def norm_title(t):
    return re.sub(r"[\s\W_]+", "", strip_em(t)).lower()


def clean_title(t):
    return strip_em(t)


def match_works(works, cache, limit=None):
    empty = [k for k, v in cache.items() if not (v or {}).get("epmap")]
    for k in empty:
        cache.pop(k, None)
    if empty:
        print("cleared empty bili cache", len(empty), flush=True)

    def clean_ver(t):
        t = clean_title(t)
        t = re.sub(r"[（(]?\s*(中配版|国语版|日语版|普通话版|中文字幕|中配)\s*[）)]?$", "", t)
        return t.strip()

    todo = []
    for w in works:
        eps = [e for s in w.get("seasons") or [] for e in (s.get("episodes") or [])]
        miss = [e for e in eps if not str(e.get("thumb") or "")]
        if miss and w["id"] not in cache:
            todo.append(w)
    print("bili match todo", len(todo), flush=True)
    if limit:
        todo = todo[:limit]
    n = 0
    for w in todo:
        title = w.get("title") or ""
        our_eps = sum(len(s.get("episodes") or []) for s in w.get("seasons") or [])
        base = re.sub(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季期部].*$", "", title).strip()
        queries = []
        for q in (title, base):
            if q and q not in queries:
                queries.append(q)
        nt = norm_title(clean_ver(title))
        nc = norm_title(base)
        best = None
        all_items = []
        for q in queries:
            try:
                items = search_bili(q)
            except Exception as e:
                print("bili search err", q, str(e)[:80], flush=True)
                items = []
            time.sleep(3.0)
            for it in items:
                key = str(it.get("season_id") or it.get("media_id") or it.get("title"))
                if key in [x[0] for x in all_items]:
                    continue
                all_items.append((key, it, q))
            if all_items and any((it.get("eps") or []) and abs(len(it.get("eps") or []) - our_eps) <= 1 for _, it, _ in all_items):
                break
        for _, it, q in all_items:
            eps = it.get("eps") or []
            if not eps:
                continue
            nm = norm_title(clean_ver(it.get("title")))
            exact = (nm == nt)
            sim = exact or (nc and (nc in nm or nm in nc))
            if not sim:
                continue
            epmap = {}
            cnt = 0
            for e in eps:
                t2 = str(e.get("title") or e.get("index_title") or "").strip()
                m2 = re.search(r"(\d+)", t2)
                cnt += 1
                idx = int(m2.group(1)) if m2 else cnt
                epmap[idx] = {"id": e.get("id"), "cover": e.get("cover"),
                              "long_title": e.get("long_title") or ""}
            cover_cnt = sum(1 for e in eps if e.get("cover"))
            score = (1 if exact else 0, 1 if len(eps) == our_eps else 0,
                     cover_cnt, -abs(len(eps) - our_eps), 1 if q == title else 0)
            rec = {"season_id": it.get("season_id"), "title": clean_ver(it.get("title")),
                   "eps_total": len(eps), "our_total": our_eps, "cover_cnt": cover_cnt,
                   "epmap": epmap, "score": list(score)}
            if best is None or tuple(rec["score"]) > tuple(best["score"]):
                best = rec
        cache[w["id"]] = best or {}
        n += 1
        if n % 5 == 0:
            with _lock:
                json.dump(cache, open(CACHE + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
                os.replace(CACHE + ".tmp", CACHE)
            print("bili matched", n, "/", len(todo), "hits", sum(1 for v in cache.values() if v.get("epmap")), flush=True)
    json.dump(cache, open(CACHE + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(CACHE + ".tmp", CACHE)
    print("BILI MATCH DONE", len(cache), "hits", sum(1 for v in cache.values() if v.get("epmap")), flush=True)

def dl_one(task):
    url, dst, wid, sn, ep = task
    if os.path.exists(dst) and os.path.getsize(dst) > 500:
        return True
    url = url.replace("http://", "https://")
    try:
        s = make_session()
        for attempt in range(3):
            time.sleep(0.2 + attempt * 0.5)
            r = s.get(url, timeout=25)
            if r.status_code in (403, 429):
                time.sleep(2.0 + attempt * 2)
                continue
            if r.status_code != 200 or len(r.content) < 500:
                continue
            im = Image.open(io.BytesIO(r.content)).convert("RGB")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            im.save(dst, "WEBP", quality=80, method=4)
            im.close()
            return True
        return False
    except Exception:
        return False


def download(limit=None):
    works = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    cache = json.load(open(CACHE, encoding="utf-8")) if os.path.exists(CACHE) else {}
    tasks = []
    for w in works:
        wid = w["id"]
        rec = cache.get(wid) or {}
        epmap = rec.get("epmap") or {}
        if not epmap:
            continue
        path = w.get("path")
        if not path:
            continue
        for s in w.get("seasons") or []:
            sn = s.get("season") or 1
            for e in s.get("episodes") or []:
                if str(e.get("thumb") or ""):
                    continue
                ep = int(e["ep"])
                be = epmap.get(ep) or epmap.get(str(ep))
                if not be or not be.get("cover"):
                    continue
                rel = f"Season {int(sn):02d}/{wid}-S{int(sn):02d}E{ep:02d}-bili.webp"
                dst = os.path.join(BM, path, rel)
                if not os.path.exists(dst):
                    tasks.append((be["cover"], dst, wid, sn, ep))
    print("bili thumbs to download", len(tasks), flush=True)
    done = ok = 0
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(dl_one, t) for t in tasks]
        for fut in cf.as_completed(futs):
            done += 1
            if fut.result():
                ok += 1
            if done % 200 == 0:
                print("bili dl", done, "/", len(tasks), "ok", ok, flush=True)
    # 回写 catalog：只有 bili 文件存在才写
    for w in works:
        wid = w["id"]; path = w.get("path") or ""
        rec = cache.get(wid) or {}; epmap = rec.get("epmap") or {}
        if not epmap:
            continue
        for s in w.get("seasons") or []:
            sn = s.get("season") or 1
            for e in s.get("episodes") or []:
                if str(e.get("thumb") or ""):
                    continue
                ep = int(e["ep"])
                rel = f"Season {int(sn):02d}/{wid}-S{int(sn):02d}E{ep:02d}-bili.webp"
                if os.path.exists(os.path.join(BM, path, rel)):
                    e["thumb"] = rel
                # 顺带补中文标题（若还是通用第N集）
                nm = str(e.get("name") or "")
                be = epmap.get(ep) or epmap.get(str(ep)) or {}
                lt = str(be.get("long_title") or "").strip()
                if lt and re.fullmatch(r"第\s*\d+\s*[集话話]", nm):
                    e["name"] = lt
    raw = json.dumps({"count": len(works), "works": works}, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print("BILI DOWNLOAD DONE", ok, "/", len(tasks), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("phase")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    works = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    if a.phase == "match":
        cache = json.load(open(CACHE, encoding="utf-8")) if os.path.exists(CACHE) else {}
        match_works(works, cache, a.limit or None)
    elif a.phase == "download":
        download(a.limit or None)
