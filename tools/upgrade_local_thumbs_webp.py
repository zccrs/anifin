#!/usr/bin/env python3
"""把内置元数据里的本地分集剧照从 160px JPG 重新从本地源生成 480px WebP（仅本地已有剧照的集）。"""
import concurrent.futures as cf
import gc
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
            if im.width > 480:
                im = im.resize((480, max(1, int(im.height * 480 / im.width))), Image.LANCZOS)
            im.save(dst, "WEBP", quality=82, method=4)
            im.close()
        return True
    except Exception:
        return False


def main():
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    tasks = []
    mapping = []  # (work, ep, newrel)
    for w in ws:
        path = w.get("path")
        if not path:
            continue
        src = find_src(path)
        if not src:
            continue
        for s in w.get("seasons") or []:
            if not isinstance(s, dict):
                continue
            for e in s.get("episodes") or []:
                th = str(e.get("thumb") or "")
                if not th or e.get("_") == 1:
                    continue
                if f"{w['id']}-S" in th:
                    continue                       # TMDB 补的，由 tmdb apply 生成 webp
                if th.endswith(".webp"):
                    continue
                sp = os.path.join(src, th)
                if not os.path.isfile(sp):
                    # 后缀可能不同，尝试替换
                    stem = os.path.splitext(th)[0]
                    sp = ""
                    for suf in ("-thumb.jpg", "-thumb.jpeg", "-thumb.png"):
                        cand = os.path.join(src, stem[:-6] + suf if stem.endswith("-thumb") else stem + suf)
                        if os.path.isfile(cand):
                            sp = cand; break
                    if not sp:
                        continue
                newrel = os.path.splitext(th)[0] + ".webp"
                dst = os.path.join(BM, path, newrel)
                tasks.append((sp, dst))
                mapping.append((e, newrel))
    print("local thumbs to convert", len(tasks), flush=True)
    ok = done = 0
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(convert, t) for t in tasks]
        for fut in cf.as_completed(futs):
            done += 1
            if fut.result():
                ok += 1
            if done % 500 == 0:
                print("converted", done, "/", len(tasks), "ok", ok, flush=True)
    # 只有成功的才更新路径（按 task 顺序与 mapping 一一对应；为安全再确认文件存在）
    for (e, newrel), (sp, dst) in zip(mapping, tasks):
        if os.path.isfile(dst):
            e["thumb"] = newrel
    raw = json.dumps({"count": len(ws), "works": ws}, ensure_ascii=False, separators=(",", ":")).encode()
    tmp = CAT + ".tmp"
    tmp = CAT + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(raw)
    os.replace(tmp, CAT)
    print("UPGRADE DONE converted", ok, "/", len(tasks), flush=True)


if __name__ == "__main__":
    main()
