#!/usr/bin/env python3
"""Remove duplicate episodes (same title + air date) inside a season.

Pairs with tools/audit_duplicate_episodes.py: the audit only reports phantom
entries that repeat inside a season, this tool removes the higher-numbered
copies from catalog.json.gz and deletes their sidecar files (nfo/strm/
sources.json/thumb) so episode numbering stays contiguous.

Only groups whose entries also share the same plot text are treated as exact
duplicates; anything that looks like two genuinely different episodes with a
reused title is left untouched.

Usage:
  python3 tools/dedupe_duplicate_episodes.py [--meta-root builtin_meta] [--apply]
"""
import argparse
import gzip
import json
import re
from collections import defaultdict
from pathlib import Path

from cleanup_placeholder_plots import is_placeholder

def norm(text):
    return re.sub(r"[\s\W_]+", "", str(text or "")).casefold()


def plot_key(text):
    """Comparable plot text: TMDB placeholder sentences count as empty."""
    value = str(text or "").strip()
    if is_placeholder(value):
        return ""
    return value


def duplicate_groups(season):
    """Group episodes sharing title + air date; return groups of >1 episode."""
    groups = defaultdict(list)
    for ep in season.get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        name = norm(ep.get("name"))
        if not name:
            continue
        groups[(name, str(ep.get("aired") or "").strip())].append(ep)
    out = []
    for (name, aired), eps in groups.items():
        if len(eps) < 2:
            continue
        plots = {plot_key(e.get("plot")) for e in eps}
        if len(plots) > 1:
            continue
        eps = sorted(eps, key=lambda e: int(e.get("ep") or 0))
        out.append({"name": name, "aired": aired, "episodes": eps})
    return out


def plan_catalog(catalog):
    """Return per-season dedupe actions without mutating the catalog."""
    actions = []
    for work in catalog.get("works") or []:
        for season in work.get("seasons") or []:
            groups = duplicate_groups(season)
            if not groups:
                continue
            keep = []
            drop = []
            for group in groups:
                keep.append(int(group["episodes"][0]["ep"]))
                drop.extend(int(e["ep"]) for e in group["episodes"][1:])
            actions.append({
                "work_id": work.get("id"),
                "title": work.get("title"),
                "path": work.get("path"),
                "season": int(season.get("season") or 1),
                "keep": sorted(keep),
                "drop": sorted(set(drop)),
            })
    return actions


def sidecar_files(meta_root, work, season_no, ep, thumb=""):
    """All on-disk files that belong to one episode entry."""
    root = Path(meta_root)
    work_dir = root / work["path"]
    season_dir = work_dir / f"Season {season_no:02d}"
    tag = f"S{season_no:02d}E{ep:02d}"
    paths = []
    if thumb:
        paths.append(work_dir / thumb)
    for suffix in (".nfo", ".strm", ".sources.json"):
        paths.extend(sorted(season_dir.glob(f"* - {tag}{suffix}")))
        paths.extend(sorted(season_dir.glob(f"*-{tag}{suffix}")))
    paths.extend(sorted(season_dir.glob(f"*-{tag}-*.webp")))
    paths.append(work_dir / f"{tag}.sources.json")
    seen, out = set(), []
    for p in paths:
        if p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def apply_plan(meta_root, catalog, actions, dry_run=True):
    """Drop duplicate episodes from catalog and delete their sidecar files."""
    root = Path(meta_root)
    works = {w.get("id"): w for w in catalog.get("works") or []}
    removed_files = []
    removed_eps = 0
    for action in actions:
        work = works.get(action["work_id"])
        if not work:
            continue
        season = next((s for s in work.get("seasons") or []
                       if int(s.get("season") or 1) == action["season"]), None)
        if season is None:
            continue
        drop = set(action["drop"])
        eps = season.get("episodes") or []
        by_ep = {int(e["ep"]): e for e in eps if isinstance(e, dict) and str(e.get("ep", "")).isdigit()}
        for n in sorted(drop):
            ep = by_ep.get(n)
            if not ep:
                continue
            for path in sidecar_files(root, work, action["season"], n, ep.get("thumb") or ""):
                if path.exists():
                    removed_files.append(str(path))
                    if not dry_run:
                        path.unlink()
        kept = [e for e in eps
                if not (isinstance(e, dict) and int(e.get("ep") or 0) in drop)]
        removed_eps += len(drop)
        if dry_run:
            continue
        season["episodes"] = kept
        if "eps" in season:
            season["eps"] = len(kept)
        numbers = [int(e.get("ep") or 0) for e in kept if str(e.get("ep", "")).isdigit()]
        if numbers:
            work["episodes"] = max(numbers)
    return {"removed_episodes": removed_eps, "removed_files": removed_files}


def save_catalog(meta_root, catalog):
    catalog["count"] = len(catalog.get("works") or [])
    path = Path(meta_root) / "catalog.json.gz"
    path.write_bytes(gzip.compress(
        json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    catalog = json.loads(gzip.decompress((args.meta_root / "catalog.json.gz").read_bytes()))
    actions = plan_catalog(catalog)
    result = apply_plan(args.meta_root, catalog, actions, dry_run=not args.apply)
    print(f"works={len(actions)} drop_episodes={result['removed_episodes']} "
          f"files={len(result['removed_files'])} mode={'apply' if args.apply else 'dry-run'}")
    for action in actions:
        print(f"  {action['work_id']} {action['title']} S{action['season']:02d} "
              f"keep={len(action['keep'])} drop={action['drop']}")
    if args.apply:
        save_catalog(args.meta_root, catalog)


if __name__ == "__main__":
    main()
