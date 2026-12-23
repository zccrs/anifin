#!/usr/bin/env python3
"""用 media-index 的 id-map（Bangumi ↔ AniList ↔ TMDB）补齐 catalog 缺失的 TMDB id。

数据来源：media-index 数据集的 ``id-map.json``（按 AniList id 索引，字段含
``bangumi``、``tmdb``、``tmdb_type``）与 ``builtin_meta/automation/bangumi-state.json``
（作品 → Bangumi subject）。

严格口径（任一不满足即跳过，宁缺毋滥）：
1. 作品当前没有 tmdb id，且有 Bangumi subject；
2. 该 subject 在 id-map 中只对应**一个** AniList 条目，且该条目带 ``tmdb`` 与
   ``tmdb_type``（tv/movie）；
3. TV：TMDB 详情里必须**恰好一个**正式季（``season_number > 0``）同时满足
   ``episode_count == 作品集数`` 且 ``air_date`` 年份 == 作品 year。只认同年——
   实测放宽 ±1 年会把「王者天下 第六季 (2025)」错配到 2024 年播出的 TMDB S5；
4. 标题：与 TMDB 名称（name/title/original_name/original_title）或
   ``alternative_titles`` 中的各国译名（CN/TW/HK/JP/US…）规范化后相似度
   >= 0.85 才接受（``title_ratio``，含互相包含）；记录命中的来源；
5. 年份：TV 由第 3 条保证（目标季 air_date）；Movie 要求 ``release_date``
   的年份与作品 year 相同。

写入：``catalog.json.gz`` 的 ``tmdb``、``tmdb_ids.json``（source=media-index）、
作品 ``tvshow.nfo`` / ``movie.nfo`` 的 ``<tmdbid>`` 与 ``<uniqueid type="tmdb">``。
默认 dry-run，``--apply`` 才写盘。API key 解析顺序与其它 TMDB 工具一致
（``TMDB_API_KEY`` → ``--config`` / ``ANIFIN_CONFIG`` / ``/data/config.json``），
绝不在日志或文件里输出 key。

用法：
  python3 tools/backfill_tmdb_from_media_index.py [--root builtin_meta] \
      [--media-index /path/to/media-index/data] [--config /data/config.json] \
      [--limit N] [--workers 8] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backfill_tmdb_from_bangumi as B  # noqa: E402
from validate_bangumi_mapping import title_ratio  # noqa: E402

BASE_URL = "https://api.themoviedb.org/3"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_MEDIA_INDEX = "/home/abc/.hermes/workspace/datasets/media-index/data"
MIN_TITLE_RATIO = 0.85
KINDS = ("tv", "movie")


def _get_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("TMDB HTTP %s" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("TMDB request failed: %s" % type(exc).__name__) from None


def fetch_alt_titles(kind, tmdb_id, key, get_json=_get_json):
    """取 TMDB alternative_titles（TV 用 results、Movie 用 titles）。"""
    url = "%s/%s/%s/alternative_titles?api_key=%s" % (
        BASE_URL, kind, urllib.parse.quote(str(tmdb_id), safe=""), key)
    payload = get_json(url)
    rows = (payload or {}).get("results")
    if rows is None:
        rows = (payload or {}).get("titles")
    return [str(r.get("title") or "") for r in rows or []
            if isinstance(r, dict) and r.get("title")]


def load_idmap(media_index):
    data = json.loads((Path(media_index) / "id-map.json").read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def reverse_bangumi(idmap):
    """subject -> [(anilist_id, row), ...]（只列带 bangumi 的条目）。"""
    rev = {}
    for aid, row in idmap.items():
        if not isinstance(row, dict):
            continue
        b = row.get("bangumi")
        if b in (None, ""):
            continue
        rev.setdefault(str(b), []).append((str(aid), row))
    return rev


def work_episodes(work):
    try:
        n = int(work.get("episodes") or 0)
    except (TypeError, ValueError):
        n = 0
    if n > 0:
        return n
    total = 0
    for s in work.get("seasons") or []:
        total += len((s or {}).get("episodes") or [])
    return total


def collect_candidates(root, media_index, catalog=None):
    """列出缺 tmdb 且可经 Bangumi subject 唯一映射到 TMDB 的作品。"""
    root = Path(root)
    catalog = catalog if catalog is not None else B.load_catalog(root)
    st_path = root / "automation" / "bangumi-state.json"
    state = json.loads(st_path.read_text(encoding="utf-8")) if st_path.is_file() else {}
    subjects = {}
    for sid, row in (state.get("subjects") or {}).items():
        wid = str((row or {}).get("work_id") or "")
        if wid:
            subjects[wid] = str(sid)
    rev = reverse_bangumi(load_idmap(media_index))
    out = []
    for work in catalog.get("works") or []:
        if str(work.get("tmdb") or "").strip():
            continue
        sid = subjects.get(str(work.get("id")))
        if not sid:
            continue
        rows = rev.get(sid) or []
        if len(rows) != 1:
            continue
        aid, row = rows[0]
        tid = str(row.get("tmdb") or "").strip()
        kind = str(row.get("tmdb_type") or "").strip()
        if not tid or kind not in KINDS:
            continue
        out.append({
            "work_id": str(work.get("id")),
            "title": str(work.get("title") or ""),
            "year": str(work.get("year") or ""),
            "episodes": work_episodes(work),
            "path": str(work.get("path") or ""),
            "subject_id": sid,
            "anilist": aid,
            "kind": kind,
            "tmdb": tid,
            "season": None,
        })
    return out


def pick_season(payload, episodes, year):
    """按「集数相等 + 同年 air_date」唯一确定 TMDB 季号；无或歧义返回 (None, reason)。"""
    if not str(year or "").isdigit() or not episodes:
        return None, "year_or_episodes_missing"
    hits = []
    for item in (payload or {}).get("seasons") or []:
        if not isinstance(item, dict):
            continue
        try:
            no = int(item.get("season_number"))
        except (TypeError, ValueError):
            continue
        if no <= 0:
            continue
        try:
            cnt = int(item.get("episode_count"))
        except (TypeError, ValueError):
            continue
        if cnt != int(episodes):
            continue
        if str(item.get("air_date") or "")[:4] != str(year):
            continue
        hits.append(no)
    if len(hits) == 1:
        return hits[0], "ok"
    if len(hits) > 1:
        return None, "season_ambiguous"
    return None, "season_none"


def base_names(payload, kind):
    if kind == "movie":
        raw = [payload.get("title"), payload.get("original_title"), payload.get("name")]
    else:
        raw = [payload.get("name"), payload.get("original_name"), payload.get("title")]
    return [str(n) for n in raw if n]


def title_score(title, names):
    return max([title_ratio(title, n) for n in names if n] or [0.0])


def validate(cand, payload, alt_titles=None):
    """校验 TMDB 详情/详情+译名是否与作品一致，返回 (ok, info)。"""
    kind = cand.get("kind")
    names = base_names(payload, kind)
    score = title_score(cand["title"], names)
    source = "base"
    if score < MIN_TITLE_RATIO and alt_titles:
        for alt in alt_titles:
            r = title_ratio(cand["title"], alt)
            if r > score:
                score, source = r, "alt"
    info = {"title_ratio": round(score, 2), "title_source": source}
    if score < MIN_TITLE_RATIO:
        return False, dict(info, reason="title_mismatch")
    year = str(cand.get("year") or "")
    if kind == "movie":
        if str(payload.get("release_date") or "")[:4] != year:
            return False, dict(info, reason="year_mismatch")
        return True, dict(info, reason="ok", season=None)
    season, why = pick_season(payload, cand.get("episodes"), year)
    if season is None:
        return False, dict(info, reason=why)
    return True, dict(info, reason="ok", season=season)


def scan(root, media_index, key, detail_fn=None, alt_fn=None, workers=8, limit=0):
    root = Path(root)
    catalog = B.load_catalog(root)
    cands = collect_candidates(root, media_index, catalog)
    if limit:
        cands = cands[:limit]
    detail_fn = detail_fn or (lambda c: B.fetch_detail(c["kind"], c["tmdb"], key))
    alt_fn = alt_fn or (lambda c: fetch_alt_titles(c["kind"], c["tmdb"], key))

    def one(c):
        try:
            payload = detail_fn(c)
        except RuntimeError as exc:
            return c, None, None, str(exc)
        alts = []
        # 先用基础名判断；只有基础名不达标时才取 alternative_titles，避免无谓请求
        if title_score(c["title"], base_names(payload or {}, c["kind"])) < MIN_TITLE_RATIO:
            try:
                alts = alt_fn(c) or []
            except RuntimeError:
                alts = []
        return c, payload, alts, None

    results = []
    if workers > 1 and len(cands) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(cands))) as ex:
            results = list(ex.map(one, cands))
    else:
        results = [one(c) for c in cands]
    accepted, rejected, errors = [], [], []
    for c, payload, alts, err in results:
        if err is not None:
            errors.append(dict(c, error=err))
            continue
        ok, info = validate(c, payload, alts)
        row = dict(c, **info)
        (accepted if ok else rejected).append(row)
    return catalog, cands, accepted, rejected, errors


def apply(root, accepted, catalog, source="media-index"):
    root = Path(root)
    by_id = {str(w.get("id")): w for w in catalog.get("works") or []}
    ids_path = root / "tmdb_ids.json"
    tmdb_ids = json.loads(ids_path.read_text(encoding="utf-8")) if ids_path.is_file() else {}
    stats = {"catalog_updated": 0, "nfo_updated": 0, "tmdb_ids_added": 0}
    for item in accepted:
        work = by_id.get(item["work_id"])
        if work is None or str(work.get("tmdb") or "").strip():
            continue
        work["tmdb"] = item["tmdb"]
        stats["catalog_updated"] += 1
        rel = str(work.get("path") or "").strip("/")
        if rel:
            nfo = root / rel / ("movie.nfo" if str(work.get("library")) == "电影" else "tvshow.nfo")
            if B._set_nfo_tmdb(nfo, item["tmdb"]):
                stats["nfo_updated"] += 1
        cur = tmdb_ids.get(item["work_id"])
        same = isinstance(cur, dict) and str(cur.get("tmdb") or "").strip() == str(item["tmdb"])
        if not same:
            entry = {
                "tmdb": item["tmdb"],
                "title": item["title"],
                "year": item["year"],
                "source": source,
            }
            if item.get("subject_id"):
                entry["subject_id"] = item["subject_id"]
            if item.get("anilist"):
                entry["anilist"] = item["anilist"]
            tmdb_ids[item["work_id"]] = entry
            stats["tmdb_ids_added"] += 1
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
    ap.add_argument("--media-index", default=DEFAULT_MEDIA_INDEX)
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
    catalog, cands, accepted, rejected, errors = scan(
        args.root, args.media_index, key, workers=args.workers, limit=args.limit)
    reasons = {}
    for r in rejected:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    out = {
        "candidates": len(cands),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "errors": len(errors),
        "reject_reasons": reasons,
        "items": [{"title": it["title"], "year": it["year"], "episodes": it["episodes"],
                   "anilist": it["anilist"], "tmdb": it["tmdb"], "kind": it["kind"],
                   "season": it.get("season"), "title_ratio": it.get("title_ratio"),
                   "title_source": it.get("title_source")} for it in accepted],
    }
    if args.apply and accepted:
        out["apply"] = apply(args.root, accepted, catalog)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("候选 %d，接受 %d，拒绝 %d（%s），请求错误 %d%s" % (
            len(cands), len(accepted), len(rejected),
            ", ".join("%s=%d" % kv for kv in sorted(reasons.items())),
            len(errors), "" if args.apply else "，dry-run 未写入"))
        for it in accepted[:30]:
            print("  + %s (%s, %d 集) -> %s %s S%s [anilist %s, %s %.2f]" % (
                it["title"], it["year"], it["episodes"], it["kind"], it["tmdb"],
                it.get("season"), it["anilist"], it.get("title_source"), it.get("title_ratio") or 0))
        if "apply" in out:
            s = out["apply"]
            print("已写入 catalog %d 部，NFO %d 个，tmdb_ids 新增 %d 条" % (
                s["catalog_updated"], s["nfo_updated"], s["tmdb_ids_added"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
