#!/usr/bin/env python3
"""用 ``tmdb_ids.json`` 里的既有候选为缺 tmdb 的 catalog 作品补写 TMDB id。

背景：``tmdb_ids.json`` 记录了之前搜索阶段得到的候选 id（source 多为 ``search``
/ ``search_orig``）。这些候选只是「标题搜索命中」，未经严格校验，不能直接写回
catalog。本工具按与 ``backfill_tmdb_from_media_index.py`` 相同的严格口径逐条复核：

1. 作品当前没有 ``tmdb``，且 ``tmdb_ids.json`` 有数字型候选 id；
2. 依次尝试 TV 与 Movie 两个实体（同一数字 id 在 TV/Movie 命名空间可能都存在）；
3. 标题：TMDB 名称（name/original_name，或 movie 的 title/original_title）规范
   化后相似度 >= 0.85；基础名不达标时才取 ``alternative_titles`` 再比；
4. TV：必须**恰好一个**正式季（``season_number > 0``）同时满足
   ``episode_count == 作品集数`` 且 ``air_date`` 年份 == 作品 year（只认同年）；
   若仅因 TMDB 把多季合并成一条（``season_none``）失败，回退到分集播出日期校验：
   逐个正式季取 ``/tv/{id}/season/{n}``，统计 ``air_date`` 落在作品年内、集数恰好
   等于作品集数的季，唯一命中即接受（``season_source=episodes``）；
5. Movie：``release_date`` 年份 == 作品 year；
6. 只有一个实体通过校验才接受；TV 与 Movie 都通过视为歧义跳过（``ambiguous_kind``）。

写入：``catalog.json.gz`` 的 ``tmdb``、作品 ``tvshow.nfo`` / ``movie.nfo`` 的
``<tmdbid>`` + ``<uniqueid type="tmdb">``，并把 ``tmdb_ids.json`` 对应条目
``source`` 更新为 ``validated``（保留原有标题/年份等字段）。默认 dry-run，
``--apply`` 才写盘。API key 解析顺序与其它 TMDB 工具一致（``TMDB_API_KEY`` →
``--config`` / ``ANIFIN_CONFIG`` / ``/data/config.json``），绝不在日志或文件里输出 key。

用法：
  python3 tools/backfill_tmdb_from_ids.py [--root builtin_meta] \
      [--config /data/config.json] [--limit N] [--workers 8] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
from pathlib import Path

import backfill_tmdb_from_anilist as A  # noqa: E402
import backfill_tmdb_from_bangumi as B  # noqa: E402
import backfill_tmdb_from_media_index as M  # noqa: E402

KINDS = ("tv", "movie")
FOUND = "found"


def collect_candidates(root, catalog=None):
    """列出 catalog 缺 tmdb、但 tmdb_ids.json 有数字候选的作品。"""
    root = Path(root)
    catalog = catalog if catalog is not None else B.load_catalog(root)
    ids_path = root / "tmdb_ids.json"
    tmdb_ids = json.loads(ids_path.read_text(encoding="utf-8")) if ids_path.is_file() else {}
    out = []
    for work in catalog.get("works") or []:
        if str(work.get("tmdb") or "").strip():
            continue
        wid = str(work.get("id") or "")
        row = tmdb_ids.get(wid)
        if not isinstance(row, dict):
            continue
        tid = str(row.get("tmdb") or "").strip()
        if not tid.isdigit():
            continue
        out.append({
            "work_id": wid,
            "title": str(work.get("title") or ""),
            "year": str(work.get("year") or ""),
            "episodes": M.work_episodes(work),
            "path": str(work.get("path") or ""),
            "tmdb": tid,
            "source": str(row.get("source") or ""),
        })
    return out


def _try_kind(cand, kind, detail_fn, alt_fn):
    """尝试一个实体；不存在返回 None，否则返回 (payload, (ok, info))。"""
    try:
        payload = detail_fn(kind, cand["tmdb"])
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return None
        raise
    cc = dict(cand, kind=kind)
    alts = []
    if M.title_score(cand["title"], M.base_names(payload or {}, kind)) < M.MIN_TITLE_RATIO:
        try:
            alts = alt_fn(kind, cand["tmdb"]) or []
        except RuntimeError:
            alts = []
    return payload, M.validate(cc, payload, alts)


def evaluate(cand, detail_fn, alt_fn, season_fn=None):
    """校验单个候选，返回 (accepted_row|None, rejected_row|None, error|None)。"""
    found = {}
    errors = []
    for kind in KINDS:
        try:
            res = _try_kind(cand, kind, detail_fn, alt_fn)
        except RuntimeError as exc:
            errors.append(str(exc))
            continue
        if res is not None:
            found[kind] = res
    if errors and len(found) < len(KINDS):
        return None, None, dict(cand, error="; ".join(errors))
    if not found:
        return None, dict(cand, kind=None, reason="not_found"), None
    good = []
    for k, (payload, (ok, info)) in found.items():
        if not ok and k == "tv" and season_fn is not None \
                and info.get("reason") == "season_none" and cand.get("episodes"):
            # TMDB 把多季合并成一条时，按分集播出年份回退确定季号。
            try:
                season, _why = A.pick_season_by_episodes(
                    payload, cand["tmdb"], cand["episodes"], cand.get("year"),
                    lambda no: season_fn(cand["tmdb"], no))
            except RuntimeError:
                season = None
            if season is not None:
                ok = True
                info = dict(info, reason="ok", season=season, season_source="episodes")
        if ok:
            good.append((k, info))
    if len(good) == 1:
        kind, info = good[0]
        return dict(cand, **info, kind=kind), None, None
    if len(good) > 1:
        return None, dict(cand, kind=None, reason="ambiguous_kind"), None
    # 都不合格：TV 优先取原因（更常见），否则取 movie
    if "tv" in found:
        kind, info = "tv", found["tv"][1][1]
    else:
        kind, (_payload, (_ok, info)) = next(iter(found.items()))
    return None, dict(cand, **info, kind=kind), None


def scan(root, key, detail_fn=None, alt_fn=None, season_fn=None, workers=8, limit=0):
    root = Path(root)
    catalog = B.load_catalog(root)
    cands = collect_candidates(root, catalog)
    if limit:
        cands = cands[:limit]
    detail_fn = detail_fn or (lambda kind, tid: B.fetch_detail(kind, tid, key))
    alt_fn = alt_fn or (lambda kind, tid: M.fetch_alt_titles(kind, tid, key))
    season_fn = season_fn or (
        lambda tid, no: M._get_json("%s/tv/%s/season/%s?api_key=%s&language=zh-CN" % (
            M.BASE_URL, tid, no, key)))

    def one(c):
        return evaluate(c, detail_fn, alt_fn, season_fn)

    results = []
    if workers > 1 and len(cands) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(cands))) as ex:
            results = list(ex.map(one, cands))
    else:
        results = [one(c) for c in cands]
    accepted, rejected, errors = [], [], []
    for acc, rej, err in results:
        if err is not None:
            errors.append(err)
        elif acc is not None:
            accepted.append(acc)
        else:
            rejected.append(rej)
    return catalog, cands, accepted, rejected, errors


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
            nfo = root / rel / ("movie.nfo" if str(work.get("library")) == "电影" else "tvshow.nfo")
            if B._set_nfo_tmdb(nfo, item["tmdb"]):
                stats["nfo_updated"] += 1
        cur = tmdb_ids.get(item["work_id"])
        if isinstance(cur, dict):
            cur["source"] = "validated"
            cur["kind"] = item["kind"]
            stats["tmdb_ids_updated"] += 1
    if stats["catalog_updated"]:
        import gzip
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
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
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
    catalog, cands, accepted, rejected, errors = scan(
        args.root, key, workers=args.workers, limit=args.limit)
    reasons = {}
    for r in rejected:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    out = {
        "candidates": len(cands),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "errors": len(errors),
        "reject_reasons": reasons,
        "error_items": [{"title": it["title"], "tmdb": it["tmdb"], "error": it.get("error")} for it in errors],
        "items": [{"title": it["title"], "year": it["year"], "tmdb": it["tmdb"],
                   "kind": it["kind"], "season": it.get("season"),
                   "title_ratio": it.get("title_ratio")} for it in accepted],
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
        for it in accepted[:20]:
            print("  + %s (%s) -> %s %s S%s [%.2f]" % (
                it["title"], it["year"], it["kind"], it["tmdb"],
                it.get("season"), it.get("title_ratio") or 0))
        if "apply" in out:
            s = out["apply"]
            print("已写入 catalog %d 部，NFO %d 个，tmdb_ids 更新 %d 条" % (
                s["catalog_updated"], s["nfo_updated"], s["tmdb_ids_updated"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
