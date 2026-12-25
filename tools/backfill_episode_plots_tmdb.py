#!/usr/bin/env python3
"""用 TMDB 分集简介（overview）补 catalog 缺失的分集 ``plot``。

- 只处理已有 ``tmdb`` id、对应分集 ``plot`` 为空的作品；
- 不按「作品季号 == TMDB 季号」硬套：先取 TMDB 剧集详情，用分集播出日期
  （``aired`` ↔ ``air_date``）匹配出对应的 TMDB 季，再逐集匹配——分季拆播
  会自动落到正确的 TMDB 季；
- 只有存在播出日期佐证（至少 1 集日期完全相同）才采用整季，避免张冠李戴；
  同一日期多集同时放出且集数相等时按集号顺序对应；
- 只接受**中文**简介（含汉字且无假名），英文/日文原文与占位文案一律跳过；
- TV 条目 ``/tv/{id}`` 404 时对**单集作品**回退 TMDB Movie（``/movie/{id}``）：
  标题（复用 ``backfill_aired_tmdb.title_matches``）与上映年份守卫通过、
  ``overview`` 为中文非占位文案才采用；多集作品不走 Movie 回退；
- 默认 dry-run，``--apply`` 才写 catalog.json.gz；分集 NFO 的 ``<plot>``
  由 ``tools/sync_episode_nfo_plots.py --apply`` 从 catalog 同步。
- API key 解析顺序与其它 TMDB 工具一致（``TMDB_API_KEY`` →
  ``--config`` / ``ANIFIN_CONFIG`` / ``/data/config.json``），不在日志或
  文件中输出 key。

用法：
  python3 tools/backfill_episode_plots_tmdb.py [--root builtin_meta] \\
      [--config /data/config.json] [--limit N] [--workers 4] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import urllib.parse
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_aired_tmdb import fetch_movie, title_matches  # noqa: E402
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import find_meta_nfo, load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import (  # noqa: E402
    BASE_URL, _get_json, candidate_seasons, choose_tmdb_season, fetch_detail,
)
from cleanup_placeholder_plots import is_placeholder  # noqa: E402

KANA = re.compile(r"[\u3040-\u30ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
MIN_PLOT_LEN = 4


def fetch_season(tmdb_id, season_no, key, get_json=_get_json):
    url = "%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""),
        urllib.parse.quote(str(season_no), safe=""), key)
    return get_json(url)


def parse_episodes(payload):
    """TMDB 季 payload → [(ep, air_date, overview)]（按集号排序）。"""
    out = []
    for ep in (payload or {}).get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        try:
            ep_no = int(ep.get("episode_number"))
        except (TypeError, ValueError):
            continue
        out.append((
            ep_no,
            str(ep.get("air_date") or "").strip()[:10],
            str(ep.get("overview") or "").strip(),
        ))
    out.sort(key=lambda x: x[0])
    return out


def catalog_season_episodes(season):
    """catalog 季 → [(ep, aired, missing_plot)]。"""
    out = []
    for ep in (season or {}).get("episodes") or []:
        try:
            ep_no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        out.append((ep_no, str(ep.get("aired") or "").strip()[:10],
                    not (ep.get("plot") or "").strip()))
    return out


def is_chinese_plot(text) -> bool:
    t = str(text or "").strip()
    return bool(CJK.search(t)) and not KANA.search(t)


def acceptable_plot(text) -> bool:
    t = str(text or "").strip()
    if len(t) < MIN_PLOT_LEN:
        return False
    if is_placeholder(t):
        return False
    return is_chinese_plot(t)


def map_missing_plots(cat_eps, tmdb_eps):
    """把 catalog 缺 plot 的集映射到 TMDB 简介，返回 {ep: overview}。

    日期对齐口径（宁缺毋滥）：
    1. 播出日期在 TMDB 只有 1 集 → 直接采用；
    2. 多集同日（一次放出多集）时，若整季集数相等 → 按集号一一对应；
    3. 整季集数不等（如 TMDB 季比 catalog 多出未收录集）但**该日期**下
       catalog 与 TMDB 的集数相等 → 按集号升序一一对应（同日成组对齐）；
    4. catalog 没有播出日期时，仅在整季集数相等时按集号对应。
    """
    if not tmdb_eps:
        return {}
    by_date = defaultdict(list)
    by_ep = {}
    for ep, air, overview in tmdb_eps:
        by_ep[ep] = overview
        if air:
            by_date[air].append((ep, overview))
    equal_count = len(tmdb_eps) == len(cat_eps)
    by_cat_date = defaultdict(list)
    for ep, aired, _missing in cat_eps:
        if aired:
            by_cat_date[aired].append(ep)
    group_map = {}
    for aired, eps in by_cat_date.items():
        cands = sorted(by_date.get(aired) or [])
        if len(cands) < 2 or len(cands) != len(eps):
            continue
        for cep, (_tep, overview) in zip(sorted(eps), cands):
            group_map[(cep, aired)] = overview
    out = {}
    for ep, aired, missing in cat_eps:
        if not missing:
            continue
        overview = None
        if aired and aired in by_date:
            cands = by_date[aired]
            if len(cands) == 1:
                overview = cands[0][1]
            elif equal_count:
                overview = by_ep.get(ep)
            else:
                overview = group_map.get((ep, aired))
        elif not aired and equal_count:
            overview = by_ep.get(ep)
        if overview and acceptable_plot(overview):
            out[ep] = overview.strip()
    return out


def offset_fixed_paths(root):
    """已被分集偏移修正（provenance/tmdb_season_offset_fixes.json）的作品 path 集。

    这些作品的 catalog 季/集号与 TMDB 季/集号是**有意错开**的（见
    tools/backfill_episode_tmdb_offset.py），按季号/日期自动对齐的补齐工具
    会取到另一季的内容，必须跳过。
    """
    p = Path(root) / "provenance" / "tmdb_season_offset_fixes.json"
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out = set()
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("path"):
            out.add(str(row["path"]).strip("/"))
    return out


def collect(root, key, catalog=None, limit=0, workers=4, detail_fn=None, season_fn=None,
            movie_fn=None):
    """扫描 catalog，返回可补分集简介条目（不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    default_detail = detail_fn is None
    detail_fn = detail_fn or (lambda tid: fetch_detail(tid, key))
    season_fn = season_fn or (lambda tid, sn: fetch_season(tid, sn, key))
    if movie_fn is None and default_detail:
        movie_fn = lambda tid: fetch_movie(tid, key)  # noqa: E731

    works = []
    offset_fixed = offset_fixed_paths(root)
    for work in catalog.get("works") or []:
        tmdb = str(work.get("tmdb") or "").strip()
        if not tmdb:
            continue
        rel = str(work.get("path") or "").strip("/")
        if not rel or rel in offset_fixed:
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

    def movie_fallback(work, rel, tmdb, seasons):
        """TV 404 时的单集作品 Movie 回退（overview 作为该集 plot）。"""
        if movie_fn is None:
            return None, []
        total_eps = sum(len(s.get("episodes") or [])
                        for s in work.get("seasons") or [])
        if total_eps != 1 or len(seasons) != 1 or len(seasons[0][1]) != 1:
            return None, []
        try:
            movie = movie_fn(tmdb)
        except RuntimeError as exc:
            if "404" in str(exc):
                return None, []
            return None, [{"work": work.get("title"), "error": str(exc)}]
        if not isinstance(movie, dict):
            return None, []
        if not title_matches(work.get("title"), movie):
            return None, []
        release_date = str(movie.get("release_date") or "").strip()[:10]
        wy = str(work.get("year") or "").strip()
        ry = release_date[:4]
        if wy.isdigit() and ry.isdigit() and abs(int(ry) - int(wy)) > 1:
            return None, []
        overview = str(movie.get("overview") or "").strip()
        if not acceptable_plot(overview):
            return None, []
        sn, cat_eps = seasons[0]
        ep_no, aired, missing = cat_eps[0]
        if not missing:
            return None, []
        nfo = find_meta_nfo(root / rel, sn, ep_no)
        return [{
            "work": work.get("title"),
            "work_path": rel,
            "tmdb": tmdb,
            "tmdb_type": "movie",
            "tmdb_season": None,
            "season": sn,
            "episode": ep_no,
            "plot": overview,
            "nfo": str(nfo) if nfo is not None else "",
        }], []

    def process(item):
        work, rel, tmdb, seasons = item
        try:
            detail = detail_fn(tmdb)
        except RuntimeError as exc:
            # 404 = 该 id 是电影/无 TV 条目 → 单集作品回退 Movie；其它错误上报
            if "404" in str(exc):
                return movie_fallback(work, rel, tmdb, seasons)
            return None, [{"work": work.get("title"), "error": str(exc)}]
        items, errors = [], []
        for sn, eps in seasons:
            cand_nos = candidate_seasons(detail, eps, sn)
            payloads = {}
            for sno in cand_nos:
                try:
                    payloads[sno] = parse_episodes(season_fn(tmdb, sno))
                except RuntimeError as exc:
                    errors.append({"work": work.get("title"), "season": sn,
                                   "tmdb_season": sno, "error": str(exc)})
            picked = choose_tmdb_season(eps, payloads, sn)
            if picked is None:
                continue
            tno, teps = picked
            for ep_no, plot in sorted(map_missing_plots(eps, teps).items()):
                nfo = find_meta_nfo(root / rel, sn, ep_no)
                items.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "tmdb": tmdb,
                    "tmdb_season": tno,
                    "season": sn,
                    "episode": ep_no,
                    "plot": plot,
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
    """把列出的 plot 写回 catalog（只填为空的集，不覆盖已有简介）。"""
    by_path = {}
    for work in catalog.get("works") or []:
        by_path[str(work.get("path") or "").strip("/")] = work
    updated = 0
    for item in items:
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        for season in work.get("seasons") or []:
            try:
                if int(season.get("season") or 1) != int(item["season"]):
                    continue
            except (TypeError, ValueError):
                continue
            for ep in season.get("episodes") or []:
                try:
                    eno = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                if eno == int(item["episode"]) and not (ep.get("plot") or "").strip():
                    ep["plot"] = item["plot"]
                    updated += 1
    if updated:
        save_catalog(Path(root), catalog)
    return {"updated_fields": updated}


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
        row = {
            "path": item.get("work_path"),
            "tmdb": int(item["tmdb"]) if str(item.get("tmdb", "")).isdigit() else item.get("tmdb"),
            "season": item.get("season"),
            "episode": item.get("episode"),
            "tmdb_season": item.get("tmdb_season"),
        }
        if item.get("tmdb_type") == "movie":
            row["tmdb_type"] = "movie"
        rows.append(row)
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default=None)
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
    res = collect(root, key, limit=args.limit, workers=args.workers)
    items = res["items"]
    if args.json:
        print(json.dumps({"count": len(items), "works": res["works"],
                          "errors": res["errors"][:50],
                          "items": [{k: v for k, v in it.items() if k != "plot"} | {"plot_len": len(it["plot"])}
                                    for it in items[:50]]},
                         ensure_ascii=False, indent=2))
    else:
        print("待补分集简介 %d 集（扫描 %d 部，请求错误 %d）%s" % (
            len(items), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:8]:
            src = "电影" if it.get("tmdb_type") == "movie" else "S%02d" % it["tmdb_season"]
            print("  - %s S%02dE%02d tmdb %s %s" % (
                it["work"], it["season"], it["episode"], src, it["plot"][:40]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and items:
        catalog = load_catalog(root)
        stats = apply_all(root, items, catalog)
        added = merge_provenance(root / "provenance" / "tmdb_episode_plots.json", items)
        print("已回填 catalog.plot %d 条，provenance +%d" % (stats["updated_fields"], added))
    return 0


if __name__ == "__main__":
    sys.exit(main())
