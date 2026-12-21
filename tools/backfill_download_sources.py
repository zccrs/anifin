#!/usr/bin/env python3
"""为内置元数据中缺少 .sources.json 的集补齐单集来源（校验 season/episode 与文件名一致）。"""
import argparse
import concurrent.futures
import gzip
import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "app"))
import collect_download_sources as C  # noqa: E402

META = ROOT / "builtin_meta"


def missing_slots(work, meta_root=None):
    root = Path(meta_root or META)
    wd = root / str(work.get("path") or "")
    out = []
    if not wd.is_dir():
        return out
    for s in work.get("seasons") or []:
        sn = int(s.get("season") or 1)
        d = wd / f"Season {sn:02d}"
        if not d.is_dir():
            continue
        for e in s.get("episodes") or []:
            ep = int(e.get("ep") or 0)
            if ep <= 0:
                continue
            pat = f"S{sn:02d}E{ep:02d}"
            stem = None
            for fn in os.listdir(d):
                if fn.endswith((".nfo", ".strm")) and pat in fn:
                    stem = os.path.splitext(fn)[0]
                    break
            if not stem:
                continue
            if not (d / f"{stem}.sources.json").exists():
                out.append((sn, ep, stem, d))
    return out


def write_sidecar(work, slot, sources, meta_root=None):
    sn, ep, stem, d = slot
    srcs = [dict(x, episode=ep) for x in (sources or []) if isinstance(x, dict)]
    if not srcs:
        return False
    out = {"schema": 1, "work_id": work.get("id") or "", "title": work.get("title") or "",
           "year": work.get("year") or "", "tmdb": work.get("tmdb") or "",
           "path": work.get("path") or "", "season": sn, "episode": ep,
           "default_index": 0, "sources": srcs}
    (Path(d) / f"{stem}.sources.json").write_text(
        json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return True


def define_work(work, meta_root=None):
    slots = missing_slots(work, meta_root)
    if not slots:
        return {"title": work.get("title"), "slots": 0, "written": 0, "missing": 0}
    _, rec = C.collect_work(work)
    written = 0
    for slot in slots:
        sn, ep = slot[0], slot[1]
        eo = ((rec.get("seasons") or {}).get(str(sn)) or {}).get("episodes", {}).get(str(ep))
        srcs = (eo or {}).get("sources") or []
        if write_sidecar(work, slot, srcs, meta_root):
            written += 1
    return {"title": work.get("title"), "slots": len(slots), "written": written,
            "missing": len(slots) - written}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--meta", default=str(META))
    a = ap.parse_args()
    meta = Path(a.meta)
    cat = json.load(gzip.open(meta / "catalog.json.gz", "rt", encoding="utf-8"))
    todo = []
    total_missing = 0
    for w in cat["works"]:
        n = len(missing_slots(w, meta))
        if n:
            todo.append((n, w)); total_missing += n
    todo.sort(key=lambda x: -x[0])
    if a.limit:
        todo = todo[:a.limit]
    print(f"works={len(todo)} missing_episodes={total_missing}", flush=True)
    lock = threading.Lock(); done = 0; written = 0
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = {ex.submit(define_work, w, meta): (n, w) for n, w in todo}
        for fut in concurrent.futures.as_completed(futs):
            n, w = futs[fut]
            try:
                r = fut.result()
            except Exception as e:
                r = {"title": w.get("title"), "slots": n, "written": 0, "error": str(e)[:80]}
            with lock:
                done += 1; written += int(r.get("written") or 0)
                if done % 10 == 0 or n >= 20:
                    print(f"[{done}/{len(todo)}] wrote={written} {r.get('title','')[:40]} slots={n} ok={r.get('written',0)} missing={r.get('missing',0)} err={r.get('error','')}", flush=True)
    print(f"DONE works={done} written={written} sec={round(time.time()-t0)}", flush=True)


if __name__ == "__main__":
    main()
