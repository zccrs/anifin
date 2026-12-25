#!/usr/bin/env python3
"""用 TMDB 分集名称（name）补 catalog 中占位/空白的 ``name``（默认 dry-run）。

背景：catalog 仍有约 5,593 集标题是「第 N 集」这类占位（486 部作品），
其中 2,337 集 / 189 部带 TMDB id。TMDB 的 zh-CN 分季数据里相当一部分
作品有真实分集名（含国产 3D 动画），此前只有 media-index 标题来源
（``backfill_episode_titles_media_index.py``），没走过 TMDB。

口径（复用 ``backfill_episode_thumbs_tmdb`` 的季匹配，宁缺毋滥）：
1. 只处理 catalog 中带 ``tmdb`` id 的作品；分集 ``name`` 只补空白或占位
   （``第 N 集`` / ``第 N 话`` / ``Episode N`` / ``EP N``），已有真实标题不动；
2. 不按「作品季号 == TMDB 季号」硬套：按分集播出日期（``aired`` ↔
   ``air_date``）锚定到 TMDB 季（``candidate_seasons`` +
   ``choose_tmdb_season``，至少 1 集日期完全相同才采用整季）；
3. 同一日期多集同时放出且集数相等时按集号顺序对应；无日期且集数相等时按集号；
4. TMDB 分集名必须非空、非占位、且为中文（含汉字、无假名，
   ``・`` U+30FB 间隔号不算假名）；
5. 默认 dry-run；``--apply`` 写 ``catalog.json.gz`` 的 ``name``、分集 NFO
   的 ``<title>``（仅在缺失/空白/占位时替换，复用
   ``backfill_episode_titles_media_index.apply_title_to_nfo``）与
   ``provenance/tmdb_episode_titles.json``（按 path/season/episode 去重）。

API key 解析顺序与其它 TMDB 工具一致（``TMDB_API_KEY`` → ``--config`` /
``ANIFIN_CONFIG`` / ``/data/config.json`` 的 ``tmdb.api_key``），key 只用于
请求，不打印、不写入日志或元数据文件。

用法：
  python3 tools/backfill_episode_titles_tmdb.py [--root builtin_meta] \\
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
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import find_meta_nfo, load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import (  # noqa: E402
    BASE_URL, _get_json, candidate_seasons, choose_tmdb_season, fetch_detail,
)
from backfill_episode_titles_media_index import (  # noqa: E402
    apply_title_to_nfo, is_placeholder_name,
)

KANA = re.compile(r"[\u3040-\u30fa\u30fc-\u30ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
MAX_TITLE_LEN = 120

DEFAULT_ROOT = Path(__file__).resolve().parents[1] / "builtin_meta"


def fetch_season(tmdb_id, season_no, key, get_json=_get_json):
    url = "%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, urllib.parse.quote(str(tmdb_id), safe=""),
        urllib.parse.quote(str(season_no), safe=""), key)
    return get_json(url)


def acceptable_title(text) -> bool:
    t = str(text or "").strip()
    if not t or len(t) > MAX_TITLE_LEN:
        return False
    if is_placeholder_name(t):
        return False
    return bool(CJK.search(t)) and not KANA.search(t)


def parse_episodes(payload):
    """TMDB 季 payload → [(ep, air_date, name)]（按集号排序）。"""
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
            str(ep.get("name") or "").strip(),
        ))
    out.sort(key=lambda x: x[0])
    return out


def catalog_season_episodes(season):
    """catalog 季 → [(ep, aired, missing_name)]。"""
    out = []
    for ep in (season or {}).get("episodes") or []:
        try:
            ep_no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        out.append((ep_no, str(ep.get("aired") or "").strip()[:10],
                    is_placeholder_name(ep.get("name"))))
    return out


def map_missing_titles(cat_eps, tmdb_eps):
    """把 catalog 占位/空白标题的集映射到 TMDB 分集名，返回 {ep: name}。

    日期对齐口径（宁缺毋滥）：提交日期唯一 → 直接采用；多集同日时整季集数
    相等 → 按集号对应；整季集数不等但**该日期**下两侧集数相等 → 同日成组
    按集号升序一一对应；catalog 无播出日期时仅在整季集数相等时按集号对应。
    """
    if not tmdb_eps:
        return {}
    by_date = defaultdict(list)
    by_ep = {}
    for ep, air, name in tmdb_eps:
        by_ep[ep] = name
        if air:
            by_date[air].append((ep, name))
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
        for cep, (_tep, name) in zip(sorted(eps), cands):
            group_map[(cep, aired)] = name
    out = {}
    for ep, aired, missing in cat_eps:
        if not missing:
            continue
        name = None
        if aired and aired in by_date:
            cands = by_date[aired]
            if len(cands) == 1:
                name = cands[0][1]
            elif equal_count:
                name = by_ep.get(ep)
            else:
                name = group_map.get((ep, aired))
        elif not aired and equal_count:
            name = by_ep.get(ep)
        if name and acceptable_title(name):
            out[ep] = name.strip()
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


def collect(root, key, catalog=None, limit=0, workers=4,
            detail_fn=None, season_fn=None):
    """扫描 catalog，返回可补分集标题条目（不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    detail_fn = detail_fn or (lambda tid: fetch_detail(tid, key))
    season_fn = season_fn or (lambda tid, sn: fetch_season(tid, sn, key))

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
                seasons.append((sn, eps, season))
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
        for sn, eps, season in seasons:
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
            ep_by_no = {}
            for e in season.get("episodes") or []:
                try:
                    ep_by_no[int(e.get("ep"))] = str(e.get("name") or "")
                except (TypeError, ValueError):
                    continue
            for ep_no, name in sorted(map_missing_titles(eps, teps).items()):
                nfo = find_meta_nfo(root / rel, sn, ep_no)
                items.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "tmdb": tmdb,
                    "tmdb_season": tno,
                    "season": sn,
                    "episode": ep_no,
                    "name": name,
                    "old": ep_by_no.get(ep_no, ""),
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


