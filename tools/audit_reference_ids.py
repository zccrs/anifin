#!/usr/bin/env python3
"""Read-only cross-check of catalog TMDB IDs against local reference snapshots."""
import argparse
from collections import defaultdict, Counter
import gzip
import json
import os
from pathlib import Path
import re
import subprocess


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args])


def blobs(repo, names):
    """Read local Git objects in one process, without triggering per-file fetches."""
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1")
    proc = subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
    try:
        for name in names:
            proc.stdin.write((name + "\n").encode())
            proc.stdin.flush()
            header = proc.stdout.readline().decode().strip().split()
            if len(header) != 3 or header[1] != "blob":
                continue
            size = int(header[2])
            data = proc.stdout.read(size)
            proc.stdout.read(1)
            try:
                yield name, json.loads(data)
            except (ValueError, UnicodeError):
                continue
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait()


def tmdb_id(value):
    m = re.fullmatch(r"(?:(?:tv|movie)/)?(\d+)(?:/season/\d+(?:/episode/\d+)?)?", str(value or ""))
    return m[1] if m else ""


def compare(catalog, subjects, linker, index_rows, tmdb_rows, atlas_rows):
    maps = {name: defaultdict(set) for name in ("BangumiExtLinker", "media-index", "bangumi-tmdb", "AnimeAtlas")}
    for row in linker:
        sid, tid = str(row.get("bgm_id") or ""), tmdb_id(row.get("tmdb_id"))
        if sid and tid:
            maps["BangumiExtLinker"][sid].add(tid)
    for row in index_rows.values():
        sid, tid = str(row.get("bangumi") or ""), tmdb_id(row.get("tmdb"))
        if sid and tid and row.get("bangumi_confidence") == "STRONG":
            maps["media-index"][sid].add(tid)
    for row in tmdb_rows:
        sid = str(row.get("bangumiId") or "")
        for rule in row.get("rules") or []:
            tid = tmdb_id(rule.get("tmdbId") or rule.get("movieId"))
            if sid and tid:
                maps["bangumi-tmdb"][sid].add(tid)
    for row in atlas_rows:
        refs = row.get("provider_refs") or []
        sids = {str(r.get("id")) for r in refs if r.get("provider") == "bangumi" and r.get("entity") == "subject"}
        tids = {tmdb_id(r.get("id")) for r in refs if r.get("provider") == "tmdb"
                and r.get("entity") in ("tv", "movie")} - {""}
        for sid in sids:
            maps["AnimeAtlas"][sid].update(tids)
    by_work = defaultdict(set)
    for sid, row in subjects.items():
        if row.get("work_id"):
            by_work[str(row["work_id"])].add(str(sid))
    counts, conflicts = Counter(), []
    for work in catalog["works"]:
        ids = by_work.get(str(work["id"]), set())
        current = tmdb_id(work.get("tmdb"))
        if len(ids) != 1 or not current:
            continue
        sid = next(iter(ids))
        for source, mapping in maps.items():
            refs = mapping.get(sid, set())
            if not refs:
                continue
            counts[source + ":checked"] += 1
            if current not in refs:
                counts[source + ":different"] += 1
                conflicts.append({"work_id": work["id"], "bangumi_id": sid, "title": work.get("title"),
                                  "current_tmdb": current, "source": source, "reference_tmdb": sorted(refs)})
    return {"counts": dict(counts), "review": conflicts}


def main():
    p = argparse.ArgumentParser()
    for name in ("catalog", "state", "linker-repo", "index-repo", "tmdb-repo", "atlas-repo"):
        p.add_argument("--" + name, type=Path, required=True)
    a = p.parse_args()
    with gzip.open(a.catalog, "rt", encoding="utf-8") as f:
        catalog = json.load(f)
    subjects = json.loads(a.state.read_text(encoding="utf-8"))["subjects"]
    linker = json.loads(git(a.linker_repo, "show", "HEAD:data/anime_map.json"))
    index = json.loads(git(a.index_repo, "show", "HEAD:data/id-map.json"))
    tmdb_names = ["HEAD:data/" + sid + ".json" for sid in subjects if sid.isdigit()]
    atlas_tree = git(a.atlas_repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", "db/media").decode().split("\0")
    atlas_names = ["HEAD:" + name for name in atlas_tree if name.endswith(".json")]
    result = compare(catalog, subjects, linker, index,
                     (obj for _, obj in blobs(a.tmdb_repo, tmdb_names)),
                     (obj for _, obj in blobs(a.atlas_repo, atlas_names)))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
