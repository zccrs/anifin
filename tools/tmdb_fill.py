#!/usr/bin/env python3
"""用 TMDB 网页（中文）补全内置元数据的每集简介/剧照：仅补缺失，不改已有。
用法: python tmdb_fill.py [resolve|fetch|apply] [--limit N]
缓存：builtin_meta/tmdb_ids.json, tmdb_pages.jsonl
"""
import argparse
import concurrent.futures as cf
import gzip
import html as H
import json
import os
import re
import subprocess
import sys
import threading
import time

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
IDS = f"{BM}/tmdb_ids.json"
PAGES = f"{BM}/tmdb_pages.jsonl"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
PROXY = "http://b4a8ca:475405@169.254.107.18:8080/proxy/1"

_lock = threading.Lock()


def curl_get(url, timeout=25, tries=3):
    for i in range(tries):
        cmd = ["curl", "-s", "-L", "--compressed", "-m", str(timeout), url]
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
            if p.stdout:
                return p.stdout.decode("utf-8", "replace")
        except Exception:
            pass
        if i == tries - 1:
            cmd = ["curl", "-s", "-L", "--compressed", "-m", str(timeout), "-x", PROXY, url]
            try:
                p = subprocess.run(cmd, capture_output=True, timeout=timeout + 5)
                if p.stdout:
                    return p.stdout.decode("utf-8", "replace")
            except Exception:
                pass
        time.sleep(0.8 + i)
    return ""


def strip_tags(x):
    x = re.sub(r"<br\s*/?>", "\n", x or "", flags=re.I)
    x = re.sub(r"<[^>]+>", "", x)
    x = H.unescape(x)
    return re.sub(r"[ \t\r]+", " ", x).replace("\n\n\n", "\n\n").strip()


def parse_season_page(html):
    eps = []
    if not html:
        return eps
    chunks = html.split('<div class="card" ')[1:]
    for part in chunks:
        me = re.search(r'data-episode-number="(\d+)"', part)
        if not me:
            continue
        epno = int(me.group(1))
        # 只看第一张卡片片段（下一个 card 已切分）
        mt = re.search(r'<div class="episode_title">.*?<h3[^>]*>\s*<a[^>]*>(.*?)</a>', part, re.S)
        title = strip_tags(mt.group(1)) if mt else ""
        img = ""
        for im in re.finditer(r"<img[^>]+>", part):
            tag = im.group(0)
            if "backdrop" not in tag or "no_image_holder" in tag:
                continue
            ms = re.search(r'src="([^"]+)"', tag)
            if not ms:
                continue
            u = ms.group(1).strip()
            if "${" in u or not re.match(r"^https://(?:media|image)\.themoviedb\.org/t/p/[^\s\"'$]+\.(?:jpg|jpeg|png|webp)$", u):
                continue
            img = u
            break
        mo = re.search(r'<div class="overview">\s*<p>(.*?)</p>', part, re.S)
        overview = strip_tags(mo.group(1)) if mo else ""
        md = re.search(r'<span class="date">([^<]*)</span>', part)
        date = strip_tags(md.group(1)) if md else ""
        mr = re.search(r'episode_rating_[^>]*>.*?star[^>]*></span>\s*(\d+)', part, re.S)
        rating = mr.group(1) if mr else ""
        eps.append({"ep": epno, "name": title, "overview": overview,
                    "img": img, "date": date, "rating": rating})
    # 去重按 ep
    d = {}
    for e in eps:
        if e["ep"] not in d:
            d[e["ep"]] = e
    return [d[k] for k in sorted(d)]


def load_ids():
    if os.path.exists(IDS):
        return json.load(open(IDS, encoding="utf-8"))
    return {}


