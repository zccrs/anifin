#!/usr/bin/env python3
"""把作品分集下载来源 sidecar 的 season 对齐到 catalog 的作品内季号。

背景：catalog 里每个独立条目用 season=1（目录 Season 01 / S01E..），
但部分 .sources.json / download_sources.batches.json 里写的是原标题季号
（如 第二季 -> season=2）。app/engine.py 按侧斗 season 过滤候选，
季号不一致会导致已有片源匹配不到、退回线上现搜。

本工具：
  - 默认 dry-run，只打印将要修改的文件与出现次数
  - --apply 时先完整备份到元数据根目录之外，再原子写回，并逐文件回读校验
  - --restore <manifest.json> 按备份校验哈希后恢复原文件
  - 任一文件存在混合季号/结构异常时整部作品跳过，不做部分修改
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = HERE / "builtin_meta"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _season_slots(obj: dict) -> list[tuple[str, int]]:
    """列出对象内已知 season 字段的取值：顶层、sources[]、batches[]。"""
    out: list[tuple[str, int]] = []
    if "season" in obj:
        v = _int_or_none(obj.get("season"))
        if v is not None:
            out.append(("$", v))
    for i, s in enumerate(obj.get("sources") or []):
        if isinstance(s, dict) and "season" in s:
            v = _int_or_none(s.get("season"))
            if v is not None:
                out.append((f"$.sources[{i}]", v))
    for i, s in enumerate(obj.get("batches") or []):
        if isinstance(s, dict) and "season" in s:
            v = _int_or_none(s.get("season"))
            if v is not None:
                out.append((f"$.batches[{i}]", v))
    return out


def _rewrite_seasons(obj: dict, target: int) -> int:
    """就地改写上述已知槽位的 season 为 target，返回改写次数。"""
    n = 0
    if "season" in obj:
        v = _int_or_none(obj.get("season"))
        if v is not None and v != target:
            obj["season"] = target
            n += 1
    for key in ("sources", "batches"):
        for s in obj.get(key) or []:
            if not isinstance(s, dict):
                continue
            if "season" in s:
                v = _int_or_none(s.get("season"))
                if v is not None and v != target:
                    s["season"] = target
                    n += 1
    return n


def _work_files(base: Path) -> list[Path]:
    files: list[Path] = []
    for dp, _dn, fn in os.walk(base):
        for name in sorted(fn):
            low = name.lower()
            if low.endswith(".sources.json") or low == "download_sources.batches.json":
                files.append(Path(dp) / name)
    return sorted(files)


def _target_for_work(work: dict) -> tuple[int | None, str]:
    seasons = [s for s in (work.get("seasons") or []) if isinstance(s, dict)]
    if len(seasons) != 1:
        return None, "multi_season_or_empty"
    target = _int_or_none(seasons[0].get("season"))
    if target is None or target < 1:
        return None, "invalid_target_season"
    return target, ""


def plan_work(root: Path, work: dict) -> dict:
    """为单个作品生成对齐计划（不写文件）。"""
    wid = str(work.get("id"))
    target, why = _target_for_work(work)
    if target is None:
        return {"work_id": wid, "title": work.get("title"), "ok": False, "skip_reason": why}
    rel = work.get("path") or ""
    base = root / rel
    if not rel or base.is_symlink() or not base.is_dir():
        return {"work_id": wid, "title": work.get("title"), "ok": False, "skip_reason": "work_dir_missing"}
    entries = []
    errors = []
    for fp in _work_files(base):
        relf = str(fp.relative_to(root))
        try:
            raw = fp.read_text(encoding="utf-8")
            obj = json.loads(raw)
        except (OSError, ValueError) as exc:
            errors.append({"file": relf, "reason": f"parse_error:{exc}"})
            continue
        if not isinstance(obj, dict):
            errors.append({"file": relf, "reason": "not_object"})
            continue
        slots = _season_slots(obj)
        if not slots:
            errors.append({"file": relf, "reason": "no_season_slot"})
            continue
        values = sorted({v for _, v in slots})
        if values == [target]:
            continue  # 已对齐
        if len(values) != 1:
            errors.append({"file": relf, "reason": f"mixed_seasons:{values}"})
            continue
        old = values[0]
        changed = _rewrite_seasons(obj, target)
        entries.append({
            "file": relf,
            "path": str(fp),
            "old_season": old,
            "new_season": target,
            "occurrences": changed,
            "sha256_before": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "new_content": json.dumps(obj, ensure_ascii=False, separators=(",", ":")),
        })
    if errors:
        return {
            "work_id": wid, "title": work.get("title"), "target_season": target,
            "ok": False, "skip_reason": "file_constraints_failed", "errors": errors,
        }
    if not entries:
        return {
            "work_id": wid, "title": work.get("title"), "target_season": target,
            "ok": False, "skip_reason": "no_files_to_align",
        }
    return {
        "work_id": wid, "title": work.get("title"), "target_season": target,
        "ok": True, "files": entries,
    }


def load_catalog(root: Path) -> dict:
    return json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()).decode("utf-8"))


def build_plan(root: Path, ids: list[str]) -> dict:
    root = Path(root).resolve()
    catalog = load_catalog(root)
    by_id = {str(w.get("id")): w for w in (catalog.get("works") or []) if w.get("id") is not None}
    plans = []
    for wid in ids:
        w = by_id.get(str(wid))
        if not w:
            plans.append({"work_id": str(wid), "ok": False, "skip_reason": "work_not_found"})
            continue
        plans.append(plan_work(root, w))
    return {"root": str(root), "plans": plans}


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp-align")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def apply_plan(root: Path, plan: dict, backup_dir: Path | None = None) -> dict:
    root = Path(root).resolve()
    ok_plans = [p for p in plan.get("plans") or [] if p.get("ok")]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if backup_dir is None:
        backup_dir = root.parent / f"align-source-seasons-backup-{stamp}"
        n = 2
        while backup_dir.exists():
            backup_dir = root.parent / f"align-source-seasons-backup-{stamp}-{n}"
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
    if not ok_plans:
        return {"applied": [], "skipped": [p.get("work_id") for p in plan.get("plans") or [] if not p.get("ok")],
                "backup_dir": None}
    backup_dir.mkdir(parents=True, exist_ok=True)
    applied_files = []
    for p in ok_plans:
        for ent in p["files"]:
            src = Path(ent["path"])
            rel = ent["file"]
            dest = backup_dir / "files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                raise FileExistsError(f"备份文件已存在: {dest}")
            shutil.copy2(src, dest)
            actual_before = _sha256(src)
            if actual_before != ent["sha256_before"]:
                raise RuntimeError(f"备份前后哈希不一致（文件已被并发修改）: {rel}")
            backup_sha = _sha256(dest)
            if backup_sha != actual_before:
                raise RuntimeError(f"备份校验失败: {rel}")
            _atomic_write_text(src, ent["new_content"])
            after_sha = _sha256(src)
            # 回读校验：season 槽位都必须等于 target
            obj2 = json.loads(src.read_text(encoding="utf-8"))
            slots = _season_slots(obj2)
            if not slots or {v for _, v in slots} != {int(ent["new_season"])}:
                raise RuntimeError(f"回读校验失败: {rel}")
            applied_files.append({
                "file": rel,
                "old_season": ent["old_season"],
                "new_season": ent["new_season"],
                "occurrences": ent["occurrences"],
                "sha256_before": actual_before,
                "sha256_after": after_sha,
            })
    manifest = {
        "schema": 1,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "backup_dir": str(backup_dir),
        "works": [{"work_id": p["work_id"], "title": p.get("title"),
                   "target_season": p.get("target_season")} for p in ok_plans],
        "files": applied_files,
        "skipped": [{"work_id": p.get("work_id"), "skip_reason": p.get("skip_reason"),
                     "errors": p.get("errors")} for p in plan.get("plans") or [] if not p.get("ok")],
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def restore(manifest_path: Path) -> dict:
    manifest_path = Path(manifest_path).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = Path(manifest["root"]).resolve()
    backup_dir = Path(manifest["backup_dir"]).resolve()
    restored = []
    for ent in manifest.get("files") or []:
        rel = ent["file"]
        bpath = backup_dir / "files" / rel
        if not bpath.is_file():
            raise FileNotFoundError(f"备份文件缺失: {bpath}")
        if _sha256(bpath) != ent["sha256_before"]:
            raise RuntimeError(f"备份文件哈希不匹配，拒绝恢复: {rel}")
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".tmp-restore")
        shutil.copy2(bpath, tmp)
        os.replace(tmp, dst)
        if _sha256(dst) != ent["sha256_before"]:
            raise RuntimeError(f"恢复后哈希校验失败: {rel}")
        restored.append(rel)
    return {"restored": restored, "count": len(restored)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把 sidecar season 对齐到 catalog 作品内季号（默认 dry-run）")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--ids", default="", help="逗号分隔的作品 id")
    ap.add_argument("--apply", action="store_true", help="真正写入（先备份）")
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--restore", default=None, help="按 manifest.json 恢复")
    args = ap.parse_args(argv)
    if args.restore:
        res = restore(Path(args.restore))
        print(f"restored {res['count']} files")
        return 0
    ids = [x.strip() for x in args.ids.split(",") if x.strip()]
    if not ids:
        print("需要 --ids 或 --restore", file=sys.stderr)
        return 2
    root = Path(args.root).resolve()
    plan = build_plan(root, ids)
    for p in plan["plans"]:
        if p.get("ok"):
            print(f"[PLAN] {p['work_id']} {p.get('title')} target_season={p['target_season']} files={len(p['files'])}")
            for f in p["files"]:
                print(f"   {f['file']}: season {f['old_season']} -> {f['new_season']} ({f['occurrences']} 处)")
        else:
            print(f"[SKIP] {p.get('work_id')} {p.get('title') or ''}: {p.get('skip_reason')} {p.get('errors') or ''}")
    if not args.apply:
        print("dry-run only; pass --apply to modify files")
        return 0
    manifest = apply_plan(root, plan, Path(args.backup_dir) if args.backup_dir else None)
    print(f"applied files={len(manifest.get('files') or [])} backup={manifest.get('backup_dir')}")
    for s in manifest.get("skipped") or []:
        print(f"   skipped {s['work_id']}: {s['skip_reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
