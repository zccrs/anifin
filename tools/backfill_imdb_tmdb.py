#!/usr/bin/env python3
"""用 TMDB external_ids 补作品缺失的 imdb id（默认只读）。

- 只处理 catalog 里 ``imdb`` 为空且带 ``tmdb`` id 的作品，不覆盖已有值；
- 每个条目只发 1 次请求：``/{tv|movie}/{id}?append_to_response=external_ids,alternative_titles``，
  ``/tv/{id}`` 404 时回退 ``/movie/{id}``（与 ``backfill_fanart_tmdb`` 一致）；
- 标题守卫：TMDB ``name``/``original_name``/``title``/``original_title`` 规范化后
  （或去掉季号后）必须与作品标题完全一致；或规范化后作品标题以 TMDB 标题为前缀
  （拆季条目 TMDB 只给总条目名，如「石纪元 科学与未来」↔「石纪元」）；主名都不中时
  再用 ``alternative_titles`` 里的别名做同样的规范化全等判定（只认全等，不放宽前缀），
  命中记 ``title_source=alt_title``；仍不中才跳过（``title_mismatch``）；
- 年份守卫：movie 用 ``release_date`` 年份、tv 用任一分季（含 ``first_air_date``）
  的 ``air_date`` 年份，与作品 ``year`` 相差 ≤1 年；tv 不比较集数
  （TMDB 常把多季合并成 1 季 / 集数与 catalog 拆季不一致）；
- imdb id 必须形如 ``tt`` + 6~10 位数字；TMDB 返回空 id 记为 ``no_imdb``；
- ``--apply`` 只写空缺：catalog ``imdb``、作品目录 ``tvshow.nfo``/``movie.nfo`` 的
  ``<uniqueid type="imdb">`` + ``<imdbid>``，并合并写 ``provenance/tmdb_imdb.json``
  （按 path 去重）。已有 ``<imdbid>`` 的 NFO 不动。
- TMDB key 解析顺序：环境变量 ``TMDB_API_KEY`` → ``--config`` / 环境变量
  ``ANIFIN_CONFIG`` / 默认 ``/data/config.json`` 的 ``tmdb.api_key``；
  key 只用于请求，不打印、不写入日志或元数据文件。

用法：
  python3 tools/backfill_imdb_tmdb.py [--root builtin_meta] [--config /data/config.json] \\
      [--limit N] [--workers 8] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_fanart_tmdb import (  # noqa: E402
    alt_names as tmdb_alt_names,
    tmdb_api_key,
    _get_json,
    _detail_names,
    title_matches,
)
from import_media_index import norm_title  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
BASE_URL = "https://api.themoviedb.org/3"
PROVENANCE = "provenance/tmdb_imdb.json"
SOURCE = "tmdb"
IMDB_RE = re.compile(r"^tt\d{6,10}$")


def _year_int(value):
    try:
        return int(str(value or "").strip()[:4])
    except (TypeError, ValueError):
        return None


def fetch_card(tmdb_id, key, get_json=_get_json):
    """返回 {kind, names, imdb, seasons, year}；tv 404 回退 movie，均无则 None。"""
    q = urllib.parse.quote(str(tmdb_id), safe="")
    for kind in ("tv", "movie"):
        url = "%s/%s/%s?api_key=%s&append_to_response=external_ids,alternative_titles&language=zh-CN" % (
            BASE_URL, kind, q, key)
        try:
            data = get_json(url)
        except RuntimeError as exc:
            if "404" in str(exc):
                continue
            raise
        if not isinstance(data, dict):
            continue
        ext = data.get("external_ids") if isinstance(data.get("external_ids"), dict) else {}
        imdb = str(ext.get("imdb_id") or data.get("imdb_id") or "").strip()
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
            "alt_names": tmdb_alt_names(data),
            "imdb": imdb,
            "seasons": seasons,
            "year": _year_int(data.get("first_air_date") or data.get("release_date")),
        }
    return None


def title_ok(title, names) -> bool:
    """严格标题相等，或作品标题以 TMDB 标题为前缀（拆季条目只给总条目名）。"""
    if title_matches(title, names):
        return True
    norm = norm_title(title)
    if not norm:
        return False
    for name in names or []:
        nn = norm_title(name)
        if len(nn) >= 2 and norm.startswith(nn):
            return True
    return False


def year_guard(work_year, card) -> bool:
    """年份守卫：movie 看上映年，tv 看任一分季（含首播）年份；无年份信息拒绝。"""
    wy = _year_int(work_year)
    if wy is None:
        return False
    card_year = card.get("year")
    if card.get("kind") == "movie":
        return card_year is not None and abs(wy - card_year) <= 1
    years = [s["year"] for s in card.get("seasons") or []
             if (s.get("season") or 0) >= 1 and s.get("year") is not None]
    if card_year is not None:
        years.append(card_year)
    return any(abs(y - wy) <= 1 for y in years)


def classify(work, card):
    """返回 ('ok', item) 或 (跳过原因, None)。"""
    imdb = (card or {}).get("imdb") or ""
    if not card:
        return "no_tmdb_entry", None
    title = work.get("title") or ""
    if title_ok(title, card.get("names") or []):
        title_source = "name"
    elif title_matches(title, card.get("alt_names") or []):
        title_source = "alt_title"
    else:
        return "title_mismatch", None
    if not year_guard(work.get("year"), card):
        return "year_mismatch", None
    if not imdb:
        return "no_imdb", None
    if not IMDB_RE.match(imdb):
        return "bad_imdb_id", None
    return "ok", {
        "work_id": work.get("id"),
        "title": work.get("title") or "",
        "year": work.get("year") or "",
        "path": str(work.get("path") or "").strip("/"),
        "tmdb": str(work.get("tmdb") or "").strip(),
        "tmdb_type": card.get("kind"),
        "imdb": imdb,
        "source": SOURCE,
        "title_source": title_source,
    }


def collect(root, key, get_json=_get_json, limit=0, workers=8):
    root = Path(root)
    catalog = load_catalog(root)
    candidates = []
    for work in catalog.get("works") or []:
        rel = str(work.get("path") or "").strip("/")
        tmdb = str(work.get("tmdb") or "").strip()
        if not rel or not tmdb:
            continue
        if str(work.get("imdb") or "").strip():
            continue
        candidates.append((work, rel, tmdb))
    works_missing = len(candidates)
    if limit and len(candidates) > limit * 3:
        candidates = candidates[:limit * 3]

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
        if card is None:
            skipped["no_tmdb_entry"] = skipped.get("no_tmdb_entry", 0) + 1
            continue
        reason, item = classify(work, card)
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


def nfo_path(work_dir):
    for name in ("tvshow.nfo", "movie.nfo"):
        p = Path(work_dir) / name
        if p.is_file():
            return p
    return None


def set_nfo_imdb(path, imdb):
    """在作品 NFO 写入 imdb 标签；返回 (changed, reason)。"""
    path = Path(path)
    if path is None or not path.is_file():
        return False, "no_nfo"
    text = path.read_text(encoding="utf-8")
    if "<imdbid>" in text or 'type="imdb"' in text:
        return False, "has_imdb"
    lines = text.splitlines(keepends=True)
    anchor = None
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("<genre"):
            anchor = idx
            break
    if anchor is None:
        for idx, line in enumerate(lines):
            if re.match(r"\s*</(?:tv|movie)>\s*$", line):
                anchor = idx
                break
    if anchor is None:
        return False, "no_anchor"
    block = ('  <uniqueid type="imdb">%s</uniqueid>\n  <imdbid>%s</imdbid>\n'
             % (imdb, imdb))
    lines.insert(anchor, block)
    path.write_text("".join(lines), encoding="utf-8")
    return True, ""


def apply_items(root, items):
    """写回 catalog imdb、作品 NFO 与 provenance（只补空缺）。"""
    root = Path(root)
    catalog = load_catalog(root)
    by_path = {str(w.get("path") or "").strip("/"): w for w in catalog.get("works") or []}
    stats = {"catalog": 0, "nfo_written": 0, "nfo_skipped": {}, "applied": []}
    for item in items:
        rel = item["path"]
        work = by_path.get(rel)
        if work is None or str(work.get("imdb") or "").strip():
            continue
        work["imdb"] = item["imdb"]
        stats["catalog"] += 1
        nfo = nfo_path(root / rel)
        if nfo is None:
            reason, changed = "no_nfo", False
        else:
            changed, reason = set_nfo_imdb(nfo, item["imdb"])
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
            "imdb": item["imdb"],
            "source": SOURCE,
        }
        if (item.get("title_source") or "name") != "name":
            row["title_source"] = item["title_source"]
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
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）")
        return 2
    plan = collect(args.root, key, limit=args.limit, workers=args.workers)
    items = plan["items"]
    out = {
        "count": len(items),
        "works_missing": plan["works_missing"],
        "skipped": plan["skipped"],
        "errors": len(plan["errors"]),
        "items": [{"title": it["title"], "year": it["year"], "tmdb": it["tmdb"],
                   "tmdb_type": it["tmdb_type"], "imdb": it["imdb"],
                   "title_source": it.get("title_source") or "name"} for it in items[:50]],
    }
    if args.apply and items:
        stats = apply_items(args.root, items)
        out["applied"] = stats["catalog"]
        out["nfo_written"] = stats["nfo_written"]
        out["nfo_skipped"] = stats["nfo_skipped"]
        out["provenance_added"] = merge_provenance(
            Path(args.root) / PROVENANCE, stats["applied"])
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print("待补 %d 部（缺 imdb 且有 tmdb 共 %d 部；跳过 %s；请求错误 %d）"
              % (out["count"], out["works_missing"], out["skipped"], out["errors"]))
        for it in out["items"]:
            mark = " [别名]" if it.get("title_source") == "alt_title" else ""
            print("  %s (%s) tmdb=%s %s → %s%s" % (
                it["title"], it["year"], it["tmdb"], it["tmdb_type"], it["imdb"], mark))
        if args.apply and items:
            print("已回填 catalog.imdb %d 条、NFO %d 个（跳过 %s）、provenance +%d"
                  % (out["applied"], out["nfo_written"], out["nfo_skipped"], out["provenance_added"]))
        if errors := plan["errors"][:10]:
            print("请求错误示例:", errors)
        print("（dry-run，未写盘）" if not args.apply else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
