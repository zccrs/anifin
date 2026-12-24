#!/usr/bin/env python3
"""用 TMDB 分集评分（vote_average）补 catalog 缺失的分集 ``rating``。

背景：catalog 里还有 7,700+ 集没有分集评分（14,091 / 25,753），而已有分集评分
正是来源于 TMDB 分集页（episode NFO 的 ``<rating>``）。本脚本按「分集播出日期
锚点」把 catalog 缺评分的集对到正确的 TMDB 季/集，取 ``vote_average`` 回填。

口径（与 backfill_episode_plots_tmdb 保持一致，宁缺毋滥）：
- 只处理已有 ``tmdb`` id、对应分集 ``rating`` 为空的作品；
- 不按「作品季号 == TMDB 季号」硬套：用 catalog 分集 ``aired`` ↔ TMDB
  ``air_date`` 锚定到对应 TMDB 季（至少 1 集日期完全相同才采用整季）；
  日期相同有多集时，只有集数一致才按集号顺序对应；
- TMDB 分集必须有 ``vote_count >= --min-votes``（默认 5 票，票数太少的评分
  噪声太大）且 ``0 < vote_average <= 10`` 才采用；
- 评分格式与 catalog 既有值一致（``%.1f`` 去掉末尾 ``.0``，如 8 / 8.4）；
- 只补空缺，已有 ``rating`` 的集绝不覆盖；
- 默认 dry-run；``--apply`` 写 catalog.json.gz、分集 NFO 的 ``<rating>``
  （NFO 已有非空评分不动）与 ``provenance/tmdb_episode_ratings.json``。

API key 解析顺序与其它 TMDB 工具一致（``TMDB_API_KEY`` → ``--config`` /
``ANIFIN_CONFIG`` / ``/data/config.json`` 的 ``tmdb.api_key``），key 只用于请求，
不打印、不写入日志或元数据文件。

用法：
  python3 tools/backfill_episode_ratings_tmdb.py [--root builtin_meta] \\
      [--config /data/config.json] [--min-votes 5] [--limit N] [--workers 4] \\
      [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import sys
import urllib.parse
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import find_meta_nfo, load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import (  # noqa: E402
    BASE_URL, _get_json, candidate_seasons, choose_tmdb_season, fetch_detail,
)
from backfill_rating_bangumi import set_nfo_rating, valid_score  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/tmdb_episode_ratings.json"
SOURCE = "tmdb"
DEFAULT_MIN_VOTES = 5


def fetch_season(tmdb_id, season_no, key, get_json=_get_json):
    url = "%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""),
        urllib.parse.quote(str(season_no), safe=""), key)
    return get_json(url)


def parse_ratings(payload):
    """TMDB 季 payload → [(ep, air_date, (vote_average, vote_count))]。"""
    out = []
    for ep in (payload or {}).get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        try:
            ep_no = int(ep.get("episode_number"))
        except (TypeError, ValueError):
            continue
        try:
            avg = float(ep.get("vote_average") or 0)
        except (TypeError, ValueError):
            avg = 0.0
        try:
            votes = int(ep.get("vote_count") or 0)
        except (TypeError, ValueError):
            votes = 0
        out.append((ep_no, str(ep.get("air_date") or "").strip()[:10], (avg, votes)))
    out.sort(key=lambda x: x[0])
    return out


def catalog_season_episodes(season):
    """catalog 季 → [(ep, aired, missing_rating)]。"""
    out = []
    for ep in (season or {}).get("episodes") or []:
        try:
            ep_no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        out.append((ep_no, str(ep.get("aired") or "").strip()[:10],
                    not str(ep.get("rating") or "").strip()))
    return out


def format_rating(num) -> str:
    """0<num<=10 的评分 → catalog 既有格式（1 位小数，去掉 .0）。"""
    text = "%.1f" % float(num)
    return text[:-2] if text.endswith(".0") else text


def match_episode_info(cat_eps, tmdb_eps):
    """catalog 缺评分集 → 对应的 TMDB 分集 (vote_average, vote_count)。"""
    if not tmdb_eps:
        return {}
    by_date = defaultdict(list)
    by_ep = {}
    for ep, air, info in tmdb_eps:
        by_ep[ep] = info
        if air:
            by_date[air].append((ep, info))
    equal_count = len(tmdb_eps) == len(cat_eps)
    out = {}
    for ep, aired, missing in cat_eps:
        if not missing:
            continue
        info = None
        if aired and aired in by_date:
            cands = by_date[aired]
            if len(cands) == 1:
                info = cands[0][1]
            elif equal_count:
                info = by_ep.get(ep)
        elif not aired and equal_count:
            info = by_ep.get(ep)
        if info:
            out[ep] = info
    return out


def map_missing_ratings(cat_eps, tmdb_eps, min_votes=DEFAULT_MIN_VOTES):
    """把 catalog 缺评分的集映射到 TMDB 评分，返回 {ep: rating_str}。"""
    out = {}
    for ep, info in match_episode_info(cat_eps, tmdb_eps).items():
        avg, votes = info
        if int(votes) < int(min_votes):
            continue
        num = valid_score(avg)
        if num is None:
            continue
        out[ep] = format_rating(num)
    return out


def collect(root, key, catalog=None, limit=0, workers=4,
            min_votes=DEFAULT_MIN_VOTES, detail_fn=None, season_fn=None):
    """扫描 catalog，返回可补评分条目（不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    detail_fn = detail_fn or (lambda tid: fetch_detail(tid, key))
    season_fn = season_fn or (lambda tid, sn: fetch_season(tid, sn, key))

    works = []
    for work in catalog.get("works") or []:
        tmdb = str(work.get("tmdb") or "").strip()
        if not tmdb:
            continue
        rel = str(work.get("path") or "").strip("/")
        if not rel:
            continue
        seasons = []
        for season in work.get("seasons") or []:
            try:
                sn = int(season.get("season") or 1)
            except (TypeError, ValueError):
                continue
            eps = catalog_season_episodes(season)
            if any(miss for _, _, miss in eps):
                seasons.append((sn, eps))
        if seasons:
            works.append((work, rel, tmdb, seasons))
    if limit and len(works) > limit:
        works = works[:limit]

    def process(item):
        work, rel, tmdb, seasons = item
        try:
            detail = detail_fn(tmdb)
        except RuntimeError as exc:
            # 404 = 该 id 是电影/无 TV 条目，不算失败
            if "404" in str(exc):
                return None, []
            return None, [{"work": work.get("title"), "error": str(exc)}]
        items, errors = [], []
        for sn, eps in seasons:
            cand_nos = candidate_seasons(detail, eps, sn)
            payloads = {}
            for sno in cand_nos:
                try:
                    payloads[sno] = parse_ratings(season_fn(tmdb, sno))
                except RuntimeError as exc:
                    errors.append({"work": work.get("title"), "season": sn,
                                   "tmdb_season": sno, "error": str(exc)})
            picked = choose_tmdb_season(eps, payloads, sn)
            if picked is None:
                continue
            tno, teps = picked
            resolved = match_episode_info(eps, teps)
            for ep_no, rating in sorted(map_missing_ratings(eps, teps, min_votes).items()):
                nfo = find_meta_nfo(root / rel, sn, ep_no)
                items.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "tmdb": tmdb,
                    "tmdb_season": tno,
                    "season": sn,
                    "episode": ep_no,
                    "rating": rating,
                    "votes": int((resolved.get(ep_no) or (0, 0))[1] or 0),
                    "nfo": str(nfo) if nfo is not None else "",
                })
        return items, errors

    results = []
    if workers > 1 and len(works) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(works))) as ex:
            results = list(ex.map(process, works))
    else:
        results = [process(item) for item in works]

    items, errors = [], []
    for got, errs in results:
        items.extend(got or [])
        errors.extend(errs or [])
    return {"items": items, "count": len(items), "errors": errors, "works": len(works)}