def apply_all(root, items, catalog=None, rows=None):
    """把列出的标题写回 catalog（只补占位）并同步分集 NFO <title>。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    by_path = {}
    for work in catalog.get("works") or []:
        by_path[str(work.get("path") or "").strip("/")] = work
    out = {"written": 0, "nfo_written": 0}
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
        if ep is None or not is_placeholder_name(ep.get("name")):
            continue
        old = str(ep.get("name") or "")
        new = str(item.get("name") or "").strip()
        if not acceptable_title(new):
            continue
        ep["name"] = new
        out["written"] += 1
        if rows is not None:
            rows.append({
                "path": item.get("work_path"),
                "tmdb": item.get("tmdb"),
                "tmdb_season": item.get("tmdb_season"),
                "season": item.get("season"),
                "episode": item.get("episode"),
                "old": old,
                "name": new,
            })
        nfo_path = str(item.get("nfo") or "").strip()
        nfo = Path(nfo_path) if nfo_path else None
        if nfo is not None and nfo.is_file():
            try:
                text = nfo.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            updated = apply_title_to_nfo(text, new)
            if updated is not None:
                try:
                    nfo.write_text(updated, encoding="utf-8")
                    out["nfo_written"] += 1
                except OSError:
                    pass
    if out["written"]:
        save_catalog(root, catalog)
    return out


def merge_provenance(path, rows) -> int:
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
    for row in rows or []:
        key = (row.get("path"), row.get("season"), row.get("episode"))
        if key in seen or not row.get("path"):
            continue
        seen.add(key)
        existing.append({
            "path": row.get("path"),
            "tmdb": row.get("tmdb"),
            "tmdb_season": row.get("tmdb_season"),
            "season": row.get("season"),
            "episode": row.get("episode"),
            "old": row.get("old"),
            "name": row.get("name"),
            "source": "tmdb",
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return added


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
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
        print(json.dumps({
            "count": len(items), "works": res["works"],
            "errors": res["errors"][:20],
            "items": items[:50],
        }, ensure_ascii=False, indent=2))
    else:
        print("待补分集标题 %d 集（扫描 %d 部，请求错误 %d）%s" % (
            len(items), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:8]:
            print("  - %s S%02dE%02d tmdb S%02d %s" % (
                it["work"], it["season"], it["episode"], it["tmdb_season"], it["name"][:40]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and items:
        catalog = load_catalog(root)
        rows: list = []
        stats = apply_all(root, items, catalog, rows)
        added = merge_provenance(root / "provenance" / "tmdb_episode_titles.json", rows)
        print("已回填 catalog.name %d 条、NFO %d 个，provenance +%d" % (
            stats["written"], stats["nfo_written"], added))
    return 0


if __name__ == "__main__":
    sys.exit(main())
