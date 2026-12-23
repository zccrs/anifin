#!/usr/bin/env python3
"""清理 `builtin_meta/tmdb_ids.json` 里已经失效的缓存条目（默认只读）。

背景：`tmdb_ids.json` 是「work_id -> TMDB id」的缓存，key 是作品 id。作品在
元数据重建/合并后 id 会变，旧 key 就变成「stale」（work_id 在 catalog 里已不存在）。
`tools/scan_missing_works.py` 会把它们当成 MISSING_TMDB 报出来，混进真实缺片清单里
（本轮实测 37 条 stale，其中 26 条是纯噪声）。

判定（只删「能证明是噪声」的，其余一律保留）：

1. `duplicate`：条目的 TMDB id 已经被 catalog 里某个现存作品占用 —— 说明这条只是
   旧 work_id 的残留副本，删掉不丢信息；
2. `dirty`：条目连 title 都没有（也没对应作品），无法追溯，删掉；
3. `backlog`：TMDB id 没被任何现存作品占用、且有 title —— 可能是「catalog 尚未
   收录的作品」，**保留**，只列出来作为缺片线索。

⚠️ 不做自动改键（remap）：title 与某个现存作品同名且该作品 `tmdb` 为空时**不**
自动写入，因为实测这些 TMDB id 往往是同系列**另一季**的（例：stale 条目
「测不准的阿波连同学 第二季」带的 130237 实际是 2022 第一季的 TMDB id），
自动改键会写入错映射。这类条目只在报告里列出 `remap?` 供人工核实。

用法：
  python3 tools/cleanup_tmdb_ids.py [--meta-root builtin_meta] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path

DEFAULT_META_ROOT = Path(__file__).resolve().parents[1] / "builtin_meta"


def load_catalog(meta_root: Path) -> dict:
    return json.loads(gzip.decompress((meta_root / "catalog.json.gz").read_bytes()))


def load_ids(meta_root: Path) -> dict:
    p = meta_root / "tmdb_ids.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def classify(catalog: dict, tmdb_ids: dict) -> dict:
    """把 stale 条目分成 duplicate / dirty / backlog 三类。"""
    works = catalog.get("works") or []
    by_id = {str(w.get("id")): w for w in works if w.get("id")}
    used: dict[str, list[str]] = {}
    by_title: dict[str, list[dict]] = {}
    for w in works:
        tid = str(w.get("tmdb") or "").strip()
        if tid:
            used.setdefault(tid, []).append(str(w.get("id")))
        by_title.setdefault(str(w.get("title") or ""), []).append(w)

    out = {"duplicate": [], "dirty": [], "backlog": [], "remap_candidates": []}
    for wid, row in tmdb_ids.items():
        if wid in by_id:
            continue
        row = row if isinstance(row, dict) else {}
        tid = str(row.get("tmdb") or "").strip()
        title = str(row.get("title") or "").strip()
        if not title:
            out["dirty"].append({"id": wid, "tmdb": tid})
            continue
        if tid and tid in used:
            out["duplicate"].append({"id": wid, "tmdb": tid, "title": title,
                                     "used_by": used[tid]})
            continue
        item = {"id": wid, "tmdb": tid, "title": title,
                "year": str(row.get("year") or "")}
        out["backlog"].append(item)
        same = by_title.get(title) or []
        if len(same) == 1 and not str(same[0].get("tmdb") or "").strip():
            out["remap_candidates"].append(dict(item, work_id=str(same[0].get("id")),
                                                work_year=str(same[0].get("year") or "")))
    return out


def apply_cleanup(meta_root: Path, report: dict) -> dict:
    drop = {i["id"] for i in report["duplicate"]} | {i["id"] for i in report["dirty"]}
    ids = load_ids(meta_root)
    before = len(ids)
    kept = {k: v for k, v in ids.items() if k not in drop}
    # 保持原文件风格：2 空格缩进、键序不变（只删键，不重排）
    (meta_root / "tmdb_ids.json").write_text(
        json.dumps(kept, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    return {"before": before, "after": len(kept), "removed": before - len(kept)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--meta-root", default=str(DEFAULT_META_ROOT))
    ap.add_argument("--apply", action="store_true", help="写回 tmdb_ids.json")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    root = Path(args.meta_root)
    catalog = load_catalog(root)
    report = classify(catalog, load_ids(root))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"stale duplicate（TMDB id 已被现存作品占用）：{len(report['duplicate'])}")
        print(f"stale dirty（无 title）：{len(report['dirty'])}")
        print(f"stale backlog（保留，疑似 catalog 未收录）：{len(report['backlog'])}")
        for it in report["backlog"]:
            print(f"  - {it['title']} ({it['year'] or '?'}) tmdb={it['tmdb'] or '-'}")
        if report["remap_candidates"]:
            print(f"同名且现存作品 tmdb 为空（需人工核实，不自动改键）：{len(report['remap_candidates'])}")
            for it in report["remap_candidates"]:
                print(f"  - {it['title']}: stale {it['id']} tmdb={it['tmdb']} -> work {it['work_id']} ({it['work_year']})")

    if args.apply:
        res = apply_cleanup(root, report)
        print(f"[apply] tmdb_ids.json {res['before']} -> {res['after']}（删除 {res['removed']} 条）")
    else:
        print("（dry-run，未写盘；加 --apply 才写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
