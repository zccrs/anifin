#!/usr/bin/env python3
"""Prune `.sources.json` candidates that clearly belong to another season.

The source collector matches releases by title/episode, and a season-less
release title (common on Mikan/DMHY for long-running shows) used to be assumed
to be the season the work was missing. That attached first-season releases to
later seasons, e.g. a 2018 "[星辰变][07]" release on "星辰变 第六季" (2025).

Rules (same as automation/video_sources.py):
* a release with an explicit season marker must match the sidecar's season
  after the work's absolute/internal season mapping;
* a release without a season marker is dropped when the work title declares a
  season > 1 and the release year predates the work year by more than a year.

Sidecars left without any candidate are deleted so the collector can refill
them. Dry-run is the default.

Usage:
  python3 tools/prune_mismatched_sources.py [--meta-root builtin_meta] [--apply]
"""
import argparse
import gzip
import json
import sys
from pathlib import Path


def _rules(root):
    sys.path.insert(0, str(Path(root) / "automation"))
    import video_sources  # noqa: WPS433
    return video_sources


def _older_release(vs, title, work):
    fn = getattr(vs, "older_release", None)
    if callable(fn):
        return bool(fn(title, work))
    declared = vs.title_season(work)
    year = str(work.get("year") or "").strip()
    if not declared or declared <= 1 or not year.isdigit():
        return False
    released = vs.release_year(title)
    return bool(released and released < int(year) - 1)


def plan(root):
    root = Path(root)
    vs = _rules(root)
    catalog = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()))
    wmap = {w["id"]: w for w in catalog.get("works") or []}
    actions = []
    for path in sorted(root.glob("动漫/**/*.sources.json")):
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        work = wmap.get(obj.get("work_id"))
        if not work:
            continue
        season = int(obj.get("season") or 0)
        seasons = {int(s["season"]) for s in work.get("seasons") or []}
        season_map = vs.season_mapping(work, seasons)
        keep, drop = [], []
        for cand in obj.get("sources") or []:
            title = str(cand.get("release_title") or "")
            rel_season = vs.release_season(title)
            if rel_season is not None:
                if season_map.get(rel_season, rel_season) != season:
                    drop.append(cand)
                    continue
            elif _older_release(vs, title, work):
                drop.append(cand)
                continue
            keep.append(cand)
        if not drop:
            continue
        actions.append({
            "path": path, "work": work.get("title"), "season": season,
            "episode": obj.get("episode"), "keep": keep, "drop": drop,
        })
    return actions


def apply_plan(actions, dry_run=True):
    stats = {"prune": 0, "delete": 0}
    for item in actions:
        if dry_run:
            stats["delete" if not item["keep"] else "prune"] += 1
            continue
        path = item["path"]
        if not item["keep"]:
            path.unlink()
            stats["delete"] += 1
            continue
        obj = json.loads(path.read_text(encoding="utf-8"))
        obj["sources"] = item["keep"]
        obj["default_index"] = 0
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        stats["prune"] += 1
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    actions = plan(args.meta_root)
    stats = apply_plan(actions, dry_run=not args.apply)
    dropped = sum(len(a["drop"]) for a in actions)
    print(f"prune={stats['prune']} delete={stats['delete']} dropped_sources={dropped} "
          f"files={len(actions)} mode={'apply' if args.apply else 'dry-run'}")
    for item in actions[:20]:
        print(f"  {item['work']} S{item['season']:02d}E{int(item['episode'] or 0):02d} "
              f"drop={len(item['drop'])} keep={len(item['keep'])}")


if __name__ == "__main__":
    main()
