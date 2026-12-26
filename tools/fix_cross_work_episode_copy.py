#!/usr/bin/env python3
"""修正「跨作品分集复制」：同一 TMDB 条目拆成两条作品时按播出年份重新分派分集。

背景（见 ``tools/audit_cross_work_episode_copy.py``）：同一 TMDB 条目在 catalog 里被
拆成两条作品（如「胆大党 第一季」2024 与「胆大党 第二季」2025），拆季时两侧分集被
写成了同一段（后半段），第一季自己的前半段集号/日期丢失。TMDB 对这类作品常把两季
合并成**一个季**（胆大党 ``season 1`` = 24 集、鸭乃桥论 = 26 集），因此按年份切分
全集池即可还原两侧各自的分集。

安全口径（任一不满足即跳过该对）：
1. 两个作品共享同一 TMDB id，年份不同；
2. 两侧当前分集签名（规范化剧集名 + 播出日期）**完全相同**（确实是被复制的那一对）；
3. TMDB 全集池按年份切片后，每个作品拿到的集数 == 自己的分集数（1..N 连续集号），
   且切片内剧集名非空、播出日期合法 ``YYYY-MM-DD``；
4. 两侧切片互不重叠；
5. 只修「当前内容 == 对方的目标切片」的一侧（复制来源明确），已是目标内容的跳过。

写入（``--apply``）：catalog 分集 ``name`` / ``aired`` / ``plot`` / ``rating`` /
``thumb``，分集 NFO 的 ``<title>`` / ``<aired>`` / ``<plot>`` / ``<rating>``，剧照
WebP（``still_path`` → ``Season NN/<work_id>-SxxEyy-xy.webp``），以及
``provenance/cross_work_episode_copy_fixes.json``。默认 dry-run。

用法：
  python3 tools/fix_cross_work_episode_copy.py [--root builtin_meta]
      [--config /path/config.json] [--limit N] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import re
import shutil
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_cross_work_episode_copy import (  # noqa: E402
    candidate_pairs,
    episode_signatures,
    norm,
    work_episode_count,
)
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from backfill_episode_thumbs_tmdb import convert_bytes_to_webp, download_still  # noqa: E402
from backfill_episode_titles_media_index import is_placeholder_name  # noqa: E402
import tmdb_http  # noqa: E402

BASE_URL = "https://api.themoviedb.org/3"
PROV_FILE = "cross_work_episode_copy_fixes.json"
AIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CJK_RE = re.compile(r"[\u3400-\u9fff]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")
TAG_RE = {t: re.compile(r"<%s\s*/>|<%s>(.*?)</%s>" % (t, t, t), re.S)
          for t in ("title", "aired", "plot", "rating")}


# --------------------------------------------------------------------------- #
# TMDB
# --------------------------------------------------------------------------- #
def season_relevant(season, years):
    """该季可能包含目标年份的分集吗（粗筛，宁滥勿缺）。"""
    years = [int(y) for y in (years or []) if str(y or "").strip().isdigit()]
    if not years:
        return True
    air = str(season.get("air_date") or "")
    if len(air) < 4 or not air[:4].isdigit():
        return True
    sy = int(air[:4])
    count = int(season.get("episode_count") or 0)
    if sy > max(years):
        return False
    if sy + max(count, 1) + 1 < min(years):
        return False
    return True


POOL_CACHE_DIR = Path.home() / ".hermes" / "cache" / "anifin_tmdb_pools"


def _cache_path(tmdb_id, years):
    tag = "-".join(str(y) for y in sorted(years or []))
    return POOL_CACHE_DIR / ("%s_%s.json" % (tmdb_id, tag or "all"))


def fetch_pool(tmdb_id, key, get_json=None, years=None, use_cache=False):
    """返回该 TMDB TV 条目的分集池（可按目标年份粗筛季），含季号与日期。"""
    cache = _cache_path(tmdb_id, years) if use_cache else None
    if cache is not None and cache.is_file():
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    if get_json is None:
        def get_json(url):
            return tmdb_http.get_json(url, timeout=20)

    def _get(path, **params):
        params["api_key"] = key
        return get_json(BASE_URL + path + "?" + urllib.parse.urlencode(params))

    detail = _get("/tv/%s" % tmdb_id, language="zh-CN")
    pool = []
    for season in detail.get("seasons") or []:
        try:
            no = int(season.get("season_number"))
        except (TypeError, ValueError):
            continue
        if no == 0:
            # 特别篇/番外不进主线分集池，否则按年份切片会把它们算进集数
            continue
        if int(season.get("episode_count") or 0) <= 0:
            continue
        if years and not season_relevant(season, years):
            continue
        payload = _get("/tv/%s/season/%s" % (tmdb_id, no), language="zh-CN")
        for ep in payload.get("episodes") or []:
            pool.append({
                "tmdb_season": no,
                "tmdb_episode": ep.get("episode_number"),
                "aired": str(ep.get("air_date") or "").strip(),
                "name": str(ep.get("name") or "").strip(),
                "plot": str(ep.get("overview") or "").strip(),
                "vote_average": ep.get("vote_average"),
                "vote_count": ep.get("vote_count"),
                "still": str(ep.get("still_path") or "").strip(),
            })
    if cache is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(pool, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return pool


def slice_for_year(pool, year):
    """取播出年份等于 ``year`` 的分集，按（日期, 季, 集）升序。"""
    y = str(year or "").strip()
    out = [ep for ep in pool if ep["aired"][:4] == y]
    out.sort(key=lambda e: (e["aired"], e["tmdb_season"], e["tmdb_episode"] or 0))
    return out


# --------------------------------------------------------------------------- #
# 计划
# --------------------------------------------------------------------------- #
def _work_episodes(work):
    eps = []
    for season in work.get("seasons") or []:
        for ep in season.get("episodes") or []:
            eps.append((season, ep))
    return eps


def _sigs(eps):
    return {(norm(ep.get("name")), str(ep.get("aired") or "").strip())
            for _, ep in eps
            if norm(ep.get("name")) and str(ep.get("aired") or "").strip()}


def _slice_sigs(sl):
    return {(norm(e["name"]), e["aired"]) for e in sl}


def plot_ok(text):
    text = str(text or "").strip()
    if len(text) < 8 or not CJK_RE.search(text) or KANA_RE.search(text):
        return False
    return True


def format_rating(avg, votes, min_votes=5):
    try:
        votes = int(votes)
        avg = float(avg)
    except (TypeError, ValueError):
        return ""
    if votes < min_votes or not (0 < avg <= 10):
        return ""
    text = "%.1f" % avg
    return text[:-2] if text.endswith(".0") else text


def plan_pair(work_a, work_b, pool, min_votes=5):
    """返回 ``{"rows": [...], "status": ...}``；不能确定则 ``{"rows": [], "status": reason}``。"""
    if work_a.get("year") == work_b.get("year"):
        return {"rows": [], "status": "same_year"}
    eps_a, eps_b = _work_episodes(work_a), _work_episodes(work_b)
    count_a, count_b = work_episode_count(work_a), work_episode_count(work_b)
    if not count_a or not count_b:
        return {"rows": [], "status": "no_episodes"}
    sigs_a, sigs_b = _sigs(eps_a), _sigs(eps_b)
    if sigs_a != sigs_b:
        aligned = True
        for work, sig in ((work_a, sigs_a), (work_b, sigs_b)):
            sl = slice_for_year(pool, work.get("year"))
            if not (sl and len(sl) == len(_work_episodes(work))
                    and _slice_sigs(sl) == sig):
                aligned = False
                break
        return {"rows": [], "status": "in_sync" if aligned else "not_identical"}
    slices = {}
    for work in (work_a, work_b):
        sl = slice_for_year(pool, work.get("year"))
        eps = _work_episodes(work)
        if len(sl) != len(eps):
            return {"rows": [], "status": "slice_size:%s:%d!=%d"
                    % (work.get("year"), len(sl), len(eps))}
        if not all(e["name"] and not is_placeholder_name(e["name"])
                   and AIR_RE.match(e["aired"]) for e in sl):
            return {"rows": [], "status": "slice_incomplete"}
        if len(_slice_sigs(sl)) != len(sl):
            return {"rows": [], "status": "slice_duplicate"}
        nums = sorted(int(ep.get("ep") or 0) for _, ep in eps)
        if nums != list(range(1, len(eps) + 1)):
            return {"rows": [], "status": "ep_numbering"}
        slices[work["id"]] = sl
    if set(_slice_sigs(slices[work_a["id"]])) & set(_slice_sigs(slices[work_b["id"]])):
        return {"rows": [], "status": "slice_overlap"}
    for work in (work_a, work_b):
        rows = []
        other = work_b if work["id"] == work_a["id"] else work_a
        target = slices[work["id"]]
        cur = {"a": sigs_a, "b": sigs_b}[
            "a" if work["id"] == work_a["id"] else "b"]
        if cur == _slice_sigs(target):
            continue  # 已经是自己该有的内容
        if cur != _slice_sigs(slices[other["id"]]):
            return {"rows": [], "status": "source_unclear:%s" % work.get("id")}
        seasons = work.get("seasons") or []
        if len(seasons) != 1:
            return {"rows": [], "status": "multi_season_work"}
        sn = int(seasons[0].get("season") or 1)
        eps = _work_episodes(work)
        for (season, ep), tgt in zip(eps, target):
            new = {
                "ep": int(ep.get("ep")),
                "old_name": ep.get("name") or "",
                "old_aired": ep.get("aired") or "",
                "name": tgt["name"],
                "aired": tgt["aired"],
                "plot": tgt["plot"] if plot_ok(tgt["plot"]) else "",
                "rating": format_rating(tgt["vote_average"], tgt["vote_count"], min_votes),
                "still": tgt["still"],
                "tmdb_season": tgt["tmdb_season"],
                "tmdb_episode": tgt["tmdb_episode"],
            }
            if (new["old_name"], new["old_aired"]) == (new["name"], new["aired"]):
                continue
            rows.append(new)
        if not rows:
            continue
        return {
            "rows": rows,
            "status": "fix",
            "work_id": work["id"], "work": work.get("title"),
            "year": work.get("year"), "path": str(work.get("path") or "").strip("/"),
            "season": sn, "tmdb": str(work.get("tmdb") or ""),
            "other": other.get("title"),
        }
    return {"rows": [], "status": "in_sync"}


def plan(catalog, key, get_json=None, limit=0, workers=8):
    pairs = []
    for work_a, work_b, how in candidate_pairs(catalog):
        if how != "tmdb":
            continue
        if not work_a.get("tmdb") or str(work_a.get("tmdb")) != str(work_b.get("tmdb")):
            continue
        pairs.append((work_a, work_b))
    by_tmdb = {}
    for wa, wb in pairs:
        tid = str(wa["tmdb"])
        by_tmdb.setdefault(tid, []).append((wa, wb))
    ids = list(by_tmdb)
    pools, skipped = {}, []

    def _fetch(tid):
        pairs_for = by_tmdb[tid]
        years = sorted({str(y) for wa, wb in pairs_for for y in (wa.get("year"), wb.get("year")) if y})
        try:
            return fetch_pool(tid, key, get_json=get_json, years=years, use_cache=True), None
        except Exception as exc:  # noqa: BLE001
            return None, exc

    if get_json is None and workers > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=int(workers)) as pool:
            results = list(pool.map(_fetch, ids))
    else:
        results = [_fetch(tid) for tid in ids]
    for tid, (pool_data, exc) in zip(ids, results):
        if pool_data is None:
            skipped.append({"tmdb": tid, "status": "tmdb_error:%s" % str(exc)[:60]})
        else:
            pools[tid] = pool_data

    items = []
    seen_works = set()
    for tid in ids:
        if tid not in pools:
            continue
        for work_a, work_b in by_tmdb[tid]:
            res = plan_pair(work_a, work_b, pools[tid])
            if res.get("status") == "fix":
                wid = res.get("work_id")
                if wid in seen_works:
                    continue
                seen_works.add(wid)
                items.append(res)
            elif res.get("status") not in ("in_sync", "not_identical", "same_year"):
                skipped.append({"tmdb": tid, "a": work_a.get("title"),
                                "b": work_b.get("title"), "status": res.get("status")})
            if limit and len(items) >= limit:
                break
        if limit and len(items) >= limit:
            break
    return {"items": items, "count": len(items), "skipped": skipped,
            "episodes": sum(len(it["rows"]) for it in items)}


# --------------------------------------------------------------------------- #
# 写入
# --------------------------------------------------------------------------- #
def season_dir(work_dir: Path, sn: int):
    for name in ("Season %02d" % sn, "Season %d" % sn):
        d = work_dir / name
        if d.is_dir():
            return d
    return None


def find_episode_nfo(work_dir: Path, sn: int, ep: int):
    sd = season_dir(work_dir, sn)
    if sd is None:
        return None
    pat = re.compile(r"S%02dE%02d" % (sn, ep), re.I)
    for p in sorted(sd.glob("*.nfo")):
        if pat.search(p.name):
            return p
    return None


def escape_xml(text):
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def set_tag(text, tag, value):
    """覆盖写 NFO 标签；空值不写。"""
    if not value:
        return text
    regex = TAG_RE[tag]
    rep = "<%s>%s</%s>" % (tag, escape_xml(value), tag)
    if regex.search(text):
        return regex.sub(lambda _m: rep, text, count=1)
    if "</episodedetails>" in text:
        return text.replace("</episodedetails>", "  %s\n</episodedetails>" % rep, 1)
    return text


def apply_nfo(path: Path, row):
    try:
        raw = path.read_bytes()
    except OSError:
        return False
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="replace")
    new = set_tag(text, "title", row["name"])
    new = set_tag(new, "aired", row["aired"])
    new = set_tag(new, "plot", row["plot"])
    new = set_tag(new, "rating", row["rating"])
    if new == text:
        return False
    data = new.encode("utf-8")
    path.write_bytes((b"\xef\xbb\xbf" + data) if bom else data)
    return True


def backup(root: Path, items, backup_dir: Path) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    catalog = root / "catalog.json.gz"
    if catalog.is_file():
        shutil.copy2(catalog, backup_dir / "catalog.json.gz")
    for rel in sorted({it["path"] for it in items if it.get("path")}):
        src = root / rel
        if src.is_dir():
            dest = backup_dir / "tree" / rel
            if dest.exists():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dest)
    prov = root / "provenance" / PROV_FILE
    if prov.is_file():
        (backup_dir / "provenance").mkdir(parents=True, exist_ok=True)
        shutil.copy2(prov, backup_dir / "provenance" / PROV_FILE)


def upsert_provenance(path: Path, rows) -> int:
    existing = []
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = []
    if not isinstance(existing, list):
        existing = []
    index = {(r.get("path"), r.get("season"), r.get("episode")): i
             for i, r in enumerate(existing) if isinstance(r, dict)}
    added = 0
    for row in rows:
        key = (row.get("path"), row.get("season"), row.get("episode"))
        if key in index:
            existing[index[key]].update(row)
        else:
            existing.append(row)
            added += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=1) + "\n",
                    encoding="utf-8")
    return added


def apply_plan(root: Path, result, download_fn=None, convert_fn=None,
               backup_dir=None, do_text=True, do_thumbs=True):
    """按计划写盘。``do_text`` 写 catalog 文本字段 + NFO，``do_thumbs`` 下载剧照。"""
    root = Path(root)
    download_fn = download_fn or download_still
    convert_fn = convert_fn or convert_bytes_to_webp
    if backup_dir:
        backup(root, result.get("items") or [], Path(backup_dir))
    stats = {"works": 0, "episodes": 0, "nfo": 0, "thumbs": 0, "errors": []}
    prov_rows = []
    if do_text:
        catalog = load_catalog(root)
        by_id = {str(w.get("id")): w for w in catalog.get("works") or []}
        for item in result.get("items") or []:
            work = by_id.get(item["work_id"])
            if work is None:
                continue
            season = (work.get("seasons") or [{}])[0]
            sn = int(season.get("season") or 1)
            ep_by_no = {int(ep.get("ep")): ep for ep in season.get("episodes") or []
                        if str(ep.get("ep") or "").lstrip("-").isdigit()}
            work_dir = root / item["path"]
            for row in item["rows"]:
                ep = ep_by_no.get(row["ep"])
                if ep is None:
                    continue
                ep["name"] = row["name"]
                ep["aired"] = row["aired"]
                if row["plot"]:
                    ep["plot"] = row["plot"]
                if row["rating"]:
                    ep["rating"] = row["rating"]
                nfo = find_episode_nfo(work_dir, sn, row["ep"])
                if nfo is not None and apply_nfo(nfo, row):
                    stats["nfo"] += 1
                stats["episodes"] += 1
                prov_rows.append({
                    "path": item["path"], "work": item.get("work"),
                    "work_id": item["work_id"], "season": sn, "episode": row["ep"],
                    "tmdb": item["tmdb"], "tmdb_season": row["tmdb_season"],
                    "tmdb_episode": row["tmdb_episode"],
                    "old_name": row["old_name"], "old_aired": row["old_aired"],
                    "name": row["name"], "aired": row["aired"],
                })
            stats["works"] += 1
        if stats["episodes"]:
            save_catalog(root, catalog)
            upsert_provenance(root / "provenance" / PROV_FILE, prov_rows)
    if do_thumbs:
        catalog = load_catalog(root)
        by_id = {str(w.get("id")): w for w in catalog.get("works") or []}
        for item in result.get("items") or []:
            work = by_id.get(item["work_id"])
            if work is None:
                continue
            season = (work.get("seasons") or [{}])[0]
            sn = int(season.get("season") or 1)
            ep_by_no = {int(ep.get("ep")): ep for ep in season.get("episodes") or []
                        if str(ep.get("ep") or "").lstrip("-").isdigit()}
            work_dir = root / item["path"]
            for row in item["rows"]:
                if not row.get("still"):
                    continue
                ep = ep_by_no.get(row["ep"])
                if ep is None:
                    continue
                thumb_rel = "Season %02d/%s-S%02dE%02d-xy.webp" % (
                    sn, item["work_id"], sn, row["ep"])
                dest = work_dir / thumb_rel
                try:
                    data = download_fn(row["still"])
                    convert_fn(data, dest)
                    ep["thumb"] = thumb_rel
                    stats["thumbs"] += 1
                except Exception as exc:  # noqa: BLE001
                    stats["errors"].append({"work": item["work"], "ep": row["ep"],
                                            "thumb": str(exc)[:80]})
        if stats["thumbs"]:
            save_catalog(root, catalog)
    return stats


def resolve_key(config_path):
    path = Path(config_path) if config_path else Path("/home/abc/.hermes/state/anifin_credentials.json")
    return tmdb_api_key(str(path))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--config", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--min-votes", type=int, default=5)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--plan-json", default="",
                    help="用已保存的 dry-run 计划（--json 输出）直接应用，不再访问 TMDB 列表接口")
    ap.add_argument("--skip-thumbs", action="store_true", help="只写文本字段与 NFO，不下载剧照")
    ap.add_argument("--only-thumbs", action="store_true", help="只下载剧照")
    args = ap.parse_args(argv)
    root = Path(args.root)
    if args.plan_json:
        result = json.loads(Path(args.plan_json).read_text(encoding="utf-8"))
    else:
        key = resolve_key(args.config)
        catalog = load_catalog(root)
        result = plan(catalog, key, limit=args.limit)
    if args.apply and result["items"]:
        stamp = time.strftime("xwork-copy-backup-%Y%m%d-%H%M%S")
        stats = apply_plan(root, result, backup_dir=root.parent / stamp,
                           do_text=not args.only_thumbs,
                           do_thumbs=not args.skip_thumbs)
        result["applied"] = stats
        result["backup"] = stamp
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("待修作品 %d 部 / %d 集" % (result["count"], result["episodes"]))
        for it in result["items"]:
            print("  %s (%s, %d 集) ← TMDB %s；复制来源 %s"
                  % (it["work"], it["year"], len(it["rows"]), it["tmdb"], it["other"]))
        if result.get("applied"):
            print("已写入：%s" % json.dumps(result["applied"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
