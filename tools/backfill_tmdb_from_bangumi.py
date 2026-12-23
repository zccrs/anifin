#!/usr/bin/env python3
"""用 bangumi-tmdb 映射为缺少 tmdb id 的动漫作品补齐 TMDB id。

数据来源：``builtin_meta/automation/bangumi-state.json``（作品 → Bangumi subject）
与 ``builtin_meta/bangumi_tmdb.json``（Bangumi subject → TMDB tv/movie target）。

严格口径（任一不满足即跳过，不写错误数据）：
1. 作品当前没有 tmdb id；
2. subject 在 bangumi_tmdb.json 中唯一映射到一个 (type, id)（多个 target 指向
   同一 id 视为唯一，例如 season 0/1 同 id）；
3. TMDB 详情接口确认真实存在；
4. 标题规范化后与 TMDB 中文名/原文名相似度 >= 0.85（或互相包含）；
5. 年份一致（差 ≤ 1）：tv 用目标季的 air_date（缺失时退回 first_air_date），
   movie 用 release_date；
6. 集数不矛盾：tv 目标季 episode_count 与作品集数都存在时要求相等。

写入：``catalog.json.gz`` 的 ``tmdb``、``tmdb_ids.json``、作品 ``tvshow.nfo`` /
``movie.nfo`` 的 ``<tmdbid>`` 与 ``<uniqueid type="tmdb">``。默认 dry-run，
``--apply`` 才写盘。API key 解析顺序与其它 TMDB 工具一致（环境变量
``TMDB_API_KEY`` → ``--config`` / ``ANIFIN_CONFIG`` / ``/data/config.json``），
绝不在日志或文件里输出 key。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

from validate_bangumi_mapping import normalize_title, title_ratio

BASE_URL = "https://api.themoviedb.org/3"
UA = "AnifinMetadataSync/1.0 (+https://github.com/zccrs/anifin-meta)"
DEFAULT_CONFIG = "/data/config.json"
MIN_TITLE_RATIO = 0.85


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
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("TMDB HTTP %s" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("TMDB request failed: %s" % type(exc).__name__) from None


def fetch_detail(kind, tmdb_id, key, get_json=_get_json):
    url = "%s/%s/%s?api_key=%s&language=zh-CN" % (
        BASE_URL, kind, urllib.parse.quote(str(tmdb_id), safe=""), key)
    return get_json(url)


def load_catalog(root):
    return json.loads(gzip.decompress((Path(root) / "catalog.json.gz").read_bytes()))


def collect_candidates(root, catalog=None):
    """列出 catalog 中缺 tmdb 且 bangumi_tmdb 唯一映射的作品。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    st_path = root / "automation" / "bangumi-state.json"
    state = json.loads(st_path.read_text(encoding="utf-8")) if st_path.is_file() else {}
    subjects = {}
    for sid, row in (state.get("subjects") or {}).items():
        wid = str((row or {}).get("work_id") or "")
        if wid:
            subjects[wid] = str(sid)
    bm_path = root / "bangumi_tmdb.json"
    bm = json.loads(bm_path.read_text(encoding="utf-8")) if bm_path.is_file() else {}
    out = []
    for work in catalog.get("works") or []:
        if str(work.get("tmdb") or "").strip():
            continue
        sid = subjects.get(str(work.get("id")))
        if not sid:
            continue
        row = bm.get(sid)
        if not isinstance(row, dict):
            continue
        targets = []
        for t in row.get("targets") or []:
            if not isinstance(t, dict):
                continue
            kind, tid = t.get("type"), t.get("id")
            if kind in ("tv", "movie") and tid is not None:
                targets.append((str(kind), str(tid), t.get("season")))
        keys = {(k, i) for k, i, _ in targets}
        if len(keys) != 1:
            continue
        kind, tid = next(iter(keys))
        seasons = [s for k, i, s in targets if (k, i) == (kind, tid) and s is not None]
        season = seasons[0] if seasons else None
        out.append({
            "work_id": str(work.get("id")),
            "title": str(work.get("title") or ""),
            "year": str(work.get("year") or ""),
            "episodes": int(work.get("episodes") or 0),
            "path": str(work.get("path") or ""),
            "subject_id": sid,
            "kind": kind,
            "tmdb": tid,
            "season": season,
        })
    return out


def _season_row(payload, season):
    if season is None:
        return None
    for item in payload.get("seasons") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("season_number")) == str(season):
            return item
    return None


def validate_candidate(cand, payload):
    """校验 TMDB 详情是否与作品一致，返回 (ok, info)。"""
    names = [payload.get("name"), payload.get("title"),
             payload.get("original_name"), payload.get("original_title")]
    names = [str(n) for n in names if n]
    ratio = max([title_ratio(cand["title"], n) for n in names] or [0.0])
    kind = cand["kind"]
    if kind == "tv":
        row = _season_row(payload, cand.get("season"))
        if cand.get("season") is not None and row is None:
            return False, {"reason": "season_missing", "title_ratio": round(ratio, 2)}
        date = (row or {}).get("air_date") or payload.get("first_air_date") or ""
        ep_count = (row or {}).get("episode_count")
    else:
        date = payload.get("release_date") or ""
        ep_count = None
    year = cand.get("year") or ""
    year_ok = False
    if date[:4].isdigit() and year.isdigit():
        year_ok = abs(int(date[:4]) - int(year)) <= 1
    info = {
        "title_ratio": round(ratio, 2),
        "air_date": date,
        "year_ok": year_ok,
        "episode_count": ep_count,
        "name": names[0] if names else "",
    }
    if ratio < MIN_TITLE_RATIO:
        return False, dict(info, reason="title_mismatch")
    if not year_ok:
        return False, dict(info, reason="year_mismatch")
    if cand.get("episodes") and ep_count and int(ep_count) != cand["episodes"]:
        return False, dict(info, reason="episode_mismatch")
    return True, dict(info, reason="ok")


