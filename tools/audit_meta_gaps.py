#!/usr/bin/env python3
"""只读统计 builtin_meta 的元数据缺口（口径固定，供每轮进展对照）。

口径（与历史各轮手动统计一致）：
- 分集级（catalog ``seasons[].episodes[]``）：``rating`` / ``plot`` / ``thumb`` /
  ``aired`` 去空白后为空即算缺；``name`` 用
  ``backfill_episode_titles_media_index.is_placeholder_name`` 判占位
  （空白 / 「第 N 集」/「Episode N」，含中文数字占位）。
- 作品级（catalog ``works[]``）：``rating`` / ``plot`` / ``tmdb`` / ``imdb`` 为空算缺。
- 作品级文件（磁盘，相对 ``--root``）：``cast.json`` 需为 dict 且 ``actors`` 非空
  （列表形式非空也算）；``fanart`` 认 ``fanart.jpg|png|webp`` 或 ``backdrop.*``；
  ``poster`` 认 ``poster.webp|jpg|png``。

默认只打印文本表格；``--json`` 输出机器可读字典；``--compare OLD.json`` 与上一次
``--json`` 快照比对，逐项打印变化（负数 = 缺口减少）。本脚本只读，不写任何文件。

用法：
  python3 tools/audit_meta_gaps.py [--root builtin_meta] [--json] [--compare old.json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from backfill_episode_thumbs import load_catalog  # noqa: E402
from backfill_episode_titles_media_index import is_placeholder_name  # noqa: E402

DEFAULT_ROOT = HERE.parent / "builtin_meta"
EPISODE_FIELDS = ("rating", "plot", "thumb", "aired")
EPISODE_PLACEHOLDER = "name_placeholder"
WORK_FIELDS = ("rating", "plot", "tmdb", "imdb")
WORK_FILES = ("cast", "fanart", "poster")
FANART_NAMES = ("fanart.jpg", "fanart.png", "fanart.webp",
                "backdrop.jpg", "backdrop.png", "backdrop.webp")
POSTER_NAMES = ("poster.webp", "poster.jpg", "poster.png")


def _text(value) -> str:
    return str(value if value is not None else "").strip()


def work_dir(root: Path, work: dict) -> Path:
    rel = _text(work.get("path")).strip("/")
    return (Path(root) / rel) if rel else Path(root)


def has_cast(path: Path) -> bool:
    p = Path(path) / "cast.json"
    if not p.is_file():
        return False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if isinstance(data, dict):
        return bool(data.get("actors"))
    return bool(data) if isinstance(data, list) else False


def has_fanart(path: Path) -> bool:
    return any((Path(path) / n).is_file() for n in FANART_NAMES)


def has_poster(path: Path) -> bool:
    return any((Path(path) / n).is_file() for n in POSTER_NAMES)


def episode_gaps(works):
    """返回 (分集总数, {字段: 缺失集数}, {字段: 涉及作品数})。"""
    keys = list(EPISODE_FIELDS) + [EPISODE_PLACEHOLDER]
    missing = {k: 0 for k in keys}
    hit = {k: set() for k in keys}
    total = 0
    for work in works or []:
        wid = work.get("id") or work.get("path") or work.get("title") or ""
        for season in work.get("seasons") or []:
            for ep in season.get("episodes") or []:
                total += 1
                for field in EPISODE_FIELDS:
                    if not _text(ep.get(field)):
                        missing[field] += 1
                        hit[field].add(wid)
                if is_placeholder_name(ep.get("name")):
                    missing[EPISODE_PLACEHOLDER] += 1
                    hit[EPISODE_PLACEHOLDER].add(wid)
    return total, missing, {k: len(v) for k, v in hit.items()}


def work_gaps(root: Path, works) -> dict:
    missing = {f: 0 for f in list(WORK_FIELDS) + list(WORK_FILES)}
    for work in works or []:
        for field in WORK_FIELDS:
            if not _text(work.get(field)):
                missing[field] += 1
        d = work_dir(root, work)
        if not has_cast(d):
            missing["cast"] += 1
        if not has_fanart(d):
            missing["fanart"] += 1
        if not has_poster(d):
            missing["poster"] += 1
    return missing


def audit_catalog(catalog: dict, root: Path) -> dict:
    works = (catalog or {}).get("works") or []
    episodes, ep_missing, ep_missing_works = episode_gaps(works)
    return {
        "works": len(works),
        "episodes": episodes,
        "episodes_missing": ep_missing,
        "episodes_missing_works": ep_missing_works,
        "works_missing": work_gaps(root, works),
    }


def audit(root=DEFAULT_ROOT) -> dict:
    root = Path(root)
    return audit_catalog(load_catalog(root), root)


def _flatten(stats: dict) -> dict:
    flat = {"works": stats.get("works"), "episodes": stats.get("episodes")}
    for section in ("episodes_missing", "works_missing"):
        for key, val in (stats.get(section) or {}).items():
            flat["%s.%s" % (section, key)] = val
    for key, val in (stats.get("episodes_missing_works") or {}).items():
        flat["episodes_missing_works.%s" % key] = val
    return flat


def compare(old: dict, new: dict):
    """返回 [(key, 旧, 新, 变化)]，只列有变化的项。"""
    a, b = _flatten(old or {}), _flatten(new or {})
    rows = []
    for key in sorted(set(a) & set(b)):
        if a[key] is None or b[key] is None:
            continue
        if a[key] != b[key]:
            rows.append((key, a[key], b[key], b[key] - a[key]))
    return rows


def _pct(missing: int, total: int) -> str:
    return "%.1f%%" % (100.0 * missing / total) if total else "-"


def format_report(stats: dict) -> str:
    works = stats.get("works") or 0
    episodes = stats.get("episodes") or 0
    lines = ["builtin_meta 元数据缺口（works=%d, episodes=%d）" % (works, episodes), ""]
    lines.append("分集级：")
    missed = stats.get("episodes_missing") or {}
    hit = stats.get("episodes_missing_works") or {}
    for key in list(EPISODE_FIELDS) + [EPISODE_PLACEHOLDER]:
        n = missed.get(key, 0)
        lines.append("  %-16s 缺 %6d 集 / %4d 部（%s）" % (
            key, n, hit.get(key, 0), _pct(n, episodes)))
    lines.append("")
    lines.append("作品级：")
    wmiss = stats.get("works_missing") or {}
    for key in list(WORK_FIELDS) + list(WORK_FILES):
        n = wmiss.get(key, 0)
        lines.append("  %-16s 缺 %6d 部（%s）" % (key, n, _pct(n, works)))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    ap.add_argument("--json", action="store_true", help="输出 JSON 快照")
    ap.add_argument("--compare", type=Path, default=None,
                    help="与上一次 --json 快照比对，打印变化")
    args = ap.parse_args(argv)

    stats = audit(args.root)
    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(format_report(stats))
    if args.compare is not None:
        try:
            old = json.loads(args.compare.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print("无法读取比对快照 %s: %s" % (args.compare, exc), file=sys.stderr)
            return 2
        rows = compare(old, stats)
        if rows:
            print("")
            print("与 %s 的变化：" % args.compare)
            for key, before, after, delta in rows:
                print("  %-40s %6s -> %6s (%+d)" % (key, before, after, delta))
        else:
            print("")
            print("与 %s 相比无变化。" % args.compare)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
