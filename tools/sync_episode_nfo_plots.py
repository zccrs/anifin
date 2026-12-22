#!/usr/bin/env python3
"""把 catalog 里已有的分集简介与播出日期同步写回分集 NFO。

背景：catalog.json.gz 的分集简介经过多轮补齐与翻译（import_media_index、
translate_untranslated 等），但只有部分链路会同时写 NFO。结果内置元数据里
catalog 已有真实简介，而分集 NFO 的 <plot> 仍是空的或残留占位文案
（「暂无英文版的简介，请添加内容帮助我们完善数据库。」），JF/播放器就显示不出简介。

本脚本做两件事（都只补空缺，不覆盖已有值，不动 catalog）：
1. catalog 有真实简介 且 NFO 的 <plot> 为空/占位 时，把简介写进 NFO；
2. catalog 有合法播出日期（YYYY-MM-DD） 且 NFO 缺少 <aired> 时，把日期写进 NFO。

用法：
  python3 tools/sync_episode_nfo_plots.py [--meta-root builtin_meta] [--apply] [--json]
默认 dry-run，只打印统计与示例。
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
from pathlib import Path

PLACEHOLDER_MARK = "暂无"


def plot_is_missing(plot: str) -> bool:
    p = (plot or "").strip()
    return (not p) or (PLACEHOLDER_MARK in p)


def escape_xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def season_dir(work_dir: Path, sn: int) -> Path | None:
    for name in ("Season %02d" % sn, "Season %d" % sn, "Season %02d " % sn):
        d = work_dir / name.strip()
        if d.is_dir():
            return d
    return None


def find_episode_nfo(work_dir: Path, sn: int, ep: int) -> Path | None:
    sd = season_dir(work_dir, sn)
    if sd is None:
        return None
    pat = re.compile(r"S%02dE%02d" % (sn, ep), re.I)
    for p in sorted(sd.glob("*.nfo")):
        if pat.search(p.name):
            return p
    return None


PLOT_TAG_RE = re.compile(r"<plot\s*/>|<plot>(.*?)</plot>", re.S)


def read_nfo_plot(text: str) -> tuple[bool, str]:
    m = PLOT_TAG_RE.search(text)
    if not m:
        return False, ""
    return True, (m.group(1) or "")


def apply_plot_to_nfo(text: str, plot: str) -> str | None:
    """返回写入后的文本；无需修改时返回 None。"""
    has_tag, current = read_nfo_plot(text)
    if has_tag and not plot_is_missing(current):
        return None
    esc = escape_xml(plot.strip())
    if has_tag:
        new = PLOT_TAG_RE.sub(lambda _m: "<plot>%s</plot>" % esc, text, count=1)
    else:
        if "</episodedetails>" in text:
            new = text.replace("</episodedetails>", "  <plot>%s</plot>\n</episodedetails>" % esc, 1)
        else:
            new = text
    return new if new != text else None


AIR_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AIRED_TAG_RE = re.compile(r"<aired\s*/>|<aired>(.*?)</aired>", re.S)


def aired_is_valid(aired: str) -> bool:
    return bool(AIR_DATE_RE.match((aired or "").strip()))


def read_nfo_aired(text: str) -> tuple[bool, str]:
    m = AIRED_TAG_RE.search(text)
    if not m:
        return False, ""
    return True, (m.group(1) or "")


def apply_aired_to_nfo(text: str, aired: str) -> str | None:
    """返回写入后的文本；无需修改时返回 None。"""
    aired = (aired or "").strip()
    if not aired_is_valid(aired):
        return None
    has_tag, current = read_nfo_aired(text)
    if has_tag and current.strip():
        return None
    if has_tag:
        new = AIRED_TAG_RE.sub(lambda _m: "<aired>%s</aired>" % aired, text, count=1)
    elif "</episodedetails>" in text:
        new = text.replace("</episodedetails>", "  <aired>%s</aired>\n</episodedetails>" % aired, 1)
    else:
        new = text
    return new if new != text else None


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((meta_root / "catalog.json.gz").read_bytes()))


def year_mismatch(work_year, aired: str, tolerance: int = 1) -> bool:
    """播出日期年份与作品年份相差超过 tolerance 年时视为可疑（catalog 可能串了别的季）。"""
    wy = str(work_year or "").strip()
    if not wy.isdigit() or not aired_is_valid(aired):
        return False
    return abs(int(aired[:4]) - int(wy)) > tolerance


def collect(meta_root: Path, allow_year_mismatch: bool = False) -> dict:
    """扫描 catalog 与 NFO，返回需要同步的条目列表。"""
    catalog = load_catalog(meta_root)
    todo = []
    skipped_year = 0
    for work in catalog.get("works") or []:
        rel = (work.get("path") or "").strip("/")
        if not rel:
            continue
        work_dir = meta_root / rel
        if not work_dir.is_dir():
            continue
        for season in work.get("seasons") or []:
            sn = int(season.get("season") or 1)
            for ep in season.get("episodes") or []:
                plot = (ep.get("plot") or "").strip()
                try:
                    ep_no = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                nfo = find_episode_nfo(work_dir, sn, ep_no)
                if nfo is None:
                    continue
                try:
                    text = nfo.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                plot_needed = (not plot_is_missing(plot)) and apply_plot_to_nfo(text, plot) is not None
                aired = str(ep.get("aired") or "").strip()
                aired_needed = apply_aired_to_nfo(text, aired) is not None
                if aired_needed and not allow_year_mismatch and year_mismatch(work.get("year"), aired):
                    aired_needed = False
                    skipped_year += 1
                if not plot_needed and not aired_needed:
                    continue
                todo.append({
                    "nfo": str(nfo),
                    "work": work.get("title"),
                    "season": sn,
                    "episode": ep_no,
                    "plot": plot if plot_needed else "",
                    "aired": aired if aired_needed else "",
                })
    return {"items": todo, "count": len(todo), "skipped_year": skipped_year}


def apply_all(items: list[dict]) -> int:
    written = 0
    for item in items:
        nfo = Path(item["nfo"])
        try:
            text = nfo.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        new = text
        if item.get("plot"):
            r = apply_plot_to_nfo(new, item["plot"])
            if r is not None:
                new = r
        if item.get("aired"):
            r = apply_aired_to_nfo(new, item["aired"])
            if r is not None:
                new = r
        if new == text:
            continue
        nfo.write_text(new, encoding="utf-8")
        written += 1
    return written


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--allow-year-mismatch", action="store_true",
                    help="即使播出年份与作品年份相差超过 1 年也写入（默认跳过可疑项）")
    args = ap.parse_args()

    result = collect(args.meta_root, allow_year_mismatch=args.allow_year_mismatch)
    items = result["items"]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    written = apply_all(items) if args.apply else 0
    out = {
        "count": result["count"],
        "applied": written,
        "dry_run": not args.apply,
        "works": len({i["work"] for i in items}),
        "skipped_year": result.get("skipped_year", 0),
        "plot_items": sum(1 for i in items if i.get("plot")),
        "aired_items": sum(1 for i in items if i.get("aired")),
        "samples": [
            {"work": i["work"], "season": i["season"], "episode": i["episode"],
             "nfo": i["nfo"], "plot": (i.get("plot") or "")[:60], "aired": i.get("aired") or ""}
            for i in items[:5]
        ],
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("待同步 %d 条（%d 部作品；简介 %d、播出日期 %d；年份可疑跳过 %d），%s" % (
            out["count"], out["works"], out["plot_items"], out["aired_items"], out["skipped_year"],
            "已写入 %d 条" % written if args.apply else "dry-run 未写入"))
        for s in out["samples"]:
            print("  %s S%02dE%02d -> %s | plot=%s aired=%s" % (
                s["work"], s["season"], s["episode"], s["nfo"], s["plot"], s["aired"]))


if __name__ == "__main__":
    main()
