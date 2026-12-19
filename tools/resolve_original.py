#!/usr/bin/env python3
"""对仍未匹配 TMDB 的作品，用本地 NFO 的 originaltitle 再搜一次 TMDB。"""
import concurrent.futures as cf
import gzip
import json
import os
import re
import sys
import time

sys.path.insert(0, "/home/abc/.hermes/workspace/chaseanime/tools")
import tmdb_fill as T

BASE = "/home/abc/.hermes/workspace/chaseanime"
CAT = f"{BASE}/builtin_meta/catalog.json.gz"
IDS = f"{BASE}/builtin_meta/tmdb_ids.json"
ROOT = "/lzcapp/document/小龙猫放文件/媒体库"


def orig_title(w):
    p = w.get("path") or ""
    parts = p.split("/", 2)
    cands = [p]
    if len(parts) == 3 and parts[0] == "动漫":
        cands.append(f"新番点播/{parts[1]}/{parts[2]}")
    for c in cands:
        d = os.path.join(ROOT, c)
        fp = os.path.join(d, "tvshow.nfo")
        if os.path.exists(fp):
            try:
                s = open(fp, encoding="utf-8", errors="replace").read(200000)
                m = re.search(r"<originaltitle>(.*?)</originaltitle>", s)
                if m:
                    v = m.group(1).strip()
                    if v:
                        return v
            except Exception:
                pass
    return ""


def work(args):
    wid, title, orig, year = args
    cands = []
    if orig and orig.strip() and orig.strip() != title.strip():
        cands.append(orig.strip())
    if title:
        cands.append(title)
    for q in cands:
        try:
            ids = T._search_tmdb(q)
        except Exception:
            ids = []
        if ids:
            return wid, title, q, ids[0], ids[:3]
        time.sleep(0.2)
    return wid, title, "", "", []


def main():
    ws = json.loads(gzip.open(CAT, "rb").read()).get("works") or []
    ids = json.load(open(IDS, encoding="utf-8"))
    todo = []
    for w in ws:
        wid = w["id"]
        cur = str((ids.get(wid) or {}).get("tmdb") or w.get("tmdb") or "")
        if cur.isdigit():
            continue
        todo.append((wid, w.get("title") or "", orig_title(w), w.get("year") or ""))
    print("resolve_orig todo", len(todo), flush=True)
    n = 0; ok = 0
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for wid, title, q, tid, cands in ex.map(work, todo):
            n += 1
            if tid:
                ids[wid] = {"tmdb": tid, "title": title, "source": "search_orig", "query": q, "cands": cands}
                ok += 1
            else:
                ids.setdefault(wid, {"tmdb": "", "title": title, "source": "fail"})
            if n % 20 == 0:
                json.dump(ids, open(IDS + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
                os.replace(IDS + ".tmp", IDS)
                print("resolved_orig", n, "/", len(todo), "ok", ok, flush=True)
    json.dump(ids, open(IDS + ".tmp", "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(IDS + ".tmp", IDS)
    print("RESOLVE ORIG DONE", ok, "/", len(todo), flush=True)


if __name__ == "__main__":
    main()