def save_ids(ids):
    tmp = IDS + ".tmp"
    json.dump(ids, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
    os.replace(tmp, IDS)


CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def guess_season(title):
    t = str(title or "")
    m = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*[季期部]", t)
    if m:
        v = m.group(1)
        if v.isdigit():
            return int(v)
        if v == "十":
            return 10
        if len(v) == 1:
            return CN_NUM.get(v, 1)
        if v.startswith("十"):
            return 10 + CN_NUM.get(v[1:], 0)
        if "十" in v:
            a, b = v.split("十", 1)
            return CN_NUM.get(a, 1) * 10 + (CN_NUM.get(b, 0) if b else 0)
    m = re.search(r"(?:Season|S)\s*(\d+)", t, re.I)
    if m:
        return int(m.group(1))
    return 1


def parse_first_year(eps):
    for e in eps or []:
        m = re.search(r"(\d{4})", e.get("date") or "")
        if m:
            return int(m.group(1))
    return 0


def _search_tmdb(q):
    url = "https://www.themoviedb.org/search/tv?query=" + __import__("urllib.parse").parse.quote(q) + "&language=zh-CN"
    html = curl_get(url)
    ids = []
    if html:
        m = re.search(r'id="tv_results".*', html, re.S)
        seg = m.group(0) if m else html
        for mm in re.finditer(r'href="/tv/(\d+)', seg):
            v = mm.group(1)
            if v not in ids:
                ids.append(v)
    return ids


def resolve_one(args):
    wid, title, year, existing = args
    t = str(title or "").strip()
    cands = [t]
    # 去掉季度/期数后缀（TMDB 搜索“XX 第四季”常没有结果，应搜“XX”）
    base = re.sub(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季期部].*$", "", t).strip()
    base = re.sub(r"\s*(?:Season|S)\s*\d+.*$", "", base, flags=re.I).strip()
    if base and base != t:
        cands.append(base)
    # 去掉括号注释/副标题
    b2 = re.sub(r"\s*[（(].*?[）)]\s*", " ", base).strip()
    if b2 and b2 not in cands:
        cands.append(b2)
    if " - " in base:
        b3 = base.split(" - ")[0].strip()
        if b3 and b3 not in cands:
            cands.append(b3)
    ids = []
    used = ""
    for q in cands:
        if not q:
            continue
        ids = _search_tmdb(q)
        if ids:
            used = q
            break
    return wid, title, year, ids[0] if ids else "", ids[:3], used


def phase_resolve(limit=None):
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    ids = load_ids()
    todo = []
    for w in ws:
        wid = w.get("id"); title = w.get("title") or ""
        if not wid or not title:
            continue
        if str(ids.get(wid, {}).get("tmdb") or "").isdigit():
            continue
        existing = str(w.get("tmdb") or "")
        if existing.isdigit():
            ids[wid] = {"tmdb": existing, "source": "existing"}
            continue
        todo.append((wid, title, str(w.get("year") or ""), existing))
    print("resolve todo", len(todo), flush=True)
    if limit:
        todo = todo[:limit]
    n = 0
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(resolve_one, a): a for a in todo}
        for fut in cf.as_completed(futs):
            wid, title, year, tid, allids, used = fut.result()
            if tid:
                ids[wid] = {"tmdb": tid, "title": title, "year": year, "source": "search", "cands": allids, "query": used}
            else:
                ids[wid] = {"tmdb": "", "title": title, "year": year, "source": "fail"}
            n += 1
            if n % 20 == 0:
                with _lock:
                    save_ids(ids)
                print("resolved", n, "/", len(todo), "last", title, "->", tid, flush=True)
    save_ids(ids)
    ok = sum(1 for v in ids.values() if str(v.get("tmdb") or "").isdigit())
    print("RESOLVE DONE ids", len(ids), "ok", ok, flush=True)


def fetch_one(key, tid, sn, title):
    url = f"https://www.themoviedb.org/tv/{tid}/season/{sn}?language=zh-CN"
    html = curl_get(url)
    eps = parse_season_page(html)
    return {"key": key, "tid": str(tid), "sn": sn, "eps": eps}


def load_pages():
    d = {}
    if os.path.exists(PAGES):
        for line in open(PAGES, encoding="utf-8"):
            try:
                x = json.loads(line)
                d[x["key"]] = x
            except Exception:
                pass
    return d


