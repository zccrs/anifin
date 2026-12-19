#!/usr/bin/env python3
"""富化内置元数据：给 catalog 补 path(季度)/3 分类路径 + 生成内置缩略海报。
路径统一成 动漫/电影/电视剧 三类（原新番点播并入 动漫）。
"""
import gc
import gzip
import json
import os
import re

from PIL import Image

ROOT = "/lzcapp/document/小龙猫放文件/媒体库"
BASE = "/home/abc/.hermes/workspace/chaseanime"
CAT = f"{BASE}/app/data/catalog.json.gz"
OUT_DIR = f"{BASE}/app/data/builtin_posters"


def parse_folder(folder):
    m = re.search(r"^(.*?)\s*\((\d{4})\)", folder)
    if m:
        return m.group(1).strip(), m.group(2)
    return folder.strip(), ""


def find_poster(d):
    for x in ("poster.jpg", "poster.png", "poster.webp", "folder.jpg", "folder.png"):
        p = os.path.join(d, x)
        if os.path.isfile(p):
            return p
    return ""


def norm_lib(lib):
    return "动漫" if lib == "新番点播" else lib


def main():
    idx = {}
    for lib in ("动漫", "新番点播", "电影", "电视剧"):
        lp = os.path.join(ROOT, lib)
        if not os.path.isdir(lp):
            continue
        for grp in sorted(os.listdir(lp)):
            gp = os.path.join(lp, grp)
            if not os.path.isdir(gp):
                continue
            for name in sorted(os.listdir(gp)):
                wp = os.path.join(gp, name)
                if not os.path.isdir(wp):
                    continue
                t, y = parse_folder(name)
                rel = f"{lib}/{grp}/{name}"
                # 优先保留 动漫 条目
                if (t, y) not in idx or idx[(t, y)][1].startswith("新番点播") and (lib != "新番点播"):
                    idx[(t, y)] = (wp, rel)

    os.makedirs(OUT_DIR, exist_ok=True)
    data = json.loads(gzip.open(CAT, "rb").read())
    works = data.get("works") or []
    matched = newp = 0
    for w in works:
        hit = idx.get(((w.get("title") or "").strip(), (w.get("year") or "").strip()))
        if not hit:
            continue
        wp, rel = hit
        lib, rest = rel.split("/", 1)
        nlib = norm_lib(lib)
        nrel = f"{nlib}/{rest}"
        w["path"] = nrel
        w["library"] = nlib
        matched += 1
        outf = os.path.join(OUT_DIR, str(w["id"]) + ".jpg")
        if not os.path.exists(outf):
            pp = find_poster(wp)
            if pp:
                try:
                    with Image.open(pp) as im0:
                        im = im0.convert("RGB")
                        if im.width > 240:
                            im = im.resize((240, max(1, int(im.height * 240 / im.width))), Image.LANCZOS)
                        im.save(outf, "JPEG", quality=78, optimize=True)
                        im.close()
                    newp += 1
                except Exception:
                    pass
        if matched % 200 == 0:
            gc.collect()
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print("matched", matched, "new posters", newp, "total posters",
          len(os.listdir(OUT_DIR)), "catalog gz", os.path.getsize(CAT))


if __name__ == "__main__":
    main()
