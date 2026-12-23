#!/usr/bin/env python3
"""用 media-index 数据集里的 AniList 横幅图补作品目录的 fanart.jpg（默认只读）。

匹配口径（宁缺毋滥）：
- 只处理只有 1 季的作品（多季作品标题/集数无法唯一对应到单个 AniList 条目）；
- 候选条目必须在 AniList/ Bangumi 别名里与作品标题**规范化后完全一致**
  （同时接受去掉「第 N 季」后的标题）；
- 候选年份与作品 year 完全一致、集数与分季集数完全一致；
- 多个候选都满足条件时跳过（歧义）；
- 已有 fanart.jpg 的不覆盖。

图片来源：`media-index/data/anime/<aid//1000>/<aid>/index.json` 的
`images.banner`（AniList CDN）。下载后校验 JPEG 头再原子写入作品目录。

用法：
  python3 tools/backfill_fanart.py --media-index /path/to/media-index/data
  python3 tools/backfill_fanart.py --media-index ... --apply [--limit N]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_media_index as M  # noqa: E402

DEFAULT_META_ROOT = Path(__file__).resolve().parents[1] / "builtin_meta"
UA = "Anifin-Metadata/1.0 (https://github.com/zccrs/anifin)"
MAX_BYTES = 15 * 1024 * 1024
JPEG_MAGIC = b"\xff\xd8\xff"


def candidate_names(detail: dict) -> set[str]:
    """候选条目的所有别名（规范化后，含去季号形式）。"""
    t = detail.get("titles") or {}
    b = detail.get("bangumi") or {}
    raw = [t.get("romaji"), t.get("english"), t.get("native"),
           b.get("name_cn"), b.get("name")]
    raw += list(b.get("search_names") or [])
    out: set[str] = set()
    for name in raw:
        if not name:
            continue
        out.add(M.norm_title(name))
        out.add(M.norm_title(M.strip_season(name)))
    out.discard("")
    return out


def strict_match(work: dict, season: dict, candidates: list[tuple[int, dict]]):
    """返回 (anilist_id, banner_url)，无法唯一确定时返回 None。"""
    want_title = M.norm_title(work.get("title") or "")
    want_base = M.norm_title(M.strip_season(work.get("title") or ""))
    want_year = str(work.get("year") or "").strip()
    want_eps = len(season.get("episodes") or [])
    if not want_title or not want_year or want_eps <= 0:
        return None
    hits = []
    for aid, detail in candidates:
        names = candidate_names(detail)
        if want_title not in names and want_base not in names:
            continue
        if str(detail.get("season_year") or "").strip() != want_year:
            continue
        try:
            if int(detail.get("episodes") or 0) != want_eps:
                continue
        except (TypeError, ValueError):
            continue
        banner = ((detail.get("images") or {}).get("banner") or "").strip()
        if not banner:
            continue
        hits.append((int(aid), banner))
    if len({aid for aid, _ in hits}) != 1:
        return None
    return hits[0]


def build_plan(meta_root: Path, media_index: Path) -> list[dict]:
    catalog = M.load_catalog(meta_root)
    by_name = M.build_candidate_index(media_index)
    plan = []
    for work in catalog.get("works") or []:
        rel = work.get("path") or ""
        if not rel:
            continue
        work_dir = meta_root / rel
        if (work_dir / "fanart.jpg").exists():
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            continue
        season = seasons[0]
        key = M.norm_title(M.strip_season(work.get("title") or ""))
        matched = strict_match(work, season, by_name.get(key) or [])
        if not matched:
            continue
        aid, banner = matched
        plan.append({"id": work.get("id") or "", "title": work.get("title") or "",
                     "year": str(work.get("year") or ""), "path": rel,
                     "anilist": aid, "banner": banner})
    return plan


def fetch_bytes(url: str, timeout: int = 30) -> bytes:
    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("image too large")
            return data
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise RuntimeError(str(last_err))


def save_fanart(work_dir: Path, banner_url: str, fetch=fetch_bytes) -> int:
    """下载并写入 fanart.jpg；返回写入字节数，校验失败返回 0。"""
    dest = work_dir / "fanart.jpg"
    if dest.exists():
        return 0
    try:
        data = fetch(banner_url)
    except Exception:
        return 0
    if not data or not data.startswith(JPEG_MAGIC):
        return 0
    tmp = dest.with_name("fanart.jpg.part")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return len(data)


def apply_plan(meta_root: Path, plan: list[dict], workers: int = 4, limit: int = 0,
               fetch=fetch_bytes) -> dict:
    items = plan[:limit] if limit and limit > 0 else plan
    stats = {"planned": len(items), "written": 0, "bytes": 0, "failed": 0}
    if not items:
        return stats

    def job(item):
        return item, save_fanart(meta_root / item["path"], item["banner"], fetch=fetch)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(job, it) for it in items]
        for fut in as_completed(futs):
            item, written = fut.result()
            if written:
                stats["written"] += 1
                stats["bytes"] += written
            else:
                stats["failed"] += 1
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=DEFAULT_META_ROOT)
    ap.add_argument("--media-index", type=Path,
                    default=Path("/home/abc/.hermes/workspace/datasets/media-index/data"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    plan = build_plan(args.meta_root, args.media_index)
    if args.apply:
        stats = apply_plan(args.meta_root, plan, workers=args.workers, limit=args.limit)
    else:
        shown = plan[:args.limit] if args.limit and args.limit > 0 else plan
        stats = {"planned": len(plan), "written": 0, "failed": 0,
                 "sample": [{"title": x["title"], "year": x["year"],
                             "anilist": x["anilist"]} for x in shown[:20]]}
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print("fanart 待补：%d 部；写入 %d 张 / %d 字节；失败 %d" % (
            stats.get("planned", 0), stats.get("written", 0),
            stats.get("bytes", 0), stats.get("failed", 0)))
        for it in stats.get("sample") or []:
            print("  - %s (%s) anilist=%s" % (it["title"], it["year"], it["anilist"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
