#!/usr/bin/env python3
"""Project open-ani/bangumi-tmdb data into a compact local lookup index.

The upstream repository maps Bangumi subjects/episodes to TMDB targets.
We only keep the fields needed by Anifin matching:
  {bangumi_id: {"targets": [...], "rules": [...]}}
and (optional) episode id mapping when --episodes is given.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def project_subject(d: dict) -> dict:
    out = {"bangumiId": d.get("bangumiId")}
    targets = []
    for t in d.get("targets") or []:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        x = {"type": t.get("type") or "tv", "id": t.get("id")}
        if t.get("season") is not None:
            x["season"] = t["season"]
        targets.append(x)
    if targets:
        out["targets"] = targets
    rules = []
    for r in d.get("rules") or []:
        if not isinstance(r, dict):
            continue
        keep = {k: r.get(k) for k in ("bangumiType", "start", "end", "episodeStart",
                                      "season", "tmdbId") if r.get(k) is not None}
        if keep:
            rules.append(keep)
    if rules:
        out["rules"] = rules
    return out


def build(data_dir: Path):
    result = {}
    for p in sorted(data_dir.glob("*.json")):
        if p.name.startswith("."):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        bid = d.get("bangumiId") or p.stem
        item = project_subject(d)
        item["bangumiId"] = bid
        result[str(bid)] = item
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    idx = build(args.data_dir)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(idx, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {len(idx)} subjects -> {args.out}")


if __name__ == "__main__":
    main()
