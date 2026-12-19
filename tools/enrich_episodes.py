#!/usr/bin/env python3
"""把本地媒体库的分集简介/剧照富化进内置元数据（catalog + builtin_meta 分集缩略图/分集 nfo）。
缩略图缩到宽 208 JPEG q62，控制镜像体积。
"""
import gc
import gzip
import json
import os
import re
import shutil
import sys
import time

from PIL import Image

ROOT = "/lzcapp/document/小龙猫放文件/媒体库"
BASE = "/home/abc/.hermes/workspace/chaseanime"
CAT = f"{BASE}/builtin_meta/catalog.json.gz"
OUT = f"{BASE}/builtin_meta"
sys.path.insert(0, f"{BASE}/app")
import library as _lib  # noqa: E402


def find_src(cat_path):
    cands = [cat_path]
    parts = cat_path.split("/", 2)
    if len(parts) == 3 and parts[0] == "动漫":
        cands.append(f"新番点播/{parts[1]}/{parts[2]}")
    for c in cands:
        d = os.path.join(ROOT, c)
        if os.path.isdir(d):
            return d
    return None


def main():
    works = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    done = epn = thumbn = plotn = 0
    t0 = time.time()
    for w in works:
        cp = w.get("path") or ""
        if not cp:
            continue
        src = find_src(cp)
        if not src:
            continue
        dst_root = os.path.join(OUT, cp)
        os.makedirs(dst_root, exist_ok=True)
        seasons = []
        total = 0
        try:
            entries = sorted(os.listdir(src))
        except Exception:
            continue
        for e in entries:
            sp = os.path.join(src, e)
            if not (os.path.isdir(sp) and e.lower().startswith("season")):
                continue
            try:
                num = int(re.sub(r"\D", "", e) or 0) or 1
            except ValueError:
                num = 1
            try:
                files = sorted(os.listdir(sp))
            except Exception:
                files = []
            eps = []
            for f in files:
                if not f.lower().endswith(".strm"):
                    continue
                base = f[:-5]
                em = re.search(r"S(\d+)E(\d+)", f, re.I)
                ep = int(em.group(2)) if em else len(eps) + 1
                en = {}
                np = os.path.join(sp, base + ".nfo")
                if os.path.exists(np):
                    try:
                        en = _lib._parse_nfo(np) or {}
                    except Exception:
                        en = {}
                # 分集缩略图
                thumb_rel = ""
                for suf in ("-thumb.jpg", "-thumb.jpeg", "-thumb.png", "-thumb.webp"):
                    tp = os.path.join(sp, base + suf)
                    if os.path.isfile(tp):
                        ddir = os.path.join(dst_root, e)
                        os.makedirs(ddir, exist_ok=True)
                        outp = os.path.join(ddir, base + "-thumb.jpg")
                        if not os.path.exists(outp):
                            try:
                                with Image.open(tp) as im0:
                                    im = im0.convert("RGB")
                                    if im.width > 208:
                                        im = im.resize((208, max(1, int(im.height * 208 / im.width))), Image.LANCZOS)
                                    im.save(outp, "JPEG", quality=62, optimize=True)
                                    im.close()
                                thumbn += 1
                            except Exception:
                                outp = ""
                        if outp and os.path.exists(outp):
                            thumb_rel = f"{e}/{base}-thumb.jpg"
                        break
                # 分集 nfo 一并放进内置树（数据完整，便于调试/扫描）
                if os.path.exists(np):
                    ddir = os.path.join(dst_root, e)
                    os.makedirs(ddir, exist_ok=True)
                    op = os.path.join(ddir, base + ".nfo")
                    if not os.path.exists(op):
                        try:
                            shutil.copy2(np, op)
                        except Exception:
                            pass
                plot = en.get("plot") or ""
                if plot:
                    plotn += 1
                eps.append({"ep": ep, "name": en.get("title") or base,
                            "plot": plot, "aired": en.get("aired") or "",
                            "rating": en.get("rating") or "", "thumb": thumb_rel})
            if eps:
                eps.sort(key=lambda x: x["ep"])
                seasons.append({"season": num, "episodes": eps})
                total += len(eps)
        if seasons:
            w["seasons"] = seasons
            w["episodes"] = total
        done += 1
        epn += total
        if done % 100 == 0:
            gc.collect()
            print(f"[{time.strftime('%H:%M:%S')}] works {done} eps {epn} thumbs {thumbn} plots {plotn} ({time.time()-t0:.0f}s)", flush=True)
            tmp = CAT + ".tmp"
            raw = json.dumps({"count": len(works), "works": works}, ensure_ascii=False, separators=(",", ":")).encode()
            with gzip.open(tmp, "wb", compresslevel=9) as f:
                f.write(raw)
            os.replace(tmp, CAT)
    raw = json.dumps({"count": len(works), "works": works}, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print(f"DONE works {done} eps {epn} thumbs {thumbn} plots {plotn} catalog {os.path.getsize(CAT)}", flush=True)


if __name__ == "__main__":
    main()
