#!/usr/bin/env python3
"""Replace computed season ratings with real source ratings.

Rule (PRODUCT_REQUIREMENTS #17): ratings must come from an existing provider
field — never an average of episode ratings.  This tool removes all computed
`seasons[].rating` values, then fills multi-season works from media-index's
AniList `score` (0-100 -> one decimal 10-point, source recorded).  Missing
source ratings are left empty.
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path

from import_media_index import norm_title, season_no, strip_season


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--media-index", type=Path, required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    meta = args.meta_root
    with gzip.open(meta / "catalog.json.gz", "rt", encoding="utf-8") as f:
        data = json.load(f)
    # Build base-title -> season-number -> candidate index from media-index.
    by_base = {}
    for p in (args.media_index / "anime").glob("*/*/index.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        aid = (d.get("ids") or {}).get("anilist") or (d.get("anilist") or {}).get("id")
        if not aid:
            continue
        t = d.get("titles") or {}
        b = d.get("bangumi") or {}
        names = [t.get("romaji"), t.get("english"), t.get("native"), b.get("name_cn"), b.get("name")] + (b.get("search_names") or [])
        full = " ".join(str(x or "") for x in names[:3])
        sn = season_no(full)
        bases = set()
        for n in names:
            if n:
                bases.add(norm_title(strip_season(n)))
        raw = d.get("score_anilist") or d.get("score") or 0
        for base in bases:
            by_base.setdefault(base, {}).setdefault(sn, []).append((int(aid), d, raw))
    removed = 0
    filled = 0
    missing = 0
    details = []
    for w in data["works"]:
        seasons = w.get("seasons") or []
        for s in seasons:
            if "rating" in s:
                s.pop("rating", None)
                removed += 1
            s.pop("rating_source", None)
            s.pop("rating_raw", None)
            s.pop("rating_source_id", None)
        if len(seasons) <= 1:
            continue
        key = norm_title(strip_season(w.get("title") or ""))
        cands_by_season = by_base.get(key) or {}
        if not cands_by_season:
            missing += len(seasons)
            continue
        used = set()
        for s in seasons:
            sn = int(s.get("season") or 1)
            cands = [x for x in cands_by_season.get(sn, []) if x[0] not in used]
            # Require a unique candidate for this specific season.  If multiple,
            # prefer one with matching episode count; never guess by order.
            chosen = None
            want_eps = len(s.get("episodes") or [])
            if len(cands) == 1:
                chosen = cands[0]
            elif cands:
                exact = [x for x in cands if int(x[1].get("episodes") or 0) == want_eps]
                if len(exact) == 1:
                    chosen = exact[0]
            if not chosen:
                missing += 1
                continue
            aid, d, raw0 = chosen
            used.add(aid)
            raw = d.get("score_anilist") or d.get("score") or 0
            try:
                raw = float(raw)
            except Exception:
                raw = 0
            if raw <= 0:
                missing += 1
                continue
            s["rating"] = f"{raw / 10:.1f}"
            s["rating_source"] = "anilist"
            s["rating_raw"] = raw
            s["rating_source_id"] = str(aid)
            filled += 1
            details.append({"title": w.get("title"), "season": sn, "rating": s["rating"], "aid": aid})
    print(json.dumps({"removed": removed, "filled": filled, "missing": missing,
                      "details": details}, ensure_ascii=False, indent=1))
    if args.apply:
        tmp = meta / "catalog.json.gz.tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        tmp.replace(meta / "catalog.json.gz")


if __name__ == "__main__":
    main()
