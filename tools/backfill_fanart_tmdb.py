#!/usr/bin/env python3
"""用 TMDB 剧照/背景图（backdrop）补作品目录缺失的 ``fanart.jpg``（默认只读）。

- 只处理已带 ``tmdb`` id 且没有 ``fanart.jpg`` 的作品；
- 先查 ``/tv/{id}``，404 再查 ``/movie/{id}``；
- 只有 TMDB 返回的标题（name/title/original_name/original_title，或详情接口
  ``append_to_response=alternative_titles`` 带出的各国别名，去掉季号后）
  与作品标题**规范化后完全一致**才采用（别名命中时 ``title_source=alt_title``）；
  年份比较取 TMDB 首播年**或任一分季播出年**年份比较取 TMDB 首播年**或任一分季播出年**
  （分季作品在 TMDB 只有一个总条目，first_air_date 往往是第一季年份），相差超过 1 年跳过；
- 优先 ``backdrop_path``，下载 ``original`` 原图，校验 JPEG 头后原子写入；
- 已有 ``fanart.jpg`` 不覆盖。

API key 解析顺序：环境变量 ``TMDB_API_KEY`` → ``--config`` / 环境变量
``ANIFIN_CONFIG`` / 默认 ``/data/config.json`` 的 ``tmdb.api_key``。
key 只用于请求，不打印、不写入日志或元数据文件。

用法：
  python3 tools/backfill_fanart_tmdb.py [--root builtin_meta] [--config /data/config.json] \
      [--limit N] [--apply] [--workers 8] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_media_index as M  # noqa: E402
import tmdb_http  # noqa: E402

BASE_URL = "https://api.themoviedb.org/3"
IMAGE_URL = "https://image.tmdb.org/t/p/original"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_META_ROOT = Path(__file__).resolve().parents[1] / "builtin_meta"
DEFAULT_CONFIG = "/data/config.json"
MAX_BYTES = 15 * 1024 * 1024
JPEG_MAGIC = b"\xff\xd8\xff"


def tmdb_api_key(config_path=None, config_env=None):
    """解析 TMDB API key（只返回值，不打印/记录）。"""
    key = (os.environ.get("TMDB_API_KEY") or "").strip()
    if key:
        return key
    candidates = []
    if config_path:
        candidates.append(str(config_path))
    if config_env:
        candidates.append(str(config_env))
    if not candidates:
        env_cfg = (os.environ.get("ANIFIN_CONFIG") or "").strip()
        if env_cfg:
            candidates.append(env_cfg)
        candidates.append(DEFAULT_CONFIG)
    for path in candidates:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        val = ((data or {}).get("tmdb") or {}).get("api_key")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _get_json(url, timeout=20):
    return tmdb_http.get_json(url, timeout=timeout, ua=UA)


def fetch_bytes(url, timeout=30):
    """背景图字节：走 tmdb_http.get_bytes（http.client + Content-Length 截断校验）。"""
    try:
        return tmdb_http.get_bytes(url, timeout=timeout, attempts=3, ua=UA,
                                   max_bytes=MAX_BYTES)
    except ValueError:
        raise RuntimeError("image too large") from None
    except RuntimeError as exc:
        raise RuntimeError(str(exc)[:120]) from None


def _detail_names(data):
    out = []
    for k in ("name", "title", "original_name", "original_title"):
        val = data.get(k)
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
    return out


def alt_names(data):
    """从 detail 响应的 ``alternative_titles`` 里取别名（TV 用 results、Movie 用 titles）。"""
    out = []
    alt = data.get("alternative_titles")
    if isinstance(alt, dict):
        for key in ("results", "titles"):
            for row in alt.get(key) or []:
                if not isinstance(row, dict):
                    continue
                val = row.get("title")
                if isinstance(val, str) and val.strip():
                    out.append(val.strip())
    return out


def fetch_card(tmdb_id, key, get_json=_get_json):
    """返回 {backdrop, names, alt_names, year, years}；tv 404 时回退 movie，均无则 None。"""
    for kind in ("tv", "movie"):
        url = "%s/%s/%s?api_key=%s&append_to_response=alternative_titles&language=zh-CN" % (
            BASE_URL, kind, urllib.parse.quote(str(tmdb_id), safe=""), key)
        try:
            data = get_json(url)
        except RuntimeError as exc:
            if "404" in str(exc):
                continue
            raise
        if not isinstance(data, dict):
            continue
        date = str(data.get("first_air_date") or data.get("release_date") or "")
        years = []
        if date[:4].isdigit():
            years.append(date[:4])
        for season in data.get("seasons") or []:
            if not isinstance(season, dict):
                continue
            sd = str(season.get("air_date") or "")
            if sd[:4].isdigit():
                years.append(sd[:4])
        # 去重并按年份排序
        years = sorted(set(years))
        return {
            "backdrop": str(data.get("backdrop_path") or "").strip(),
            "names": _detail_names(data),
            "alt_names": alt_names(data),
            "year": date[:4],
            "years": years,
        }
    return None


def card_year_matches(work_year, card) -> bool:
    """作品年份与 TMDB 首播年或任一分季播出年相差 ≤1（分季作品在 TMDB 只有总条目）。"""
    try:
        wy = int(str(work_year or "").strip())
    except (TypeError, ValueError):
        return True
    years = []
    for y in (card or {}).get("years") or []:
        if str(y).isdigit():
            years.append(int(y))
    if not years:
        y = str((card or {}).get("year") or "")
        if y.isdigit():
            years.append(int(y))
    if not years:
        return True
    return any(abs(y - wy) <= 1 for y in years)


def title_matches(title, names, work_year="", result_year="") -> bool:
    """严格标题匹配：规范化后（或去掉季号后）必须完全一致；年份差 >1 跳过。"""
    if not title or not names:
        return False
    if work_year and result_year:
        try:
            if abs(int(work_year) - int(result_year)) > 1:
                return False
        except (TypeError, ValueError):
            pass
    t = M.norm_title(title)
    tb = M.norm_title(M.strip_season(title))
    for name in names:
        nn = M.norm_title(name)
        nb = M.norm_title(M.strip_season(name))
        if not nn:
            continue
        if t == nn or (tb and (tb == nb or tb == nn or t == nb)):
            return True
    return False


def load_catalog(root):
    return json.loads(gzip.decompress((Path(root) / "catalog.json.gz").read_bytes()))


def collect(root, key, get_json=_get_json, limit=0, workers=8):
    root = Path(root)
    catalog = load_catalog(root)
    candidates = []
    for work in catalog.get("works") or []:
        rel = str(work.get("path") or "").strip("/")
        tmdb = str(work.get("tmdb") or "").strip()
        if not rel or not tmdb:
            continue
        if (root / rel / "fanart.jpg").exists():
            continue
        candidates.append((work, rel, tmdb))
    works_missing = len(candidates)
    if limit and len(candidates) > limit * 4:
        candidates = candidates[:limit * 4]

    def fetch(item):
        work, rel, tmdb = item
        try:
            return work, rel, tmdb, fetch_card(tmdb, key, get_json=get_json), None
        except RuntimeError as exc:
            return work, rel, tmdb, None, str(exc)

    if workers > 1 and len(candidates) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(candidates))) as ex:
            results = list(ex.map(fetch, candidates))
    else:
        results = [fetch(item) for item in candidates]

    items, skipped_title, skipped_year, skipped_nobackdrop, errors = [], [], [], [], []
    for work, rel, tmdb, card, err in results:
        if err is not None:
            errors.append({"work": work.get("title"), "error": err})
            continue
        if not card:
            skipped_nobackdrop.append({"title": work.get("title"), "tmdb": tmdb})
            continue
        if not card.get("backdrop"):
            skipped_nobackdrop.append({"title": work.get("title"), "tmdb": tmdb})
            continue
        title = work.get("title") or ""
        if title_matches(title, card.get("names") or []):
            title_source = "name"
        elif title_matches(title, card.get("alt_names") or []):
            title_source = "alt_title"
        else:
            skipped_title.append({"title": work.get("title"), "tmdb": tmdb,
                                  "names": card.get("names") or []})
            continue
        if not card_year_matches(str(work.get("year") or ""), card):
            skipped_year.append({"title": work.get("title"), "tmdb": tmdb,
                                 "year": work.get("year") or "",
                                 "years": card.get("years") or [card.get("year") or ""]})
            continue
        items.append({
            "work_id": work.get("id"),
            "title": work.get("title"),
            "year": work.get("year") or "",
            "path": rel,
            "tmdb": tmdb,
            "backdrop": card["backdrop"],
            "title_source": title_source,
        })
        if limit and len(items) >= limit:
            break
    return {"items": items, "count": len(items), "works_missing": works_missing,
            "skipped_title": skipped_title, "skipped_year": skipped_year,
            "skipped_nobackdrop": skipped_nobackdrop, "errors": errors}


def save_fanart(work_dir, image_url, fetch=fetch_bytes) -> int:
    """下载并写入 fanart.jpg；返回写入字节数，失败返回 0。"""
    dest = Path(work_dir) / "fanart.jpg"
    if dest.exists():
        return 0
    try:
        data = fetch(image_url)
    except Exception:  # noqa: BLE001
        return 0
    if not data or not data.startswith(JPEG_MAGIC):
        return 0
    dest.parent.mkdir(parents=True, exist_ok=True)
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


def apply_items(root, items, workers=8, limit=0, fetch=fetch_bytes):
    root = Path(root)
    planned = items[:limit] if limit and limit > 0 else items
    stats = {"planned": len(planned), "written": 0, "bytes": 0, "failed": 0}
    if not planned:
        return stats

    def job(item):
        url = IMAGE_URL + item["backdrop"]
        return item, save_fanart(root / item["path"], url, fetch=fetch)

    with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for item, written in pool.map(job, planned):
            if written:
                stats["written"] += 1
                stats["bytes"] += written
            else:
                stats["failed"] += 1
    return stats


def write_provenance(root, items, path=None):
    """合并写入 TMDB fanart 来源记录（按 path 去重）。"""
    root = Path(root)
    dest = Path(path) if path else (root / "provenance" / "tmdb_fanart.json")
    existing = []
    try:
        existing = json.loads(dest.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except (OSError, ValueError):
        existing = []
    by_path = {}
    for row in existing:
        if isinstance(row, dict) and row.get("path"):
            by_path[row["path"]] = row
    for item in items:
        if not (root / item["path"] / "fanart.jpg").exists():
            continue
        tmdb = item.get("tmdb")
        row = {
            "path": item["path"],
            "tmdb": int(tmdb) if str(tmdb).isdigit() else tmdb,
            "backdrop": item["backdrop"],
        }
        if item.get("title_source") == "alt_title":
            row["title_source"] = "alt_title"
        by_path[item["path"]] = row
    rows = [by_path[k] for k in sorted(by_path)]
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, dest)
    return len(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(DEFAULT_META_ROOT))
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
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
        "skipped_title": len(plan["skipped_title"]),
        "skipped_year": len(plan.get("skipped_year") or []),
        "skipped_nobackdrop": len(plan["skipped_nobackdrop"]),
        "errors": len(plan["errors"]),
        "alt_title": sum(1 for it in items if it.get("title_source") == "alt_title"),
        "items": [{"title": it["title"], "tmdb": it["tmdb"], "backdrop": it["backdrop"],
                   "title_source": it.get("title_source") or "name"}
                  for it in items[:50]],
    }
    if args.apply and items:
        stats = apply_items(args.root, items, workers=args.workers)
        out["apply"] = stats
        out["provenance"] = write_provenance(args.root, items)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("缺 fanart 且有 TMDB backdrop 待补：%d 部（其中靠别名命中 %d；无倒影/无 backdrop %d，标题不一致跳过 %d，年份不符跳过 %d，错误 %d）%s" % (
            len(items), out["alt_title"], len(plan["skipped_nobackdrop"]), len(plan["skipped_title"]),
            len(plan.get("skipped_year") or []),
            len(plan["errors"]), "" if args.apply else "，dry-run 未写入"))
        for it in items[:5]:
            print("  - %s (tmdb %s)" % (it["title"], it["tmdb"]))
        if "apply" in out:
            s = out["apply"]
            print("已写入 fanart.jpg %d 张 / %d 字节，失败 %d，provenance 记录 %d 条" % (
                s["written"], s["bytes"], s["failed"], out["provenance"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
