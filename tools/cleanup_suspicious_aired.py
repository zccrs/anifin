#!/usr/bin/env python3
"""清理 catalog 中明显串了系列更早一季的分集播出日期（``aired``）。

背景（2026-12-25 第六十八轮实测）：catalog 里有 1,135 集的分集 ``aired`` 比所属作品
``year`` 早了 1 年以上，且全部是「系列更早一季 / 整部系列开播日」的日期被抄到了新一季
（例：``凡人修仙传 第五季 (2026)`` 52 集写着 2020-07-25..2022-05-29 第一季的日期、
``钻石王牌 (2026)`` 写着 2015 年的日期、``名侦探柯南 (2026)`` 写着 1996-01-08）。
这些日期在 ``sync_episode_nfo_plots.py`` 里因「年份可疑」被跳过、本来就没写进分集 NFO
（实测 1,135 集 NFO 的 ``<aired>`` 全为空），但 catalog 自己仍带着它们 → 应用/播放器会把
明显错误的年份当真，同时它们又永远挂在「待核实」清单里。

口径（宁缺毋滥 + 可回滚）：
1. 只处理 ``aired`` 合法（YYYY-MM-DD）且 ``int(aired[:4]) < int(work.year) - 1`` 的集
   （与 ``sync_episode_nfo_plots.classify_aired`` 的 ``early`` 判定一致）；
2. 只清 catalog 的 ``aired``，**不动**分集 NFO；若某集 NFO 的 ``<aired>`` 非空
   （说明 catalog 与 NFO 口径不一致）则跳过并单独计数；
3. ``--apply`` 前自动备份 ``catalog.json.gz`` 到
   ``<meta_root>/../cleanup-suspicious-aired-backup-<时间戳>/``；
4. 写入 ``provenance/suspicious_aired_cleared.json`` 记录被清掉的每一天，
   ``--restore`` 可据此原样写回（可逆）。

用法：
  python3 tools/cleanup_suspicious_aired.py [--root builtin_meta] [--limit N] [--apply] [--json]
  python3 tools/cleanup_suspicious_aired.py --restore [--root builtin_meta] [--json]
"""
from __future__ import annotations

import argparse
import gzip
import json
import shutil
import sys
import time
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_episode_thumbs import load_catalog, save_catalog  # noqa: E402
from sync_episode_nfo_plots import (  # noqa: E402
    aired_is_valid, find_episode_nfo, read_nfo_aired,
)

DEFAULT_ROOT = HERE.parent / "builtin_meta"
PROVENANCE = "provenance/suspicious_aired_cleared.json"


def is_early(work_year, aired: str) -> bool:
    """aired 合法且年份比作品年份早 1 年以上（= 明显串了更早一季的日期）。

    比 ``sync_episode_nfo_plots.aired_is_valid``（只看 ``\d{4}-\d{2}-\d{2}`` 形状）
    更严一格：还要求是真实存在的日历日期，避免把 ``2020-13-99`` 这类脏值当依据。
    """
    wy = str(work_year or "").strip()
    a = str(aired or "").strip()
    if not wy.isdigit() or not aired_is_valid(a):
        return False
    try:
        date.fromisoformat(a)
    except ValueError:
        return False
    return int(a[:4]) < int(wy) - 1


def _work_year(work) -> str:
    return str((work or {}).get("year") or "").strip()


def collect(meta_root: Path, catalog: dict | None = None, limit: int = 0) -> dict:
    """扫描 catalog，返回待清理条目（不写盘）。"""
    meta_root = Path(meta_root)
    catalog = catalog if catalog is not None else load_catalog(meta_root)
    items = []
    nfo_has_aired = 0
    works = set()
    for work in catalog.get("works") or []:
        year = _work_year(work)
        if not year.isdigit():
            continue
        work_dir = meta_root / str(work.get("path") or "")
        for season in work.get("seasons") or []:
            try:
                sn = int(season.get("season"))
            except (TypeError, ValueError):
                continue
            for ep in season.get("episodes") or []:
                aired = str(ep.get("aired") or "").strip()
                if not is_early(year, aired):
                    continue
                try:
                    ep_no = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                nfo = find_episode_nfo(work_dir, sn, ep_no)
                if nfo is not None:
                    try:
                        text = nfo.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        text = ""
                    _has, current = read_nfo_aired(text)
                    if current.strip():
                        nfo_has_aired += 1
                        continue
                items.append({
                    "id": str(work.get("id") or ""),
                    "path": str(work.get("path") or ""),
                    "title": str(work.get("title") or ""),
                    "work_year": year,
                    "season": sn,
                    "episode": ep_no,
                    "aired": aired,
                })
                works.add(str(work.get("id") or ""))
                if limit and len(items) >= int(limit):
                    break
            if limit and len(items) >= int(limit):
                break
        if limit and len(items) >= int(limit):
            break
    return {
        "items": items,
        "count": len(items),
        "works": len(works),
        "nfo_has_aired": nfo_has_aired,
    }


def _catalog_work(catalog: dict, work_id: str):
    for work in catalog.get("works") or []:
        if str(work.get("id") or "") == str(work_id):
            return work
    return None


