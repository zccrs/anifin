#!/usr/bin/env python3
"""扫描元数据里被漏掉/悬空的作品引用，输出可读报告。默认只读；--online 再查 Bangumi 季度列表对比。"""
import argparse, gzip, json, re, sys
from pathlib import Path

def norm(s):
    return re.sub(r"[\s\W_]+", "", str(s or "").casefold())

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1] / "builtin_meta"))
    ap.add_argument("--online", action="store_true")
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    cat = json.load(gzip.open(root / "catalog.json.gz", "rt", encoding="utf-8"))
    works = cat.get("works") or []
    by_id = {str(w.get("id")): w for w in works}
    by_norm = {}
    for w in works:
        for k in (w.get("title"),):
            if norm(k): by_norm.setdefault(norm(k), []).append(str(w.get("id")))
    out = {"stale_tmdb": [], "dead_state": [], "missing_dirs": [], "online_missing": []}
    tm = json.load(open(root / "tmdb_ids.json")) if (root / "tmdb_ids.json").exists() else {}
    for wid, v in tm.items():
        if str(wid) in by_id: continue
        title = str(v.get("title") or "") if isinstance(v, dict) else ""
        same_title = by_norm.get(norm(title), [])
        out["stale_tmdb"].append({"work_id": str(wid), "title": title,
                                  "year": (v or {}).get("year") if isinstance(v, dict) else "",
                                  "tmdb": (v or {}).get("tmdb") if isinstance(v, dict) else "",
                                  "title_exists_as": same_title})
    st_path = root / "automation" / "bangumi-state.json"
    st = json.load(open(st_path)) if st_path.exists() else {}
    for sid, v in (st.get("subjects") or {}).items():
        wid = str((v or {}).get("work_id") or "")
        if wid and wid not in by_id:
            out["dead_state"].append({"subject": str(sid), "work_id": wid})
    for w in works:
        rel = str(w.get("path") or "")
        if rel and not (root / rel).is_dir():
            out["missing_dirs"].append({"work_id": str(w.get("id")), "path": rel})
    if a.online:
        sys.path.insert(0, str(root / "automation"))
        import datetime as dt
        import sync_bangumi as SB
        api = SB.API()
        today = dt.date.today()
        # 2022Q1 through next quarter
        year, idx = 2022, 0
        end = (today.year, (today.month - 1) // 3 + 1)
        while (year, idx) <= end:
            try:
                subs = api.subjects(year, idx)
            except Exception as exc:
                out["online_missing"].append({"quarter": SB.quarter_name(year, idx), "error": str(exc)[:120]})
                idx += 1
                if idx > 3: year += 1; idx = 0
                continue
            q = SB.quarter_name(year, idx)
            for s in subs:
                if str(s.get("platform")) not in ("TV", "WEB"): continue
                if s.get("nsfw"): continue
                if not str(s.get("date") or "").startswith(str(year)): continue
                names = [s.get("name_cn"), s.get("name")]
                if any(norm(n) in by_norm for n in names if n): continue
                out["online_missing"].append({"quarter": q, "subject": s.get("id"),
                                               "name_cn": s.get("name_cn") or "",
                                               "name": s.get("name") or "",
                                               "date": s.get("date") or "",
                                               "eps": s.get("eps") or s.get("total_episodes") or 0})
            idx += 1
            if idx > 3: year += 1; idx = 0
    print("stale_tmdb=%d (title exists elsewhere=%d) dead_state=%d missing_dirs=%d online_missing=%d" % (
        len(out["stale_tmdb"]), sum(1 for x in out["stale_tmdb"] if x["title_exists_as"]),
        len(out["dead_state"]), len(out["missing_dirs"]), len(out["online_missing"])))
    for x in out["stale_tmdb"]:
        if not x["title_exists_as"]:
            print("MISSING_TMDB", x["work_id"], x["title"], x["year"], x["tmdb"])
    for x in out["online_missing"][:30]:
        print("ONLINE", x)
    if a.json:
        Path(a.json).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

if __name__ == "__main__":
    main()
