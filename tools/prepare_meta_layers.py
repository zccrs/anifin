#!/usr/bin/env python3
"""Split builtin_meta into three Docker COPY layers while keeping final paths.

Layers:
  build_meta/static   - everything except episode *.sources.json / *.danmaku.json
  build_meta/sources  - only *.sources.json at their original relative paths
  build_meta/danmaku  - only *.danmaku.json at their original relative paths

Dockerfile copies all three into /app/builtin_meta in that order, so the final
directory structure is identical to the old single COPY, but daily source /
danmaku updates only invalidate their small layer.
"""
import argparse
import os
import shutil
from pathlib import Path

ROOT_FILES = [
    "catalog.json.gz", "platforms.json", "airing.json", "tmdb_ids.json",
    "tmdb_pages.jsonl", "translation_cache.json", "bili_matches.json",
    "xiaoya_matches.json", "download_sources_format.md", "NOTICE.md",
    "README.md", "REUSE.toml",
]
ROOT_DIRS = ["LICENSES", "cast"]
CAT_DIR = "动漫"
DYNAMIC_SUFFIXES = (".sources.json", ".danmaku.json")


def place(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def build_layers(src: Path, out: Path) -> dict:
    """Split *src* into static/sources/danmaku layers under *out*."""
    if out.exists():
        shutil.rmtree(out)
    static, sources, danmaku = out / "static", out / "sources", out / "danmaku"
    for d in (static, sources, danmaku):
        d.mkdir(parents=True, exist_ok=True)
    counts = {"static": 0, "sources": 0, "danmaku": 0}
    for name in ROOT_FILES:
        p = src / name
        if p.is_file():
            place(p, static / name)
            counts["static"] += 1
    for name in ROOT_DIRS:
        base = src / name
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file():
                rel = p.relative_to(src)
                place(p, static / rel)
                counts["static"] += 1
    cat = src / CAT_DIR
    if cat.is_dir():
        for p in cat.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(src)
            if p.name.endswith(".sources.json"):
                place(p, sources / rel)
                counts["sources"] += 1
            elif p.name.endswith(".danmaku.json"):
                place(p, danmaku / rel)
                counts["danmaku"] += 1
            else:
                place(p, static / rel)
                counts["static"] += 1
    return counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="builtin_meta")
    ap.add_argument("--out", default="build_meta")
    args = ap.parse_args()
    src = Path(args.src).resolve()
    out = Path(args.out).resolve()
    counts = build_layers(src, out)
    print(f"meta layers: static={counts['static']} sources={counts['sources']} danmaku={counts['danmaku']} -> {out}")


if __name__ == "__main__":
    main()
