#!/usr/bin/env python3
"""Build builtin_meta/platforms.json from bangumi-data (CC BY 4.0).

Only official streaming / onair sites are kept; download-source sidecars are a
separate dataset. Matching prefers TMDB id, then exact normalized titles.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").casefold()
    return re.sub(r"[\s\W_]+", "", s)


def load_bangumi_data(path: Path):
    d = json.loads(path.read_text(encoding="utf-8"))
    meta = d.get("siteMeta") or {}
    by_tmdb = {}
    by_title = defaultdict(set)
    items = d.get("items") or []
    for it in items:
        item = it
        for s in it.get("sites") or []:
            if s.get("site") == "tmdb":
                m = re.fullmatch(r"(tv|movie)/(\d+)", str(s.get("id") or ""))
                if m:
                    by_tmdb[(m.group(1), m.group(2))] = item
        names = [it.get("title") or ""]
        tt = it.get("titleTranslate") or {}
        for lang in ("zh-Hans", "zh-Hant", "en", "ja"):
            names += tt.get(lang) or []
        for n in names:
            if n:
                by_title[norm(n)].add(id(it))
    for k in by_title:
        by_title[k] = {x for x in by_title[k]}
    return items, meta, by_tmdb, by_title


def platforms_for(item, meta):
    out = []
    seen = set()
    for s in item.get("sites") or []:
        sid = str(s.get("site") or "")
        sm = meta.get(sid) or {}
        if sm.get("type") != "onair":
            continue
        tpl = sm.get("urlTemplate") or ""
        if not tpl or not s.get("id"):
            continue
        key = (sid, str(s.get("id")))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "site": sid,
            "name": sm.get("title") or sid,
            "url": tpl.replace("{{id}}", str(s.get("id"))),
            "regions": sm.get("regions") or [],
            "type": "onair",
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--bangumi-data", type=Path, required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    items, meta, by_tmdb, _ = load_bangumi_data(args.bangumi_data)
    # index by id to match by title
    id_to_item = {id(x): x for x in items}
    title_to_ids = defaultdict(set)
    for it in items:
        names = [it.get("title") or ""]
        tt = it.get("titleTranslate") or {}
        for lang in ("zh-Hans", "zh-Hant", "en", "ja"):
            names += tt.get(lang) or []
        for n in names:
            if n:
                title_to_ids[norm(n)].add(id(it))

    with gzip.open(args.meta_root / "catalog.json.gz", "rt", encoding="utf-8") as f:
        cat = json.load(f)
    out = {}
    for w in cat["works"]:
        item = None
        tm = str(w.get("tmdb") or "")
        if tm:
            item = by_tmdb.get(("tv", tm)) or by_tmdb.get(("movie", tm))
        if item is None:
            key = norm(w.get("title") or "")
            ids = title_to_ids.get(key) or set()
            if len(ids) == 1:
                item = id_to_item[next(iter(ids))]
        if item is None:
            continue
        plats = platforms_for(item, meta)
        if plats:
            out[w["id"]] = {"source": "bangumi-data", "license": "CC BY 4.0",
                            "title": item.get("title") or "", "platforms": plats}
    print(f"matched works with official platforms: {len(out)} / {len(cat['works'])}")
    if args.apply:
        dest = args.meta_root / "platforms.json"
        dest.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print("wrote", dest)


if __name__ == "__main__":
    main()
