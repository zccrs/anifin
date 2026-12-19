#!/usr/bin/env python3
"""把内置元数据里 11675 张本地分集剧照，从本地源原图按原分辨率转 WebP(quality 80)。"""
import concurrent.futures as cf
import gzip
import json
import os
import time

from PIL import Image

BASE = "/home/abc/.hermes/workspace/chaseanime"
BM = f"{BASE}/builtin_meta"
CAT = f"{BM}/catalog.json.gz"
ROOT = "/lzcapp/document/小龙猫放文件/媒体库"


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


def convert(task):
    src, dst = task
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with Image.open(src) as im0:
            im = im0.convert("RGB")
            im.save(dst, "WEBP", quality=80, method=4)     # 不缩放，保持原分辨率
            im.close()
        return True
    except Exception:
        return False


def main():
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    tasks = []
    nolocal = 0
    for w in ws:
        wid = w["id"]; path = w.get("path")
        if not path:
            continue
        src = find_src(path)
        if not src:
            continue
        for s in w.get("seasons") or []:
            for e in s.get("episodes") or []:
                th = str(e.get("thumb") or "")
                if not th or f"{wid}-S" in th:
                    continue
                base = os.path.splitext(th)[0]
                sp = None
                for suf in (".jpg", ".jpeg", ".png", ".webp"):
                    p = os.path.join(src, base + suf)
                    if os.path.isfile(p):
                        sp = p; break
                if not sp:
                    nolocal += 1
                    continue
                dst = os.path.join(BM, path, base + ".webp")
                tasks.append((sp, dst))
                e["thumb"] = base + ".webp"
    print("local orig webp tasks", len(tasks), "missing src", nolocal, flush=True)
    ok = done = 0
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(convert, t) for t in tasks]
        for fut in cf.as_completed(futs):
            done += 1
            if fut.result():
                ok += 1
            if done % 1000 == 0:
                print("local webp", done, "/", len(tasks), "ok", ok, flush=True)
    raw = json.dumps({"count": len(ws), "works": ws}, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print("LOCAL ORIG WEBP DONE", ok, "/", len(tasks), flush=True)


if __name__ == "__main__":
    main()
