#!/usr/bin/env python3
"""用 TMDB 整部作品评分（vote_average / vote_count）补 catalog 缺失的 ``rating``（默认 dry-run）。

- 只处理 catalog 中 ``rating`` 为空且带 ``tmdb`` id 的作品，已有评分绝不覆盖；
- ``/tv/{id}`` 404 时回退 ``/movie/{id}``（与 ``backfill_fanart_tmdb`` 一致）；
- 标题守卫复用 ``backfill_imdb_tmdb.title_ok``（规范化全等，或作品标题以 TMDB
  标题为前缀——拆季条目 TMDB 只给总条目名），年份守卫复用
  ``backfill_imdb_tmdb.year_guard``（tv 比任一分季年份，movie 比上映年，差 ≤1）；
- 同一 TMDB id 已被其它已评分作品占用时跳过（避免同一部作品的不同部分跨来源
  出现两种分数：如「非人哉 第二季」已有 Bangumi 6.9，拆出的两个部分不能写 TMDB 8.4）；
- 票数 ``vote_count`` 必须 >= ``--min-votes``（默认 5），评分必须 0 < value <= 10；
- 评分字符串统一一位小数并去掉尾部 ``.0``（8.389 -> 8.4，8 -> 8）；
- ``--apply`` 写 catalog ``rating``、作品 ``tvshow.nfo`` / ``movie.nfo`` 的空
  ``<rating>``（复用 ``backfill_rating_bangumi.set_nfo_rating``，已有非空评分不动）
  与 ``provenance/tmdb_ratings.json``（按 path 去重）。
- TMDB key 解析顺序同其它 TMDB 工具（``TMDB_API_KEY`` / ``--config`` /
  ``ANIFIN_CONFIG`` / ``/data/config.json`` 的 ``tmdb.api_key``），不打印不落盘。

用法：
  python3 tools/backfill_rating_tmdb.py [--root builtin_meta] [--config /data/config.json] \
      [--min-votes 5] [--limit N] [--workers 4] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import math
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_fanart_tmdb import BASE_URL, _detail_names, _get_json  # noqa: E402
from backfill_imdb_tmdb import _year_int, title_ok, year_guard  # noqa: E402
from backfill_rating_bangumi import nfo_for_work, set_nfo_rating  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/tmdb_ratings.json"
SOURCE = "tmdb"
DEFAULT_MIN_VOTES = 5


def fetch_card(tmdb_id, key, get_json=_get_json):
    """返回 {kind, names, seasons, year, vote_average, vote_count}；tv 404 回退 movie。"""
    q = urllib.parse.quote(str(tmdb_id), safe="")
    for kind in ("tv", "movie"):
        url = "%s/%s/%s?api_key=%s&append_to_response=external_ids&language=zh-CN" % (
            BASE_URL, kind, q, key)
        try:
            data = get_json(url)
        except RuntimeError as exc:
            if "404" in str(exc):
                continue
            raise
        if not isinstance(data, dict):
            continue
        seasons = []
        for season in data.get("seasons") or []:
            if not isinstance(season, dict):
                continue
            try:
                num = int(season.get("season_number"))
            except (TypeError, ValueError):
                continue
            try:
                count = int(season.get("episode_count"))
            except (TypeError, ValueError):
                count = None
            seasons.append({
                "season": num,
                "year": _year_int(season.get("air_date")),
                "episodes": count,
            })
        return {
            "kind": kind,
            "names": _detail_names(data),
            "seasons": seasons,
            "year": _year_int(data.get("first_air_date") or data.get("release_date")),
            "vote_average": data.get("vote_average"),
            "vote_count": data.get("vote_count"),
        }
    return None


def valid_rating(value):
    """0 < value <= 10 的有限数值，否则 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0 or num > 10:
        return None
    return num


def format_rating(value) -> str:
    """一位小数并去掉尾部 .0：8.389 -> 8.4，8 -> 8，5.5 -> 5.5。"""
    text = "%.1f" % float(value)
    return text[:-2] if text.endswith(".0") else text


