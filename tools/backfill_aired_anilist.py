#!/usr/bin/env python3
"""用 AniList ``airingSchedule``（每集 ``airingAt``）补 catalog 缺失的分集 ``aired``（默认 dry-run）。

背景：TMDB / media-index 两条播出日期来源都已跑尽，仍有 3,295 集 / 277 部缺 ``aired``。
AniList 的 ``Media.airingSchedule.nodes[]`` 带每集播出时间戳（``episode`` + ``airingAt``），
是第三条独立来源；实测其中 6 部能与 catalog 已有日期对上，3 部逐集一致、可安全补齐。

严格口径（任一不满足即整部跳过，宁缺毋滥）：

1. 只补 catalog 中 ``aired`` 为空的分集，**绝不覆盖**已有日期；
2. 只处理 catalog 恰好 1 个季的作品（多季跳过）；
3. AniList 条目只经 media-index ``id-map.json`` 解析：
   - 作品 ``tmdb`` 精确相等且 ``confidence`` 属 MAPPED/HIGH/MEDIUM；
   - 或 ``automation/bangumi-state.json`` 的 subject 精确相等且
     ``bangumi_confidence`` 属 STRONG/OVERRIDE；
   两种途径合起来命中多个 AniList 条目按歧义跳过；**不做标题猜测**；
4. ``provenance/tmdb_season_offset_fixes.json`` 里的作品跳过（季/集号有意错开）；
5. AniList ``episodes`` 必须非 0 且等于该季分集数（防止串到别的季/总集篇）；
6. ``airingAt`` 按 **JST（UTC+9，日本动画播出日口径）** 转 ``YYYY-MM-DD``；
7. 一致性校验：
   - 已有 ``aired`` 的集，AniList 也有日期时必须逐集相同（**有冲突整部跳过**）；
   - 双方一致（agreement）的集数须 >= ``--min-agree``（默认 1）——没对上的不说话；
   - 合并后按集号非降序（乱序整部跳过）；
   - 日期年份与作品 ``year`` 相差 <= 1；
   - 不写未来日期（> ``--today`` 的集丢弃并计入 ``skipped_future``）。

只写 ``catalog.json.gz`` 的 ``aired`` 字段与 ``provenance/anilist_aired.json``；
分集 NFO 的 ``<aired>`` 由 ``tools/sync_episode_nfo_plots.py --apply`` 从 catalog 同步。

用法：
  python3 tools/backfill_aired_anilist.py [--root builtin_meta] \\
      [--media-index /path/to/media-index/data] [--limit N] [--min-agree 1] \\
      [--today YYYY-MM-DD] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import gzip
import json
import shutil
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import anilist_http  # noqa: E402
from backfill_episode_plots_tmdb import offset_fixed_paths  # noqa: E402

DEFAULT_MEDIA_INDEX = "/home/abc/.hermes/workspace/datasets/media-index/data"
BATCH = 50
JST = timezone(timedelta(hours=9))
STRONG_CONF = {"STRONG", "OVERRIDE"}
TMDB_CONF = {"MAPPED", "HIGH", "MEDIUM"}
PROVENANCE = "provenance/anilist_aired.json"
SOURCE = "anilist"

QUERY = (
    "query($ids:[Int]){Page(perPage:%d){media(id_in:$ids,type:ANIME){"
    "id episodes airingSchedule{nodes{episode airingAt}}}}}"
) % BATCH


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((Path(meta_root) / "catalog.json.gz").read_bytes()))


def save_catalog(meta_root: Path, catalog: dict) -> None:
    raw = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (Path(meta_root) / "catalog.json.gz").write_bytes(gzip.compress(raw, mtime=0))


def load_id_map(media_index: Path) -> dict:
    p = Path(media_index) / "id-map.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def load_work_subjects(meta_root: Path) -> dict:
    p = Path(meta_root) / "automation" / "bangumi-state.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    subs = data.get("subjects") if isinstance(data, dict) else None
    out = {}
    if isinstance(subs, dict):
        for subject, row in subs.items():
            if isinstance(row, dict) and row.get("work_id"):
                out[str(row["work_id"])] = str(subject)
    return out


def build_lookups(id_map: dict):
    """{tmdb: {anilist ids}} / {bangumi subject: {anilist ids}}（按置信度过滤）。"""
    by_tmdb: dict = defaultdict(set)
    by_bgm: dict = defaultdict(set)
    for aid, rec in (id_map or {}).items():
        if not str(aid).isdigit() or not isinstance(rec, dict):
            continue
        n = int(aid)
        tmdb = rec.get("tmdb")
        if tmdb not in (None, "") and str(rec.get("confidence") or "") in TMDB_CONF:
            by_tmdb[str(tmdb)].add(n)
        bgm = rec.get("bangumi")
        if bgm not in (None, "") and str(rec.get("bangumi_confidence") or "") in STRONG_CONF:
            by_bgm[str(bgm)].add(n)
    return by_tmdb, by_bgm


def anilist_for_work(work, by_tmdb, by_bgm, subjects):
    """返回 (anilist_id, via) 或 (None, 跳过原因)。"""
    aids = set()
    tmdb = work.get("tmdb")
    if tmdb not in (None, ""):
        aids |= by_tmdb.get(str(tmdb), set())
    subj = subjects.get(str(work.get("id") or ""))
    if subj:
        aids |= by_bgm.get(subj, set())
    if not aids:
        return None, "no_mapping"
    if len(aids) > 1:
        return None, "ambiguous"
    aid = next(iter(aids))
    return aid, ("tmdb" if tmdb not in (None, "") and aid in by_tmdb.get(str(tmdb), set()) else "bangumi")


def jst_date(ts) -> str:
    """airingAt（unix 秒）→ JST 口径的 YYYY-MM-DD；非法返回空串。"""
    try:
        n = int(ts)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    try:
        return datetime.fromtimestamp(n, JST).strftime("%Y-%m-%d")
    except (OverflowError, OSError, ValueError):
        return ""


def parse_nodes(media) -> dict:
    """{集号: YYYY-MM-DD}（同集号取第一个有效节点）。"""
    out = {}
    sched = (media or {}).get("airingSchedule") or {}
    for node in sched.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        try:
            num = int(node.get("episode"))
        except (TypeError, ValueError):
            continue
        if num <= 0 or num in out:
            continue
        d = jst_date(node.get("airingAt"))
        if d:
            out[num] = d
    return out


def _year_int(value) -> int:
    try:
        return int(str(value or "").strip()[:4])
    except (TypeError, ValueError):
        return 0


def evaluate(work, season, media, today: date, min_agree: int = 1) -> tuple:
    """校验单个作品，返回 (fills, reason, stats)。

    fills = [(ep, 'YYYY-MM-DD'), ...]；reason 为空表示可补。
    """
    episodes = season.get("episodes") or []
    if not episodes:
        return [], "no_episodes", {}
    total = len(episodes)
    media_eps = (media or {}).get("episodes")
    try:
        media_eps = int(media_eps or 0)
    except (TypeError, ValueError):
        media_eps = 0
    if media_eps != total:
        return [], "episodes_mismatch", {"media_episodes": media_eps, "catalog_episodes": total}
    dates = parse_nodes(media)
    if not dates:
        return [], "no_schedule", {}
    existing = {}
    for ep in episodes:
        try:
            num = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        value = str(ep.get("aired") or "").strip()
        if value:
            existing[num] = value
    conflicts = [num for num, val in existing.items()
                 if num in dates and dates[num] != val]
    if conflicts:
        return [], "conflict", {"conflicts": sorted(conflicts)[:10]}
    agree = [num for num, val in existing.items() if dates.get(num) == val]
    if len(agree) < max(1, int(min_agree)):
        return [], "no_agree", {"agree": len(agree)}
    work_year = _year_int(work.get("year"))
    fills, skipped_future, skipped_year = [], 0, 0
    for ep in episodes:
        if str(ep.get("aired") or "").strip():
            continue
        try:
            num = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        d = dates.get(num)
        if not d:
            continue
        try:
            dd = date.fromisoformat(d)
        except ValueError:
            continue
        if dd > today:
            skipped_future += 1
            continue
        if work_year and abs(dd.year - work_year) > 1:
            skipped_year += 1
            continue
        fills.append((num, d))
    if not fills:
        return [], "no_fill", {"skipped_future": skipped_future, "skipped_year": skipped_year}
    # 合并后按集号非降序（已有一致项 + 新补）
    timeline = dict(existing)
    timeline.update({num: d for num, d in fills})
    seq = [timeline[num] for num in sorted(timeline)]
    if any(seq[i] > seq[i + 1] for i in range(len(seq) - 1)):
        return [], "out_of_order", {"fills": len(fills)}
    return fills, "", {"agree": len(agree), "skipped_future": skipped_future,
                       "skipped_year": skipped_year}


def fetch_media(ids, post_json=None, batch=BATCH, errors=None):
    """批量取 AniList 条目（返回 {id: media}）；单批失败记入 errors 并继续。"""
    post = post_json or (lambda payload: anilist_http.post_graphql(payload))
    out = {}
    ids = [int(i) for i in ids]
    for i in range(0, len(ids), max(1, batch)):
        chunk = ids[i:i + max(1, batch)]
        try:
            data = post({"query": QUERY, "variables": {"ids": chunk}})
        except RuntimeError as exc:
            if errors is None:
                raise
            errors.append({"ids": chunk, "error": str(exc)})
            continue
        page = ((data or {}).get("data") or {}).get("Page") or {}
        for item in page.get("media") or []:
            if isinstance(item, dict) and item.get("id") is not None:
                out[int(item["id"])] = item
    return out


def plan(meta_root: Path, media_index: Path, today: date | None = None,
         min_agree: int = 1, limit: int = 0, media_fn=None) -> dict:
    """扫描 catalog，返回可补条目（不写盘）。"""
    meta_root = Path(meta_root)
    catalog = load_catalog(meta_root)
    by_tmdb, by_bgm = build_lookups(load_id_map(media_index))
    subjects = load_work_subjects(meta_root)
    skip_paths = offset_fixed_paths(meta_root)
    today = today or date.today()

    stats = defaultdict(int)
    pending = []
    for work in catalog.get("works") or []:
        seasons = work.get("seasons") or []
        if not any(str(ep.get("aired") or "").strip() == ""
                   for s in seasons for ep in (s.get("episodes") or [])):
            continue
        if len(seasons) != 1:
            stats["skipped_multi_season"] += 1
            continue
        season = seasons[0]
        rel = str(work.get("path") or "").strip("/")
        if rel and rel in skip_paths:
            stats["skipped_offset_fixed"] += 1
            continue
        aid, via = anilist_for_work(work, by_tmdb, by_bgm, subjects)
        if not aid:
            stats["skipped_" + via] += 1
            continue
        stats["works_mapped"] += 1
        pending.append((work, season, aid, via))

    if limit and limit > 0:
        pending = pending[:limit]
    ids = sorted({aid for _, _, aid, _ in pending})
    errors: list = []
    getter = media_fn or (lambda xs: fetch_media(xs, errors=errors))
    media_by_id = getter(ids) if ids else {}

    items = []
    for work, season, aid, via in pending:
        media = media_by_id.get(aid)
        if not media:
            stats["skipped_no_media"] += 1
            continue
        fills, reason, extra = evaluate(work, season, media, today, min_agree)
        if reason:
            stats["skipped_" + reason] += 1
            continue
        items.append({
            "work_id": work.get("id"), "title": work.get("title"),
            "path": work.get("path"), "year": work.get("year"),
            "anilist": aid, "via": via, "season": season.get("season"),
            "agreed": extra.get("agree", 0),
            "episodes": [{"ep": num, "aired": d} for num, d in fills],
        })
        stats["stats_future"] += extra.get("skipped_future", 0)
        stats["stats_year"] += extra.get("skipped_year", 0)

    return {
        "items": items,
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "stats": dict(stats),
        "errors": errors,
    }


def apply_plan(meta_root: Path, items: list, written_rows: list | None = None) -> int:
    meta_root = Path(meta_root)
    catalog = load_catalog(meta_root)
    by_id = {str(w.get("id")): w for w in (catalog.get("works") or [])}
    written = 0
    for it in items:
        work = by_id.get(str(it.get("work_id")))
        if not work:
            continue
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            continue
        season = seasons[0]
        ep_map = {}
        for ep in season.get("episodes") or []:
            try:
                ep_map[int(ep.get("ep"))] = ep
            except (TypeError, ValueError):
                continue
        for fill in it.get("episodes") or []:
            ep = ep_map.get(int(fill["ep"]))
            if ep is None or str(ep.get("aired") or "").strip():
                continue
            ep["aired"] = fill["aired"]
            written += 1
            if written_rows is not None:
                written_rows.append({
                    "path": it.get("path"),
                    "anilist": it.get("anilist"),
                    "season": season.get("season"),
                    "episode": int(fill["ep"]),
                    "aired": fill["aired"],
                })
    if written:
        save_catalog(meta_root, catalog)
    return written


def merge_provenance(path: Path, rows: list) -> int:
    """把本轮补齐记录并入 provenance JSON（按 path/season/episode 去重）。"""
    path = Path(path)
    try:
        existing = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        existing = []
    if not isinstance(existing, list):
        existing = []
    seen = {(r.get("path"), r.get("season"), r.get("episode"))
            for r in existing if isinstance(r, dict)}
    added = 0
    for row in rows:
        key = (row.get("path"), row.get("season"), row.get("episode"))
        if key in seen or not row.get("path"):
            continue
        seen.add(key)
        existing.append({
            "path": row.get("path"),
            "anilist": row.get("anilist"),
            "season": row.get("season"),
            "episode": row.get("episode"),
            "aired": row.get("aired"),
            "source": SOURCE,
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return added


def backup_files(meta_root: Path, stamp: str | None = None) -> Path:
    """备份 catalog 与 provenance 到 <root>/../backfill-aired-anilist-backup-<ts>/。"""
    meta_root = Path(meta_root)
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    dest = meta_root.parent / ("backfill-aired-anilist-backup-" + stamp)
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(meta_root / "catalog.json.gz", dest / "catalog.json.gz")
    prov = meta_root / PROVENANCE
    if prov.is_file():
        (dest / "anilist_aired.json").write_text(prov.read_text(encoding="utf-8"), encoding="utf-8")
    return dest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--media-index", type=Path, default=Path(DEFAULT_MEDIA_INDEX))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--min-agree", type=int, default=1)
    ap.add_argument("--today", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    today = date.fromisoformat(args.today) if args.today else date.today()
    result = plan(args.root, args.media_index, today=today, min_agree=args.min_agree,
                  limit=args.limit)
    items = result["items"]
    rows: list = []
    written = 0
    backup = ""
    if args.apply and items:
        backup = str(backup_files(args.root))
        written = apply_plan(args.root, items, rows)
    prov_added = merge_provenance(args.root / PROVENANCE, rows) if rows else 0
    out = {
        "works": len(items),
        "count": sum(len(it["episodes"]) for it in items),
        "applied": written,
        "provenance_added": prov_added,
        "backup": backup,
        "dry_run": not args.apply,
        "stats": result["stats"],
        "errors": result["errors"],
        "samples": [
            {"work": it["title"], "year": it["year"], "anilist": it["anilist"],
             "via": it["via"], "agreed": it["agreed"],
             "episodes": [(x["ep"], x["aired"]) for x in it["episodes"][:4]]}
            for it in items[:8]
        ],
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        st = out["stats"]
        print("待补 %d 部 / %d 集（映射 %d 部、无映射 %d、歧义 %d、多季 %d、偏移跳过 %d、"
              "无排期 %d、日期冲突 %d、无一致 %d、集数不符 %d、乱序 %d、无新集 %d；请求错误 %d），%s" % (
                  out["works"], out["count"], st.get("works_mapped", 0),
                  st.get("skipped_no_mapping", 0), st.get("skipped_ambiguous", 0),
                  st.get("skipped_multi_season", 0), st.get("skipped_offset_fixed", 0),
                  st.get("skipped_no_schedule", 0), st.get("skipped_conflict", 0),
                  st.get("skipped_no_agree", 0), st.get("skipped_episodes_mismatch", 0),
                  st.get("skipped_out_of_order", 0), st.get("skipped_no_fill", 0),
                  len(out["errors"]),
                  "已写入 %d 集 / provenance +%d（备份 %s）" % (written, prov_added, backup)
                  if args.apply else "dry-run 未写入"))
        for s in out["samples"]:
            print("  %s (%s) anilist=%s via=%s agree=%d %s" % (
                s["work"], s["year"], s["anilist"], s["via"], s["agreed"], s["episodes"]))


if __name__ == "__main__":
    main()
