#!/usr/bin/env python3
"""并发升级内置海报：优先小雅 Emby 原始 Primary，否则本地源海报原图，统一转 WebP 原分辨率。"""
import concurrent.futures as cf
import gzip
import io
import json
import os
import re
import threading
import urllib.request

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
ROOT = "/lzcapp/document/小龙猫放文件/媒体库"
KEY = open("/lzcapp/document/小龙猫放文件/xiaoya_emby_key.txt").read().strip()
API = "http://192.168.3.2:6908"
_lock = threading.Lock()


def norm(s):
    return re.sub(r"[\s\W_]+", "", str(s or "")).lower()


def get(path, timeout=30):
    rq = urllib.request.Request(API + path, headers={"X-Emby-Token": KEY})
    return urllib.request.urlopen(rq, timeout=timeout).read()


def find_src(cat_path):
    parts = cat_path.split("/", 2)
    cands = [cat_path]
    if len(parts) == 3 and parts[0] == "动漫":
        cands.append(f"新番点播/{parts[1]}/{parts[2]}")
    for c in cands:
        d = os.path.join(ROOT, c)
        if os.path.isdir(d):
            return d
    return None


def main():
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    xy = {}
    start = 0
    while True:
        d = json.loads(get(f"/Items?Recursive=true&IncludeItemTypes=Series&Limit=1000&StartIndex={start}&Fields=ProductionYear,Path"))
        items = d.get("Items") or []
        for it in items:
            path = str(it.get("Path") or "")
            if path.startswith("/media/cat") or not (it.get("ImageTags") or {}).get("Primary"):
                continue
            k = norm(it.get("Name"))
            if k:
                xy.setdefault(k, []).append({"id": it.get("Id"), "year": str(it.get("ProductionYear") or "")})
        start += len(items)
        if not items or start >= int(d.get("TotalRecordCount") or 0):
            break
    print("xiaoya series indexed", sum(len(v) for v in xy.values()), flush=True)
    stats = {"xy": 0, "local": 0, "skip": 0, "fail": 0}

    def work(w):
        path = w.get("path")
        if not path:
            return
        outdir = os.path.join(BM, path)
        out = os.path.join(outdir, "poster.webp")
        if os.path.exists(out) and os.path.getsize(out) > 5000:
            with _lock:
                stats["skip"] += 1
            return
        title = w.get("title") or ""
        year = str(w.get("year") or "")
        cands = xy.get(norm(title)) or []
        cand = next((c for c in cands if c.get("year") == year), cands[0] if cands else None)
        if cand:
            try:
                data = get(f"/Items/{cand['id']}/Images/Primary")
                im = Image.open(io.BytesIO(data)).convert("RGB")
                os.makedirs(outdir, exist_ok=True)
                im.save(out, "WEBP", quality=78, method=4)
                im.close()
                with _lock:
                    stats["xy"] += 1
                return
            except Exception:
                pass
        src = find_src(path)
        sp = ""
        if src:
            for fn in ("poster.jpg", "poster.png", "poster.webp"):
                p = os.path.join(src, fn)
                if os.path.isfile(p):
                    sp = p; break
        if sp:
            try:
                im = Image.open(sp).convert("RGB")
                os.makedirs(outdir, exist_ok=True)
                im.save(out, "WEBP", quality=80, method=4)
                im.close()
                with _lock:
                    stats["local"] += 1
                return
            except Exception:
                pass
        with _lock:
            stats["fail"] += 1

    n = 0
    with cf.ThreadPoolExecutor(max_workers=16) as ex:
        for _ in ex.map(work, ws):
            n += 1
            if n % 100 == 0:
                print("posters", n, "/", len(ws), stats, flush=True)
    print("POSTERS2 DONE", stats, flush=True)


if __name__ == "__main__":
    main()
