#!/usr/bin/env python3
"""用 TMDB 分集播出日期（air_date）补 catalog 缺失的分集 ``aired``。

- 只处理已有 ``tmdb`` id、且某季存在空 ``aired`` 的作品；
- 先按标题校验 TMDB 条目（规范化全等 / 去季号基名全等 / 包含（双方≥4 字）/
  相似度 ≥0.85），避免把重名剧（如「狗」↔「天狗的厨房」、「死神 第二季」↔
  「决斗大师 LOST」）的日期写进来；
- TV 条目 404 时对**单季单集**作品回退 TMDB Movie：``/movie/{id}`` 的
  ``release_date``（合法 YYYY-MM-DD、年份与作品相差 ≤1、标题校验通过）作为该集
  ``aired``，provenance 记 ``tmdb_type=movie``（剧场版/单集 OVA 常见只有 Movie 条目）；
- 候选 TMDB 季须同时满足：特别篇（季号 0）只在 catalog 季号为 0 时采用、
  集数完全相等、该季首播年份（season ``air_date``）等于作品年份；候选不唯一
  直接跳过；
- 拉取该季全部分集后校验：集号集合覆盖 catalog 整季、每集 ``air_date`` 为合法
  ``YYYY-MM-DD``、按集号非降序、已存在的 ``aired`` 必须逐集与 TMDB 相同（有冲突
  整季拒绝）、所有日期年份与作品年份相差 ≤1；
- 默认 dry-run，``--apply`` 才写 catalog.json.gz 与 provenance；分集 NFO 的
  ``<aired>`` 由 ``tools/sync_episode_nfo_plots.py --apply`` 从 catalog 同步。
- API key 解析顺序与其它 TMDB 工具一致（``TMDB_API_KEY`` → ``--config`` /
  ``ANIFIN_CONFIG`` / ``/data/config.json``），不在日志或文件中输出 key。

用法：
  python3 tools/backfill_aired_tmdb.py [--root builtin_meta] \
      [--config /data/config.json] [--limit N] [--workers 4] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import difflib
import json
import re
import sys
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import (  # noqa: E402
    BASE_URL, _get_json, fetch_detail, fetch_season,
)

AIR_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SEASON_SUFFIX_RE = re.compile(
    r"(?:[\s·:：-]*第\s*[0-9零一二三四五六七八九十百]+\s*(?:季|部|部分|期)"
    r"|[\s·:：-]*season\s*\d+"
    r"|[\s·:：-]*part\s*\d+"
    r"|[\s·:：-]*\d+(?:st|nd|rd|th)\s*season)+\s*$",
    re.I,
)
CJK = re.compile(r"[\u3400-\u9fff]")


def normalize_title(text) -> str:
    return re.sub(r"[\s\W_]+", "", str(text or "")).lower()


def strip_season_suffix(title) -> str:
    text = str(title or "").strip()
    prev = None
    while prev != text:
        prev = text
        text = SEASON_SUFFIX_RE.sub("", text).strip()
    return text


def _title_forms(text) -> set:
    forms = {normalize_title(text), normalize_title(strip_season_suffix(text))}
    return {f for f in forms if f}


def title_matches(title, detail) -> bool:
    """TMDB 条目名称（name / original_name）是否与作品标题对得上。"""
    mine = _title_forms(title)
    if not mine:
        return False
    theirs = set()
    for key in ("name", "original_name", "title", "original_title"):
        theirs |= _title_forms((detail or {}).get(key))
    for a in mine:
        for b in theirs:
            if a == b:
                return True
            if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
                return True
            if min(len(a), len(b)) >= 4 and \
                    difflib.SequenceMatcher(None, a, b).ratio() >= 0.85:
                return True
    return False


def fetch_movie(tmdb_id, key, get_json=_get_json):
    url = "%s/movie/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""), key)
    return get_json(url)


def catalog_season_episodes(season):
    """catalog 季 → [(ep, aired, missing_aired)]。"""
    out = []
    for ep in (season or {}).get("episodes") or []:
        try:
            ep_no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        aired = str(ep.get("aired") or "").strip()[:10]
        out.append((ep_no, aired, not aired))
    return out


def candidate_seasons(detail, n_eps, cat_season_no, work_year):
    """返回与作品年份/集数/季号口径匹配的 TMDB 季号列表。"""
    cands = []
    for item in (detail or {}).get("seasons") or []:
        if not isinstance(item, dict):
            continue
        try:
            no = int(item.get("season_number"))
        except (TypeError, ValueError):
            continue
        if no == 0 and int(cat_season_no or 0) != 0:
            continue
        try:
            if int(item.get("episode_count") or 0) != int(n_eps):
                continue
        except (TypeError, ValueError):
            continue
        year = str(item.get("air_date") or "")[:4]
        if not year.isdigit():
            continue
        if str(work_year or "").strip() and year != str(work_year).strip():
            continue
        cands.append(no)
    return sorted(set(cands))


def parse_tmdb_episodes(payload) -> dict:
    """TMDB 季 payload → {episode_number: air_date}。"""
    out = {}
    for ep in (payload or {}).get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        try:
            no = int(ep.get("episode_number"))
        except (TypeError, ValueError):
            continue
        out[no] = str(ep.get("air_date") or "").strip()[:10]
    return out


def season_problem(cat_eps, tmdb_dates, work_year):
    """校验一季 TMDB 播出日期能否用于该 catalog 季；返回原因或 None。"""
    if not cat_eps:
        return "empty_catalog"
    cat_nos = {ep for ep, _, _ in cat_eps}
    if set(tmdb_dates) != cat_nos:
        return "episode_set_mismatch"
    for ep, date in tmdb_dates.items():
        if not AIR_DATE_RE.match(date or ""):
            return "invalid_air_date"
    ordered = sorted(tmdb_dates.items())
    for i in range(len(ordered) - 1):
        if ordered[i][1] > ordered[i + 1][1]:
            return "not_monotonic"
    wy = str(work_year or "").strip()
    if wy.isdigit():
        for _, date in ordered:
            if abs(int(date[:4]) - int(wy)) > 1:
                return "year_mismatch"
    for ep, aired, _ in cat_eps:
        if aired and aired != tmdb_dates[ep]:
            return "aired_conflict"
    return None


def map_missing_aired(cat_eps, tmdb_dates) -> dict:
    """把缺失 aired 的集号映射到 TMDB 日期，返回 {ep: air_date}。"""
    out = {}
    for ep, aired, missing in cat_eps:
        if not missing:
            continue
        date = (tmdb_dates or {}).get(ep)
        if date:
            out[ep] = date
    return out


def collect(root, key, catalog=None, limit=0, workers=4,
            detail_fn=None, season_fn=None, movie_fn=None):
    """扫描 catalog，返回可补分集 aired 的条目（不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    default_detail = detail_fn is None
    detail_fn = detail_fn or (lambda tid: fetch_detail(tid, key))
    season_fn = season_fn or (lambda tid, sn: fetch_season(tid, sn, key))
    if movie_fn is None and default_detail:
        movie_fn = lambda tid: fetch_movie(tid, key)  # noqa: E731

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

    def movie_fallback(work, rel, tmdb, seasons):
        """TV 404 时的单集作品 Movie 回退（release_date 作为该集 aired）。"""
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
        rel_date = str((movie or {}).get("release_date") or "").strip()[:10]
        if not AIR_DATE_RE.match(rel_date):
            return None, []
        wy = str(work.get("year") or "").strip()
        if wy.isdigit() and abs(int(rel_date[:4]) - int(wy)) > 1:
            return None, []
        if not title_matches(work.get("title"), movie):
            return None, []
        sn, cat_eps = seasons[0]
        ep_no, aired, missing = cat_eps[0]
        if not missing or aired:
            return None, []
        return [{
            "work": work.get("title"),
            "work_path": rel,
            "tmdb": tmdb,
            "tmdb_type": "movie",
            "tmdb_season": None,
            "season": sn,
            "episode": ep_no,
            "aired": rel_date,
        }], []

    def process(item):
        work, rel, tmdb, seasons = item
        try:
            detail = detail_fn(tmdb)
        except RuntimeError as exc:
            if "404" in str(exc):
                return movie_fallback(work, rel, tmdb, seasons)
            return None, [{"work": work.get("title"), "error": str(exc)}]
        if not title_matches(work.get("title"), detail):
            return None, []
        items, errors = [], []
        for sn, eps in seasons:
            cands = candidate_seasons(detail, len(eps), sn, work.get("year"))
            if len(cands) != 1:
                continue
            tno = cands[0]
            try:
                payload = season_fn(tmdb, tno)
            except RuntimeError as exc:
                if "404" not in str(exc):
                    errors.append({"work": work.get("title"), "season": sn,
                                   "tmdb_season": tno, "error": str(exc)})
                continue
            tdates = parse_tmdb_episodes(payload)
            if season_problem(eps, tdates, work.get("year")) is not None:
                continue
            for ep_no, date in sorted(map_missing_aired(eps, tdates).items()):
                items.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "tmdb": tmdb,
                    "tmdb_season": tno,
                    "season": sn,
                    "episode": ep_no,
                    "aired": date,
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
    return {"items": items, "count": len(items), "errors": errors,
            "works": len(works)}


