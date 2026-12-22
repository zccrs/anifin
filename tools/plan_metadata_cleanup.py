#!/usr/bin/env python3
"""把 cleanup_metadata_issues.py 的 dry-run 报告整理成可人工复核的分类清单。

只读：不会修改 builtin_meta 下的任何文件。输出 Markdown/JSON 计划，包含：
  - 季号冲突（sidecar sources.json 与 catalog seasons 不一致，且可与标题季号对齐 -> 可回滚修正）
  - 标题季号与 catalog 季号不一致但目录/strm 与外挂源内部自洽（standalone 编号，仅提示）
  - 分集 aired 年份与作品 year 不一致（疑似跨季混入，重点人工）
  - 同基础标题的季号重叠组：区分「同系列不同季（各自 season=1）」与「疑似重复/串数据」
  - 未来季度 0 集空壳（保留）与其他空壳（人工）
  - bangumi-state 里已失效的 work 映射

配合 tools/align_source_seasons.py 使用：本工具只读给出名单，后者负责带备份的
sidecar season 对齐与回滚。
"""
from __future__ import annotations

import argparse
import glob
import gzip
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cleanup_metadata_issues as C  # noqa: E402

_SE_RE = re.compile(r"S(\d{1,2})E(\d{1,3})", re.I)
_SEASON_DIR_RE = re.compile(r"^Season\s*(\d{1,2})$", re.I)


def _int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _seasons_from_name(name: str) -> set[int]:
    return {int(m.group(1)) for m in _SE_RE.finditer(name or "")}


def collect_evidence(root: Path, work: dict) -> dict:
    """只读扫描作品目录，返回季号相关证据。"""
    rel = work.get("path") or ""
    base = root / rel if rel else None
    ev = {
        "catalog_seasons": C.season_numbers(work),
        "catalog_episodes": C.total_episodes(work),
        "title_season": C.season_from_title(work.get("title") or ""),
        "dir_exists": bool(base and base.is_dir()),
        "sidecar_files": 0,
        "sidecar_seasons": [],
        "sidecar_item_seasons": [],
        "sidecar_mixed": False,
        "season_dirs": [],
        "strm_seasons": [],
        "nfo_seasons": [],
        "thumb_seasons": [],
        "aired_years": [],
        "aired_missing": 0,
    }
    years: set[str] = set()
    missing = 0
    for s in C.season_objects(work):
        for e in s.get("episodes") or []:
            if not isinstance(e, dict):
                continue
            a = str(e.get("aired") or "")[:4]
            if a.isdigit():
                years.add(a)
            else:
                missing += 1
    ev["aired_years"] = sorted(years)
    ev["aired_missing"] = missing

    if base and base.is_dir():
        side_top: set[int] = set()
        side_item: set[int] = set()
        mixed = False
        for fp in glob.glob(str(base / "**" / "*.sources.json"), recursive=True):
            try:
                with open(fp, encoding="utf-8") as fh:
                    obj = json.load(fh)
            except (OSError, ValueError):
                mixed = True
                continue
            if not isinstance(obj, dict):
                mixed = True
                continue
            ev["sidecar_files"] += 1
            top = _int_or_none(obj.get("season"))
            if top is not None:
                side_top.add(top)
            tops = {top} if top is not None else set()
            for s in obj.get("sources") or []:
                if isinstance(s, dict):
                    ss = _int_or_none(s.get("season"))
                    if ss is not None:
                        side_item.add(ss)
                        tops.add(ss)
            if len(tops) > 1:
                mixed = True
        ev["sidecar_seasons"] = sorted(side_top)
        ev["sidecar_item_seasons"] = sorted(side_item)
        ev["sidecar_mixed"] = mixed

        dirs: set[int] = set()
        strs: set[int] = set()
        nfos: set[int] = set()
        for dp, dn, fn in __import__("os").walk(base):
            for d in dn:
                m = _SEASON_DIR_RE.match(d)
                if m:
                    dirs.add(int(m.group(1)))
            for f in fn:
                low = f.lower()
                if low.endswith(".strm"):
                    strs |= _seasons_from_name(f)
                elif low.endswith(".nfo"):
                    nfos |= _seasons_from_name(f)
        for f in sorted(base.iterdir()):
            if f.is_file() and f.name.lower().endswith((".webp", ".jpg", ".jpeg", ".png")):
                strs_dummy = _seasons_from_name(f.name)
                if strs_dummy:
                    ev["thumb_seasons"] = sorted(set(ev["thumb_seasons"]) | strs_dummy)
        ev["season_dirs"] = sorted(dirs)
        ev["strm_seasons"] = sorted(strs)
        ev["nfo_seasons"] = sorted(nfos)
    return ev