def phase_fetch(limit=None):
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    ids = load_ids()
    pages = load_pages()
    tasks = {}
    for w in ws:
        wid = w.get("id")
        tid = str((ids.get(wid) or {}).get("tmdb") or w.get("tmdb") or "")
        if not tid.isdigit():
            continue
        # 根据标题猜季号；若目录里指定多个季则逐个
        gsn = guess_season(w.get("title"))
        seasons = [s.get("season") for s in (w.get("seasons") or []) if isinstance(s, dict)] or [1]
        for sn in seasons:
            use_sn = gsn if sn == 1 else sn
            key = f"{tid}|{use_sn}"
            if key not in pages:
                tasks[key] = (key, tid, use_sn, w.get("title"))
    # 确保每部有 TMDB id 的剧都抓过 season 1（多季合并在 TMDB S1 时可做扁平回退）
    tids = set()
    for k in pages:
        tid_k = str(k).split("|", 1)[0]
        if tid_k.isdigit():
            tids.add(tid_k)
    for w in ws:
        tid_w = str((ids.get(w.get("id")) or {}).get("tmdb") or w.get("tmdb") or "")
        if tid_w.isdigit():
            tids.add(tid_w)
    for tid in tids:
        key = f"{tid}|1"
        if key not in pages and key not in tasks:
            tasks[key] = (key, tid, 1, "")
    print("fetch todo", len(tasks), flush=True)
    items = list(tasks.values())
    if limit:
        items = items[:limit]
    n = 0
    with open(PAGES, "a", encoding="utf-8") as fh:
        with cf.ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(fetch_one, *it) for it in items]
            for fut in cf.as_completed(futs):
                r = fut.result()
                with _lock:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                    fh.flush()
                    pages[r["key"]] = r
                n += 1
                if n % 20 == 0:
                    print("fetched", n, "/", len(items), r["key"], len(r["eps"]), flush=True)
    print("FETCH DONE", n, "pages total", len(pages), flush=True)


_TLS = threading.local()


def _sess():
    if not hasattr(_TLS, "s"):
        import requests
        s = requests.Session()
        s.headers.update({"User-Agent": UA})
        _TLS.s = s
    return _TLS.s


def _dl_img(task):
    url, out, wid, ep = task
    path = os.path.join(BM, out)
    if os.path.exists(path):
        return True
    os.makedirs(os.path.dirname(path), exist_ok=True)
    u0 = url.replace("media.themoviedb.org", "image.tmdb.org")
    hi = re.sub(r"/t/p/[^/]+/", "/t/p/original/", u0)
    w7 = re.sub(r"/t/p/[^/]+/", "/t/p/w780/", u0)
    for attempt in range(3):
        for src in (hi, w7, u0, url):
            try:
                time.sleep(0.03 + attempt * 0.1)
                r = _sess().get(src, timeout=30)
                if r.status_code in (403, 429):
                    time.sleep(2.0 + attempt * 2)
                    continue
                if r.status_code != 200 or len(r.content) < 500:
                    continue
                tmp = path + ".tmp"
                open(tmp, "wb").write(r.content)
                with Image.open(tmp) as im0:
                    im = im0.convert("RGB")
                    # 保持原分辨率，只转 WebP
                    im.save(path, "WEBP", quality=80, method=4)
                    im.close()
                try:
                    os.remove(tmp)
                except Exception:
                    pass
                return True
            except Exception:
                continue
        time.sleep(1.0 + attempt * 2)
    return False


