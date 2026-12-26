#!/usr/bin/env python3
"""迁移拆分后的旧 work_id 引用（follow / tasks / history / source_prefs）。

背景：多季作品按播出季度拆成多个单季 work 后，旧 work_id 可能仍留在
``/data/config.json`` 里，且旧 id 对应的 work 只保留了其中一季；另一季的
follow/tasks/history 记录会指向错误的作品或找不到作品。本工具按当前
catalog 的 ``series_id`` / ``season_number`` 把旧 work_id 解析到拆分后的
单季 work，同时保留/补齐 series 分组字段。

特性：
  - 默认 dry-run，只打印将要修改的条目；
  - ``--apply`` 前先把 config 完整备份到独立目录（含 manifest.json / sha256），
    原子写回并回读校验；
  - 可重跑（幂等）：已迁移的引用再次运行不会产生变化，也不会重复备份；
  - ``--restore <manifest.json>`` 按备份校验哈希后恢复 config。

用法：
  python3 tools/migrate_split_work_refs.py --config /data/config.json
  python3 tools/migrate_split_work_refs.py --config /data/config.json --apply
  python3 tools/migrate_split_work_refs.py --restore <backup>/manifest.json
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_META_ROOT = ROOT / "builtin_meta"
DEFAULT_CONFIG = Path("/data/config.json")

sys.path.insert(0, str(ROOT / "app"))
import download_history as DH  # noqa: E402


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_catalog_works(meta_root: Path) -> list[dict]:
    catalog = Path(meta_root) / "catalog.json.gz"
    if not catalog.is_file():
        raise FileNotFoundError(f"找不到 catalog: {catalog}")
    data = json.loads(gzip.decompress(catalog.read_bytes()).decode("utf-8"))
    works = data.get("works") if isinstance(data, dict) else None
    return [w for w in (works or []) if isinstance(w, dict)]


def _season_list(value, work=None) -> list[int]:
    out: list[int] = []
    for item in value or []:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number not in out:
            out.append(number)
    if out:
        return out
    if isinstance(work, dict):
        struct = DH.work_struct_seasons(work)
        if struct:
            return struct
    return [1]


def _entry_seasons(entry: dict, work=None) -> list[int]:
    seasons: list[int] = []
    for item in entry.get("seasons") or []:
        try:
            number = int(item)
        except (TypeError, ValueError):
            continue
        if number not in seasons:
            seasons.append(number)
    if not seasons:
        for key in ("season_baselines", "source_groups"):
            mapping = entry.get(key)
            if not isinstance(mapping, dict):
                continue
            for raw in mapping.keys():
                try:
                    number = int(raw)
                except (TypeError, ValueError):
                    continue
                if number not in seasons:
                    seasons.append(number)
    if seasons:
        return sorted(seasons)
    return _season_list(None, work)


def _resolve_for(index, wid, season, name="", extra=None):
    probe = dict(extra or {})
    probe.update({"work": str(wid or ""), "work_name": str(name or "")})
    if season is not None:
        probe["season"] = season
    return DH.resolve_work(probe, index)


def _merge_follow(existing: dict, incoming: dict) -> dict:
    """Merge two follow records for the same work id (idempotent split result)."""
    merged = copy.deepcopy(existing)
    for key, value in incoming.items():
        if key not in merged or merged.get(key) in (None, "", [], {}):
            merged[key] = copy.deepcopy(value)
    merged["channels"] = list(dict.fromkeys(
        list(existing.get("channels") or []) + list(incoming.get("channels") or [])))
    seasons = sorted({int(x) for x in (existing.get("seasons") or []) + (incoming.get("seasons") or [])
                      if str(x).strip()})
    if seasons:
        merged["seasons"] = seasons
    for key in ("season_baselines", "source_groups"):
        old = existing.get(key) if isinstance(existing.get(key), dict) else {}
        new = incoming.get(key) if isinstance(incoming.get(key), dict) else {}
        if old or new:
            merged[key] = {**old, **new}
    for key in ("last_check",):
        try:
            merged[key] = max(int(existing.get(key) or 0), int(incoming.get(key) or 0))
        except (TypeError, ValueError):
            pass
    return merged


def _migrate_follow_entry(entry: dict, index, report: dict) -> list[dict]:
    wid = str(entry.get("id") or entry.get("work") or "").strip()
    name = str(entry.get("name") or "").strip()
    base_work = _resolve_for(index, wid, None, name)
    seasons = _entry_seasons(entry, base_work)

    groups: dict[str, dict] = {}
    order: list[str] = []
    for season in seasons:
        target = _resolve_for(index, wid, season, name)
        key = str(target.get("id")) if target else wid
        if key not in groups:
            groups[key] = {"target": target, "seasons": []}
            order.append(key)
        groups[key]["seasons"].append(season)

    orig_baselines = entry.get("season_baselines") if isinstance(entry.get("season_baselines"), dict) else None
    orig_groups = entry.get("source_groups") if isinstance(entry.get("source_groups"), dict) else None
    has_baseline_ep = "baseline_ep" in entry
    try:
        orig_baseline_ep = int(entry.get("baseline_ep") or 0)
    except (TypeError, ValueError):
        orig_baseline_ep = 0
    min_season = min(seasons) if seasons else 1

    out: list[dict] = []
    for key in order:
        group = groups[key]
        target = group["target"]
        gs = sorted(group["seasons"])
        new = copy.deepcopy(entry)
        if target is not None:
            target_id = str(target.get("id") or wid)
            new["id"] = target_id
            new.pop("work", None)
            new.update(DH.identity_fields(target, gs[0] if len(gs) == 1 else None))
            # follow 记录用 id 字段，identity_fields 返回的 work 不是 follow 的键
            new.pop("work", None)
            if target_id != wid or len(order) > 1:
                new["name"] = str(target.get("title") or new.get("name") or "")
        else:
            new["id"] = wid
        new["seasons"] = gs
        if orig_baselines is not None:
            new["season_baselines"] = {str(s): orig_baselines[str(s)] for s in gs
                                       if str(s) in orig_baselines}
        if orig_groups is not None:
            filtered = {str(s): orig_groups[str(s)] for s in gs if str(s) in orig_groups}
            new["source_groups"] = filtered
            if len(gs) == 1 and str(gs[0]) in filtered:
                new["source_group"] = filtered[str(gs[0])]
            elif len(order) > 1 and filtered:
                new["source_group"] = next(iter(filtered.values()))
        if has_baseline_ep:
            if len(order) == 1:
                new["baseline_ep"] = orig_baseline_ep
            elif len(gs) == 1 and str(gs[0]) in (orig_baselines or {}):
                try:
                    new["baseline_ep"] = int((orig_baselines or {})[str(gs[0])] or 0)
                except (TypeError, ValueError):
                    new["baseline_ep"] = 0
            else:
                new["baseline_ep"] = orig_baseline_ep if gs and gs[0] == min_season else 0
        out.append(new)

    if len(out) > 1 or any(item != entry for item in out):
        report["follow"]["items"].append({
            "id": wid, "name": name,
            "targets": [{"id": item.get("id"), "seasons": item.get("seasons")} for item in out],
        })
    return out


def _migrate_task(task: dict, index, report: dict) -> dict:
    if not isinstance(task, dict):
        return task
    wid = str(task.get("work") or "").strip()
    layout = task.get("layout") if isinstance(task.get("layout"), dict) else {}
    name = str(task.get("work_name") or layout.get("title") or "").strip()
    probe = dict(task)
    probe["work_name"] = name
    target = DH.resolve_work(probe, index)
    if target is None:
        return task
    new = copy.deepcopy(task)
    season = task.get("season")
    new.update(DH.identity_fields(target, season))
    target_path = str(target.get("path") or "").strip()
    if target_path and ("rel" in new or "path" in new):
        if "rel" in new:
            new["rel"] = target_path
        if "path" in new:
            new["path"] = target_path
    if isinstance(task.get("layout"), dict):
        new_layout = dict(task["layout"])
        for key in ("title", "year", "tmdb", "library"):
            value = target.get(key)
            if value not in (None, "") and key in new_layout:
                new_layout[key] = value
        if "title" not in new_layout and target.get("title"):
            new_layout["title"] = target.get("title")
        new["layout"] = new_layout
    if new != task:
        report["tasks"]["items"].append({
            "old_work": wid, "new_work": new.get("work"),
            "season": season, "ep": task.get("ep"),
            "rel": new.get("rel") or new.get("path") or "",
        })
    return new


def _migrate_history_record(record: dict, index, report: dict) -> dict:
    if not isinstance(record, dict):
        return record
    target = DH.resolve_work(record, index)
    if target is None:
        return record
    new = copy.deepcopy(record)
    season = record.get("season")
    if season is None:
        season = DH.effective_season(record, target)
    new.update(DH.identity_fields(target, season))
    if new != record:
        report["history"]["items"].append({
            "old_work": record.get("work"), "new_work": new.get("work"),
            "season": new.get("season"), "ep": new.get("ep"),
            "status": new.get("status"),
        })
    return new


def _migrate_source_prefs(prefs, index, report: dict) -> dict:
    if not isinstance(prefs, dict):
        return prefs
    out: dict = {}
    for old_id, seasons in prefs.items():
        if not isinstance(seasons, dict):
            out[str(old_id)] = copy.deepcopy(seasons)
            continue
        for season_key, pref in seasons.items():
            season_num = DH._int_or_none(season_key)
            target = _resolve_for(index, old_id, season_num, "")
            dest_id = str(target.get("id")) if target else str(old_id)
            dest_season = str(season_num) if season_num is not None else str(season_key)
            bucket = out.setdefault(dest_id, {})
            if dest_season in bucket:
                # 已存在目标记录时保留已有配置，避免覆盖用户后改的值
                continue
            bucket[dest_season] = copy.deepcopy(pref)
            if dest_id != str(old_id) or dest_season != str(season_key):
                report["source_prefs"]["items"].append({
                    "old_work": str(old_id), "new_work": dest_id,
                    "old_season": str(season_key), "new_season": dest_season,
                })
    if out == prefs:
        return prefs
    return out


def migrate_config(cfg: dict, works: list[dict]) -> tuple[dict, dict]:
    """Return (new_cfg, report); input cfg is not mutated."""
    index = DH.WorkIndex(works)
    new_cfg = copy.deepcopy(cfg) if isinstance(cfg, dict) else {}
    report = {
        "follow": {"items": []},
        "tasks": {"items": []},
        "history": {"items": []},
        "source_prefs": {"items": []},
    }

    # ---- follow ----
    follow_out: list[dict] = []
    follow_by_id: dict[str, int] = {}
    for entry in cfg.get("follow") or []:
        if not isinstance(entry, dict):
            follow_out.append(copy.deepcopy(entry))
            continue
        migrated = _migrate_follow_entry(entry, index, report)
        for item in migrated:
            wid = str(item.get("id") or "")
            if wid and wid in follow_by_id:
                idx = follow_by_id[wid]
                follow_out[idx] = _merge_follow(follow_out[idx], item)
            else:
                if wid:
                    follow_by_id[wid] = len(follow_out)
                follow_out.append(item)
    if "follow" in cfg or follow_out:
        new_cfg["follow"] = follow_out

    # ---- tasks ----
    if isinstance(cfg.get("tasks"), list):
        new_cfg["tasks"] = [_migrate_task(t, index, report) for t in cfg["tasks"]]

    # ---- history ----
    if isinstance(cfg.get("history"), list):
        new_cfg["history"] = [_migrate_history_record(h, index, report)
                              for h in cfg["history"]]

    # ---- source_prefs ----
    if isinstance(cfg.get("source_prefs"), dict):
        new_cfg["source_prefs"] = _migrate_source_prefs(cfg["source_prefs"], index, report)

    for section in report.values():
        section["changed"] = len(section["items"])
    report["changed"] = bool(new_cfg != cfg)
    return new_cfg, report


def _unique_backup_dir(parent: Path, backup_dir: Path | None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir).resolve()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = parent / f"work-refs-migrate-backup-{stamp}"
    n = 2
    while candidate.exists():
        candidate = parent / f"work-refs-migrate-backup-{stamp}-{n}"
        n += 1
    return candidate.resolve()


def apply_migration(config_path: Path, new_cfg: dict, report: dict,
                    backup_dir: Path | None = None) -> dict:
    config_path = Path(config_path).resolve()
    if not config_path.is_file():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")
    if not report.get("changed"):
        return {"changed": False, "backup_dir": None, "manifest": None}

    sha_before = _sha256(config_path)
    backup_root = _unique_backup_dir(config_path.parent, backup_dir)
    backup_root.mkdir(parents=True, exist_ok=False)
    backup_cfg = backup_root / "config.json"
    shutil.copy2(config_path, backup_cfg)
    if _sha256(backup_cfg) != sha_before:
        raise RuntimeError("备份校验失败：备份文件哈希与源配置不一致")
    if _sha256(config_path) != sha_before:
        raise RuntimeError("备份期间配置已被并发修改，请重试")

    manifest = {
        "schema": 1,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "config": str(config_path),
        "backup_dir": str(backup_root),
        "backup_config": str(backup_cfg),
        "sha256_before": sha_before,
        "report": report,
    }
    manifest_path = backup_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")

    tmp = config_path.with_name(config_path.name + ".tmp-migrate")
    tmp.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, config_path)
    try:
        reloaded = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"写入后回读失败: {exc}") from exc
    if reloaded != new_cfg:
        raise RuntimeError("写入后回读内容与预期不一致")
    manifest["sha256_after"] = _sha256(config_path)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    return {"changed": True, "backup_dir": str(backup_root), "manifest": str(manifest_path)}


def restore_backup(manifest_path: Path) -> dict:
    manifest_path = Path(manifest_path).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    config_path = Path(manifest["config"]).resolve()
    backup_dir = Path(manifest["backup_dir"]).resolve()
    backup_cfg = Path(manifest.get("backup_config") or (backup_dir / "config.json"))
    if not backup_cfg.is_file():
        raise FileNotFoundError(f"备份文件缺失: {backup_cfg}")
    if _sha256(backup_cfg) != manifest.get("sha256_before"):
        raise RuntimeError("备份文件哈希不匹配，拒绝恢复")
    tmp = config_path.with_name(config_path.name + ".tmp-restore")
    shutil.copy2(backup_cfg, tmp)
    os.replace(tmp, config_path)
    if _sha256(config_path) != manifest.get("sha256_before"):
        raise RuntimeError("恢复后哈希校验失败")
    return {"restored": True, "config": str(config_path), "backup": str(backup_cfg)}


def _print_report(report: dict, applied: bool, backup: str = "") -> None:
    print(f"{'已应用' if applied else 'dry-run（未写入）'}："
          f"follow {report['follow']['changed']} 条 / "
          f"tasks {report['tasks']['changed']} 条 / "
          f"history {report['history']['changed']} 条 / "
          f"source_prefs {report['source_prefs']['changed']} 条")
    for item in report["follow"]["items"][:20]:
        print(f"  [follow] {item['id']} -> "
              + ", ".join(f"{t['id']}(S{t['seasons']})" for t in item["targets"]))
    if len(report["follow"]["items"]) > 20:
        print(f"  ... 其余 {len(report['follow']['items']) - 20} 条 follow")
    for section in ("tasks", "history", "source_prefs"):
        items = report[section]["items"]
        for item in items[:10]:
            print(f"  [{section}] {item}")
        if len(items) > 10:
            print(f"  ... 其余 {len(items) - 10} 条 {section}")
    if backup:
        print(f"备份：{backup}")
    if not applied:
        print("dry-run only; pass --apply to write config (backup first)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径")
    ap.add_argument("--meta-root", default=str(DEFAULT_META_ROOT), help="元数据根目录（含 catalog.json.gz）")
    ap.add_argument("--apply", action="store_true", help="真正写入配置（先备份）")
    ap.add_argument("--backup-dir", default=None, help="自定义备份目录")
    ap.add_argument("--restore", default=None, help="按备份目录的 manifest.json 恢复")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = ap.parse_args(argv)

    if args.restore:
        result = restore_backup(Path(args.restore))
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json
              else f"已恢复 {result['config']}（备份 {result['backup']}）")
        return 0

    config_path = Path(args.config)
    if not config_path.is_file():
        print(f"配置文件不存在: {config_path}", file=sys.stderr)
        return 2
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    works = load_catalog_works(Path(args.meta_root))
    new_cfg, report = migrate_config(cfg, works)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_report(report, applied=args.apply and report.get("changed"))
    if not args.apply:
        return 0
    if not report.get("changed"):
        if not args.json:
            print("没有需要迁移的引用")
        return 0
    result = apply_migration(config_path, new_cfg, report,
                             Path(args.backup_dir) if args.backup_dir else None)
    if args.json:
        print(json.dumps({**report, "backup_dir": result["backup_dir"]},
                         ensure_ascii=False, indent=2))
    else:
        print(f"已写入配置，备份目录：{result['backup_dir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