def _clear(catalog: dict, item: dict) -> bool:
    """把 catalog 里对应集的 aired 清空；找不到或已为空返回 False。"""
    work = _catalog_work(catalog, item["id"])
    if work is None:
        return False
    for season in work.get("seasons") or []:
        try:
            sn = int(season.get("season"))
        except (TypeError, ValueError):
            continue
        if sn != int(item["season"]):
            continue
        for ep in season.get("episodes") or []:
            try:
                ep_no = int(ep.get("ep"))
            except (TypeError, ValueError):
                continue
            if ep_no != int(item["episode"]):
                continue
            if str(ep.get("aired") or "").strip() != item["aired"]:
                return False
            ep["aired"] = ""
            return True
    return False


def _restore_one(catalog: dict, item: dict) -> bool:
    """把 provenance 里的日期写回空 aired；已有值不覆盖。"""
    work = _catalog_work(catalog, item["id"])
    if work is None:
        return False
    for season in work.get("seasons") or []:
        try:
            sn = int(season.get("season"))
        except (TypeError, ValueError):
            continue
        if sn != int(item["season"]):
            continue
        for ep in season.get("episodes") or []:
            try:
                ep_no = int(ep.get("ep"))
            except (TypeError, ValueError):
                continue
            if ep_no != int(item["episode"]):
                continue
            if str(ep.get("aired") or "").strip():
                return False
            ep["aired"] = item["aired"]
            return True
    return False


def backup_catalog(meta_root: Path, stamp: str | None = None) -> Path:
    meta_root = Path(meta_root)
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    dest = meta_root.parent / ("cleanup-suspicious-aired-backup-" + stamp)
    dest.mkdir(parents=True, exist_ok=True)
    src = meta_root / "catalog.json.gz"
    shutil.copy2(src, dest / "catalog.json.gz")
    return dest


def load_provenance(meta_root: Path) -> list:
    p = Path(meta_root) / PROVENANCE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def save_provenance(meta_root: Path, rows: list) -> None:
    p = Path(meta_root) / PROVENANCE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(p)


def apply(meta_root: Path, catalog: dict, items: list, stamp: str | None = None) -> dict:
    """清空 catalog 里这些集的 aired，写 provenance（先备份 catalog）。"""
    meta_root = Path(meta_root)
    backup = backup_catalog(meta_root, stamp)
    rows = load_provenance(meta_root)
    seen = {(r.get("path"), r.get("season"), r.get("episode")) for r in rows}
    cleared = 0
    for item in items:
        if not _clear(catalog, item):
            continue
        cleared += 1
        key = (item["path"], item["season"], item["episode"])
        if key not in seen:
            rows.append({
                "id": item["id"], "path": item["path"], "title": item["title"],
                "work_year": item["work_year"], "season": item["season"],
                "episode": item["episode"], "aired": item["aired"],
            })
            seen.add(key)
    if cleared:
        save_catalog(meta_root, catalog)
        save_provenance(meta_root, rows)
    return {"cleared": cleared, "backup": str(backup), "provenance_rows": len(rows)}


def restore(meta_root: Path, catalog: dict | None = None) -> dict:
    """按 provenance 把被清掉的 aired 原样写回（只写回空值，不覆盖）。"""
    meta_root = Path(meta_root)
    catalog = catalog if catalog is not None else load_catalog(meta_root)
    rows = load_provenance(meta_root)
    restored = 0
    for row in rows:
        if not str(row.get("aired") or "").strip():
            continue
        if _restore_one(catalog, row):
            restored += 1
    if restored:
        save_catalog(meta_root, catalog)
    return {"restored": restored, "provenance_rows": len(rows)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="清理 catalog 里明显串季的分集 aired（默认 dry-run）")
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.restore:
        res = restore(args.root)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            print("已还原 %d 集 aired（provenance 共 %d 条）" % (res["restored"], res["provenance_rows"]))
        return 0

    res = collect(args.root, limit=args.limit)
    if args.json:
        out = {k: v for k, v in res.items() if k != "items"}
        out["items"] = res["items"][:50]
        if args.apply:
            out["apply"] = apply(args.root, load_catalog(args.root), res["items"])
        print(json.dumps(out, ensure_ascii=False))
        return 0

    print("待清理 early aired：%d 集 / %d 部作品（NFO 已有 aired 而跳过 %d 集）"
          % (res["count"], res["works"], res["nfo_has_aired"]))
    seen_works = {}
    for item in res["items"]:
        seen_works.setdefault(item["title"], []).append(item["aired"])
    for title, dates in sorted(seen_works.items(), key=lambda kv: -len(kv[1]))[:15]:
        print("  %-30s %3d 集  %s..%s" % (title[:30], len(dates), min(dates), max(dates)))
    if args.apply:
        info = apply(args.root, load_catalog(args.root), res["items"])
        print("已清空 %d 集 aired；备份 %s；provenance %d 条"
              % (info["cleared"], info["backup"], info["provenance_rows"]))
    else:
        print("（dry-run，加 --apply 才写盘）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