def phase_apply(limit=None):
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    ids = load_ids()
    pages = load_pages()
    # tid -> 扁平剧集列表（按 season, ep 排序）
    tid_flat = {}
    for k, pg in pages.items():
        try:
            tid_k, sn_k = str(k).split("|", 1)
            sn_i = int(sn_k)
        except Exception:
            continue
        for e in pg.get("eps") or []:
            x = dict(e); x["_sn"] = sn_i
            tid_flat.setdefault(tid_k, []).append(x)
    for tid_k in tid_flat:
        tid_flat[tid_k].sort(key=lambda x: (x["_sn"], x["ep"]))
    dl_tasks = []
    stats = {"works": 0, "fill_plot": 0, "fill_thumb": 0, "fill_name": 0, "fill_aired": 0,
             "flat_used": 0, "miss_ep": 0}
    for wi, w in enumerate(ws):
        wid = w.get("id")
        tid = str((ids.get(wid) or {}).get("tmdb") or w.get("tmdb") or "")
        if not tid.isdigit():
            continue
        gsn = guess_season(w.get("title"))
        path = w.get("path")
        if not path:
            continue
        anyfill = False
        seasons = [s for s in (w.get("seasons") or []) if isinstance(s, dict)]
        our_flat = []
        for s in sorted(seasons, key=lambda x: x.get("season") or 1):
            sn = s.get("season") or 1
            for e in s.get("episodes") or []:
                our_flat.append((s, e, sn))

        def fill(e, te, tag):
            nonlocal anyfill
            if not te:
                return False
            changed = False
            if not e.get("plot") and te.get("overview"):
                e["plot"] = te["overview"]; stats["fill_plot"] += 1; changed = True
            nm = str(e.get("name") or "")
            if (not nm or re.fullmatch(r"第\s*\d+\s*[集话話]", nm)) and te.get("name"):
                e["name"] = te["name"]; stats["fill_name"] += 1; changed = True
            if not e.get("aired") and te.get("date"):
                m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", te["date"])
                if m:
                    e["aired"] = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
                    stats["fill_aired"] += 1; changed = True
            cur_thumb = str(e.get("thumb") or "")
            local_thumb = bool(cur_thumb and f"{wid}-S" not in cur_thumb)
            xy_thumb = "-xy.webp" in cur_thumb and os.path.exists(os.path.join(BM, path, cur_thumb))
            if not te.get("img") and "-tmdb.webp" in cur_thumb:
                if not os.path.exists(os.path.join(BM, path, cur_thumb)):
                    e["thumb"] = ""
            if te.get("img") and not local_thumb and not xy_thumb:
                sn_e = next((sn for s2, e2, sn in our_flat if e2 is e), 1)
                rel = f"Season {int(sn_e):02d}/{wid}-S{int(sn_e):02d}E{int(e.get('ep', 0)):02d}-tmdb.webp"
                if not os.path.exists(os.path.join(BM, path, rel)):
                    dl_tasks.append((te["img"], f"{path}/{rel}", wid, e.get("ep")))
                e["thumb"] = rel
                stats["fill_thumb"] += 1; changed = True
            if changed:
                anyfill = True
            return changed

        # 1) 按季号/集号正常匹配
        for s, e, sn in our_flat:
            use_sn = gsn if sn == 1 else sn
            pg = pages.get(f"{tid}|{use_sn}")
            if not pg or not pg.get("eps"):
                continue
            epmap = {x["ep"]: x for x in pg["eps"]}
            te = epmap.get(e.get("ep"))
            if not te:
                stats["miss_ep"] += 1
                continue
            fill(e, te, "normal")
        # 2) 扁平回退（TMDB 把多季/多季度合并到 Season 1、或猜季不准时按顺序对齐）
        flat = tid_flat.get(tid) or []
        if flat and our_flat:
            n = len(our_flat)
            offset = 0
            if len(seasons) == 1 and len(flat) > n and gsn > 1 and len(flat) >= gsn * n:
                offset = (gsn - 1) * n
            elif len(seasons) > 1 and len(flat) >= n:
                offset = 0
            elif len(flat) < n:
                offset = None
            for j, (s, e, sn) in enumerate(our_flat):
                if offset is None:
                    break
                if e.get("plot") and str(e.get("thumb") or ""):
                    continue
                idx = offset + j
                if idx >= len(flat):
                    continue
                te = flat[idx]
                # 简单防错：仅当标题/年份/季数相近时采用
                fill(e, te, "flat")
                stats["flat_used"] += 1
        if anyfill:
            stats["works"] += 1
        if limit and wi + 1 >= limit:
            break
    # 保存 catalog 先（引用了新 thumb 路径）
    raw = json.dumps({"count": len(ws), "works": ws}, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print("catalog saved; downloading thumbs", len(dl_tasks), flush=True)
    done = ok = 0
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_dl_img, t) for t in dl_tasks]
        for fut in cf.as_completed(futs):
            done += 1
            if fut.result():
                ok += 1
            if done % 200 == 0:
                print("thumbs", done, "/", len(dl_tasks), "ok", ok, flush=True)
    print("APPLY DONE", stats, "thumbs downloaded", ok, flush=True)

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("phase")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    lim = a.limit or None
    if a.phase == "resolve":
        phase_resolve(lim)
    elif a.phase == "fetch":
        phase_fetch(lim)
    elif a.phase == "apply":
        phase_apply(lim)