def apply_all(root, items, catalog):
    """把列出的 rating 写回 catalog（只补空缺）并同步分集 NFO。"""
    root = Path(root)
    by_path = {}
    for work in catalog.get("works") or []:
        by_path[str(work.get("path") or "").strip("/")] = work
    out = {"updated_fields": 0, "nfo_written": 0, "nfo_skipped": {}}
    for item in items:
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        ep = None
        for season in work.get("seasons") or []:
            try:
                if int(season.get("season") or 1) != int(item["season"]):
                    continue
            except (TypeError, ValueError):
                continue
            for cand in season.get("episodes") or []:
                try:
                    if int(cand.get("ep")) == int(item["episode"]):
                        ep = cand
                        break
                except (TypeError, ValueError):
                    continue
            if ep is not None:
                break
        if ep is None or str(ep.get("rating") or "").strip():
            continue
        ep["rating"] = item["rating"]
        out["updated_fields"] += 1
        nfo = find_meta_nfo(root / str(item["work_path"]).strip("/"),
                            int(item["season"]), int(item["episode"]))
        if nfo is None:
            reason = "no_nfo"
            changed = False
        else:
            changed, reason = set_nfo_rating(nfo, item["rating"])
        if changed:
            out["nfo_written"] += 1
        else:
            out["nfo_skipped"][reason] = out["nfo_skipped"].get(reason, 0) + 1
    if out["updated_fields"]:
        save_catalog(root, catalog)
    return out


def merge_provenance(path, items):
    """把本轮补齐记录合并进 provenance JSON（按 path/season/episode 去重）。"""
    path = Path(path)
    try:
        rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        rows = []
    if not isinstance(rows, list):
        rows = []
    seen = {(r.get("path"), r.get("season"), r.get("episode"))
            for r in rows if isinstance(r, dict)}
    added = 0
    for item in items:
        key = (item.get("work_path"), item.get("season"), item.get("episode"))
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "path": item.get("work_path"),
            "tmdb": int(item["tmdb"]) if str(item.get("tmdb", "")).isdigit() else item.get("tmdb"),
            "season": item.get("season"),
            "episode": item.get("episode"),
            "tmdb_season": item.get("tmdb_season"),
            "rating": item.get("rating"),
            "votes": item.get("votes"),
            "source": SOURCE,
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--config", default=None)
    ap.add_argument("--min-votes", type=int, default=DEFAULT_MIN_VOTES)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY / --config tmdb.api_key）", file=sys.stderr)
        return 2
    root = Path(args.root)
    res = collect(root, key, limit=args.limit, workers=args.workers,
                  min_votes=args.min_votes)
    items = res["items"]
    if args.json:
        print(json.dumps({
            "count": len(items), "works": res["works"],
            "errors": res["errors"][:50],
            "items": items[:50],
        }, ensure_ascii=False, indent=2))
    else:
        print("待补分集评分 %d 集（扫描 %d 部，请求错误 %d）%s" % (
            len(items), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:8]:
            print("  - %s S%02dE%02d tmdb S%02d rating=%s (%d 票)" % (
                it["work"], it["season"], it["episode"], it["tmdb_season"],
                it["rating"], it["votes"]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and items:
        catalog = load_catalog(root)
        stats = apply_all(root, items, catalog)
        added = merge_provenance(root / PROVENANCE, items)
        print("已回填 catalog.rating %d 条、分集 NFO %d 个、provenance +%d %s" % (
            stats["updated_fields"], stats["nfo_written"], added,
            json.dumps(stats["nfo_skipped"], ensure_ascii=False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