def _votes(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def classify(work, card, min_votes=DEFAULT_MIN_VOTES):
    """返回 ('ok', item) 或 (跳过原因, None)。"""
    if not card:
        return "no_tmdb_entry", None
    if not title_ok(work.get("title") or "", card.get("names") or []):
        return "title_mismatch", None
    if not year_guard(work.get("year"), card):
        return "year_mismatch", None
    votes = _votes(card.get("vote_count"))
    if votes < int(min_votes):
        return "below_min_votes", None
    score = valid_rating(card.get("vote_average"))
    if score is None:
        return "bad_rating", None
    return "ok", {
        "work_id": work.get("id"),
        "title": work.get("title") or "",
        "year": work.get("year") or "",
        "path": str(work.get("path") or "").strip("/"),
        "tmdb": str(work.get("tmdb") or "").strip(),
        "tmdb_type": card.get("kind"),
        "rating": format_rating(score),
        "votes": votes,
        "source": SOURCE,
    }


def collect(root, key, get_json=_get_json, limit=0, workers=4,
            min_votes=DEFAULT_MIN_VOTES):
    root = Path(root)
    catalog = load_catalog(root)
    works = catalog.get("works") or []
    rated_tmdb = {}
    for w in works:
        tmdb = str(w.get("tmdb") or "").strip()
        if tmdb and str(w.get("rating") or "").strip():
            rated_tmdb[tmdb] = str(w.get("title") or "")
    candidates = []
    for work in works:
        rel = str(work.get("path") or "").strip("/")
        tmdb = str(work.get("tmdb") or "").strip()
        if not rel or not tmdb:
            continue
        if str(work.get("rating") or "").strip():
            continue
        candidates.append((work, rel, tmdb))
    works_missing = len(candidates)
    if limit and len(candidates) > limit * 4:
        candidates = candidates[:limit * 4]

    def job(item):
        work, rel, tmdb = item
        try:
            return work, rel, tmdb, fetch_card(tmdb, key, get_json=get_json), None
        except RuntimeError as exc:
            return work, rel, tmdb, None, str(exc)

    if workers > 1 and len(candidates) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(candidates))) as pool:
            results = list(pool.map(job, candidates))
    else:
        results = [job(item) for item in candidates]

    items, skipped, errors = [], {}, []
    for work, rel, tmdb, card, err in results:
        if err is not None:
            errors.append({"title": work.get("title"), "tmdb": tmdb, "error": err})
            continue
        if not card:
            skipped["no_tmdb_entry"] = skipped.get("no_tmdb_entry", 0) + 1
            continue
        reason, item = classify(work, card, min_votes=min_votes)
        if reason == "ok" and tmdb in rated_tmdb:
            reason = "shared_tmdb_rated"
        if reason != "ok":
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        items.append(item)
        if limit and len(items) >= limit:
            break
    return {
        "items": items,
        "count": len(items),
        "works_missing": works_missing,
        "skipped": skipped,
        "errors": errors,
    }


def apply_items(root, items):
    """写回 catalog rating 与作品 NFO（只补空缺）。"""
    root = Path(root)
    catalog = load_catalog(root)
    by_path = {str(w.get("path") or "").strip("/"): w for w in catalog.get("works") or []}
    stats = {"catalog": 0, "nfo_written": 0, "nfo_skipped": {}, "applied": []}
    for item in items:
        rel = item["path"]
        work = by_path.get(rel)
        if work is None or str(work.get("rating") or "").strip():
            continue
        work["rating"] = item["rating"]
        stats["catalog"] += 1
        nfo = nfo_for_work(root, rel)
        changed, reason = set_nfo_rating(nfo, item["rating"]) if nfo else (False, "no_nfo")
        if changed:
            stats["nfo_written"] += 1
        else:
            stats["nfo_skipped"][reason] = stats["nfo_skipped"].get(reason, 0) + 1
        stats["applied"].append(item)
    if stats["catalog"]:
        save_catalog(root, catalog)
    return stats


def merge_provenance(path, items):
    """合并写 provenance（按 path 去重）。"""
    path = Path(path)
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        rows = []
    if not isinstance(rows, list):
        rows = []
    by_path = {r.get("path"): r for r in rows if isinstance(r, dict) and r.get("path")}
    added = 0
    for item in items:
        row = {
            "path": item["path"],
            "work_id": item.get("work_id"),
            "title": item.get("title"),
            "year": item.get("year") or "",
            "tmdb": int(item["tmdb"]) if str(item["tmdb"]).isdigit() else item.get("tmdb"),
            "tmdb_type": item.get("tmdb_type"),
            "field": "rating",
            "rating": item["rating"],
            "votes": _votes(item.get("votes")),
            "source": SOURCE,
        }
        if by_path.get(item["path"]) == row:
            continue
        by_path[item["path"]] = row
        added += 1
    if added:
        out = [by_path[k] for k in sorted(by_path)]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        tmp.replace(path)
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description="用 TMDB vote_average 补 catalog 缺失 rating")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--min-votes", type=int, default=DEFAULT_MIN_VOTES)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）",
              file=sys.stderr)
        return 2
    plan = collect(args.root, key, limit=args.limit, workers=args.workers,
                   min_votes=args.min_votes)
    items = plan["items"]
    out = {
        "count": len(items),
        "works_missing": plan["works_missing"],
        "skipped": plan["skipped"],
        "errors": len(plan["errors"]),
        "items": [{"title": it["title"], "year": it["year"], "tmdb": it["tmdb"],
                   "tmdb_type": it["tmdb_type"], "rating": it["rating"],
                   "votes": it["votes"]} for it in items],
    }
    if args.apply and items:
        stats = apply_items(args.root, items)
        out["applied"] = stats["catalog"]
        out["nfo_written"] = stats["nfo_written"]
        out["nfo_skipped"] = stats["nfo_skipped"]
        out["provenance_added"] = merge_provenance(Path(args.root) / PROVENANCE,
                                                   stats["applied"])
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print("待补 %d 部（缺 rating 且有 tmdb 共 %d 部；跳过 %s；请求错误 %d）"
              % (out["count"], out["works_missing"], out["skipped"], out["errors"]))
        for it in out["items"]:
            print("  %s (%s) tmdb=%s %s → %s（%d 票）" % (
                it["title"], it["year"], it["tmdb"], it["tmdb_type"],
                it["rating"], it["votes"]))
        if args.apply and items:
            print("已回填 catalog.rating %d 条、NFO %d 个（跳过 %s）、provenance +%d"
                  % (out["applied"], out["nfo_written"], out["nfo_skipped"],
                     out["provenance_added"]))
        if plan["errors"][:10]:
            print("请求错误示例:", plan["errors"][:10])
        print("dry-run，未写盘" if not args.apply else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
