#!/usr/bin/env python3
"""扫描并保守清理 builtin_meta 元数据存量问题（默认 dry-run）。

只读取 builtin_meta/catalog.json.gz（以及可选的 automation/bangumi-state.json），
报告：
  - 0 集空壳作品
  - 同基础标题多条目（含季号重叠）
  - 标题季号与自身 seasons 不一致
  - 可能的安全删除/合并建议
  - bangumi-state 中指向已删除 work 的死映射

默认不修改任何文件。传入 --apply 时才执行“安全删除”：
  - 先把 catalog.json.gz 复制到备份目录；
  - 把待删除作品目录移动到备份目录（不直接 rm -rf）；
  - 原子重写 catalog.json.gz。
多季作品、有分集的作品、磁盘上仍有 .strm 的作品永远不会被自动删除。
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import json
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = HERE / "builtin_meta"

_CN_NUM = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_SEASON_CN_RE = re.compile(r"第\s*([0-9一二三四五六七八九十百两]+)\s*[季期]")
_SEASON_EN_RE = re.compile(r"(?:\bseason\s*(\d+)\b|(?<![A-Za-z0-9])S(\d{1,2})(?!\d))", re.I)
# 仅剥离末尾的季号标记；保留 “第2部分/上/下” 等篇章后缀，避免误合并不同篇章。
_BASE_SUFFIX_RE = re.compile(
    r"\s*(?:第\s*[0-9一二三四五六七八九十百两]+\s*[季期]|"
    r"(?:season\s*\d+)|(?:S\d{1,2}))\s*$",
    re.I,
)


def _cn_to_int(s: str) -> int | None:
    s = (s or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if "百" in s:
        # 仅支持 1xx 形式，足够覆盖标题季号
        left, _, right = s.partition("百")
        hundreds = _CN_NUM.get(left, 1) if left else 1
        rest = _cn_to_int(right.lstrip("零")) if right else 0
        return hundreds * 100 + (rest or 0)
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_NUM.get(left, 1) if left else 1
        ones = _CN_NUM.get(right, 0) if right else 0
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(s) == 1:
        return _CN_NUM.get(s)
    # 处理 “二二” 之类非常规写法
    total = 0
    for ch in s:
        v = _CN_NUM.get(ch)
        if v is None:
            return None
        total = total * 10 + v
    return total


def season_from_title(title: str) -> int | None:
    """从标题中提取季号；无季号返回 None。"""
    title = title or ""
    m = _SEASON_CN_RE.search(title)
    if m:
        return _cn_to_int(m.group(1))
    m = _SEASON_EN_RE.search(title)
    if m:
        return int(m.group(1) or m.group(2))
    return None


def base_title(title: str) -> str:
    """去掉末尾 第N季/Season N/Sx 得到基础标题。"""
    t = (title or "").strip()
    prev = None
    while t and t != prev:
        prev = t
        t = _BASE_SUFFIX_RE.sub("", t).strip()
    return t or (title or "").strip()


def season_objects(work: dict) -> list[dict]:
    return [s for s in (work.get("seasons") or []) if isinstance(s, dict)]


def season_numbers(work: dict) -> list[int]:
    out = []
    for s in season_objects(work):
        try:
            out.append(int(s.get("season") or 1))
        except (TypeError, ValueError):
            continue
    return sorted(set(out))


def season_episode_count(work: dict) -> int:
    total = 0
    for s in season_objects(work):
        eps = s.get("episodes")
        if isinstance(eps, list):
            total += len(eps)
    return total


def total_episodes(work: dict) -> int:
    try:
        declared = int(work.get("episodes") or 0)
    except (TypeError, ValueError):
        declared = 0
    return max(declared, season_episode_count(work))


def _quarter_ord(path: str) -> tuple[int, int] | None:
    """从路径中的 YYYY年-XX季番 提取 (year, quarter_index 1..4)。"""
    m = re.search(r"(\d{4})年-(冬季番|春季番|夏季番|秋季番)", path or "")
    if not m:
        return None
    idx = {"冬季番": 1, "春季番": 2, "夏季番": 3, "秋季番": 4}[m.group(2)]
    return int(m.group(1)), idx


def _is_future_quarter(path: str, now: datetime.date | None = None) -> bool:
    q = _quarter_ord(path)
    if q is None:
        return False
    now = now or datetime.date.today()
    cur_idx = (now.month - 1) // 3 + 1
    return q > (now.year, cur_idx)


def _disk_has_strm(root: Path, rel_path: str) -> bool:
    """检查作品目录下是否还有 .strm 文件（catalog 与磁盘不一致时的保护）。"""
    if not rel_path:
        return False
    p = root / rel_path
    try:
        if p.is_symlink() or not p.is_dir():
            return False
    except OSError:
        return False
    try:
        for _dirpath, _dirnames, filenames in os.walk(p):
            for name in filenames:
                if name.lower().endswith(".strm"):
                    return True
    except OSError:
        return True  # 读不了就按“不确定性”处理，避免误删
    return False


def _entry(work: dict) -> dict:
    return {
        "id": work.get("id"),
        "title": work.get("title"),
        "year": work.get("year"),
        "path": work.get("path"),
        "episodes": total_episodes(work),
        "seasons": season_numbers(work),
        "season_objects": len(season_objects(work)),
    }


def analyze(works: list[dict], root: Path | None = None) -> dict:
    """只读分析 catalog works，返回结构化报告。"""
    root = Path(root) if root is not None else None
    by_id = {str(w.get("id")): w for w in works if w.get("id") is not None}

    empty_shells: list[dict] = []
    title_mismatches: list[dict] = []
    anomalies: list[dict] = []
    for w in works:
        title = w.get("title") or ""
        marker = season_from_title(title)
        sns = season_numbers(w)
        eps = total_episodes(w)
        if eps == 0:
            has_strm = _disk_has_strm(root, w.get("path") or "") if root is not None else False
            item = _entry(w)
            item.update({
                "title_season": marker,
                "title_season_mismatch": bool(marker is not None and marker not in sns),
                "multi_season": len(season_objects(w)) > 1,
                "disk_has_strm": has_strm,
            })
            empty_shells.append(item)
        elif not season_objects(w):
            anomalies.append({
                **_entry(w),
                "kind": "episode_count_without_seasons",
                "detail": f"catalog episodes={w.get('episodes')} 但 seasons 为空",
            })
        if marker is not None and marker not in sns:
            title_mismatches.append({
                **_entry(w),
                "title_season": marker,
                "kind": "empty_shell" if eps == 0 else "has_episodes",
            })

    # 同基础标题分组
    groups: dict[str, list[dict]] = defaultdict(list)
    for w in works:
        groups[base_title(w.get("title") or "")].append(w)

    duplicate_groups: list[dict] = []
    overlap_groups = 0
    overlap_pairs = 0
    duplicate_entries = 0
    for base, members in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        if len(members) <= 1:
            continue
        duplicate_entries += len(members)
        items = []
        for w in members:
            it = _entry(w)
            it["title_season"] = season_from_title(w.get("title") or "")
            items.append(it)
        pairs = []
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                shared = sorted(set(season_numbers(a)) & set(season_numbers(b)))
                if not shared:
                    continue
                eps_a, eps_b = total_episodes(a), total_episodes(b)
                if eps_a == 0 and eps_b == 0:
                    rec = "manual_both_empty"
                elif eps_a == 0 or eps_b == 0:
                    rec = "safe_delete_empty_sibling"
                else:
                    rec = "manual_merge_or_fix_seasons"
                pairs.append({
                    "a": a.get("id"), "b": b.get("id"),
                    "a_title": a.get("title"), "b_title": b.get("title"),
                    "shared_seasons": shared,
                    "recommendation": rec,
                })
        if pairs:
            overlap_groups += 1
            overlap_pairs += len(pairs)
        duplicate_groups.append({
            "base_title": base,
            "count": len(members),
            "entries": items,
            "season_overlap_pairs": pairs,
            "recommendation": (
                "manual_merge_or_fix_seasons" if pairs else "distinct_seasons_ok"
            ),
        })

    # 安全动作：严格条件，只自动删除 0 集“标题季号与自身 season 冲突”的单季空壳；
    # 以及季号重叠且兄弟条目有分集、自身 0 集且磁盘无 .strm 的空壳。
    safe_delete: list[dict] = []
    safe_merge: list[dict] = []
    manual_actions: list[dict] = []
    candidates: dict[str, dict] = {}

    def _can_auto_delete(w: dict) -> tuple[bool, str]:
        if total_episodes(w) != 0:
            return False, "has_episodes"
        if len(season_objects(w)) > 1:
            return False, "multi_season"
        if _is_future_quarter(w.get("path") or ""):
            return False, "future_quarter"
        if root is not None and _disk_has_strm(root, w.get("path") or ""):
            return False, "disk_has_strm"
        return True, "empty_shell"

    for w in works:
        marker = season_from_title(w.get("title") or "")
        sns = season_numbers(w)
        if total_episodes(w) == 0 and marker is not None and marker not in sns:
            ok, why = _can_auto_delete(w)
            if ok:
                candidates[str(w.get("id"))] = {
                    **_entry(w),
                    "reason": "empty_shell_title_season_mismatch",
                    "detail": f"标题季号={marker} 与自身 seasons={sns} 不一致，且 0 集",
                }
            else:
                manual_actions.append({
                    **_entry(w),
                    "reason": f"empty_shell_title_season_mismatch_blocked:{why}",
                    "suggestion": "人工确认后处理（多季/有分集/磁盘有 strm 不允许自动删除）",
                })

    # 空壳兄弟删除建议（季号重叠 + 一方 0 集）
    for g in duplicate_groups:
        for pair in g["season_overlap_pairs"]:
            if pair["recommendation"] != "safe_delete_empty_sibling":
                continue
            a = by_id.get(str(pair["a"]))
            b = by_id.get(str(pair["b"]))
            if not a or not b:
                continue
            empty_w, keep_w = (a, b) if total_episodes(a) == 0 else (b, a)
            ok, why = _can_auto_delete(empty_w)
            if ok and str(empty_w.get("id")) not in candidates:
                candidates[str(empty_w.get("id"))] = {
                    **_entry(empty_w),
                    "reason": "empty_shell_duplicate_of_populated_sibling",
                    "detail": f"与 {keep_w.get('id')} ({keep_w.get('title')}) 季号重叠，自身 0 集",
                }
            elif not ok:
                manual_actions.append({
                    **_entry(empty_w),
                    "reason": f"duplicate_empty_sibling_blocked:{why}",
                    "suggestion": "人工确认后处理（多季/有分集/磁盘有 strm 不允许自动删除）",
                })

    for wid, item in sorted(candidates.items(), key=lambda kv: (kv[1].get("title") or "", kv[0])):
        safe_delete.append(item)

    # 其余所有问题一律人工
    for g in duplicate_groups:
        if not g["season_overlap_pairs"]:
            continue
        for pair in g["season_overlap_pairs"]:
            if pair["recommendation"] == "manual_merge_or_fix_seasons":
                manual_actions.append({
                    "kind": "duplicate_season_overlap",
                    "base_title": g["base_title"],
                    "a": pair["a"], "a_title": pair["a_title"],
                    "b": pair["b"], "b_title": pair["b_title"],
                    "shared_seasons": pair["shared_seasons"],
                    "reason": "both_sides_have_episodes",
                    "suggestion": "人工核对季号/分集后合并或改季号；禁止自动删除有分集作品",
                })
            elif pair["recommendation"] == "manual_both_empty":
                manual_actions.append({
                    "kind": "duplicate_season_overlap",
                    "base_title": g["base_title"],
                    "a": pair["a"], "b": pair["b"],
                    "shared_seasons": pair["shared_seasons"],
                    "reason": "both_sides_empty",
                    "suggestion": "人工确认保留哪一条",
                })

    title_mismatch_manual = []
    for w in works:
        marker = season_from_title(w.get("title") or "")
        sns = season_numbers(w)
        if marker is not None and marker not in sns:
            # 已进入安全删除候选的无需重复列人工
            if str(w.get("id")) in candidates:
                continue
            title_mismatch_manual.append({
                **_entry(w),
                "title_season": marker,
                "suggestion": (
                    "标题季号与自身 seasons 不一致：人工确认后修正标题或 seasons；"
                    "有分集作品不自动修改"
                ),
            })
    for item in title_mismatch_manual:
        manual_actions.append({**item, "kind": "title_season_mismatch"})

    # 非自动删除的 0 集空壳
    for item in empty_shells:
        if str(item["id"]) in candidates:
            continue
        if item.get("multi_season"):
            reason = "multi_season_empty_shell"
            suggestion = "多季空壳：保留季结构，人工确认是否需要补集或隐藏"
        elif _is_future_quarter(item.get("path") or ""):
            reason = "future_quarter_empty_shell"
            suggestion = "未来季度未开播空壳：默认保留，人工确认是否下线，不自动删除"
        elif item.get("disk_has_strm"):
            reason = "catalog_zero_but_disk_has_strm"
            suggestion = "catalog 记为 0 集但磁盘存在 .strm：先修复 catalog，禁止自动删除"
        elif item.get("title_season_mismatch"):
            reason = "title_mismatch_blocked"
            suggestion = "人工确认"
        else:
            reason = "empty_shell_no_title_mismatch"
            suggestion = "未开播/待补番空壳：默认保留，人工按季度决定是否下线"
        manual_actions.append({
            **item,
            "kind": "empty_shell",
            "reason": reason,
            "suggestion": suggestion,
        })

    report = {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root) if root is not None else None,
        "summary": {
            "works": len(works),
            "empty_shells": len(empty_shells),
            "empty_shells_title_mismatch": sum(1 for x in empty_shells if x.get("title_season_mismatch")),
            "empty_shells_multi_season": sum(1 for x in empty_shells if x.get("multi_season")),
            "empty_shells_disk_has_strm": sum(1 for x in empty_shells if x.get("disk_has_strm")),
            "duplicate_base_title_groups": len(duplicate_groups),
            "duplicate_base_title_entries": duplicate_entries,
            "duplicate_season_overlap_groups": overlap_groups,
            "duplicate_season_overlap_pairs": overlap_pairs,
            "title_season_mismatches": len(title_mismatches),
            "title_season_mismatches_with_episodes": sum(
                1 for x in title_mismatches if x.get("kind") == "has_episodes"
            ),
            "anomalies": len(anomalies),
            "safe_auto_delete": len(safe_delete),
            "safe_auto_merge": len(safe_merge),
            "manual_review": len(manual_actions),
            "stale_state_mappings": 0,  # 由 collect_stale_state 填充
        },
        "safe_actions": {
            "delete": safe_delete,
            "merge": safe_merge,
        },
        "manual_actions": manual_actions,
        "empty_shells": empty_shells,
        "duplicate_groups": duplicate_groups,
        "title_season_mismatches": title_mismatches,
        "anomalies": anomalies,
        "stale_state_mappings": [],
    }
    return report


def collect_stale_state(root: Path, works: list[dict]) -> list[dict]:
    """只读收集 bangumi-state 中指向不存在 work 的映射。"""
    state_path = Path(root) / "automation" / "bangumi-state.json"
    if not state_path.is_file():
        return []
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    ids = {str(w.get("id")) for w in works if w.get("id") is not None}
    subjects = state.get("subjects") if isinstance(state, dict) else None
    if not isinstance(subjects, dict):
        return []
    out = []
    for sid, val in sorted(subjects.items()):
        if not isinstance(val, dict):
            continue
        wid = val.get("work_id")
        if wid and str(wid) not in ids:
            out.append({"subject_id": sid, "work_id": wid})
    return out


def build_report(root: Path) -> tuple[dict, dict]:
    root = Path(root)
    cat_path = root / "catalog.json.gz"
    catalog = json.loads(gzip.decompress(cat_path.read_bytes()).decode("utf-8"))
    works = catalog.get("works") or []
    report = analyze(works, root=root)
    stale = collect_stale_state(root, works)
    report["stale_state_mappings"] = stale
    report["summary"]["stale_state_mappings"] = len(stale)
    return catalog, report


def _safe_rel_path(root: Path, rel: str) -> Path | None:
    if not rel:
        return None
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return None
    full = (root / p).resolve()
    try:
        full.relative_to(root.resolve())
    except ValueError:
        return None
    return full


def apply_cleanup(root: Path, report: dict, backup_dir: Path | None = None) -> dict:
    """执行报告中 safe_actions.delete；先备份 catalog 与目录，再原子写 catalog。"""
    root = Path(root).resolve()
    cat_path = root / "catalog.json.gz"
    delete_items = list((report.get("safe_actions") or {}).get("delete") or [])
    if backup_dir is None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup_dir = root.parent / f"cleanup-backup-{stamp}"
        n = 2
        while backup_dir.exists():
            backup_dir = root.parent / f"cleanup-backup-{stamp}-{n}"
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
    backup_dir.mkdir(parents=True, exist_ok=True)

    catalog = json.loads(gzip.decompress(cat_path.read_bytes()).decode("utf-8"))
    works = catalog.get("works") or []
    by_id = {str(w.get("id")): w for w in works}

    # 双重校验：即使报告被篡改，也再次拦截多季/有分集/磁盘有 strm 的条目
    verified: list[dict] = []
    skipped: list[dict] = []
    for item in delete_items:
        wid = str(item.get("id"))
        w = by_id.get(wid)
        if not w:
            skipped.append({**item, "skip_reason": "not_in_catalog"})
            continue
        if total_episodes(w) != 0:
            skipped.append({**item, "skip_reason": "has_episodes"})
            continue
        if len(season_objects(w)) > 1:
            skipped.append({**item, "skip_reason": "multi_season"})
            continue
        if _is_future_quarter(w.get("path") or ""):
            skipped.append({**item, "skip_reason": "future_quarter"})
            continue
        if _disk_has_strm(root, w.get("path") or ""):
            skipped.append({**item, "skip_reason": "disk_has_strm"})
            continue
        verified.append(w)

    # 1) 备份 catalog（先写临时文件再 replace，保证备份完整）
    backup_cat = backup_dir / "catalog.json.gz"
    shutil.copy2(cat_path, backup_cat)

    # 2) 备份并移走作品目录（只移动 root 内的非软链接目录）
    moved: list[str] = []
    missing_dirs: list[str] = []
    applied_works: list[dict] = []
    for w in verified:
        rel = w.get("path") or ""
        full = _safe_rel_path(root, rel)
        if full is None:
            skipped.append({**_entry(w), "skip_reason": "unsafe_path"})
            continue
        if full.is_symlink():
            skipped.append({**_entry(w), "skip_reason": "symlink_dir"})
            continue
        if full.is_dir():
            dest = backup_dir / "works" / Path(rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise FileExistsError(f"备份目标已存在: {dest}")
            shutil.move(str(full), str(dest))
            moved.append(rel)
        else:
            missing_dirs.append(rel)
        applied_works.append(w)

    # 3) 原子重写 catalog
    removed_ids = {str(w.get("id")) for w in applied_works}
    new_works = [w for w in works if str(w.get("id")) not in removed_ids]
    catalog["works"] = new_works
    catalog["count"] = len(new_works)
    tmp = cat_path.with_name(cat_path.name + ".tmp")
    payload = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tmp.write_bytes(gzip.compress(payload, mtime=0))
    os.replace(tmp, cat_path)

    manifest = {
        "schema": 1,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "backup_dir": str(backup_dir),
        "removed_count": len(applied_works),
        "removed_ids": sorted(removed_ids),
        "moved_dirs": moved,
        "missing_dirs": missing_dirs,
        "skipped": skipped,
        "catalog_count_before": len(works),
        "catalog_count_after": len(new_works),
    }
    (backup_dir / "apply-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def format_summary(report: dict) -> str:
    s = report["summary"]
    lines = [
        "== cleanup_metadata_issues (dry-run report) ==",
        f"works={s['works']}",
        f"empty_shells={s['empty_shells']} "
        f"(title_mismatch={s['empty_shells_title_mismatch']}, "
        f"multi_season={s['empty_shells_multi_season']}, "
        f"disk_has_strm={s['empty_shells_disk_has_strm']})",
        f"duplicate_base_title_groups={s['duplicate_base_title_groups']} "
        f"entries={s['duplicate_base_title_entries']} "
        f"overlap_groups={s['duplicate_season_overlap_groups']} "
        f"overlap_pairs={s['duplicate_season_overlap_pairs']}",
        f"title_season_mismatches={s['title_season_mismatches']} "
        f"(with_episodes={s['title_season_mismatches_with_episodes']})",
        f"anomalies={s['anomalies']}",
        f"safe_auto_delete={s['safe_auto_delete']} safe_auto_merge={s['safe_auto_merge']} "
        f"manual_review={s['manual_review']} stale_state_mappings={s['stale_state_mappings']}",
        "",
        "safe_auto_delete (仅 0 集、单季、标题季号冲突或空壳重复):",
    ]
    for it in report["safe_actions"]["delete"]:
        lines.append(
            f"  - {it.get('id')} | {it.get('title')} | seasons={it.get('seasons')} "
            f"| {it.get('reason')} | {it.get('path')}"
        )
    lines.append("")
    lines.append("manual_review 分类计数:")
    counts: dict[str, int] = defaultdict(int)
    for it in report["manual_actions"]:
        counts[str(it.get("kind") or it.get("reason") or "other")] += 1
    for k, v in sorted(counts.items()):
        lines.append(f"  - {k}: {v}")
    lines.append("")
    lines.append("保守建议:")
    lines.append("  1) 自动：只删除 safe_auto_delete 列出的空壳（apply 前备份 catalog + 目录）。")
    lines.append("  2) 人工：同基础标题且双方有分集的季号重叠组，逐组核对分集后合并/改季号。")
    lines.append("  3) 人工：有分集的标题季号不一致条目，按 seasons/目录修正标题，不自动修改。")
    lines.append("  4) 观察：无标题冲突的未开播 0 集空壳默认保留，避免误删正常待播番。")
    lines.append("  5) 人工：清理 bangumi-state 中 stale_state_mappings 的死映射。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="扫描/保守清理 builtin_meta 元数据存量问题")
    ap.add_argument("--root", default=str(DEFAULT_ROOT), help="builtin_meta 根目录")
    ap.add_argument("--apply", action="store_true", help="执行安全删除（默认 dry-run）")
    ap.add_argument("--backup-dir", default=None, help="apply 时的备份目录")
    ap.add_argument("--report", default=None, help="把 JSON 报告写到指定路径（如 /tmp/report.json）")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    if not (root / "catalog.json.gz").is_file():
        print(f"catalog not found: {root / 'catalog.json.gz'}", file=sys.stderr)
        return 2
    catalog, report = build_report(root)
    report["mode"] = "apply" if args.apply else "dry-run"
    print(format_summary(report))
    if args.report:
        Path(args.report).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"report written: {args.report}")

    if args.apply:
        manifest = apply_cleanup(root, report, Path(args.backup_dir) if args.backup_dir else None)
        report["apply_result"] = manifest
        print(
            f"applied: removed={manifest['removed_count']} moved_dirs={len(manifest['moved_dirs'])} "
            f"catalog_count={manifest['catalog_count_before']}->{manifest['catalog_count_after']} "
            f"backup={manifest['backup_dir']}"
        )
        if args.report:
            Path(args.report).write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    else:
        print("dry-run only; pass --apply to modify files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
