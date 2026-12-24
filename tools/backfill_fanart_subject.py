#!/usr/bin/env python3
"""用作品已绑定的 Bangumi subject 经 media-index id-map 补 fanart.jpg（默认 dry-run）。

与 `backfill_fanart.py`（按标题全等匹配 AniList 条目）互补：这里走
`automation/bangumi-state.json` 里已绑定到作品的 subject，经 media-index 的
`id-map.json`（AniList ↔ Bangumi 映射，且要求 `bangumi_confidence == STRONG`）
反查唯一的 AniList 条目，取其 `images.banner` 下载写入作品目录 `fanart.jpg`。

严格口径（任一不满足即跳过，宁缺毋滥）：
1. 作品目录已有 `fanart.jpg` 不覆盖；
2. 只处理单季作品（`len(seasons) == 1`）；
3. 作品只绑定**一个** Bangumi subject；
4. 该 subject 在 id-map 里只对应**一个** STRONG 置信度的 AniList 条目；
5. 条目 `index.json` 存在且 `images.banner` 为 `*.anilist.co` 的 https URL；
6. 标题兼容守卫（复用 `backfill_rating_bangumi.title_compatible`），条目
   AniList/Bangumi 标题或别名至少与作品标题规范化相等 / 包含 / token 相等 / LCS >= 6；
7. 条目 `season_year` 与作品 `year` 相差 <= 1；
8. 条目 `episodes` 非空且作品 `episodes > 0` 时要求 作品集数 <= 条目集数
   （在播作品 catalog 只记已播集数，条目记整季集数）。

写入（仅 `--apply`）：下载校验 JPEG 魔数后原子写入 `<作品目录>/fanart.jpg`，
并记录 `provenance/media_index_fanart.json`（按 path 去重）。

用法：
  python3 tools/backfill_fanart_subject.py [--meta-root builtin_meta] \
      [--media-index /path/to/media-index/data] [--apply] [--limit N]
      [--workers N] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import import_media_index as M  # noqa: E402
from backfill_fanart import fetch_bytes, save_fanart  # noqa: E402
from backfill_rating_bangumi import title_compatible  # noqa: E402

DEFAULT_META_ROOT = HERE.parent / "builtin_meta"
DEFAULT_MEDIA_INDEX = Path("/home/abc/.hermes/workspace/datasets/media-index/data")
PROVENANCE = "provenance/media_index_fanart.json"
STRONG_CONFIDENCE = {"STRONG", "OVERRIDE"}


def load_subjects(meta_root: Path) -> dict[str, list[str]]:
    """work_id -> 绑定的 subject id 列表（同 work 多 subject 也保留，供跳过判断）。"""
    p = meta_root / "automation" / "bangumi-state.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, list[str]] = {}
    for subj, info in (data.get("subjects") or {}).items():
        if not isinstance(info, dict):
            continue
        wid = info.get("work_id")
        if wid:
            out.setdefault(str(wid), []).append(str(subj))
    return out


def build_reverse_map(media_index: Path) -> dict[str, list[str]]:
    """Bangumi subject -> [AniList id]，只收 STRONG/OVERRIDE 置信度映射。"""
    try:
        idmap = json.loads((media_index / "id-map.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rev: dict[str, list[str]] = {}
    for aid, info in idmap.items():
        if not isinstance(info, dict):
            continue
        subj = info.get("bangumi")
        if not subj:
            continue
        if info.get("bangumi_confidence") not in STRONG_CONFIDENCE:
            continue
        rev.setdefault(str(subj), []).append(str(aid))
    return rev


def entry_names(detail: dict) -> list[str]:
    t = detail.get("titles") or {}
    b = detail.get("bangumi") or {}
    names = [t.get("romaji"), t.get("english"), t.get("native"),
             b.get("name_cn"), b.get("name")]
    names += list(b.get("search_names") or [])
    return [str(n) for n in names if n]


def banner_url_ok(url) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "anilist.co" or host.endswith(".anilist.co"))


def load_index_entry(media_index: Path, aid: str) -> dict | None:
    try:
        aid_int = int(aid)
    except (TypeError, ValueError):
        return None
    p = media_index / "anime" / str(aid_int // 1000) / str(aid_int) / "index.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def year_compatible(work_year, entry_year) -> bool:
    try:
        return abs(int(work_year) - int(entry_year)) <= 1
    except (TypeError, ValueError):
        return False


def episodes_compatible(work_eps, entry_eps) -> bool:
    try:
        we = int(work_eps or 0)
    except (TypeError, ValueError):
        we = 0
    if entry_eps is None:
        return True
    try:
        ie = int(entry_eps)
    except (TypeError, ValueError):
        return False
    if we <= 0:
        return True
    return we <= ie


def select(work: dict, work_dir: Path, subjects: dict, reverse: dict,
           media_index: Path) -> tuple[dict | None, str]:
    """返回 (候选 dict | None, 跳过原因)。跳过原因空串表示选中。"""
    if (work_dir / "fanart.jpg").exists():
        return None, "has_fanart"
    seasons = work.get("seasons") or []
    if len(seasons) != 1:
        return None, "multi_season"
    subs = subjects.get(str(work.get("id") or "")) or []
    if not subs:
        return None, "no_subject"
    if len(subs) != 1:
        return None, "multi_subject"
    subject = subs[0]
    aids = reverse.get(subject) or []
    if not aids:
        return None, "no_mapping"
    if len(aids) != 1:
        return None, "ambiguous_mapping"
    aid = aids[0]
    detail = load_index_entry(media_index, aid)
    if not isinstance(detail, dict):
        return None, "missing_entry"
    banner = ((detail.get("images") or {}).get("banner") or "")
    if not banner:
        return None, "no_banner"
    if not banner_url_ok(banner):
        return None, "bad_banner_url"
    if not title_compatible(work.get("title") or "", entry_names(detail)):
        return None, "title_mismatch"
    if not year_compatible(work.get("year"), detail.get("season_year")):
        return None, "year_mismatch"
    if not episodes_compatible(work.get("episodes"), detail.get("episodes")):
        return None, "episode_conflict"
    return {
        "id": str(work.get("id") or ""),
        "title": work.get("title") or "",
        "year": str(work.get("year") or ""),
        "path": work.get("path") or "",
        "subject": subject,
        "anilist": int(aid),
        "banner": banner.strip(),
    }, ""


def build_plan(meta_root: Path, media_index: Path) -> tuple[list[dict], Counter]:
    catalog = M.load_catalog(meta_root)
    subjects = load_subjects(meta_root)
    reverse = build_reverse_map(media_index)
    plan: list[dict] = []
    skips: Counter = Counter()
    for work in catalog.get("works") or []:
        rel = work.get("path") or ""
        if not rel:
            skips["no_path"] += 1
            continue
        item, reason = select(work, meta_root / rel, subjects, reverse, media_index)
        if item is None:
            skips[reason] += 1
        else:
            plan.append(item)
    return plan, skips


def load_provenance(meta_root: Path) -> list[dict]:
    p = meta_root / PROVENANCE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        data = data.get("records") or []
    return [r for r in data if isinstance(r, dict) and r.get("path")]


def write_provenance(meta_root: Path, existing: list[dict], new_rows: list[dict]) -> int:
    by_path = {str(r["path"]): r for r in existing}
    for row in new_rows:
        by_path[str(row["path"])] = row
    records = [by_path[k] for k in sorted(by_path)]
    p = meta_root / PROVENANCE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"source": "media-index", "records": records},
                              ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(p)
    return len(records)


def apply_plan(meta_root: Path, plan: list[dict], workers: int = 4, limit: int = 0,
               fetch=fetch_bytes) -> dict:
    items = plan[:limit] if limit and limit > 0 else plan
    stats = {"planned": len(items), "written": 0, "bytes": 0, "failed": 0}
    if not items:
        return stats
    rows: list[dict] = []

    def job(item):
        size = save_fanart(meta_root / item["path"], item["banner"], fetch=fetch)
        return item, size

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(job, it) for it in items]
        for fut in as_completed(futs):
            item, size = fut.result()
            if size:
                stats["written"] += 1
                stats["bytes"] += size
                rows.append({
                    "path": item["path"], "work_id": item["id"],
                    "title": item["title"], "year": item["year"],
                    "subject": item["subject"], "anilist": item["anilist"],
                    "banner": item["banner"], "bytes": size,
                    "source": "media-index",
                })
            else:
                stats["failed"] += 1
    if rows:
        existing = load_provenance(meta_root)
        stats["provenance"] = write_provenance(meta_root, existing, rows)
    return stats


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=DEFAULT_META_ROOT)
    ap.add_argument("--media-index", type=Path, default=DEFAULT_MEDIA_INDEX)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    plan, skips = build_plan(args.meta_root, args.media_index)
    if args.apply:
        stats = apply_plan(args.meta_root, plan, workers=args.workers, limit=args.limit)
    else:
        shown = plan[:args.limit] if args.limit and args.limit > 0 else plan
        stats = {"planned": len(plan), "written": 0, "failed": 0,
                 "skips": dict(skips),
                 "sample": [{"title": x["title"], "year": x["year"],
                             "subject": x["subject"], "anilist": x["anilist"]}
                            for x in shown[:20]]}
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print("fanart(subject) 待补：%d 部；写入 %d 张 / %d 字节；失败 %d" % (
            stats.get("planned", 0), stats.get("written", 0),
            stats.get("bytes", 0), stats.get("failed", 0)))
        if stats.get("skips"):
            print("  跳过：" + ", ".join("%s=%d" % kv for kv in sorted(skips.items())))
        for it in stats.get("sample") or []:
            print("  - %s (%s) subject=%s anilist=%s" % (
                it["title"], it["year"], it["subject"], it["anilist"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
