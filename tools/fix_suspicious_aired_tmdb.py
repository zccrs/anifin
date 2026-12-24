#!/usr/bin/env python3
"""用 TMDB 分集播出日期纠正 catalog 中「年份明显可疑」的分集 aired（默认 dry-run）。

背景：``tools/sync_episode_nfo_plots.py`` 审计发现一批作品的整季播出日期与作品
年份对不上（``early``：早于作品年份 1 年以上，多半串了本系列更早一季的日期；
``copy``/``outlier``：晚于作品年份但与本季时间线或兄弟条目对不上），这些分集
NFO 的 ``<aired>`` 因可疑被跳过写入，而 catalog 里的日期本身仍是错的。
``tools/backfill_aired_tmdb.py`` 只填**空缺** aired，且遇到已有日期冲突时整季拒绝，
无法纠正这类错误值。

本脚本只用 TMDB 官方分集日期纠正**被判定为可疑**的那些集，口径极严（任一不满足
即整季跳过）：
1. 作品有 ``tmdb`` id，TMDB 条目名称通过 ``title_matches`` 校验（主标题未命中时
   再用 TMDB ``alternative_titles`` 的地区/译名别名做同样规范化校验）；
2. 该季存在可疑 aired（复用 ``sync_episode_nfo_plots.classify_aired`` 的
   ``early`` / ``copy`` / ``outlier`` 判定）；
3. TMDB 候选季唯一（集数完全相等、首播年份等于作品年份，规则同
   ``backfill_aired_tmdb.candidate_seasons``）；
4. TMDB 季校验：集号集合与 catalog 完全一致、日期全部合法、按集号非降序、
   全部日期年份与作品年份相差 ≤1；
5. 非可疑集里已有 aired 的必须逐集与 TMDB 相同（有其它冲突整季跳过，避免误伤）；
6. 只有确实不同、且新日期本身不再可疑的集才写入。

写入（仅 ``--apply``）：
- 先把 ``catalog.json.gz`` 与将改动的分集 NFO 备份到元数据根目录之外
  （默认 ``<root 父目录>/fix-suspicious-aired-backup-<时间戳>/``）；
- ``catalog.json.gz`` 里的分集 ``aired``（仅当当前值仍等于扫描时的旧值才改）；
- 对应分集 NFO 的 ``<aired>``（已有错误值则替换，缺标签则插入）；
- ``provenance/suspicious_aired_fixes.json``（记录 old → new，按 path/season/episode 去重）。
- ``--restore <backup_dir>`` 可按备份目录的 manifest.json 还原 catalog 与 NFO。

用法：
  python3 tools/fix_suspicious_aired_tmdb.py [--root builtin_meta] \\
      [--config /data/config.json] [--limit N] [--workers 4] [--apply] [--json]
  python3 tools/fix_suspicious_aired_tmdb.py --root builtin_meta \\
      --restore /path/to/fix-suspicious-aired-backup-YYYYmmdd-HHMMSS
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backfill_aired_tmdb as B  # noqa: E402
import sync_episode_nfo_plots as SY  # noqa: E402
from backfill_cast_tmdb import tmdb_api_key  # noqa: E402
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/suspicious_aired_fixes.json"
AIRED_TAG_RE = re.compile(r"<aired\s*/>|<aired>(.*?)</aired>", re.S)
ALT_TITLES_URL = "https://api.themoviedb.org/3/tv/%s/alternative_titles?api_key=%s"


def work_year_int(work) -> int:
    yr = str((work or {}).get("year") or "").strip()
    return int(yr[:4]) if yr[:4].isdigit() else 0


def fetch_alternative_titles(tmdb_id, key, get_json=None) -> list:
    """TMDB alternative_titles（含中文/港台/地区别名）标题列表。"""
    import urllib.parse
    if get_json is None:
        get_json = B._get_json
    data = get_json(ALT_TITLES_URL % (
        urllib.parse.quote(str(tmdb_id), safe=""), key))
    out = []
    for row in (data or {}).get("results") or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if title:
            out.append(title)
    return out


def alt_title_matches(title, alt_titles) -> bool:
    """作品标题是否与 TMDB 别名规范化后相等/包含（不含模糊相似，避免串季）。"""
    mine = B._title_forms(title)
    for name in alt_titles or []:
        theirs = B._title_forms(name)
        for a in mine:
            for b in theirs:
                if a == b:
                    return True
                if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
                    return True
    return False


def suspicious_eps(work, season, franchise_entries=None) -> set:
    """返回该季被判为可疑（classify_aired != ok）的集号集合。"""
    seq = SY.season_aired_seq(season)
    out = set()
    for ep in (season or {}).get("episodes") or []:
        try:
            no = int(ep.get("ep"))
        except (TypeError, ValueError):
            continue
        aired = str(ep.get("aired") or "").strip()[:10]
        if not aired:
            continue
        if SY.classify_aired(work.get("id"), work.get("year"), aired, seq,
                             franchise_entries or []) != "ok":
            out.add(no)
    return out


def season_fix_ok(work, season, tmdb_dates, sus) -> str | None:
    """校验一季 TMDB 日期能否用于纠正可疑 aired；返回拒绝原因或 None。"""
    eps = B.catalog_season_episodes(season)
    if not eps:
        return "empty_catalog"
    catmap = {ep: aired for ep, aired, _ in eps}
    if set(tmdb_dates or {}) != set(catmap):
        return "episode_set_mismatch"
    for _, date in (tmdb_dates or {}).items():
        if not B.AIR_DATE_RE.match(date or ""):
            return "invalid_air_date"
    ordered = sorted(tmdb_dates.items())
    for i in range(len(ordered) - 1):
        if ordered[i][1] > ordered[i + 1][1]:
            return "not_monotonic"
    wy = work_year_int(work)
    if wy:
        for _, date in ordered:
            if abs(int(date[:4]) - wy) > 1:
                return "year_mismatch"
    for ep_no, aired in catmap.items():
        if ep_no in sus or not aired:
            continue
        if aired[:10] != tmdb_dates.get(ep_no):
            return "other_conflict"
    if not any(catmap.get(ep_no) and catmap[ep_no][:10] != tmdb_dates.get(ep_no)
               for ep_no in sus):
        return "no_change"
    return None


def movie_fallback(work, rel, tmdb, seasons, movie_fn):
    """TV 404 时的单集作品 Movie 回退（release_date 作为该集 aired）。"""
    if movie_fn is None:
        return None, []
    all_eps = [ep for s in (work.get("seasons") or [])
               for ep in (s.get("episodes") or [])]
    if len(all_eps) != 1 or len(seasons) != 1:
        return None, []
    sn, season, sus = seasons[0]
    eps = B.catalog_season_episodes(season)
    if len(eps) != 1:
        return None, []
    ep_no, aired, _missing = eps[0]
    if ep_no not in sus:
        return None, []
    try:
        movie = movie_fn(tmdb)
    except RuntimeError as exc:
        if "404" in str(exc):
            return None, []
        return None, [{"work": work.get("title"), "error": str(exc)[:120]}]
    rel_date = str((movie or {}).get("release_date") or "").strip()[:10]
    if not B.AIR_DATE_RE.match(rel_date):
        return None, []
    wy = work_year_int(work)
    if wy and abs(int(rel_date[:4]) - wy) > 1:
        return None, []
    if not B.title_matches(work.get("title"), movie):
        return None, []
    old = str(aired or "").strip()[:10]
    if old == rel_date:
        return None, []
    return [{
        "work": work.get("title"),
        "work_path": rel,
        "tmdb": tmdb,
        "tmdb_type": "movie",
        "tmdb_season": None,
        "season": sn,
        "episode": ep_no,
        "old": old,
        "aired": rel_date,
    }], []


def collect(root, key, catalog=None, limit=0, workers=4,
            detail_fn=None, season_fn=None, alt_fn=None, movie_fn=None):
    """扫描 catalog，返回可用 TMDB 纠正可疑 aired 的条目（不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    default_detail = detail_fn is None
    detail_fn = detail_fn or (lambda tid: B.fetch_detail(tid, key))
    season_fn = season_fn or (lambda tid, sn: B.fetch_season(tid, sn, key))
    alt_fn = alt_fn or (lambda tid: fetch_alternative_titles(tid, key))
    if movie_fn is None and default_detail:
        movie_fn = lambda tid: B.fetch_movie(tid, key)  # noqa: E731
    franchise = SY.build_franchise_index(catalog)

    works = []
    for work in catalog.get("works") or []:
        tmdb = str(work.get("tmdb") or "").strip()
        rel = str(work.get("path") or "").strip("/")
        if not tmdb or not rel:
            continue
        entries = franchise.get(SY.franchise_key(work.get("title")), [])
        seasons = []
        for season in work.get("seasons") or []:
            try:
                sn = int(season.get("season") or 1)
            except (TypeError, ValueError):
                continue
            sus = suspicious_eps(work, season, entries)
            if sus:
                seasons.append((sn, season, sus))
        if seasons:
            works.append((work, rel, tmdb, seasons))
    if limit and len(works) > limit:
        works = works[:limit]

    def process(item):
        work, rel, tmdb, seasons = item
        try:
            detail = detail_fn(tmdb)
        except RuntimeError as exc:
            if "404" in str(exc):
                return movie_fallback(work, rel, tmdb, seasons, movie_fn)
            return None, [{"work": work.get("title"), "error": str(exc)[:120]}]
        if not B.title_matches(work.get("title"), detail):
            # TMDB 主标题未命中时，用 alternative_titles（地区/译名别名）复核；
            # 后续季校验（集数/年份/逐集日期）仍按原口径严格执行。
            try:
                alt_titles = alt_fn(tmdb)
            except RuntimeError as exc:
                if "404" in str(exc):
                    return None, []
                return None, [{"work": work.get("title"),
                               "error": "alternative_titles: " + str(exc)[:100]}]
            if not alt_title_matches(work.get("title"), alt_titles):
                return None, []
        items, errors = [], []
        for sn, season, sus in seasons:
            eps = B.catalog_season_episodes(season)
            cands = B.candidate_seasons(detail, len(eps), sn, work.get("year"))
            if len(cands) != 1:
                continue
            tno = cands[0]
            try:
                payload = season_fn(tmdb, tno)
            except RuntimeError as exc:
                if "404" not in str(exc):
                    errors.append({"work": work.get("title"), "season": sn,
                                   "tmdb_season": tno, "error": str(exc)[:120]})
                continue
            tdates = B.parse_tmdb_episodes(payload)
            if season_fix_ok(work, season, tdates, sus) is not None:
                continue
            oldmap = {ep: aired for ep, aired, _ in eps}
            for ep_no in sorted(sus):
                old = str(oldmap.get(ep_no) or "").strip()[:10]
                new = tdates.get(ep_no)
                if not new or old == new:
                    continue
                items.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "tmdb": tmdb,
                    "tmdb_season": tno,
                    "season": sn,
                    "episode": ep_no,
                    "old": old,
                    "aired": new,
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


