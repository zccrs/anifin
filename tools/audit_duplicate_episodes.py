#!/usr/bin/env python3
"""Read-only audit: find episodes that repeat inside the same season.

A season listing occasionally ends up with the same episode twice (same title
and air date, different episode numbers), e.g. when a specials batch is merged
into the main numbering. Those phantom entries pollute episode counts and make
the source collector chase releases that do not exist.

Usage:
  python3 tools/audit_duplicate_episodes.py [--meta-root builtin_meta] [--json]
"""
import argparse
import gzip
import json
import re
from collections import defaultdict
from pathlib import Path


def norm(text):
    return re.sub(r"[\s\W_]+", "", str(text or "")).casefold()


def season_duplicates(season):
    """Group episodes that share the same title + air date."""
    groups = defaultdict(list)
    for ep in season.get("episodes") or []:
        name = norm(ep.get("name"))
        if not name:
            continue
        groups[(name, str(ep.get("aired") or "").strip())].append(int(ep["ep"]))
    return [
        {"name": ep_name, "aired": aired, "episodes": sorted(nums)}
        for (ep_name, aired), nums in groups.items()
        if len(nums) > 1
    ]


def audit(catalog):
    works = []
    total_extra = 0
    for work in catalog.get("works") or []:
        for season in work.get("seasons") or []:
            dups = season_duplicates(season)
            if not dups:
                continue
            extra = sum(len(d["episodes"]) - 1 for d in dups)
            total_extra += extra
            works.append({
                "id": work.get("id"),
                "title": work.get("title"),
                "year": work.get("year"),
                "path": work.get("path"),
                "season": season.get("season"),
                "episodes": len(season.get("episodes") or []),
                "duplicate_groups": dups,
                "extra_episodes": extra,
            })
    return {
        "works": works,
        "work_count": len(works),
        "duplicate_groups": sum(len(w["duplicate_groups"]) for w in works),
        "extra_episodes": total_extra,
    }


def load_catalog(meta_root):
    path = Path(meta_root) / "catalog.json.gz"
    return json.loads(gzip.decompress(path.read_bytes()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = audit(load_catalog(args.meta_root))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"works={result['work_count']} groups={result['duplicate_groups']} "
          f"extra_episodes={result['extra_episodes']}")
    for w in result["works"]:
        sample = w["duplicate_groups"][0]
        print(f"  {w['id']} {w['title']} S{w['season']:02} eps={w['episodes']} "
              f"dup={w['extra_episodes']} 例: {sample['episodes']} "
              f"({sample['aired']})")


if __name__ == "__main__":
    main()
