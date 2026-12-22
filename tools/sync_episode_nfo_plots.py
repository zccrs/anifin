#!/usr/bin/env python3
"""把 catalog 里已有的分集简介同步写回分集 NFO。

背景：catalog.json.gz 的分集简介经过多轮补齐与翻译（import_media_index、
translate_untranslated 等），但只有部分链路会同时写 NFO。结果内置元数据里
catalog 已有真实简介，而分集 NFO 的 <plot> 仍是空的或残留占位文案
（「暂无英文版的简介，请添加内容帮助我们完善数据库。」），JF/播放器就显示不出简介。

本脚本只做一件事：catalog 有真实简介 且 NFO 的 <plot> 为空/占位 时，把简介写进 NFO。
不覆盖已有真实简介，不动 catalog，不动其它字段。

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


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((meta_root / "catalog.json.gz").read_bytes()))


def collect(meta_root: Path) -> dict:
    """扫描 catalog 与 NFO，返回需要同步的条目列表。"""
    catalog = load_catalog(meta_root)
    todo = []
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
                if plot_is_missing(plot):
                    continue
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
                if apply_plot_to_nfo(text, plot) is None:
                    continue
                todo.append({
                    "nfo": str(nfo),
                    "work": work.get("title"),
                    "season": sn,
                    "episode": ep_no,
                    "plot": plot,
                })
    return {"items": todo, "count": len(todo)}


def apply_all(items: list[dict]) -> int:
    written = 0
    for item in items:
        nfo = Path(item["nfo"])
        try:
            text = nfo.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        new = apply_plot_to_nfo(text, item["plot"])
        if new is None:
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
    args = ap.parse_args()

    result = collect(args.meta_root)
    items = result["items"]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    written = apply_all(items) if args.apply else 0
    out = {
        "count": result["count"],
        "applied": written,
        "dry_run": not args.apply,
        "works": len({i["work"] for i in items}),
        "samples": [
            {"work": i["work"], "season": i["season"], "episode": i["episode"],
             "nfo": i["nfo"], "plot": i["plot"][:60]}
            for i in items[:5]
        ],
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("待同步 %d 条（%d 部作品），%s" % (
            out["count"], out["works"], "已写入 %d 条" % written if args.apply else "dry-run 未写入"))
        for s in out["samples"]:
            print("  %s S%02dE%02d -> %s | %s" % (s["work"], s["season"], s["episode"], s["nfo"], s["plot"]))


if __name__ == "__main__":
    main()