def _ep_signature(work: dict) -> tuple[set[int], set[str], set[str]]:
    eps: set[int] = set()
    aired: set[str] = set()
    names: set[str] = set()
    for s in C.season_objects(work):
        for e in s.get("episodes") or []:
            if not isinstance(e, dict):
                continue
            ep = _int_or_none(e.get("ep"))
            if ep:
                eps.add(ep)
            a = str(e.get("aired") or "")[:10]
            if a:
                aired.add(a)
            nm = str(e.get("name") or "").strip()
            compact = re.sub(r"\s+", "", nm)
            if not compact or re.fullmatch(r"第?\d+[集话話]?", compact):
                continue
            if not C.season_from_title(nm):
                names.add(compact)
    return eps, aired, names


def _item(kind, work, evidence, action, note=""):
    return {
        "bucket": kind,
        "id": str(work.get("id")),
        "title": work.get("title"),
        "year": work.get("year"),
        "path": work.get("path"),
        "episodes": C.total_episodes(work),
        "evidence": evidence,
        "action": action,
        "note": note,
    }


def classify(root: Path, catalog: dict, report: dict) -> dict:
    """基于 cleanup 报告 + 磁盘证据生成人工复核分类。"""
    works = catalog.get("works") or []
    by_id = {str(w.get("id")): w for w in works if w.get("id") is not None}
    buckets: dict[str, list[dict]] = defaultdict(list)

    for m in report.get("title_season_mismatches") or []:
        if m.get("kind") != "has_episodes":
            continue  # 0 集空壳在 empty_shell 分类里单独处理
        wid = str(m.get("id"))
        w = by_id.get(wid)
        if not w:
            continue
        ev = collect_evidence(root, w)
        cat_s = set(ev["catalog_seasons"])
        title_s = ev["title_season"]
        side_s = set(ev["sidecar_seasons"]) | set(ev["sidecar_item_seasons"])
        aired_bad = [y for y in ev["aired_years"] if str(ev.get("year") or "") and y not in (
            str(w.get("year") or ""), str(int(w.get("year") or 0) + 1) if str(w.get("year") or "").isdigit() else "")]
        has_side_conflict = bool(ev["sidecar_files"]) and (ev["sidecar_mixed"] or side_s != cat_s)
        if aired_bad or len(ev["aired_years"]) > 1:
            buckets["aired_dates_inconsistent"].append(_item(
                "aired_dates_inconsistent", w, ev,
                "分集首播年份与作品 year 不一致或跨多年：疑似不同季分集/元数据混在一起，人工核对后再动季号",
                f"aired_years={ev['aired_years']} year={w.get('year')}"
                + (f"；另有 sidecar 季号冲突 {sorted(side_s)} vs catalog {sorted(cat_s)}" if has_side_conflict else "")))
        elif has_side_conflict:
            if ev["sidecar_mixed"]:
                buckets["season_conflict_review"].append(_item(
                    "season_conflict_review", w, ev,
                    "同一作品内 sidecar 季号不一致，人工逐个核对后修正；不要批量改"))
            elif title_s is not None and side_s == {title_s} and title_s not in cat_s:
                buckets["align_sidecar_to_catalog"].append(_item(
                    "align_sidecar_to_catalog", w, ev,
                    f"sidecar season={sorted(side_s)} 与 catalog season={sorted(cat_s)} 不一致；"
                    f"可用 tools/align_source_seasons.py --ids {wid} 对齐到 catalog（JSON-only，带备份可回滚）",
                    "catalog/目录/strm 用的是作品内相对季号，sidecar 用原标题季号，导致按季过滤源时匹配不到"))
            else:
                buckets["season_conflict_review"].append(_item(
                    "season_conflict_review", w, ev,
                    "sidecar 季号与 catalog、标题季号都不一致，人工核对发行季号后再处理"))
        elif ev["dir_exists"] and ev["season_dirs"] and set(ev["season_dirs"]) <= cat_s \
                and (not ev["strm_seasons"] or set(ev["strm_seasons"]) <= cat_s):
            buckets["standalone_numbering_ok"].append(_item(
                "standalone_numbering_ok", w, ev,
                "目录/strm/缩略图均使用 catalog 季号，仅标题含第N季：内部自洽、不影响播放，建议不改名",
                "独立条目按 season=1 编号（与多季合并作品不同）"))
        else:
            buckets["title_mismatch_review"].append(_item(
                "title_mismatch_review", w, ev,
                "标题季号与 catalog/磁盘季号不一致，人工确认标题或 seasons"))

    # 空壳
    for m in report.get("manual_actions") or []:
        if m.get("kind") == "empty_shell":
            wid = str(m.get("id"))
            w = by_id.get(wid)
            if not w:
                continue
            ev = collect_evidence(root, w)
            reason = str(m.get("reason") or "")
            if reason == "future_quarter_empty_shell":
                buckets["empty_shell_keep_future"].append(_item(
                    "empty_shell_keep_future", m, ev,
                    "未来季度尚未开播的空壳：保留占位，不删除"))
            else:
                buckets["empty_shell_review"].append(_item(
                    "empty_shell_review", m, ev,
                    "0 集空壳：默认保留，人工按季度决定是否补番/下线", reason))

    # 同基础标题、季号重叠组
    seen_pairs: set[tuple[str, str]] = set()
    for m in report.get("manual_actions") or []:
        if m.get("reason") != "both_sides_have_episodes":
            continue
        a_id, b_id = str(m.get("a")), str(m.get("b"))
        key = tuple(sorted((a_id, b_id)))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        a, b = by_id.get(a_id), by_id.get(b_id)
        if not a or not b:
            continue
        ea, eb = _ep_signature(a), _ep_signature(b)
        aired_ov = sorted(ea[1].intersection(eb[1]))
        names_ov = sorted(ea[2].intersection(eb[2]))
        ev = {
            "a_id": a_id, "b_id": b_id,
            "a_title": a.get("title"), "b_title": b.get("title"),
            "a_year": a.get("year"), "b_year": b.get("year"),
            "a_episodes": C.total_episodes(a), "b_episodes": C.total_episodes(b),
            "shared_seasons": m.get("shared_seasons"),
            "aired_overlap": len(aired_ov),
            "name_overlap": len(names_ov),
            "a_evidence": collect_evidence(root, a),
            "b_evidence": collect_evidence(root, b),
        }
        if aired_ov or names_ov:
            buckets["overlap_suspicious_review"].append({
                "bucket": "overlap_suspicious_review",
                "id": f"{a_id},{b_id}",
                "title": f"{a.get('title')} vs {b.get('title')}",
                "evidence": ev,
                "action": "两作品存在相同首播日期/分集名，疑似重复条目或跨季串数据：人工核对分集后决定改季号或合并（不自动删）",
            })
        else:
            buckets["overlap_distinct_seasons_ok"].append({
                "bucket": "overlap_distinct_seasons_ok",
                "id": f"{a_id},{b_id}",
                "title": f"{a.get('title')} vs {b.get('title')}",
                "evidence": ev,
                "action": "同系列不同季，各自按 season=1 独立编号、首播年份不同：不是重复数据，无需合并",
            })

    for m in report.get("stale_state_mappings") or []:
        buckets["stale_state_mappings"].append({
            "bucket": "stale_state_mappings",
            "id": str(m.get("subject_id")),
            "title": f"subject {m.get('subject_id')} -> work {m.get('work_id')}",
            "evidence": m,
            "action": "bangumi-state 指向不存在 work：人工确认后清理该映射（仅 JSON）",
        })

    reduced = {}
    for k, v in sorted(buckets.items()):
        reduced[k] = sorted(v, key=lambda x: (str(x.get("title") or ""), str(x.get("id") or "")))
    return {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "counts": {k: len(v) for k, v in reduced.items()},
        "buckets": reduced,
    }


