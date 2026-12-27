#!/usr/bin/env python3
"""为内置元数据中缺少 .sources.json 的集补齐单集来源（校验 season/episode 与文件名一致）。"""
import argparse
import concurrent.futures
import gzip
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "app"))
import collect_download_sources as C  # noqa: E402

META = ROOT / "builtin_meta"


def missing_slots(work, meta_root=None, repair_keys=None, only_empty=False):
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
            sidecar = d / f"{stem}.sources.json"
            if only_empty:
                if not sidecar.is_file():
                    continue
                try:
                    obj = json.loads(sidecar.read_text(encoding="utf-8"))
                    srcs = obj.get("sources") if isinstance(obj, dict) else None
                except (OSError, UnicodeError, ValueError):
                    continue
                if not isinstance(srcs, list) or srcs:
                    continue
                out.append((sn, ep, stem, d))
                continue
            needs_sources = not sidecar.exists() or (sn, ep) in (repair_keys or set())
            if not needs_sources:
                try:
                    obj = json.loads(sidecar.read_text(encoding="utf-8"))
                    srcs = obj.get("sources") if isinstance(obj, dict) else None
                    needs_sources = not isinstance(srcs, list) or not srcs
                except (OSError, UnicodeError, ValueError):
                    needs_sources = True
            if needs_sources:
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
    dest = Path(d) / f"{stem}.sources.json"
    text = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        mode = (dest.stat().st_mode & 0o777) if dest.exists() else 0o644
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return True


def define_work(work, meta_root=None, repair_keys=None, only_empty=False, mikan_base_url="",
                search_timeout=None, search_retries=3, skip_sources=()):
    slots = missing_slots(work, meta_root, repair_keys, only_empty=only_empty)
    if not slots:
        return {"title": work.get("title"), "slots": 0, "written": 0, "missing": 0}
    _, rec = C.collect_work(work, mikan_base_url=mikan_base_url, timeout=search_timeout,
                            retries=search_retries, skip_sources=skip_sources)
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
    ap.add_argument("--audit-report", help="audit_anime_sources.py JSON; refill explicit 404/410-only slots")
    ap.add_argument("--path-contains", action="append", default=[],
                    help="restrict to catalog work paths containing this text; may be repeated")
    ap.add_argument("--only-empty", action="store_true",
                    help="refill only existing sidecars whose sources array is empty")
    ap.add_argument("--mikan-base-url", default=os.environ.get("ANIFIN_MIKAN_BASE_URL", ""),
                    help="optional Mikan mirror base URL (for example https://mikanani.me)")
    ap.add_argument("--search-timeout", type=float, default=None,
                    help="per-request timeout in seconds; defaults to app search timing")
    ap.add_argument("--search-retries", type=int, default=3)
    ap.add_argument("--skip-source", action="append", default=[],
                    help="skip a confirmed unavailable source id; may be repeated")
    a = ap.parse_args()
    meta = Path(a.meta)
    cat = json.load(gzip.open(meta / "catalog.json.gz", "rt", encoding="utf-8"))
    todo = []
    repair_map = {}
    if a.audit_report:
        audit = json.loads(Path(a.audit_report).read_text(encoding="utf-8"))
        for row in audit.get("episodes_detail") or []:
            if row.get("reason") == "来源失效":
                repair_map.setdefault(str(row.get("work_id") or ""), set()).add(
                    (int(row.get("season") or 0), int(row.get("episode") or 0)))
    total_missing = 0
    for w in cat["works"]:
        work_path = str(w.get("path") or "")
        if a.path_contains and not any(x in work_path for x in a.path_contains):
            continue
        keys = repair_map.get(str(w.get("id") or ""), set())
        n = len(missing_slots(w, meta, keys, only_empty=a.only_empty))
        if n:
            todo.append((n, w, keys)); total_missing += n
    todo.sort(key=lambda x: -x[0])
    if a.limit:
        todo = todo[:a.limit]
    print(f"works={len(todo)} missing_episodes={total_missing}", flush=True)
    lock = threading.Lock(); done = 0; written = 0
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = {ex.submit(define_work, w, meta, keys, a.only_empty, a.mikan_base_url,
                          a.search_timeout, a.search_retries, tuple(a.skip_source)): (n, w)
                for n, w, keys in todo}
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