def apply_all(root, items, catalog):
    """把列出的 aired 写回 catalog（只填空 aired，不覆盖已有值）。"""
    by_path = {}
    for work in catalog.get("works") or []:
        by_path[str(work.get("path") or "").strip("/")] = work
    updated = 0
    for item in items:
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        date = str(item.get("aired") or "").strip()[:10]
        if not AIR_DATE_RE.match(date):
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
                if eno == int(item["episode"]) and not (ep.get("aired") or "").strip():
                    ep["aired"] = date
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
            "aired": item.get("aired"),
        }
        if item.get("tmdb_type"):
            row["tmdb_type"] = item.get("tmdb_type")
        rows.append(row)
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return added


def main(argv=None) -> int:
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
                          "errors": res["errors"][:50], "items": items[:100]},
                         ensure_ascii=False, indent=2))
    else:
        print("待补分集 aired %d 集（扫描 %d 部，请求错误 %d）%s" % (
            len(items), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:20]:
            season_label = ("S%02d" % it["tmdb_season"]
                            if it.get("tmdb_season") is not None else "movie")
            print("  - %s S%02dE%02d tmdb %s -> %s" % (
                it["work"], it["season"], it["episode"], season_label,
                it["aired"]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and items:
        catalog = load_catalog(root)
        stats = apply_all(root, items, catalog)
        added = merge_provenance(root / "provenance" / "tmdb_episode_aired.json", items)
        print("已回填 catalog.aired %d 条，provenance +%d" % (
            stats["updated_fields"], added))
    return 0


if __name__ == "__main__":
    sys.exit(main())
