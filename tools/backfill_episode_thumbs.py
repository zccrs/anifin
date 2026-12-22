#!/usr/bin/env python3
"""把本地媒体库里已有的分集剧照补进内置元数据（catalog.thumb + Season NN/*-thumb.webp）。

背景：catalog 里仍有 5,000+ 集 `thumb` 为空，其中一部分作品在本地媒体库
（默认 /lzcapp/document/小龙猫放文件/媒体库）里已经存有同名分集剧照
（`SxxEyy*-thumb.jpg/png/webp`）。本脚本只做「本地已有素材 → 内置元数据」的搬运：

1. 按 catalog 作品路径（找不到时把 `动漫/` 换成 `新番点播/` 再找）定位本地作品目录；
2. 在 `Season NN` 目录里按 `SxxEyy` 精确匹配分集剧照（要求集号后不接数字）；
3. 用 Pillow 转成宽 ≤1280 的 WebP（与仓库里现有剧照一致）写到
   `builtin_meta/<作品路径>/Season NN/<同名 nfo 主干>-thumb.webp`；
4. 回填 catalog 里该集的 `thumb` 字段（相对作品目录的路径）。

只补空缺：`thumb` 已有值的集不碰；目标文件已存在时不重新编码，只补字段。
默认 dry-run，`--apply` 才写盘。

用法：
  python3 tools/backfill_episode_thumbs.py [--meta-root builtin_meta] \
      [--library-root /lzcapp/document/小龙猫放文件/媒体库] [--apply] [--json] [--limit N]
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from pathlib import Path

DEFAULT_LIBRARY_ROOT = "/lzcapp/document/小龙猫放文件/媒体库"
THUMB_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".jfif")
MAX_WIDTH = 1280
WEBP_QUALITY = 78


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((meta_root / "catalog.json.gz").read_bytes()))


def save_catalog(meta_root: Path, catalog: dict) -> None:
    raw = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    (meta_root / "catalog.json.gz").write_bytes(gzip.compress(raw, mtime=0))


def library_candidates(work_path: str, library_root: Path) -> list[Path]:
    rel = (work_path or "").strip("/")
    if not rel:
        return []
    out = [library_root / rel]
    if rel.startswith("动漫/"):
        out.append(library_root / ("新番点播/" + rel[len("动漫/"):]))
    return out


def find_library_work(work_path: str, library_root: Path) -> Path | None:
    for cand in library_candidates(work_path, library_root):
        if cand.is_dir():
            return cand
    return None


def _ep_pattern(season_no: int, ep_no: int) -> re.Pattern:
    return re.compile(r"S%02dE%02d(?!\d)" % (season_no, ep_no), re.I)


def index_library_thumbs(season_dir: Path, season_no: int) -> dict[int, Path]:
    """一次性列出本地 Season 目录，返回 {集号: 剧照路径}（网络挂载上逐集列目录太慢）。"""
    out: dict[int, Path] = {}
    if not season_dir.is_dir():
        return out
    pat = re.compile(r"S%02dE(\d+)(?!\d)" % season_no, re.I)
    for p in sorted(season_dir.iterdir()):
        if p.suffix.lower() not in THUMB_SUFFIXES or "thumb" not in p.stem.lower():
            continue
        m = pat.search(p.stem)
        if not m:
            continue
        out.setdefault(int(m.group(1)), p)
    return out


def find_meta_nfo(work_dir: Path, season_no: int, ep_no: int) -> Path | None:
    season_dir = work_dir / ("Season %02d" % season_no)
    if not season_dir.is_dir():
        return None
    pat = _ep_pattern(season_no, ep_no)
    for p in sorted(season_dir.glob("*.nfo")):
        if pat.search(p.stem):
            return p
    return None


def convert_to_webp(src: Path, dest: Path, max_width: int = MAX_WIDTH,
                    quality: int = WEBP_QUALITY) -> None:
    """把本地剧照转成 WebP（宽不超过 max_width），与仓库现有 thumb 规格一致。"""
    from PIL import Image  # 延迟导入：dry-run / 单元测试无需 Pillow

    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im.load()
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        if im.width > max_width:
            im = im.resize((max_width, max(1, int(im.height * max_width / im.width))), Image.LANCZOS)
        im.save(dest, "WEBP", quality=quality, method=4)


def collect(meta_root: Path, library_root: Path) -> dict:
    """扫描 catalog，返回「本地有剧照但 catalog 缺 thumb」的待补条目。"""
    catalog = load_catalog(meta_root)
    todo: list[dict] = []
    works_without_library = 0
    for work in catalog.get("works") or []:
        rel = (work.get("path") or "").strip("/")
        if not rel:
            continue
        work_dir = meta_root / rel
        if not work_dir.is_dir():
            continue
        lib_work = find_library_work(rel, library_root)
        if lib_work is None:
            works_without_library += 1
            continue
        meta_seasons = set()
        for season in work.get("seasons") or []:
            sn = int(season.get("season") or 1)
            pending = [ep for ep in season.get("episodes") or []
                       if not (ep.get("thumb") or "").strip()]
            if not pending:
                continue
            meta_seasons.add(sn)
            lib_index = index_library_thumbs(lib_work / ("Season %02d" % sn), sn)
            if not lib_index:
                continue
            for ep in pending:
                try:
                    ep_no = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                src = lib_index.get(ep_no)
                if src is None:
                    continue
                nfo = find_meta_nfo(work_dir, sn, ep_no)
                if nfo is None:
                    continue
                dest = nfo.with_name(nfo.stem + "-thumb.webp")
                todo.append({
                    "work": work.get("title"),
                    "work_path": rel,
                    "season": sn,
                    "episode": ep_no,
                    "src": str(src),
                    "dest": str(dest),
                    "thumb": "Season %02d/%s" % (sn, dest.name),
                })
    return {"items": todo, "count": len(todo), "works_without_library": works_without_library}


def apply_all(meta_root: Path, items: list[dict], convert=convert_to_webp) -> dict:
    """写剧照文件并回填 catalog.thumb，返回统计。"""
    catalog = load_catalog(meta_root)
    index = {}
    for work in catalog.get("works") or []:
        rel = (work.get("path") or "").strip("/")
        index[rel] = work
    written = 0
    reused = 0
    updated_fields = 0
    for item in items:
        dest = Path(item["dest"])
        if dest.exists() and dest.stat().st_size > 0:
            reused += 1
        else:
            convert(Path(item["src"]), dest)
            written += 1
        work = index.get(item["work_path"])
        if work is None:
            continue
        for season in work.get("seasons") or []:
            if int(season.get("season") or 1) != int(item["season"]):
                continue
            for ep in season.get("episodes") or []:
                try:
                    ep_no = int(ep.get("ep"))
                except (TypeError, ValueError):
                    continue
                if ep_no != int(item["episode"]):
                    continue
                if (ep.get("thumb") or "").strip():
                    continue
                ep["thumb"] = item["thumb"]
                updated_fields += 1
    if updated_fields:
        save_catalog(meta_root, catalog)
    return {"written": written, "reused": reused, "updated_fields": updated_fields}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--meta-root", default="builtin_meta")
    ap.add_argument("--library-root", default=DEFAULT_LIBRARY_ROOT)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    meta_root = Path(args.meta_root)
    library_root = Path(args.library_root)
    res = collect(meta_root, library_root)
    items = res["items"]
    if args.limit and args.limit > 0:
        items = items[: args.limit]

    if args.json:
        print(json.dumps({"count": len(items), "items": items[:50]}, ensure_ascii=False, indent=2))
    else:
        print("待补分集剧照 %d 条（本地库缺目录的作品 %d 部）%s" % (
            len(items), res["works_without_library"], "" if args.apply else "，dry-run 未写入"))
        for it in items[:5]:
            print("  - %s S%02dE%02d  %s" % (it["work"], it["season"], it["episode"], it["thumb"]))

    if args.apply and items:
        stats = apply_all(meta_root, items)
        print("已写入剧照 %d 张（复用已有 %d 张），回填 catalog.thumb %d 条" % (
            stats["written"], stats["reused"], stats["updated_fields"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