_BUCKET_TITLES = [
    ("align_sidecar_to_catalog", "A. sidecar 季号冲突（可脚本对齐，JSON-only 可回滚）"),
    ("season_conflict_review", "B. sidecar 季号混乱（人工逐个核对）"),
    ("aired_dates_inconsistent", "C. 分集首播年份与作品 year 不一致（疑似跨季混数据）"),
    ("standalone_numbering_ok", "D. 标题含第N季但目录/strm 用 Season 01（内部自洽，建议不改名）"),
    ("title_mismatch_review", "E. 其他标题季号不一致（人工确认）"),
    ("overlap_suspicious_review", "F. 同基础标题重叠：疑似重复/串数据（人工）"),
    ("overlap_distinct_seasons_ok", "G. 同基础标题重叠：同系列不同季（无需合并）"),
    ("empty_shell_review", "H. 0 集空壳（人工，默认保留）"),
    ("empty_shell_keep_future", "I. 未来季度 0 集空壳（保留）"),
    ("stale_state_mappings", "J. bangumi-state 失效映射（人工清理）"),
]


def render_markdown(plan: dict, max_rows: int = 200) -> str:
    lines = [
        "# Anifin 元数据人工复核分类清单",
        "",
        f"- 生成时间：{plan.get('generated_at')}",
        f"- 根目录：`{plan.get('root')}`",
        "- 性质：只读分析，不修改任何文件",
        "",
        "## 分类计数",
        "",
        "| 分类 | 数量 |",
        "| --- | ---: |",
    ]
    for key, title in _BUCKET_TITLES:
        lines.append(f"| {title} | {plan['counts'].get(key, 0)} |")
    lines.append("")
    for key, title in _BUCKET_TITLES:
        items = plan["buckets"].get(key) or []
        if not items:
            continue
        lines.append(f"## {title}（{len(items)}）")
        lines.append("")
        for it in items[:max_rows]:
            lines.append(f"- **{it.get('title')}** `{it.get('id')}`")
            if it.get("action"):
                lines.append(f"  - 建议：{it.get('action')}")
            ev = it.get("evidence") or {}
            if key in ("overlap_suspicious_review", "overlap_distinct_seasons_ok"):
                lines.append(
                    "  - 证据：a_year={a_year} b_year={b_year} a_eps={a_episodes} b_eps={b_episodes} "
                    "aired_overlap={aired_overlap} name_overlap={name_overlap}".format(**ev))
            elif key == "stale_state_mappings":
                continue
            elif isinstance(ev, dict) and "catalog_seasons" in ev:
                lines.append(
                    "  - 证据：catalog_seasons={catalog_seasons} title_season={title_season} "
                    "sidecar_seasons={sidecar_seasons} season_dirs={season_dirs} strm_seasons={strm_seasons} "
                    "aired_years={aired_years} episodes={catalog_episodes}".format(**ev))
            if it.get("note"):
                lines.append(f"  - 说明：{it.get('note')}")
        if len(items) > max_rows:
            lines.append(f"- ... 其余 {len(items) - max_rows} 条见 JSON")
        lines.append("")
    lines.append("## 备注")
    lines.append("")
    lines.append("- A 类可运行 `python3 -B tools/align_source_seasons.py --ids <id> [--apply]` 对齐 sidecar season 到 catalog（自动备份，支持 --restore 回滚）。")
    lines.append("- 其余分类均需人工确认；任何含分集的作品都不应自动删除或整体合并。")
    lines.append("- 本清单中的「同系列不同季」重叠组（G）不是重复数据，无需处理。")
    return "\n".join(lines) + "\n"


def build_plan(root: Path, report: dict | None = None, catalog: dict | None = None) -> dict:
    root = Path(root).resolve()
    if catalog is None:
        catalog = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()).decode("utf-8"))
    if report is None:
        _, report = C.build_report(root)
    return classify(root, catalog, report)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 builtin_meta 元数据人工复核分类清单（只读）")
    ap.add_argument("--root", default=str(C.DEFAULT_ROOT))
    ap.add_argument("--out-md", default=None)
    ap.add_argument("--out-json", default=None)
    ap.add_argument("--max-rows", type=int, default=200)
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if not (root / "catalog.json.gz").is_file():
        print(f"catalog not found: {root / 'catalog.json.gz'}", file=sys.stderr)
        return 2
    plan = build_plan(root)
    md = render_markdown(plan, max_rows=args.max_rows)
    if args.out_md:
        Path(args.out_md).write_text(md, encoding="utf-8")
        print(f"markdown written: {args.out_md}")
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"json written: {args.out_json}")
    if not args.out_md and not args.out_json:
        print(md)
    for k, v in plan["counts"].items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
