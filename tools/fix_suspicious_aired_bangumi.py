#!/usr/bin/env python3
"""用 Bangumi 分集播出日期纠正 catalog 中「年份明显可疑」的分集 aired（默认 dry-run）。

背景：``tools/sync_episode_nfo_plots.py`` 审计发现一批作品整季播出日期与作品
年份对不上（``early``：早于作品年份 1 年以上；``copy``/``outlier``：晚于作品
年份但与本季时间线或兄弟条目对不上），这些集既不会写进 NFO，catalog 里的日期
也还是错的。``tools/fix_suspicious_aired_tmdb.py`` 已用 TMDB 纠正能安全匹配的
作品；``tools/backfill_bangumi_episodes.py`` 只用 Bangumi 补**空缺** aired 且要求
整个作品集号集合与 Bangumi 完全一致，无法纠正已有的错误值。

本脚本用 ``automation/bangumi-state.json`` 里已绑定的 Bangumi subject 的分集
``airdate`` 纠正这些**被判定为可疑**的集，口径极严（任一不满足即该季跳过）：
1. 作品只绑定**一个** Bangumi subject，且 Bangumi 分集号无重复/非法
   （复用 ``backfill_bangumi_episodes.episode_map`` 的 conflict 判定）；
2. 该季存在可疑 aired（复用 ``sync_episode_nfo_plots.classify_aired``）；
3. 结构守卫：catalog 该季的集号必须都能在 Bangumi 分集里找到（Bangumi 允许
   多出集，如连载中作品已排好整季集数，catalog 只记已播部分）；
4. 锚点守卫：非可疑且已有日期的集必须**至少 1 条**、且逐集与 Bangumi 日期
   完全一致（有冲突说明集号错位，整季跳过，宁可不补也不能写串集）；
5. 只改可疑集，且 Bangumi 日期必须合法 ``YYYY-MM-DD``、年份与作品年份相差
   ≤1 年（也就是改完不会再被判可疑）；
6. 只有 catalog 当前值仍等于扫描时旧值的集才写（避免覆盖其它进程并发修改）。

写入（仅 ``--apply``）：
- 先把 ``catalog.json.gz`` 与将改动的分集 NFO 备份到元数据根目录之外
  （默认 ``<root 父目录>/fix-suspicious-aired-bangumi-backup-<时间戳>/``）；
- 写回 ``catalog.json.gz`` 的分集 ``aired`` 与分集 NFO 的 ``<aired>``；
- 追加 ``provenance/suspicious_aired_fixes_bangumi.json``（按 path/season/episode 去重）。
- ``--restore <backup_dir>`` 可按备份目录的 manifest.json 还原 catalog 与 NFO。

用法：
  python3 tools/fix_suspicious_aired_bangumi.py [--root builtin_meta] [--apply]
      [--limit N] [--cache-dir DIR] [--refresh] [--json]
  python3 tools/fix_suspicious_aired_bangumi.py --root builtin_meta \
      --restore /path/to/fix-suspicious-aired-bangumi-backup-YYYYmmdd-HHMMSS
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backfill_bangumi_episodes as BG  # noqa: E402
import sync_episode_nfo_plots as SY  # noqa: E402
from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/suspicious_aired_fixes_bangumi.json"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AIRED_TAG_RE = re.compile(r"<aired\s*/>|<aired>(.*?)</aired>", re.S)


def load_bangumi_subjects(meta_root) -> dict:
    """work_id -> [subject_id, ...]，按 bangumi-state.json 原样读取（不猜映射）。"""
    p = Path(meta_root) / "automation" / "bangumi-state.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict = {}
    for sid, info in (data.get("subjects") or {}).items():
        wid = str((info or {}).get("work_id") or "")
        if wid:
            out.setdefault(wid, []).append(str(sid))
    return out


def work_year(work) -> int:
    yr = str((work or {}).get("year") or "").strip()[:4]
    return int(yr) if yr.isdigit() else 0


def season_episodes(season):
    """返回 [(ep_no, aired)]；集号缺省/非数字/重复时返回 None（无法对齐）。"""
    out = []
    seen = set()
    for ep in (season or {}).get("episodes") or []:
        try:
            no = int(ep.get("ep"))
        except (TypeError, ValueError):
            return None
        if no < 1 or no in seen:
            return None
        seen.add(no)
        out.append((no, str(ep.get("aired") or "").strip()[:10]))
    return out


def suspicious_numbers(work, season, entries) -> set:
    """该季被 classify_aired 判为可疑的集号集合。"""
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
        verdict = SY.classify_aired(work.get("id"), work.get("year"), aired, seq, entries)
        if verdict != "ok":
            out.add(no)
    return out


def season_plan(work, season, sus, dates):
    """按守卫生成该季待纠正条目；返回 (items, skip_reason)。dates: {ep: air}。"""
    eps = season_episodes(season)
    if eps is None:
        return [], "season_conflict"
    if not sus:
        return [], "no_suspicious"
    nums = [n for n, _ in eps]
    if any(n not in dates for n in nums):
        return [], "structure"
    anchors = [(n, a) for n, a in eps if n not in sus and a]
    if not anchors:
        return [], "no_anchor"
    for n, a in anchors:
        if dates.get(n) != a:
            return [], "anchor_conflict"
    wy = work_year(work)
    sn = int(season.get("season") or 1)
    items = []
    for n, old in eps:
        if n not in sus:
            continue
        new = str(dates.get(n) or "").strip()[:10]
        if not DATE_RE.match(new) or new == old:
            continue
        if wy and abs(int(new[:4]) - wy) > 1:
            continue
        items.append({"season": sn, "episode": n, "old": old, "aired": new})
    return items, ("" if items else "no_fixable")


def collect(root, catalog=None, subjects=None, fetch=None, cache_dir=None,
            refresh=False, limit=0) -> dict:
    """扫描 catalog，返回可用 Bangumi 纠正可疑 aired 的条目（不写盘）。"""
    root = Path(root)
    catalog = catalog if catalog is not None else load_catalog(root)
    subjects = subjects if subjects is not None else load_bangumi_subjects(root)
    fetch = fetch or (lambda sid: BG.fetch_episodes(sid))
    franchise = SY.build_franchise_index(catalog)

    items, errors = [], []
    skipped: dict = {}
    scanned = 0

    def bump(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    for work in catalog.get("works") or []:
        wid = str(work.get("id") or "")
        subs = subjects.get(wid) or []
        if len(subs) != 1:
            continue
        entries = franchise.get(SY.franchise_key(work.get("title")), [])
        sus_seasons = []
        for season in work.get("seasons") or []:
            sus = suspicious_numbers(work, season, entries)
            if sus:
                sus_seasons.append((season, sus))
        if not sus_seasons:
            continue
        scanned += 1
        if limit and scanned > limit:
            break
        sid = subs[0]
        raws = None
        if cache_dir and not refresh:
            cached = BG.read_cached(cache_dir, sid)
            if isinstance(cached, list):
                raws = cached
        if raws is None:
            try:
                raws = fetch(sid)
            except (RuntimeError, ValueError) as exc:
                errors.append({"work": work.get("title"), "subject": sid,
                               "error": str(exc)[:120]})
                continue
            if cache_dir:
                try:
                    BG.write_cached(cache_dir, sid, raws)
                except (OSError, ValueError):
                    pass
        emap, conflict = BG.episode_map(raws)
        if conflict:
            bump("bgm_conflict")
            continue
        dates = {n: str(v.get("air") or "").strip()[:10] for n, v in emap.items()}
        for season, sus in sus_seasons:
            got, reason = season_plan(work, season, sus, dates)
            if reason:
                bump(reason)
                continue
            for it in got:
                items.append({
                    "work": work.get("title"),
                    "work_id": wid,
                    "work_path": str(work.get("path") or "").strip("/"),
                    "subject": sid,
                    "season": it["season"],
                    "episode": it["episode"],
                    "old": it["old"],
                    "aired": it["aired"],
                })
    return {"items": items, "count": len(items), "errors": errors,
            "skipped": skipped, "works": scanned}


def _nfo_set_aired(text: str, aired: str):
    """把 NFO 的 <aired> 设为 aired（有标签则替换，无标签则插入）。"""
    aired = (aired or "").strip()
    if not DATE_RE.match(aired):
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
    """写回 catalog 与分集 NFO（先备份到元数据根目录之外）。"""
    root = Path(root).resolve()
    if not items:
        return {"updated_fields": 0, "nfo_written": 0, "nfo_missing": 0,
                "files": 0, "backup_dir": None}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if backup_dir is None:
        backup_dir = root.parent / ("fix-suspicious-aired-bangumi-backup-" + stamp)
        n = 1
        while backup_dir.exists():
            backup_dir = root.parent / ("fix-suspicious-aired-bangumi-backup-%s-%d" % (stamp, n))
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
    (backup_dir / "files").mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "catalog.json.gz", backup_dir / "files" / "catalog.json.gz")
    files = ["catalog.json.gz"]

    by_path = {str(w.get("path") or "").strip("/"): w
               for w in catalog.get("works") or []}
    updated = nfo_written = nfo_missing = 0
    for item in items:
        work = by_path.get(str(item.get("work_path") or "").strip("/"))
        if work is None:
            continue
        new = str(item.get("aired") or "").strip()[:10]
        old = str(item.get("old") or "").strip()[:10]
        if not DATE_RE.match(new):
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
                nfo = SY.find_episode_nfo(root / str(item["work_path"]),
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
        subj = str(item.get("subject") or "")
        rows.append({
            "path": item.get("work_path"),
            "subject": int(subj) if subj.isdigit() else subj,
            "season": item.get("season"),
            "episode": item.get("episode"),
            "old": item.get("old"),
            "aired": item.get("aired"),
            "source": "bangumi",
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
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 部候选作品（调试用）")
    ap.add_argument("--cache-dir", default="", help="Bangumi 分集响应缓存目录（默认 <root>/.bgm-cache/episodes）")
    ap.add_argument("--refresh", action="store_true", help="忽略已有缓存重新抓取")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--restore", default=None, help="按备份目录还原")
    args = ap.parse_args(argv)
    root = Path(args.root)

    if args.restore:
        res = restore(root, args.restore)
        print("已还原 %d 个文件" % res["restored"])
        return 0

    cache_dir = args.cache_dir or str(root / ".bgm-cache" / "episodes")
    res = collect(root, cache_dir=cache_dir, refresh=args.refresh, limit=args.limit)
    items = res["items"]
    works = sorted({it["work_path"] for it in items})
    if args.json:
        print(json.dumps({"count": len(items), "works": len(works),
                          "scanned": res["works"], "skipped": res["skipped"],
                          "errors": res["errors"][:50],
                          "items": items[:200]}, ensure_ascii=False, indent=2))
    else:
        print("可用 Bangumi 纠正可疑 aired %d 集 / %d 部作品（扫描 %d 部，请求错误 %d）%s" % (
            len(items), len(works), res["works"], len(res["errors"]),
            "" if args.apply else "，dry-run 未写入"))
        for it in items[:30]:
            print("  - %s S%02dE%02d: %s -> %s (bgm %s)" % (
                it["work"], it["season"], it["episode"], it["old"] or "-",
                it["aired"], it["subject"]))
        for err in res["errors"][:5]:
            print("  ! %s: %s" % (err.get("work"), err.get("error")))
        if res["skipped"]:
            print("  跳过：" + ", ".join("%s=%d" % kv for kv in sorted(res["skipped"].items())))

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
