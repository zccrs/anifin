#!/usr/bin/env python3
"""用 TMDB 搜索 API 为缺少 tmdb id 的作品寻找并校验 TMDB id。

与 ``backfill_tmdb_from_ids.py``（校验历史缓存候选）不同，本工具直接调用
``/search/tv`` 与 ``/search/movie``，用作品标题及其别名（去掉季号的基础名、
tvshow.nfo 的 originaltitle、分集文件名保留的原名）检索，再按与其它 TMDB 工具
相同的严格口径校验，只有**唯一**候选通过时才接受：

1. 标题规范化相似度 >= 0.85（基础名不达标时才查 ``alternative_titles``）；
2. TV：TMDB 详情里**恰好一个**正式季（season_number > 0）同时满足
   ``episode_count == 作品集数`` 且 ``air_date`` 年份 == 作品 year（只认同年）；
3. Movie：``release_date`` 年份 == 作品 year。

多个不同 (kind, id) 同时通过记为 ambiguous 跳过。默认 dry-run，``--apply`` 才写盘；
写入 catalog ``tmdb``、作品 NFO ``<tmdbid>/<uniqueid>``、``tmdb_ids.json``
（source=tmdb-search）。API key 解析顺序与其它 TMDB 工具一致，绝不在日志/文件输出。

用法：
  python3 tools/backfill_tmdb_from_search.py [--root builtin_meta] \
      [--config /data/config.json] [--limit N] [--workers 8] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import difflib
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backfill_tmdb_from_bangumi as B  # noqa: E402
import backfill_tmdb_from_media_index as M  # noqa: E402
from validate_bangumi_mapping import normalize_title  # noqa: E402

BASE_URL = "https://api.themoviedb.org/3"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
KINDS = ("tv", "movie")
SEASON_RE = re.compile(
    r"\s*(?:第\s*[0-9一二三四五六七八九十百]+\s*[季部期]|Season\s*\d+|S\d+).*$", re.I)
MAX_QUERIES = 3
TOP_RESULTS = 5
MIN_FUZZY_RATIO = 0.88


def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("TMDB HTTP %s" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("TMDB request failed: %s" % type(exc).__name__) from None


def search_url(kind, query, key):
    return "%s/search/%s?api_key=%s&language=zh-CN&include_adult=false&query=%s" % (
        BASE_URL, kind, key, urllib.parse.quote(str(query), safe=""))


def search_tmdb(kind, query, key, get_json=_get_json):
    payload = get_json(search_url(kind, query, key)) or {}
    return [r for r in payload.get("results") or [] if isinstance(r, dict)]


def _strip_season(title):
    base = SEASON_RE.sub("", str(title or "")).strip()
    return base or str(title or "").strip()


def _strict_title_match(title, names, allow_containment):
    """比 title_ratio 更严格的标题判定：排除短标题/副标题误配。

    - 规范化后完全相等必然通过；
    - TV 允许「去季号后的基础名是 TMDB 名的前缀」（如 风姿物语 仙罗篇 → 风姿物语），
      但短名必须至少 4 个字符，避免「星」命中「明星大侦探」、「猫」命中「猫眼三姐妹」；
    - 其余只接受序列相似度 >= MIN_FUZZY_RATIO；Movie 不做包含匹配
      （避免「哆啦A梦」命中「哆啦A梦：新·大雄的海底鬼岩城」这类续作电影）。
    """
    a = normalize_title(title)
    if not a:
        return False
    for n in names or []:
        b = normalize_title(n)
        if not b:
            continue
        if a == b:
            return True
        if allow_containment:
            short, long = (a, b) if len(a) <= len(b) else (b, a)
            if len(short) >= 4 and long.startswith(short):
                return True
        if difflib.SequenceMatcher(None, a, b).ratio() >= MIN_FUZZY_RATIO:
            return True
    return False


def _nfo_original_titles(root, work):
    rel = str(work.get("path") or "").strip("/")
    if not rel:
        return []
    name = "movie.nfo" if str(work.get("library")) == "电影" else "tvshow.nfo"
    path = Path(root) / rel / name
    try:
        node = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return []
    out = []
    for tag in ("originaltitle", "sorttitle", "title"):
        val = (node.findtext(tag) or "").strip()
        if val:
            out.append(val)
    return out


def _filename_title(root, work):
    rel = str(work.get("path") or "").strip("/")
    if not rel:
        return ""
    base = Path(root) / rel
    try:
        seasons = sorted(base.glob("Season *"))
        if not seasons:
            return ""
        files = sorted(seasons[0].glob("*.nfo"))[:1] + sorted(seasons[0].glob("*.strm"))[:1]
    except OSError:
        return ""
    for path in files:
        stem = re.sub(r"\s*-\s*S\d{1,2}E\d{1,3}.*$", "", path.stem)
        stem = re.sub(r"\s*\(\d{4}\)$", "", stem)
        stem = re.sub(r"\s+", " ", stem).strip()
        if stem:
            return stem
    return ""


def queries_for(root, work):
    """按优先级给出最多 MAX_QUERIES 个去重搜索词（标题 → 基础名 → 原标题）。"""
    title = str(work.get("title") or "").strip()
    cands = [title]
    base = _strip_season(title)
    if base and base != title:
        cands.append(base)
    cands += _nfo_original_titles(root, work)
    cands.append(_filename_title(root, work))
    out = []
    seen = set()
    for q in cands:
        q = re.sub(r"\s+", " ", str(q or "")).strip()
        key = q.casefold()
        if not q or key in seen:
            continue
        seen.add(key)
        out.append(q)
        if len(out) >= MAX_QUERIES:
            break
    return out


def work_episodes(work):
    total = sum(len((s or {}).get("episodes") or []) for s in work.get("seasons") or [])
    if total:
        return total
    try:
        return int(work.get("episodes") or 0)
    except (TypeError, ValueError):
        return 0


def collect_targets(root, catalog=None):
    root = Path(root)
    catalog = catalog if catalog is not None else B.load_catalog(root)
    out = []
    for work in catalog.get("works") or []:
        if str(work.get("tmdb") or "").strip():
            continue
        year = str(work.get("year") or "").strip()
        if not year.isdigit():
            continue
        out.append({
            "work_id": str(work.get("id") or ""),
            "title": str(work.get("title") or ""),
            "year": year,
            "episodes": work_episodes(work),
            "path": str(work.get("path") or ""),
        })
    return out


def scan(root, key, limit=0, workers=8, search_fn=None, detail_fn=None, alt_fn=None):
    root = Path(root)
    catalog = B.load_catalog(root)
    targets = collect_targets(root, catalog)
    if limit:
        targets = targets[:limit]
    search_fn = search_fn or (lambda kind, query: search_tmdb(kind, query, key))
    detail_fn = detail_fn or (lambda kind, tid: B.fetch_detail(kind, tid, key))
    alt_fn = alt_fn or (lambda kind, tid: M.fetch_alt_titles(kind, tid, key))

    def one(t):
        queries = queries_for(root, t)
        passing = {}
        seen = set()
        reasons = []
        errors = []
        tried = 0
        for query in queries:
            for kind in KINDS:
                if kind == "movie" and int(t.get("episodes") or 0) > 1:
                    continue
                try:
                    rows = search_fn(kind, query)
                except RuntimeError as exc:
                    errors.append(str(exc))
                    continue
                for row in (rows or [])[:TOP_RESULTS]:
                    tid = str(row.get("id") or "").strip()
                    if not tid or (kind, tid) in seen:
                        continue
                    seen.add((kind, tid))
                    tried += 1
                    try:
                        payload = detail_fn(kind, tid)
                    except RuntimeError as exc:
                        errors.append(str(exc))
                        continue
                    allow_containment = kind == "tv"
                    names = M.base_names(payload or {}, kind)
                    alts = []
                    if not _strict_title_match(t["title"], names, allow_containment):
                        try:
                            alts = alt_fn(kind, tid) or []
                        except RuntimeError:
                            alts = []
                    if not _strict_title_match(t["title"], names + alts, allow_containment):
                        reasons.append("title_mismatch")
                        continue
                    cand = dict(t, kind=kind, tmdb=tid)
                    ok, info = M.validate(cand, payload, alts)
                    if ok:
                        passing[(kind, tid)] = dict(cand, query=query, **info)
                    else:
                        reasons.append(info.get("reason") or "rejected")
        unique = list(passing.values())
        if len(unique) == 1:
            return t, unique[0], None, None, tried
        if len(unique) > 1:
            return t, None, "ambiguous", None, tried
        reason = Counter(reasons).most_common(1)[0][0] if reasons else "no_match"
        return t, None, reason, errors or None, tried

    if workers > 1 and len(targets) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(targets))) as ex:
            rows = list(ex.map(one, targets))
    else:
        rows = [one(t) for t in targets]
    accepted, rejected, errors = [], [], []
    for t, acc, reason, errs, tried in rows:
        if acc is not None:
            accepted.append(acc)
        else:
            rejected.append(dict(t, reason=reason))
        for e in errs or []:
            errors.append(dict(t, error=e))
    return catalog, targets, accepted, rejected, errors


def _nfo_path(root, work):
    base = Path(root) / str(work.get("path") or "").strip("/")
    tv, movie = base / "tvshow.nfo", base / "movie.nfo"
    if str(work.get("library")) == "电影":
        return movie
    if not tv.is_file() and movie.is_file():
        return movie
    return tv


def apply(root, accepted, catalog):
    root = Path(root)
    by_id = {str(w.get("id")): w for w in catalog.get("works") or []}
    ids_path = root / "tmdb_ids.json"
    tmdb_ids = json.loads(ids_path.read_text(encoding="utf-8")) if ids_path.is_file() else {}
    stats = {"catalog_updated": 0, "nfo_updated": 0, "tmdb_ids_updated": 0}
    for item in accepted:
        work = by_id.get(item["work_id"])
        if work is None or str(work.get("tmdb") or "").strip():
            continue
        work["tmdb"] = item["tmdb"]
        stats["catalog_updated"] += 1
        rel = str(work.get("path") or "").strip("/")
        if rel:
            nfo = _nfo_path(root, work)
            if B._set_nfo_tmdb(nfo, item["tmdb"]):
                stats["nfo_updated"] += 1
        tmdb_ids[item["work_id"]] = {
            "tmdb": item["tmdb"],
            "title": item["title"],
            "year": item["year"],
            "source": "tmdb-search",
            "kind": item["kind"],
            "query": item.get("query") or "",
        }
        stats["tmdb_ids_updated"] += 1
    if stats["catalog_updated"]:
        raw = gzip.compress(json.dumps(catalog, ensure_ascii=False).encode("utf-8"), mtime=0)
        cat_path = root / "catalog.json.gz"
        tmp = cat_path.with_name(cat_path.name + ".anifin-tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, cat_path)
        tmp_ids = ids_path.with_name(ids_path.name + ".anifin-tmp")
        tmp_ids.write_text(json.dumps(tmdb_ids, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_ids, ids_path)
    return stats


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    key = B.tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）")
        return 2
    catalog, targets, accepted, rejected, errors = scan(
        args.root, key, limit=args.limit, workers=args.workers)
    reasons = Counter(r["reason"] for r in rejected)
    out = {
        "targets": len(targets),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "errors": len(errors),
        "reject_reasons": dict(reasons),
        "items": [{"title": it["title"], "year": it["year"], "episodes": it["episodes"],
                   "work_id": it["work_id"], "kind": it["kind"], "tmdb": it["tmdb"],
                   "season": it.get("season"),
                   "query": it.get("query"), "title_ratio": it.get("title_ratio"),
                   "title_source": it.get("title_source")} for it in accepted],
    }
    if args.apply and accepted:
        out["apply"] = apply(args.root, accepted, catalog)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("目标 %d 部，接受 %d，拒绝 %d（%s），请求错误 %d%s" % (
            len(targets), len(accepted), len(rejected),
            ", ".join("%s=%d" % kv for kv in sorted(reasons.items())),
            len(errors), "" if args.apply else "，dry-run 未写入"))
        for it in accepted[:40]:
            print("  + %s (%s, %d 集) -> %s %s S%s [query=%s, %s %.2f]" % (
                it["title"], it["year"], it["episodes"], it["kind"], it["tmdb"],
                it.get("season"), it.get("query"), it.get("title_source"),
                it.get("title_ratio") or 0))
        if "apply" in out:
            s = out["apply"]
            print("已写入 catalog %d 部，NFO %d 个，tmdb_ids %d 条" % (
                s["catalog_updated"], s["nfo_updated"], s["tmdb_ids_updated"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
