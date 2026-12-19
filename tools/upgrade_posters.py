#!/usr/bin/env python3
"""升级内置海报：优先小雅 Emby（1000×1500 原图），否则本地源海报原图，统一转 WebP 原分辨率。"""
import gzip
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
ROOT = "/lzcapp/document/小龙猫放文件/媒体库"
KEY = open("/lzcapp/document/小龙猫放文件/xiaoya_emby_key.txt").read().strip()
API = "http://192.168.3.2:6908"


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
    # 全部小雅 Series 建索引
    xy = {}
    start = 0
    while True:
        d = json.loads(get(f"/Items?Recursive=true&IncludeItemTypes=Series&Limit=1000&StartIndex={start}&Fields=ProductionYear,Path"))
        items = d.get("Items") or []
        for it in items:
            path = str(it.get("Path") or "")
            if path.startswith("/media/cat"):
                continue
            if not (it.get("ImageTags") or {}).get("Primary"):
                continue
            k = norm(it.get("Name"))
            if not k:
                continue
            xy.setdefault(k, []).append({"id": it.get("Id"), "name": it.get("Name"),
                                         "year": str(it.get("ProductionYear") or ""), "path": path})
        start += len(items)
        if not items or start >= int(d.get("TotalRecordCount") or 0):
            break
    print("xiaoya series indexed", sum(len(v) for v in xy.values()), flush=True)
    stats = {"xy": 0, "local": 0, "fail": 0, "poster_webp": 0}
    for w in ws:
        path = w.get("path")
        if not path:
            continue
        outdir = os.path.join(BM, path)
        out = os.path.join(outdir, "poster.webp")
        if os.path.exists(out) and os.path.getsize(out) > 5000:
            stats["poster_webp"] += 1
            continue
        title = w.get("title") or ""
        year = str(w.get("year") or "")
        cands = xy.get(norm(title)) or []
        # 优先年份相同，其次任意
        cand = next((c for c in cands if c.get("year") == year), cands[0] if cands else None)
        ok = False
        if cand:
            try:
                data = get(f"/Items/{cand['id']}/Images/Primary")
                im = Image.open(io.BytesIO(data)).convert("RGB")
                os.makedirs(outdir, exist_ok=True)
                im.save(out, "WEBP", quality=80, method=4)
                im.close()
                stats["xy"] += 1
                stats["poster_webp"] += 1
                ok = True
            except Exception:
                pass
        if not ok:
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
                    stats["local"] += 1
                    stats["poster_webp"] += 1
                    ok = True
                except Exception:
                    pass
        if not ok:
            stats["fail"] += 1
    print("POSTER UPGRADE DONE", stats, flush=True)


if __name__ == "__main__":
    main()