def _nfo_set_aired(text: str, aired: str):
    """把 NFO 的 <aired> 设为 aired（有标签则替换，无标签则插入）。"""
    aired = (aired or "").strip()
    if not B.AIR_DATE_RE.match(aired):
        return None
    if AIRED_TAG_RE.search(text):
        new = AIRED_TAG_RE.sub(lambda _m: "<aired>%s</aired>" % aired, text, count=1)
    elif "</episodedetails>" in text:
        new = text.replace("</episodedetails>",
                           "  <aired>%s</aired>\n</episodedetails>" % aired, 1)
    else:
        new = text
    return new if new != text else None


def apply_all(root, items, catalog, backup_dir=None) -> dict:
    """把列出的 aired 写入 catalog 与分集 NFO（先备份到元数据根目录之外）。"""
    root = Path(root).resolve()
    if not items:
        return {"updated_fields": 0, "nfo_written": 0, "nfo_missing": 0,
                "files": 0, "backup_dir": None}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if backup_dir is None:
        backup_dir = root.parent / ("fix-suspicious-aired-backup-" + stamp)
        n = 1
        while backup_dir.exists():
            backup_dir = root.parent / ("fix-suspicious-aired-backup-%s-%d" % (stamp, n))
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
    (backup_dir / "files").mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "catalog.json.gz", backup_dir / "files" / "catalog.json.gz")
    files = ["catalog.json.gz"]

    by_path = {}
    for work in catalog.get("works") or []:
        by_path[str(work.get("path") or "").strip("/")] = work

    updated = 0
    nfo_written = 0
    nfo_missing = 0
    for item in items:
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        new = str(item.get("aired") or "").strip()[:10]
        old = str(item.get("old") or "").strip()[:10]
        if not B.AIR_DATE_RE.match(new):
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
                if eno != int(item["episode"]):
                    continue
                cur = str(ep.get("aired") or "").strip()[:10]
                if old and cur and cur != old:
                    continue
                if cur == new:
                    continue
                ep["aired"] = new
                updated += 1
                nfo = SY.find_episode_nfo(root / item["work_path"],
                                          int(item["season"]), eno)
                if nfo is None:
                    nfo_missing += 1
                else:
                    try:
                        text = nfo.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        nfo_missing += 1
                        continue
                    changed = _nfo_set_aired(text, new)
                    if changed is not None:
                        rel = str(nfo.relative_to(root))
                        dst = backup_dir / "files" / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(nfo, dst)
                        nfo.write_text(changed, encoding="utf-8")
                        nfo_written += 1
                        files.append(rel)
    if updated:
        save_catalog(root, catalog)
    (backup_dir / "manifest.json").write_text(json.dumps(
        {"catalog": "catalog.json.gz", "files": files,
         "created_at": time.strftime("%F %T")}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8")
    return {"updated_fields": updated, "nfo_written": nfo_written,
            "nfo_missing": nfo_missing, "files": len(files),
            "backup_dir": str(backup_dir)}


def merge_provenance(path, items) -> int:
    """把本轮纠正记录并入 provenance JSON（按 path/season/episode 去重）。"""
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
        rows.append({
            "path": item.get("work_path"),
            "tmdb": int(item["tmdb"]) if str(item.get("tmdb", "")).isdigit() else item.get("tmdb"),
            "season": item.get("season"),
            "episode": item.get("episode"),
            "tmdb_season": item.get("tmdb_season"),
            "tmdb_type": item.get("tmdb_type"),
            "old": item.get("old"),
            "aired": item.get("aired"),
            "at": int(time.time()),
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n",
                        encoding="utf-8")
    return added


def restore(root, backup_dir) -> dict:
    """按备份目录 manifest.json 还原 catalog 与 NFO。"""
    root = Path(root).resolve()
    backup_dir = Path(backup_dir).resolve()
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    restored = 0
    for rel in manifest.get("files") or []:
        src = backup_dir / "files" / rel
        if not src.is_file():
            continue
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        restored += 1
    return {"restored": restored}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--config", default=None)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--restore", default=None, help="按备份目录还原")
    args = ap.parse_args(argv)
    root = Path(args.root)

    if args.restore:
        res = restore(root, args.restore)
        print("已还原 %d 个文件" % res["restored"])
        return 0

    key = tmdb_api_key(args.config)
    if not key:
        print("未找到 TMDB API key（TMDB_API_KEY / --config tmdb.api_key）",
              file=sys.stderr)
        return 2
    res = collect(root, key, limit=args.limit, workers=args.workers)
    items = res["items"]
    works = sorted({it["work_path"] for it in items})
    if args.json:
        print(json.dumps({"count": len(items), "works": len(works),
                          "scanned": res["works"],
                          "errors": res["errors"][:50],
                          "items": items[:200]}, ensure_ascii=False, indent=2))
    else:
        print("可纠正可疑 aired %d 集 / %d 部作品（扫描 %d 部，请求错误 %d）%s" % (
            len(items), len(works), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:25]:
            tno = it.get("tmdb_season")
            tag = "tmdb movie" if tno is None else ("tmdb S%02d" % tno)
            print("  - %s S%02dE%02d: %s -> %s (%s)" % (
                it["work"], it["season"], it["episode"], it["old"] or "-",
                it["aired"], tag))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))

    if args.apply and items:
        catalog = load_catalog(root)
        stats = apply_all(root, items, catalog)
        added = merge_provenance(root / PROVENANCE, items)
        print("已纠正 catalog.aired %d 条，NFO 写入 %d（缺 NFO %d），provenance +%d，备份 %s" % (
            stats["updated_fields"], stats["nfo_written"], stats["nfo_missing"],
            added, stats["backup_dir"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
