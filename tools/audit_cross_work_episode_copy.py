#!/usr/bin/env python3
"""Read-only audit: episodes copied across two works of the same franchise.

Sibling works (same TMDB id, or same franchise title prefix) sometimes end up
with identical episode lists: same normalized episode name *and* same air date.
Typical causes are a season's episode table being cloned onto another season
entry, or a split-season work absorbing its sibling's episodes.  Those phantom
episodes inflate episode counts and pollute aired dates / NFO metadata.

This audit only reports; it never writes metadata.

Usage:
  python3 tools/audit_cross_work_episode_copy.py [--meta-root builtin_meta] [--json]
                                                 [--min-shared N] [--min-ratio R]
"""
import argparse
import gzip
import json
import re
from collections import defaultdict
from pathlib import Path


def norm(text):
    return re.sub(r"[\s\W_]+", "", str(text or "")).casefold()


def franchise_key(title):
    text = re.split(r"[\s：:·]", (str(title or "")).strip())[0]
    return re.sub(r"\d+$", "", text)


def episode_signature(ep):
    """(normalized name, aired date) of an episode, or None when incomplete."""
    name = norm(ep.get("name"))
    aired = str(ep.get("aired") or "").strip()
    if not name or not aired:
        return None
    return (name, aired)


def episode_signatures(work):
    """signature -> [episode numbers] over every season of the work."""
    out = defaultdict(list)
    for season in work.get("seasons") or []:
        for ep in season.get("episodes") or []:
            sig = episode_signature(ep)
            if sig is None:
                continue
            out[sig].append(ep.get("ep"))
    return out


def work_episode_count(work):
    return sum(len(s.get("episodes") or []) for s in work.get("seasons") or [])


def candidate_pairs(catalog):
    """Pairs of distinct works sharing a TMDB id (preferred) or a franchise key."""
    by_tmdb, by_key, works = defaultdict(list), defaultdict(list), {}
    for work in catalog.get("works") or []:
        wid = work.get("id")
        if not wid:
            continue
        works[wid] = work
        if work.get("tmdb"):
            by_tmdb[str(work["tmdb"])].append(work)
        key = franchise_key(work.get("title"))
        if key:
            by_key[key].append(work)
    pairs = {}
    for bucket, how in ((by_tmdb, "tmdb"), (by_key, "title")):
        for ws in bucket.values():
            for i in range(len(ws)):
                for j in range(i + 1, len(ws)):
                    pair = tuple(sorted((ws[i]["id"], ws[j]["id"])))
                    if pair not in pairs:  # TMDB 关系先登记，标题分组不覆盖
                        pairs[pair] = how
    return [(works[a], works[b], how) for (a, b), how in pairs.items()]


def pair_overlap(work_a, work_b):
    sig_a, sig_b = episode_signatures(work_a), episode_signatures(work_b)
    common = sorted(set(sig_a) & set(sig_b))
    shared = sum(min(len(sig_a[s]), len(sig_b[s])) for s in common)
    count_a, count_b = work_episode_count(work_a), work_episode_count(work_b)
    smaller = min(count_a, count_b)
    return {
        "shared": shared,
        "episodes_a": count_a,
        "episodes_b": count_b,
        "ratio": round(shared / smaller, 3) if smaller else 0.0,
        "full_copy": bool(smaller) and shared >= smaller,
        "samples": [
            {"name": s[0], "aired": s[1],
             "a": sorted(x for x in sig_a[s] if x is not None),
             "b": sorted(x for x in sig_b[s] if x is not None)}
            for s in common[:3]
        ],
    }


def audit(catalog, min_shared=1, min_ratio=0.0):
    pairs = []
    for work_a, work_b, how in candidate_pairs(catalog):
        info = pair_overlap(work_a, work_b)
        if info["shared"] < max(1, int(min_shared)):
            continue
        if info["ratio"] < float(min_ratio):
            continue
        pairs.append({
            "match_by": how,
            "a": {"id": work_a.get("id"), "title": work_a.get("title"),
                  "year": work_a.get("year"), "tmdb": work_a.get("tmdb")},
            "b": {"id": work_b.get("id"), "title": work_b.get("title"),
                  "year": work_b.get("year"), "tmdb": work_b.get("tmdb")},
            **info,
        })
    pairs.sort(key=lambda p: (-p["shared"], -p["ratio"]))
    return {
        "pairs": pairs,
        "pair_count": len(pairs),
        "shared_episodes": sum(p["shared"] for p in pairs),
        "full_copy_pairs": sum(1 for p in pairs if p["full_copy"]),
    }


def load_catalog(meta_root):
    path = Path(meta_root) / "catalog.json.gz"
    return json.loads(gzip.decompress(path.read_bytes()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--min-shared", type=int, default=1)
    ap.add_argument("--min-ratio", type=float, default=0.0)
    args = ap.parse_args()
    result = audit(load_catalog(args.meta_root), args.min_shared, args.min_ratio)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"pairs={result['pair_count']} shared_episodes={result['shared_episodes']} "
          f"full_copy_pairs={result['full_copy_pairs']}")
    for p in result["pairs"]:
        flag = "整季复制" if p["full_copy"] else "部分重复"
        print(f"  [{flag}] {p['a']['title']} ({p['a']['year']}, {p['episodes_a']}集) ↔ "
              f"{p['b']['title']} ({p['b']['year']}, {p['episodes_b']}集) "
              f"shared={p['shared']} ratio={p['ratio']} via={p['match_by']}")
        sample = p["samples"][0]
        print(f"      例: {sample['aired']} {sample['name']} A={sample['a']} B={sample['b']}")


if __name__ == "__main__":
    main()
