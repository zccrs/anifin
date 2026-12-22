#!/usr/bin/env python3
"""Clean up stray ``.sources.json`` sidecars sitting at a work root.

Episode source sidecars belong next to the episode files inside
``Season NN/`` and are keyed by the season/episode stored in their JSON.
Older layouts (and season cleanups) left files like ``S01E04.sources.json``
directly under the work directory. Such files are either:

* orphan - their (season, episode) is not part of the catalog any more,
* misplaced - the episode still exists and the sidecar can be moved into
  ``Season NN/`` under the episode file's base name, or
* duplicate - a correct sidecar already exists inside ``Season NN/``.

The catalog is never modified; this tool only deletes orphans/duplicates and
moves misplaced sidecars. Dry-run is the default.

Usage:
  python3 tools/cleanup_misplaced_sources.py [--meta-root builtin_meta] [--apply]
"""
import argparse
import gzip
import json
import re
from pathlib import Path

TAG_RE = re.compile(r"^S(\d+)E(\d+)\.sources\.json$", re.I)


def catalog_keys(work):
    keys = set()
    for season in work.get("seasons") or []:
        sn = int(season.get("season") or 1)
        for ep in season.get("episodes") or []:
            if not isinstance(ep, dict):
                continue
            try:
                keys.add((sn, int(ep["ep"])))
            except (KeyError, TypeError, ValueError):
                continue
    return keys


def episode_stem(season_dir, sn, ep):
    """Base name of the episode's strm/nfo file inside its season directory."""
    if not season_dir.is_dir():
        return ""
    pat = re.compile(r"S%02dE%02d" % (sn, ep), re.I)
    for suffix in (".strm", ".nfo"):
        for p in sorted(season_dir.glob("*")):
            if p.suffix.lower() == suffix and pat.search(p.name):
                return p.name[: -len(suffix)]
    return ""


def read_key(path, name):
    """Season/episode from the sidecar JSON, falling back to the file name."""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return int(obj.get("season") or 1), int(obj["episode"])
    except (OSError, ValueError, TypeError, KeyError):
        m = TAG_RE.match(name)
        if m:
            return int(m.group(1)), int(m.group(2))
        return None


def plan(meta_root):
    """Return actions for every stray sidecar at a work root."""
    root = Path(meta_root)
    catalog = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()))
    actions = []
    for work in catalog.get("works") or []:
        work_dir = root / work.get("path", "")
        if not work_dir.is_dir():
            continue
        keys = catalog_keys(work)
        for path in sorted(work_dir.glob("*.sources.json")):
            if not path.is_file() or path.is_symlink():
                continue
            key = read_key(path, path.name)
            if key is None:
                actions.append({"action": "skip", "path": path, "work": work.get("title"),
                                "reason": "unreadable"})
                continue
            sn, ep = key
            if key not in keys:
                actions.append({"action": "orphan", "path": path, "work": work.get("title"),
                                "season": sn, "episode": ep})
                continue
            season_dir = work_dir / ("Season %02d" % sn)
            stem = episode_stem(season_dir, sn, ep)
            if not stem:
                actions.append({"action": "skip", "path": path, "work": work.get("title"),
                                "season": sn, "episode": ep, "reason": "no episode file"})
                continue
            target = season_dir / (stem + ".sources.json")
            if target.exists():
                actions.append({"action": "duplicate", "path": path, "target": target,
                                "work": work.get("title"), "season": sn, "episode": ep})
            else:
                actions.append({"action": "move", "path": path, "target": target,
                                "work": work.get("title"), "season": sn, "episode": ep})
    return actions


def apply_plan(actions, dry_run=True):
    stats = {"orphan": 0, "duplicate": 0, "move": 0, "skip": 0}
    for item in actions:
        kind = item["action"]
        stats[kind] = stats.get(kind, 0) + 1
        if dry_run:
            continue
        path = item["path"]
        if kind in ("orphan", "duplicate"):
            path.unlink()
        elif kind == "move":
            target = item["target"]
            target.parent.mkdir(parents=True, exist_ok=True)
            path.replace(target)
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    actions = plan(args.meta_root)
    stats = apply_plan(actions, dry_run=not args.apply)
    print(" ".join(f"{k}={v}" for k, v in stats.items()) +
          f" total={len(actions)} mode={'apply' if args.apply else 'dry-run'}")
    for item in actions:
        if item["action"] == "skip":
            print(f"  skip {item['work']}: {item.get('reason')} {item['path'].name}")


if __name__ == "__main__":
    main()
