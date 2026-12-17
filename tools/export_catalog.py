#!/usr/bin/env python3
"""把本地媒体库扫描缓存导出为应用内置目录 app/data/catalog.json.gz

清洗规则：
1. 丢掉没有剧集的空壳（episodes == 0）
2. 去重：同名同年只保留集数最多的
3. 「被追番挪走」的作品（_点播库去重_已并入动漫_* 里记录的原始目录）恢复回原目录
   （新番点播/<季节>/<作品>），避免目录数据里缺条目
"""
import gzip
import json
import os
import re
import sys

SRC = "/lzcapp/document/小龙猫放文件/媒体库/.chaseanime_library_cache.json"
MOVED_DIR = "/lzcapp/document/小龙猫放文件/_点播库去重_已并入动漫_20261216"
OUT = "/home/abc/.hermes/workspace/chaseanime/app/data/catalog.json.gz"


def parse_folder(folder: str):
    """从 '作品名 (2024)' 拆出 (title, year)"""
    m = re.search(r"^(.*?)\s*\((\d{4})\)\s*$", folder)
    if m:
        return m.group(1).strip(), m.group(2)
    return folder.strip(), ""


def collect_moved():
    """返回 {(title, year): (library, path)}——被去重挪走的作品的原始位置"""
    out = {}
    if not os.path.isdir(MOVED_DIR):
        return out
    for season in os.listdir(MOVED_DIR):
        sp = os.path.join(MOVED_DIR, season)
        if not os.path.isdir(sp):
            continue
        for folder in os.listdir(sp):
            t, y = parse_folder(folder)
            out[(t, y)] = ("新番点播", f"新番点播/{season}/{folder}")
    return out


def main():
    d = json.load(open(SRC, encoding="utf-8"))
    works = d.get("works") or []
    moved = collect_moved()
    print("moved 原始位置", len(moved))

    # 1) 空壳丢掉
    cleaned = [w for w in works if (w.get("episodes") or 0) > 0]
    print("去掉空壳", len(works) - len(cleaned))

    # 2) 挪走的恢复原目录
    restored = 0
    for w in cleaned:
        key = ((w.get("title") or "").strip(), (w.get("year") or "").strip())
        if key in moved:
            lib, path = moved[key]
            if w.get("library") != lib or w.get("path") != path:
                w["library"] = lib
                w["path"] = path
                restored += 1
    print("恢复原始目录", restored)

    # 2.5) 挪走但没匹配上的（季度合并进总条目），从原目录单独扫一份补进目录
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
    try:
        import library as _lib
    except Exception:
        _lib = None
    if _lib:
        have_keys = {((w.get("title") or "").strip(), (w.get("year") or "").strip()) for w in cleaned}
        added = 0
        for (title, year), (lib_name, path) in moved.items():
            if (title, year) in have_keys:
                continue
            folder = os.path.join(MOVED_DIR, path.split("/", 1)[1])
            if not os.path.isdir(folder):
                continue
            try:
                w = _lib._scan_work(folder, path)
            except Exception:
                w = None
            if w and (w.get("episodes") or 0) > 0:
                w["library"] = lib_name
                cleaned.append(w)
                added += 1
        print("补扫未匹配的挪走作品", added)

    # 3) 同名同年去重（保留集数多的）
    best = {}
    for w in cleaned:
        key = ((w.get("title") or "").strip(), (w.get("year") or "").strip())
        cur = best.get(key)
        if cur is None or (w.get("episodes") or 0) > (cur.get("episodes") or 0):
            best[key] = w
    cat = list(best.values())
    print("去重后", len(cat))

    out = []
    for w in cat:
        seasons = []
        for s in w.get("seasons") or []:
            eps = [[e.get("ep"), e.get("name") or ""] for e in (s.get("episodes") or [])]
            if eps:
                seasons.append({"season": s.get("season"), "eps": eps})
        out.append({
            "id": w.get("id"),
            "title": w.get("title") or "",
            "year": w.get("year") or "",
            "rating": w.get("rating") or "",
            "plot": (w.get("plot") or "")[:400],
            "tmdb": w.get("tmdb") or "",
            "imdb": w.get("imdb") or "",
            "episodes": w.get("episodes") or 0,
            "library": w.get("library") or "",
            "groups": (w.get("groups") or [])[:6],
            "quality": (w.get("quality") or [])[:3],
            "genres": (w.get("genres") or [])[:4],
            "seasons": seasons,
        })
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    raw = json.dumps({"count": len(out), "works": out},
                     ensure_ascii=False, separators=(",", ":")).encode()
    with gzip.open(OUT, "wb", compresslevel=9) as fh:
        fh.write(raw)
    print("catalog works", len(out), "raw", len(raw), "gz", os.path.getsize(OUT))


if __name__ == "__main__":
    main()
