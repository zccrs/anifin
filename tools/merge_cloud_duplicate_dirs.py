#!/usr/bin/env python3
"""清理 115 网盘上重复的 ``{tmdb-ID}`` 作品目录（默认只读 dry-run）。

背景：旧版下载布局给作品目录追加 `` {tmdb-ID}`` 后缀，与当前元数据目录名不一致，
会在同分类下多出同名作品目录。本工具只处理「同分类下同时存在
``<作品名> (年份) {tmdb-ID}`` 与 ``<作品名> (年份)``」的重复目录：
- 仅当重复目录内每个文件都能在同名规范目录找到相同相对路径与相同大小才计划删除；
- 任一文件在规范目录缺失或大小不同则整对跳过（报告 blocked），不冒险删除；
- 删除顺序：重复文件 -> 空 Season 目录 -> 空作品目录，每次删除后 fresh 列目录回读；
- 默认 dry-run；--apply 先写备份清单（不含 cookie），再执行并输出 post_verify。

运行（在 aios 的 anifin 容器内，复用生产 config 的 115 cookie 与视频根目录）：
  lzc-cli docker exec cloudlazycatappanifin-anifin-1 python3 \
      /lzcapp/document/zccrs/小龙猫放文件/anifin-repair-tmp/merge_cloud_duplicate_dirs.py \
      --config /data/config.json --report /tmp/report.json
去掉 dry-run 才加 ``--apply``。cookie 只在内存中使用，不写入报告/备份/日志。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

CATS = ("动漫", "电视剧", "电影")
_TMDB_TAG_RE = re.compile(r"(?i)\s*\{tmdb-\d+\}\s*$")


class AdapterError(RuntimeError):
    pass


def strip_tmdb(name):
    return _TMDB_TAG_RE.sub("", str(name or "").strip()).strip()


def has_tmdb_tag(name):
    return bool(_TMDB_TAG_RE.search(str(name or "").strip()))


def _entry_name(x):
    return str(x.get("name") or x.get("n") or "")


def _entry_id(x):
    return str(x.get("id") or x.get("cid") or x.get("fid") or "")


class Direct115Adapter:
    """115 adapter using p115client with cookies loaded from app config."""

    provider = "115"

    def __init__(self, config_path, delay=0.7, retries=4):
        try:
            cfg = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise AdapterError("读取配置失败: %s" % str(exc)[:120]) from exc
        cookies = str((((cfg.get("storage") or {}).get("115") or {}).get("cookies")) or "")
        if not cookies:
            raise AdapterError("配置中没有 115 cookie")
        self._cookies = cookies
        self._delay = delay
        self._retries = retries
        self._client = None
        try:
            from p115client import P115Client
            self._client = P115Client(cookies)
        except Exception as exc:  # noqa: BLE001
            raise AdapterError("初始化 115 客户端失败: %s" % str(exc)[:120]) from exc

    def _call(self, fn):
        last = None
        for i in range(self._retries):
            try:
                r = fn()
            except Exception as exc:  # noqa: BLE001
                last = exc
                time.sleep(2 + i * 2)
                continue
            if isinstance(r, dict) and r.get("state") is False and (
                    r.get("code") in (770004, 990001, 990002)
                    or "访问上限" in str(r.get("message") or "")
                    or "稍后" in str(r.get("message") or "")):
                last = AdapterError("115 频率限制")
                time.sleep(4 + i * 3)
                continue
            time.sleep(self._delay)
            return r
        if isinstance(last, Exception):
            raise AdapterError("115 API 失败: %s" % str(last)[:140])
        raise AdapterError("115 API 失败")

    def list(self, parent):
        out, offset, limit = [], 0, 100
        while True:
            r = self._call(lambda: self._client.fs_files_aps(
                {"cid": int(parent), "limit": limit, "offset": offset}))
            if not isinstance(r, dict) or not r.get("state", True):
                if isinstance(r, dict) and r.get("state") is False:
                    raise AdapterError("115 列目录失败: %s" % str(r)[:140])
            data = (r or {}).get("data") or []
            for x in data:
                has_fid = "fid" in x
                out.append({
                    "id": str(x.get("fid") if has_fid else x.get("cid")),
                    "name": str(x.get("n") or ""),
                    "dir": not has_fid,
                    "size": int(x.get("s") or 0),
                    "pc": str(x.get("pc") or x.get("pick_code") or ""),
                })
            total = int((r or {}).get("count") or 0)
            if len(data) < limit or (total and len(out) >= total) or len(out) >= 10000:
                break
            offset += len(data)
        return out

    def delete(self, item_id):
        r = self._call(lambda: self._client.fs_delete([str(item_id)]))
        if isinstance(r, dict) and r.get("state") is False:
            raise AdapterError("115 删除失败: %s" % str(r)[:140])
        return r


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------
def find_duplicate_pairs(lib_items):
    """Return [(canonical, dup)] for dirs where canonical base also exists."""
    dirs = [x for x in (lib_items or []) if x.get("dir")]
    by_name = {str(x["name"]): x for x in dirs}
    pairs = []
    for item in sorted(dirs, key=lambda x: str(x["name"])):
        name = str(item["name"])
        if not has_tmdb_tag(name):
            continue
        base = strip_tmdb(name)
        canonical = by_name.get(base)
        if canonical and canonical.get("id") != item.get("id"):
            pairs.append((canonical, item))
    return pairs


def collect_tree(adapter, root_id, root_name):
    """List a work directory recursively; returns {relpath: file_record}, dirs."""
    files = {}
    dirs = []

    def walk(cid, rel, depth=0):
        for x in adapter.list(cid):
            child_rel = (rel + "/" + x["name"]) if rel else x["name"]
            rec = {"id": x["id"], "name": x["name"], "dir": bool(x.get("dir")),
                   "size": int(x.get("size") or 0), "pc": str(x.get("pc") or ""),
                   "parent_id": str(cid),
                   "rel": child_rel, "path": root_name + "/" + child_rel}
            if rec["dir"]:
                dirs.append(rec)
                if depth < 4:
                    walk(x["id"], child_rel, depth + 1)
            else:
                files[child_rel] = rec
    walk(root_id, "", 0)
    return files, dirs


def build_pair_plan(adapter, canonical, dup):
    """Compare dup tree with canonical; plan deletes only when all files duplicate."""
    cname, dname = str(canonical["name"]), str(dup["name"])
    res = {"canonical": {"id": canonical["id"], "name": cname},
           "dup": {"id": dup["id"], "name": dname},
           "actions": [], "blocked": [], "safe": False}
    try:
        cfiles, _ = collect_tree(adapter, canonical["id"], cname)
        dfiles, ddirs = collect_tree(adapter, dup["id"], dname)
    except Exception as exc:  # noqa: BLE001
        res["blocked"].append({"reason": "列目录失败: %s" % str(exc)[:140]})
        return res
    res["dup_file_count"] = len(dfiles)
    res["canonical_file_count"] = len(cfiles)
    res["dup_dirs"] = [{"id": d["id"], "name": d["name"], "path": d["path"],
                        "parent_id": d["parent_id"]} for d in ddirs]
    for rel, f in sorted(dfiles.items()):
        c = cfiles.get(rel)
        if not c:
            res["blocked"].append({"path": f["path"], "fid": f["id"],
                                   "reason": "规范目录缺少同名文件"})
            continue
        if int(c["size"]) != int(f["size"]):
            res["blocked"].append({"path": f["path"], "fid": f["id"],
                                   "canonical_fid": c["id"],
                                   "reason": "同名文件大小不同（%s != %s）" % (f["size"], c["size"])})
            continue
        res["actions"].append({
            "kind": "delete_duplicate_file", "id": f["id"],
            "parent_id": f["parent_id"], "name": f["name"], "size": f["size"],
            "old_pc": f.get("pc") or "", "canonical_pc": c.get("pc") or "",
            "path": f["path"], "canonical_fid": c["id"],
            "canonical_path": c["path"]})
    if res["blocked"]:
        res["actions"] = []
        return res
    # Bottom-up empty directory removals (Season dirs before work dir).
    dirs = sorted(ddirs, key=lambda d: d["rel"].count("/"), reverse=True)
    for d in dirs:
        res["actions"].append({
            "kind": "delete_empty_dir", "id": d["id"], "parent_id": d["parent_id"],
            "name": d["name"], "path": d["path"]})
    res["actions"].append({
        "kind": "delete_empty_work_dir", "id": dup["id"],
        "parent_id": dup.get("parent_id") or "", "name": dname, "path": dname})
    res["safe"] = True
    return res


def discover(adapter, root_cid):
    """Find duplicate pairs across video categories; returns (lib_roots, plans)."""
    out = {"library_roots": {}, "work_dirs": [], "plans": []}
    root_items = adapter.list(root_cid)
    for cat in CATS:
        cat_entry = next((x for x in root_items
                          if x.get("dir") and x.get("name") == cat), None)
        if not cat_entry:
            continue
        out["library_roots"][cat] = cat_entry["id"]
        lib_items = adapter.list(cat_entry["id"])
        for canonical, dup in find_duplicate_pairs(lib_items):
            rec = {"library": cat, "parent_id": cat_entry["id"],
                   "canonical": {"id": canonical["id"], "name": canonical["name"]},
                   "dup": {"id": dup["id"], "name": dup["name"]}}
            out["work_dirs"].append(rec)
            dup_with_parent = dict(dup, parent_id=cat_entry["id"])
            out["plans"].append(build_pair_plan(adapter, canonical, dup_with_parent))
    return out


def apply_plan(adapter, plans, backup_dir):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(os.path.expanduser(backup_dir or "~/.cache/anifin-repair"))
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / ("merge-cloud-tmdb-duplicates-%s-before.json" % ts)
    safe_plans = [p for p in plans if p.get("safe")]
    backup = {"schema": 1, "kind": "before_apply",
              "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
              "plans": safe_plans}
    backup_path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")

    applied, failed, skipped = [], [], []
    order = {"delete_duplicate_file": 0, "delete_empty_dir": 1, "delete_empty_work_dir": 2}
    for plan in safe_plans:
        actions = sorted(plan.get("actions") or [],
                         key=lambda a: (order.get(a["kind"], 9),
                                        -str(a.get("path") or "").count("/")))
        for a in actions:
            try:
                cur = adapter.list(a["parent_id"])
                if not any(x["id"] == a["id"] for x in cur):
                    skipped.append(dict(a, reason="条目已不存在（幂等跳过）"))
                    continue
                if a["kind"] != "delete_duplicate_file":
                    children = adapter.list(a["id"])
                    if children:
                        skipped.append(dict(a, reason="目录非空，保留：%s 项" % len(children)))
                        continue
                adapter.delete(a["id"])
                after = adapter.list(a["parent_id"])
                if any(x["id"] == a["id"] for x in after):
                    failed.append(dict(a, reason="删除后回读仍存在"))
                else:
                    applied.append(dict(a, verified=True, readback="id_absent"))
            except Exception as exc:  # noqa: BLE001
                failed.append(dict(a, reason=str(exc)[:160]))
    return {"applied": applied, "failed": failed, "skipped": skipped,
            "verified": not failed, "backup": str(backup_path)}


def build_report(config_path, apply=False, backup_dir="", delay=0.7):
    cfg = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
    target = cfg.get("video_target") or {}
    if str(target.get("type") or "") != "115" or not target.get("cid"):
        raise AdapterError("video_target 不是 115 或缺少 cid")
    adapter = Direct115Adapter(config_path, delay=delay)
    root_cid = str(target["cid"])
    found = discover(adapter, root_cid)
    report = {
        "schema": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if apply else "dry-run",
        "provider": "115",
        "root_cid": root_cid,
        "library_roots": found["library_roots"],
        "work_dirs": found["work_dirs"],
        "plans": found["plans"],
        "summary": {
            "pairs": len(found["plans"]),
            "safe_pairs": sum(1 for p in found["plans"] if p.get("safe")),
            "blocked_pairs": sum(1 for p in found["plans"] if not p.get("safe")),
            "delete_files": sum(sum(1 for a in p["actions"]
                                    if a["kind"] == "delete_duplicate_file")
                                for p in found["plans"] if p.get("safe")),
            "delete_dirs": sum(sum(1 for a in p["actions"]
                                   if a["kind"] != "delete_duplicate_file")
                               for p in found["plans"] if p.get("safe")),
        },
    }
    if apply:
        if not report["summary"]["pairs"]:
            report["apply_result"] = {"applied": [], "failed": [], "skipped": [],
                                      "verified": True, "note": "没有重复目录"}
        else:
            report["apply_result"] = apply_plan(adapter, found["plans"], backup_dir)
        fresh = Direct115Adapter(config_path, delay=delay)
        after = discover(fresh, root_cid)
        remaining_safe = sum(1 for p in after["plans"] if p.get("safe"))
        report["post_verify"] = {
            "remaining_pairs": len(after["plans"]),
            "remaining_safe_pairs": remaining_safe,
            "work_dirs": after["work_dirs"],
            # Blocked pairs are intentionally left untouched; only safe duplicates matter.
            "verified": remaining_safe == 0 and bool(report["apply_result"]["verified"]),
        }
    return report


def _list_work_pcs(adapter, work_id):
    """Map file id -> pickcode for every file under a canonical work dir."""
    out = {}
    for season in adapter.list(work_id):
        if not season.get("dir"):
            continue
        for f in adapter.list(season["id"]):
            if f.get("dir"):
                continue
            pc = str(f.get("pc") or "")
            if f.get("id") and pc:
                out[str(f["id"])] = {"pc": pc, "name": f["name"],
                                     "size": int(f.get("size") or 0)}
    return out


def plan_strm_repairs(backup_path, meta_upper, adapter):
    """Plan .strm URL updates for pickcodes of deleted duplicate files."""
    backup = json.loads(Path(backup_path).expanduser().read_text(encoding="utf-8"))
    repl = {}
    issues = []
    for plan in backup.get("plans") or []:
        can = plan.get("canonical") or {}
        cid = str(can.get("id") or "")
        actions = [a for a in (plan.get("actions") or [])
                   if a.get("kind") == "delete_duplicate_file"]
        if not cid or not actions:
            continue
        pcs = _list_work_pcs(adapter, cid) if any(
            not a.get("canonical_pc") for a in actions) else {}
        for a in actions:
            old_pc = str(a.get("old_pc") or "")
            cfid = str(a.get("canonical_fid") or "")
            new_pc = str(a.get("canonical_pc") or "")
            if not new_pc:
                info = pcs.get(cfid)
                new_pc = str((info or {}).get("pc") or "")
            if not old_pc:
                issues.append({"reason": "备份缺少已删文件的旧 pickcode，拒绝按文件名猜测",
                               "name": a.get("name"), "canonical_fid": cfid})
                continue
            if not new_pc:
                issues.append({"reason": "规范文件缺失，无法修复 strm",
                               "name": a.get("name"), "canonical_fid": cfid})
                continue
            repl[old_pc] = {"pc": new_pc, "name": str(a.get("name") or ""),
                            "size": int(a.get("size") or 0), "fid": cfid}
    changes = []
    root = Path(os.path.expanduser(str(meta_upper or "")))
    if not root.is_dir():
        issues.append({"reason": "元数据 upper 目录不存在: %s" % str(root)})
        return {"changes": [], "issues": issues}
    for fp in sorted(root.rglob("*.strm")):
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        m = re.search(r"/v/(115|quark)/([^/]+)/(.+)$", text)
        if not m or m.group(1) != "115":
            continue
        key, nameenc = m.group(2), m.group(3)
        name = urllib.parse.unquote(nameenc)
        old_pc = key.split("~", 1)[-1]
        new = repl.get(old_pc)
        if not new:
            continue
        if new["name"] and name != new["name"]:
            issues.append({"file": str(fp), "old_pc": old_pc,
                           "reason": "pickcode 相同但文件名不一致，跳过"})
            continue
        if new["pc"] == old_pc:
            continue
        new_key = (key.split("~", 1)[0] + "~" + new["pc"]) if "~" in key else new["pc"]
        new_text = text.replace("/v/115/" + key + "/", "/v/115/" + new_key + "/", 1)
        changes.append({"file": str(fp), "name": name, "old_pc": old_pc,
                        "new_pc": new["pc"], "before": text, "after": new_text})
    return {"changes": changes, "issues": issues}


def apply_strm_repairs(repairs, backup_dir):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(os.path.expanduser(backup_dir or "~/.cache/anifin-repair"))
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / ("repair-strm-pickcodes-%s-before.json" % ts)
    backup_path.write_text(json.dumps({
        "schema": 1, "kind": "before_strm_repair",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": [{"file": c["file"], "before": c["before"], "after": c["after"]}
                  for c in repairs]}, ensure_ascii=False, indent=2), encoding="utf-8")
    applied, failed = [], []
    for c in repairs:
        fp = Path(c["file"])
        try:
            tmp = fp.with_name(fp.name + ".tmp-writing")
            tmp.write_text(c["after"], encoding="utf-8")
            os.replace(tmp, fp)
            got = fp.read_text(encoding="utf-8", errors="ignore").strip()
            if got == c["after"]:
                applied.append({"file": c["file"], "name": c["name"],
                                "old_pc": c["old_pc"], "new_pc": c["new_pc"]})
            else:
                failed.append({"file": c["file"], "reason": "写入后回读不一致"})
        except OSError as exc:
            failed.append({"file": c["file"], "reason": str(exc)[:140]})
    return {"applied": applied, "failed": failed, "verified": not failed,
            "backup": str(backup_path)}


def repair_strm_backup(config_path, backup_path, meta_upper, apply=False,
                       backup_dir="", delay=0.7):
    adapter = Direct115Adapter(config_path, delay=delay)
    planned = plan_strm_repairs(backup_path, meta_upper, adapter)
    out = {"schema": 1, "mode": "apply" if apply else "dry-run",
           "kind": "repair_strm_pickcodes",
           "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
           "summary": {"planned": len(planned["changes"]),
                       "issues": len(planned["issues"])},
           "changes": [{k: v for k, v in c.items() if k not in ("before", "after")}
                       for c in planned["changes"]],
           "issues": planned["issues"]}
    if apply and planned["changes"]:
        out["apply_result"] = apply_strm_repairs(planned["changes"], backup_dir)
        after = plan_strm_repairs(backup_path, meta_upper, adapter)
        out["post_verify"] = {"remaining": len(after["changes"]),
                              "verified": len(after["changes"]) == 0
                              and bool(out["apply_result"]["verified"])}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="清理重复的 {tmdb-ID} 作品目录（默认只读 dry-run）")
    ap.add_argument("--config", default="/data/config.json", help="含 115 cookie/video_target 的配置")
    ap.add_argument("--report", default="", help="输出 JSON 报告路径")
    ap.add_argument("--backup-dir", default="", help="--apply 前备份目录")
    ap.add_argument("--repair-strm-backup", default="",
                    help="按此前 apply 备份中的已删重复文件，修复 strm 指向的旧 pickcode")
    ap.add_argument("--meta-upper", default="/data/.anifin-overlay/upper",
                    help="元数据可写 upper 目录（repair-strm 模式扫描 *.strm）")
    ap.add_argument("--apply", action="store_true", help="执行删除（默认只读）")
    ap.add_argument("--delay", type=float, default=0.7, help="115 API 调用间隔秒")
    args = ap.parse_args(argv)
    try:
        if args.repair_strm_backup:
            report = repair_strm_backup(args.config, args.repair_strm_backup,
                                        args.meta_upper, apply=args.apply,
                                        backup_dir=args.backup_dir, delay=args.delay)
        else:
            report = build_report(args.config, apply=args.apply,
                                  backup_dir=args.backup_dir, delay=args.delay)
    except AdapterError as exc:
        raise SystemExit(str(exc))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
