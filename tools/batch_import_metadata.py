#!/usr/bin/env python3
"""Batch-run ready-made metadata imports/backfills for builtin_meta.

Dry-run by default: every step is printed (or passed to a custom runner) without
``--apply`` unless ``--apply`` is given.  Uses the existing import/backfill
scripts in this directory, adds the upstream source + license to
``provenance/datasets.json``, and prints a gap summary for the remaining fields.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import subprocess
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT_DEFAULT = TOOLS.parent / "builtin_meta"

DATASETS = {
    "bangumi": {
        "source": "Bangumi 番组计划", "license": "CC BY-SA 3.0",
        "source_url": "https://bgm.tv/about/copyright",
    },
    "tmdb": {
        "source": "TMDB", "license": "TMDB API Terms of Use",
        "source_url": "https://www.themoviedb.org/terms-of-use",
    },
    "anilist": {
        "source": "AniList", "license": "AniList API Terms of Use",
        "source_url": "https://docs.anilist.co/guide/terms-of-use",
    },
    "bangumi-tmdb": {
        "source": "open-ani/bangumi-tmdb", "license": "CC BY 4.0",
        "source_url": "https://github.com/open-ani/bangumi-tmdb",
    },
    "fribb": {
        "source": "Fribb/anime-lists",
        "license": "upstream licenses (see builtin_meta/NOTICE.md)",
        "source_url": "https://github.com/Fribb/anime-lists",
    },
    "media-index": {
        "source": "pommieyewear/media-index",
        "license": "MIT-0; images follow AniList/TMDB terms",
        "source_url": "https://github.com/pommieyewear/media-index",
    },
}


def _add(step, dataset, script, args, apply_args):
    step_args = list(args)
    if apply_args:
        step_args.extend(apply_args)
    return {"dataset": dataset, "script": script, "args": step_args}


def plan_steps(root, *, bangumi_tmdb_dir=None, fribb_source=None,
               media_index=None, tmdb_config=None, with_tmdb=False,
               with_search=False, with_cast=False, with_fanart=False,
               with_thumbs=False, limit=0, apply=False):
    """Return the ordered list of import/backfill steps to run."""
    root = Path(root)
    steps = []
    apply_flag = ["--apply"] if apply else []
    limit_args = ["--limit", str(int(limit))] if limit else []

    if bangumi_tmdb_dir and Path(bangumi_tmdb_dir).is_dir():
        steps.append(_add(None, "bangumi-tmdb", "import_bangumi_tmdb.py",
                          ["--data-dir", str(bangumi_tmdb_dir),
                           "--out", str(root / "bangumi_tmdb.json")], []))
    if fribb_source and Path(fribb_source).is_file():
        steps.append(_add(None, "fribb", "import_fribb.py",
                          ["--source", str(fribb_source),
                           "--out", str(root / "fribb_map.json"),
                           "--catalog", str(root / "catalog.json.gz")], apply_flag))
    if media_index and Path(media_index).is_dir():
        args = ["--meta-root", str(root), "--media-index", str(media_index),
                "--fill-plots"]
        steps.append(_add(None, "media-index", "import_media_index.py", args, apply_flag))

    if with_tmdb or tmdb_config:
        base = ["--root", str(root)]
        if tmdb_config:
            base += ["--config", str(tmdb_config)]
        base += limit_args
        for dataset, script in (
            ("bangumi", "backfill_tmdb_from_bangumi.py"),
            ("anilist", "backfill_tmdb_from_anilist.py"),
            ("media-index", "backfill_tmdb_from_media_index.py"),
            ("tmdb", "backfill_tmdb_from_ids.py"),
        ):
            if dataset == "media-index" and not (media_index and Path(media_index).is_dir()):
                continue
            steps.append(_add(None, dataset, script, base, apply_flag))
        if with_search:
            steps.append(_add(None, "tmdb", "backfill_tmdb_from_search.py", base, apply_flag))
        if with_cast:
            steps.append(_add(None, "tmdb", "backfill_cast_tmdb.py", base, apply_flag))
        if with_fanart:
            steps.append(_add(None, "tmdb", "backfill_fanart_tmdb.py", base, apply_flag))
        if with_thumbs:
            steps.append(_add(None, "tmdb", "backfill_episode_thumbs_tmdb.py", base, apply_flag))
    if media_index and Path(media_index).is_dir() and not with_tmdb:
        pass
    return steps


def run_steps(steps, root, runner=None):
    """Execute steps (or a test runner); return list of results."""
    runner = runner or (lambda script, args: subprocess.run(
        [sys.executable, str(TOOLS / script), *args],
        cwd=str(Path(root).parent) if Path(root).name == "builtin_meta" else None,
        text=True, capture_output=True))
    results = []
    for step in steps:
        res = runner(step["script"], step["args"])
        if isinstance(res, subprocess.CompletedProcess):
            item = {"script": step["script"], "dataset": step["dataset"],
                    "returncode": res.returncode,
                    "stdout": res.stdout[-2000:] if res.stdout else "",
                    "stderr": res.stderr[-1000:] if res.stderr else ""}
            if res.returncode != 0:
                results.append(item)
                raise RuntimeError(f"{step['script']} failed: {item['stderr'] or item['returncode']}")
        else:
            item = {"script": step["script"], "dataset": step["dataset"]}
            item.update(res if isinstance(res, dict) else {"result": res})
            if item.get("returncode") not in (None, 0):
                results.append(item)
                raise RuntimeError(f"{step['script']} failed: {item.get('stderr') or item['returncode']}")
        results.append(item)
    return results


def merge_provenance(root, entries, path=None):
    """Merge per-dataset provenance records into ``provenance/datasets.json``."""
    root = Path(root)
    dest = Path(path) if path else (root / "provenance" / "datasets.json")
    base = {}
    if dest.is_file():
        try:
            loaded = json.loads(dest.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base = loaded
        except (OSError, ValueError):
            base = {}
    old = base.get("entries") if isinstance(base.get("entries"), list) else []
    if not isinstance(old, list):
        old = []
    rows, index = [], {}
    for row in old:
        if not isinstance(row, dict):
            continue
        key = str(row.get("dataset") or row.get("script") or "")
        if key and key not in index:
            index[key] = len(rows)
            rows.append(row)
    for row in entries or []:
        if not isinstance(row, dict):
            continue
        key = str(row.get("dataset") or row.get("script") or "")
        if key in index:
            rows[index[key]] = row
        else:
            index[key] = len(rows)
            rows.append(row)
    doc = {"schema": 1, "kind": "datasets", "updated": time.strftime("%Y-%m-%d"),
           "count": len(rows), "entries": rows}
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, dest)
    return len(rows)


def provenance_entries(steps, results, apply=False):
    out = []
    for step, result in zip(steps, results):
        info = DATASETS.get(step.get("dataset") or "", {})
        out.append({
            "dataset": step.get("dataset") or "",
            "script": step.get("script") or "",
            "source": info.get("source") or "",
            "license": info.get("license") or "",
            "source_url": info.get("source_url") or "",
            "apply": bool(apply),
            "returncode": result.get("returncode", 0) if isinstance(result, dict) else 0,
        })
    return out


def gap_summary(root):
    """Count remaining metadata gaps from catalog.json.gz (read-only)."""
    root = Path(root)
    cat_path = root / "catalog.json.gz"
    if not cat_path.is_file():
        return {}
    with gzip.open(cat_path, "rt", encoding="utf-8") as fh:
        catalog = json.load(fh)
    stats = {"works": 0, "no_tmdb": 0, "missing_cast": 0, "missing_fanart": 0,
             "episodes": 0, "missing_thumb": 0, "missing_plot": 0, "missing_aired": 0}
    for work in catalog.get("works") or []:
        stats["works"] += 1
        if not str(work.get("tmdb") or "").strip():
            stats["no_tmdb"] += 1
        rel = str(work.get("path") or "").strip("/")
        if rel:
            if not (root / rel / "cast.json").is_file():
                stats["missing_cast"] += 1
            if not (root / rel / "fanart.jpg").is_file():
                stats["missing_fanart"] += 1
        for season in work.get("seasons") or []:
            for ep in season.get("episodes") or []:
                stats["episodes"] += 1
                if not str(ep.get("thumb") or "").strip():
                    stats["missing_thumb"] += 1
                if not str(ep.get("plot") or "").strip():
                    stats["missing_plot"] += 1
                if not str(ep.get("aired") or "").strip():
                    stats["missing_aired"] += 1
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(ROOT_DEFAULT))
    ap.add_argument("--bangumi-tmdb-dir")
    ap.add_argument("--fribb-source")
    ap.add_argument("--media-index")
    ap.add_argument("--tmdb-config")
    ap.add_argument("--with-tmdb", action="store_true")
    ap.add_argument("--with-search", action="store_true")
    ap.add_argument("--with-cast", action="store_true")
    ap.add_argument("--with-fanart", action="store_true")
    ap.add_argument("--with-thumbs", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.root)
    steps = plan_steps(root, bangumi_tmdb_dir=args.bangumi_tmdb_dir,
                       fribb_source=args.fribb_source,
                       media_index=args.media_index,
                       tmdb_config=args.tmdb_config,
                       with_tmdb=args.with_tmdb,
                       with_search=args.with_search,
                       with_cast=args.with_cast,
                       with_fanart=args.with_fanart,
                       with_thumbs=args.with_thumbs,
                       limit=args.limit, apply=args.apply)
    results = run_steps(steps, root) if steps else []
    if args.apply and steps:
        merge_provenance(root, provenance_entries(steps, results, apply=True))
    out = {
        "root": str(root), "apply": bool(args.apply),
        "steps": [{"script": s["script"], "dataset": s["dataset"], "args": s["args"]}
                  for s in steps],
        "results": results,
        "gaps": gap_summary(root),
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"steps={len(steps)} apply={bool(args.apply)}")
        for s in steps:
            print(f"  [{s['dataset'] or '-'}] {s['script']} {' '.join(s['args'])}")
        if out["gaps"]:
            print("gaps:", json.dumps(out["gaps"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
