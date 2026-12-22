#!/usr/bin/env python3
"""清理分集/作品简介里的 TMDB 占位文案（无真实内容）。

背景：早期从 TMDB 网页抓取分集简介时，未翻译的条目会把页面上的
「暂无英文版的简介，请添加内容帮助我们完善数据库。」当正文写进
catalog.json.gz 和分集 NFO 的 <plot>，前端/播放器就把这句占位当简介显示。
本轮只做一件事：把这些占位文案清成空（catalog 里置空字符串、NFO 里删掉
<plot> 节点），让「无简介」回归真实缺失状态，不新增/不推测任何内容。

用法：
  python3 tools/cleanup_placeholder_plots.py [--meta-root builtin_meta] [--apply] [--json] [--limit N]
默认 dry-run，只打印统计与示例。
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
from pathlib import Path

PLACEHOLDER_MARKERS = (
    "请添加内容帮助我们完善数据库",
    "暂无英文版的简介",
    "暂无简介",
)


def is_placeholder(text) -> bool:
    """判断文本是否是占位文案（空字符串不算占位，是真实的『没有』）。"""
    t = str(text or "").strip()
    if not t:
        return False
    if not t.startswith("暂无"):
        return False
    return any(m in t for m in PLACEHOLDER_MARKERS)


PLOT_TAG_RE = re.compile(r"[ \t]*<plot\s*/>[ \t]*\r?\n|[ \t]*<plot>(.*?)</plot>[ \t]*\r?\n?", re.S)


def strip_placeholder_plot_nfo(text: str) -> str | None:
    """删除 NFO 里的占位 <plot>；无需修改返回 None。"""
    m = PLOT_TAG_RE.search(text)
    if not m:
        return None
    inner = m.group(1) if m.lastindex else None
    if not is_placeholder(inner or ""):
        return None
    new = PLOT_TAG_RE.sub(lambda _m: "", text, count=1)
    return new if new != text else None


def season_dir(work_dir: Path, sn: int) -> Path | None:
    for name in ("Season %02d" % sn, "Season %d" % sn):
        d = work_dir / name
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


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((meta_root / "catalog.json.gz").read_bytes()))


def save_catalog(meta_root: Path, catalog: dict) -> None:
    """按仓库既有格式（紧凑分隔符、mtime=0）原子写回 catalog.json.gz。"""
    payload = gzip.compress(
        json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)
    path = meta_root / "catalog.json.gz"
    tmp = path.with_suffix(".json.gz.tmp")
    tmp.write_bytes(payload)
    tmp.replace(path)


def collect(meta_root: Path) -> dict:
    """扫描 catalog 与 NFO，返回待清理条目。"""
    catalog = load_catalog(meta_root)
    items = []
    works = set()
    for work in catalog.get("works") or []:
        rel = (work.get("path") or "").strip("/")
        work_dir = (meta_root / rel) if rel else None
        if is_placeholder(work.get("plot")):
            items.append({"kind": "work", "work": work.get("title"), "work_dir": rel,
                          "season": 0, "episode": 0, "nfo": ""})
            works.add(work.get("title"))
        for season in work.get("seasons") or []:
            sn = int(season.get("season") or 1)
            for ep in season.get("episodes") or []:
                if not is_placeholder(ep.get("plot")):
                    continue
                try:
                    ep_no = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                nfo = find_episode_nfo(work_dir, sn, ep_no) if work_dir and work_dir.is_dir() else None
                items.append({"kind": "episode", "work": work.get("title"), "work_dir": rel,
                              "season": sn, "episode": ep_no, "nfo": str(nfo) if nfo else ""})
                works.add(work.get("title"))
    return {"items": items, "count": len(items), "works": len(works)}


def apply_all(meta_root: Path, items: list[dict]) -> dict:
    """置空 catalog 占位简介 + 删除 NFO 占位 <plot>。"""
    catalog = load_catalog(meta_root)
    by_work = {}
    for work in catalog.get("works") or []:
        by_work[(work.get("title"), (work.get("path") or "").strip("/"))] = work
    catalog_cleared = 0
    for item in items:
        work = by_work.get((item["work"], item["work_dir"]))
        if work is None:
            continue
        if item["kind"] == "work":
            if is_placeholder(work.get("plot")):
                work["plot"] = ""
                catalog_cleared += 1
            continue
        for season in work.get("seasons") or []:
            if int(season.get("season") or 1) != item["season"]:
                continue
            for ep in season.get("episodes") or []:
                if ep.get("ep") == item["episode"] and is_placeholder(ep.get("plot")):
                    ep["plot"] = ""
                    ep.pop("plot_source", None)
                    catalog_cleared += 1
    if catalog_cleared:
        save_catalog(meta_root, catalog)
    nfo_cleared = 0
    for item in items:
        path = item.get("nfo")
        if not path:
            continue
        p = Path(path)
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        new = strip_placeholder_plot_nfo(text)
        if new is None:
            continue
        p.write_text(new, encoding="utf-8")
        nfo_cleared += 1
    return {"catalog_cleared": catalog_cleared, "nfo_cleared": nfo_cleared}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    res = collect(args.meta_root)
    items = res["items"]
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    applied = apply_all(args.meta_root, items) if args.apply else {"catalog_cleared": 0, "nfo_cleared": 0}
    out = {
        "count": len(items),
        "works": res["works"],
        "nfo_items": sum(1 for i in items if i.get("nfo")),
        "dry_run": not args.apply,
        "catalog_cleared": applied["catalog_cleared"],
        "nfo_cleared": applied["nfo_cleared"],
        "samples": [
            {"work": i["work"], "season": i["season"], "episode": i["episode"], "nfo": i["nfo"]}
            for i in items[:5]
        ],
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("占位简介 %d 条（%d 部作品；其中 %d 条有 NFO），%s" % (
            out["count"], out["works"], out["nfo_items"],
            "已清理 catalog %d 条 / NFO %d 个" % (out["catalog_cleared"], out["nfo_cleared"])
            if args.apply else "dry-run 未写入"))
        for s in out["samples"]:
            print("  %s S%02dE%02d -> %s" % (s["work"], s["season"], s["episode"], s["nfo"]))


if __name__ == "__main__":
    main()