def scan(root, key, detail_fn=None, workers=8, limit=0):
    root = Path(root)
    catalog = load_catalog(root)
    cands = collect_candidates(root, catalog)
    if limit:
        cands = cands[:limit]
    detail_fn = detail_fn or (lambda c: fetch_detail(c["kind"], c["tmdb"], key))

    def one(c):
        try:
            payload = detail_fn(c)
        except RuntimeError as exc:
            return c, None, str(exc)
        return c, payload, None

    results = []
    if workers > 1 and len(cands) > 1:
        with cf.ThreadPoolExecutor(max_workers=min(workers, len(cands))) as ex:
            results = list(ex.map(one, cands))
    else:
        results = [one(c) for c in cands]
    accepted, rejected, errors = [], [], []
    for c, payload, err in results:
        if err is not None:
            errors.append(dict(c, error=err))
            continue
        ok, info = validate_candidate(c, payload)
        row = dict(c, **info)
        (accepted if ok else rejected).append(row)
    return catalog, cands, accepted, rejected, errors


def _set_nfo_tmdb(nfo_path, tmdb_id):
    """给作品 NFO 写入 tmdbid/uniqueid；已有则不覆盖。返回是否修改。"""
    if not nfo_path.is_file():
        return False
    text = nfo_path.read_text(encoding="utf-8")
    if re.search(r"<tmdbid>\s*%s\s*</tmdbid>" % re.escape(tmdb_id), text):
        return False
    block = ('  <uniqueid type="tmdb" default="true">%s</uniqueid>\n'
             '  <tmdbid>%s</tmdbid>\n' % (escape(tmdb_id), escape(tmdb_id)))
    m = re.search(r"(^[ \t]*<rating>[^\n]*</rating>\n)", text, re.M)
    if m:
        new = text[:m.end()] + block + text[m.end():]
    else:
        m2 = re.search(r"</(?:tv|movie)>\s*$", text)
        if not m2:
            return False
        new = text[:m2.start()] + block + text[m2.start():]
    tmp = nfo_path.with_name(nfo_path.name + ".anifin-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, nfo_path)
    return True


def apply(root, accepted, catalog):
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
            if _set_nfo_tmdb(nfo, item["tmdb"]):
                stats["nfo_updated"] += 1
        if item["work_id"] not in tmdb_ids or not str((tmdb_ids.get(item["work_id"]) or {}).get("tmdb") or "").strip():
            tmdb_ids[item["work_id"]] = {
                "tmdb": item["tmdb"],
                "title": item["title"],
                "year": item["year"],
                "source": "bangumi-tmdb",
                "subject_id": item["subject_id"],
            }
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


def sync_existing_nfo(root, catalog=None):
    """给已有 tmdb 但 NFO 未写 tmdbid 的作品补齐 NFO 标记（只补缺失）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    changed = []
    for work in catalog.get("works") or []:
        tmdb = str(work.get("tmdb") or "").strip()
        rel = str(work.get("path") or "").strip("/")
        if not tmdb or not rel:
            continue
        nfo = root / rel / ("movie.nfo" if str(work.get("library")) == "电影" else "tvshow.nfo")
        if _set_nfo_tmdb(nfo, tmdb):
            changed.append(str(work.get("title") or ""))
    return changed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default=None, help="Anifin config.json 路径（读取 tmdb.api_key）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--sync-nfo", action="store_true", help="顺带补齐已有 tmdb 但 NFO 缺 tmdbid 的作品")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY 或 --config/ANIFIN_CONFIG//data/config.json 的 tmdb.api_key）")
        return 2
    catalog, cands, accepted, rejected, errors = scan(
        args.root, key, workers=args.workers, limit=args.limit)
    out = {
        "candidates": len(cands),
        "accepted": len(accepted),
        "rejected": len(rejected),
        "errors": len(errors),
        "items": [{"title": it["title"], "year": it["year"], "tmdb": it["tmdb"],
                   "kind": it["kind"], "season": it.get("season"),
                   "name": it["name"], "title_ratio": it["title_ratio"]} for it in accepted],
        "reject_reasons": {},
    }
    for r in rejected:
        out["reject_reasons"][r["reason"]] = out["reject_reasons"].get(r["reason"], 0) + 1
    if args.apply and accepted:
        out["apply"] = apply(args.root, accepted, catalog)
    if args.apply and args.sync_nfo:
        out["nfo_synced"] = sync_existing_nfo(args.root, catalog)
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("候选 %d，接受 %d，拒绝 %d（%s），请求错误 %d%s" % (
            len(cands), len(accepted), len(rejected),
            ", ".join("%s=%d" % kv for kv in sorted(out["reject_reasons"].items())),
            len(errors), "" if args.apply else "，dry-run 未写入"))
        for it in accepted[:10]:
            print("  + %s (%s) -> %s %s S%s [%s]" % (
                it["title"], it["year"], it["kind"], it["tmdb"], it.get("season"), it["name"]))
        if "apply" in out:
            s = out["apply"]
            print("已写入 catalog %d 部，NFO %d 个，tmdb_ids 新增 %d 条" % (
                s["catalog_updated"], s["nfo_updated"], s["tmdb_ids_added"]))
        if out.get("nfo_synced"):
            print("补齐既有 tmdb 的 NFO：%d 个（%s）" % (
                len(out["nfo_synced"]), "、".join(out["nfo_synced"][:5])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
