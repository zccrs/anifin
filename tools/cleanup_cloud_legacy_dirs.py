#!/usr/bin/env python3
"""清理夸克/115 上遗留旧作品目录（默认只读 dry-run）。

支持三类显式计划动作（计划 JSON 中写清 fid 与期望目录名，执行前逐项校验）：
- quark rename_dir: 旧目录去掉 `` {tmdb-ID}`` 后缀改名为当前元数据目录名；
  要求新名称 = strip_tmdb(旧名)，且分类下没有同名目标。
- quark delete_duplicate_dir: 旧目录与规范目录并存且旧目录内每个文件都能在规范目录
  找到相同季集号+相同大小的文件、且没有任何 .strm 引用旧文件 fid，才删除旧目录
  （文件 -> 空目录 -> 工作目录，逐项回读）。
- 115 delete_empty_dir: 目录下完全没有文件时删除空 Season/工作目录（逐项回读）。

默认 dry-run；--apply 先写备份（计划 + 受影响目录树快照，不含 cookie），每次改动后
fresh 回读，最后重新扫描 upper 下的 .strm 校验引用完整可解析。

运行（aios 的 anifin 容器内）：
  lzc-cli docker exec cloudlazycatappanifin-anifin-1 python3 \
      /lzcapp/document/zccrs/小龙猫放文件/anifin-repair-tmp/cleanup_cloud_legacy_dirs.py \
      --config /data/config.json --plan plan.json --report report.json [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

_TMDB_TAG_RE = re.compile(r"(?i)\s*\{tmdb-\d+\}\s*$")
_EP_RE = re.compile(r"(?i)S(\d{1,2})E(\d{1,3})")


class AdapterError(RuntimeError):
    pass


def strip_tmdb(name):
    return _TMDB_TAG_RE.sub("", str(name or "").strip()).strip()


def has_tmdb_tag(name):
    return bool(_TMDB_TAG_RE.search(str(name or "").strip()))


def episode_key(name):
    m = _EP_RE.search(str(name or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _entry_name(x):
    return str(x.get("name") or x.get("n") or "")


def _target_type(cfg, target):
    typ = str((target or {}).get("type") or "").strip().lower()
    if typ:
        return typ
    mid = str((target or {}).get("mount_id") or "")
    for m in (cfg or {}).get("mounts") or []:
        if str(m.get("id") or m.get("mount_id") or "") == mid:
            return str(m.get("type") or "").strip().lower()
    return ""


def pick_provider_target(cfg, provider):
    """Select target matching provider by type/mount; never reuse another provider's cid."""
    for key in ("video_target", "video_fallback_target"):
        target = (cfg or {}).get(key) or {}
        if isinstance(target, dict) and _target_type(cfg, target) == provider:
            return target
    return {}


class DirectQuarkAdapter:
    provider = "quark"

    def __init__(self, config_path, delay=0.25):
        try:
            for app_dir in (os.environ.get("ANIFIN_APP_DIR"), "/app/app",
                            str(Path(__file__).resolve().parents[1] / "app")):
                if app_dir and os.path.isdir(app_dir) and app_dir not in sys.path:
                    sys.path.insert(0, app_dir)
            import quark_offline as qo
        except Exception as exc:  # noqa: BLE001
            raise AdapterError("导入 quark_offline 失败: %s" % str(exc)[:120]) from exc
        cfg = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
        cookies = str((((cfg.get("storage") or {}).get("quark") or {}).get("cookies")) or "")
        target = pick_provider_target(cfg, "quark")
        if not cookies:
            raise AdapterError("配置中没有夸克 cookie")
        if not target.get("cid"):
            raise AdapterError("配置缺少夸克类型的视频根目录 cid")
        self._qo = qo
        self._cookies = cookies
        self._root_cid = str(target["cid"])
        self._delay = delay

    @property
    def root_cid(self):
        return self._root_cid

    def list(self, parent):
        time.sleep(self._delay)
        data = self._qo.list_dir(self._cookies, str(parent)) or {}
        out = []
        for x in data.get("files") or []:
            out.append({"id": str(x.get("fid") or ""), "name": _entry_name(x),
                        "dir": bool(x.get("is_dir")), "size": int(x.get("size") or 0)})
        return out

    def rename(self, item_id, new_name):
        r = self._qo.rename_item(self._cookies, str(item_id), str(new_name))
        if isinstance(r, dict) and str(r.get("code", 0)) not in ("0", "None", ""):
            raise AdapterError("夸克改名失败: %s" % str(r)[:140])
        return r

    def delete(self, item_id):
        ok = self._qo.delete_items(self._cookies, [str(item_id)])
        if not ok:
            raise AdapterError("夸克删除失败: %s" % str(item_id))
        return True


class Direct115Adapter:
    provider = "115"

    def __init__(self, config_path, delay=0.25):
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from merge_cloud_duplicate_dirs import Direct115Adapter as _Base115
        except Exception as exc:  # noqa: BLE001
            raise AdapterError("加载 115 适配器失败: %s" % str(exc)[:120]) from exc
        cfg = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
        target = pick_provider_target(cfg, "115")
        if not target.get("cid"):
            raise AdapterError("配置缺少 115 类型的视频根目录 cid")
        self._inner = _Base115(config_path, delay=delay)
        self._root_cid = str(target["cid"])

    @property
    def root_cid(self):
        return self._root_cid

    def list(self, parent):
        return self._inner.list(parent)

    def delete(self, item_id):
        return self._inner.delete(item_id)


# ---------------------------------------------------------------------------
# Tree / strm helpers
# ---------------------------------------------------------------------------
def collect_tree(adapter, root_id, root_name):
    files, dirs = {}, []

    def walk(cid, rel, depth=0):
        for x in adapter.list(cid):
            child_rel = (rel + "/" + x["name"]) if rel else x["name"]
            rec = {"id": x["id"], "name": x["name"], "dir": bool(x.get("dir")),
                   "size": int(x.get("size") or 0), "parent_id": str(cid),
                   "rel": child_rel, "path": root_name + "/" + child_rel}
            if rec["dir"]:
                dirs.append(rec)
                if depth < 4:
                    walk(x["id"], child_rel, depth + 1)
            else:
                files[child_rel] = rec
    walk(root_id, "", 0)
    return files, dirs


def find_category(adapter, category):
    for x in adapter.list(adapter.root_cid):
        if x.get("dir") and x["name"] == category:
            return x
    return None


def _find_entry(items, fid=None, name=None):
    for x in items or []:
        if fid is not None and str(x.get("id")) == str(fid):
            return x
        if fid is None and name is not None and x.get("name") == name:
            return x
    return None


def scan_strm(meta_upper):
    """Scan *.strm under meta_upper; return (refs, errors)."""
    refs, errors = [], []
    root = Path(os.path.expanduser(str(meta_upper or "")))
    if not root.is_dir():
        return refs, [{"file": str(root), "reason": "元数据 upper 目录不存在"}]
    for fp in sorted(root.rglob("*.strm")):
        try:
            text = fp.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        if not text or "/v/placeholder/" in text:
            continue
        m = re.search(r"/v/(115|quark)/([^/]+)/(.+)$", text)
        if not m:
            errors.append({"file": str(fp), "reason": "无法解析播放地址"})
            continue
        provider, key, nameenc = m.groups()
        fid = key.split("~", 1)[-1]
        refs.append({"file": str(fp), "provider": provider, "key": key,
                     "fid": fid, "name": urllib.parse.unquote(nameenc)})
    return refs, errors


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------
def _block(res, reason, **extra):
    row = {"reason": reason}
    row.update(extra)
    res["blocked"].append(row)
    res["actions"] = []
    res["safe"] = False
    return res


def build_provider_plans(adapter, provider, spec, strm_refs, strm_errors=None):
    cat_name = str((spec or {}).get("category") or "动漫")
    cat = find_category(adapter, cat_name)
    plans = []
    if not cat:
        return [{"provider": provider, "safe": False, "actions": [],
                 "blocked": [{"reason": "分类目录不存在: " + cat_name}],
                 "category": cat_name}]
    cat_items = adapter.list(cat["id"])
    for action in (spec or {}).get("actions") or []:
        kind = str(action.get("kind") or "")
        fid = str(action.get("fid") or "")
        expect = str(action.get("expect_name") or "")
        res = {"provider": provider, "kind": kind, "category": cat_name,
               "category_id": cat["id"], "fid": fid, "expect_name": expect,
               "safe": False, "actions": [], "blocked": []}
        entry = _find_entry(cat_items, fid=fid)
        if not entry or not entry.get("dir"):
            _block(res, "目标目录不存在", fid=fid)
            plans.append(res)
            continue
        if entry.get("name") != expect:
            _block(res, "目录名与计划期望不一致", actual=entry.get("name"), expect=expect)
            plans.append(res)
            continue
        if kind == "rename_dir":
            to = str(action.get("to") or "")
            if not has_tmdb_tag(expect) or not to or to != strip_tmdb(expect):
                _block(res, "改名目标必须等于去掉 {tmdb-ID} 后的名称", expect=expect, to=to)
                plans.append(res)
                continue
            if _find_entry(cat_items, name=to):
                _block(res, "分类下已存在同名目标目录", to=to)
                plans.append(res)
                continue
            res["safe"] = True
            res["to"] = to
            res["actions"] = [{"kind": "rename_dir", "id": fid, "parent_id": cat["id"],
                               "from": expect, "to": to, "path": expect}]
        elif kind == "delete_duplicate_dir" and provider == "quark":
            if strm_errors:
                _block(res, "strm 预检失败或无法读取元数据 upper，拒绝按无引用删除",
                       strm_errors=list(strm_errors)[:3])
                plans.append(res)
                continue
            cfid = str(action.get("canonical_fid") or "")
            cname = str(action.get("canonical_name") or "")
            canon = _find_entry(cat_items, fid=cfid)
            if not canon or not canon.get("dir") or canon.get("name") != cname:
                _block(res, "规范目录不存在或名称不符", canonical_fid=cfid,
                       canonical_name=cname, actual=(canon or {}).get("name"))
                plans.append(res)
                continue
            ofiles, odirs = collect_tree(adapter, fid, expect)
            cfiles, _ = collect_tree(adapter, cfid, cname)
            if not ofiles:
                _block(res, "待删除目录没有文件（请使用 delete_empty_dir 规则）")
                plans.append(res)
                continue
            res["dup_file_count"] = len(ofiles)
            res["canonical_file_count"] = len(cfiles)
            ref_by_fid = {r["fid"] for r in strm_refs if r["provider"] == "quark"}
            for rel, f in sorted(ofiles.items()):
                ep = episode_key(f["name"])
                if not ep:
                    _block(res, "旧文件无法解析季集号，拒绝删除", file=f["name"])
                    continue
                match = next((cf for cf in cfiles.values()
                              if episode_key(cf["name"]) == ep
                              and int(cf["size"]) == int(f["size"])), None)
                if not match:
                    _block(res, "规范目录没有相同季集号+大小的对应文件", file=f["name"],
                           size=f["size"], episode=list(ep))
                    continue
                if f["id"] in ref_by_fid:
                    _block(res, "旧文件仍被 .strm 引用，拒绝删除", file=f["name"],
                           fid=f["id"])
                    continue
                res["actions"].append({
                    "kind": "delete_file", "id": f["id"], "parent_id": f["parent_id"],
                    "name": f["name"], "size": f["size"], "path": f["path"],
                    "matched_canonical_fid": match["id"]})
            if res["blocked"]:
                res["actions"] = []
                plans.append(res)
                continue
            for d in sorted(odirs, key=lambda x: x["rel"].count("/"), reverse=True):
                res["actions"].append({
                    "kind": "delete_dir", "id": d["id"], "parent_id": d["parent_id"],
                    "name": d["name"], "path": d["path"]})
            res["actions"].append({
                "kind": "delete_dir", "id": fid, "parent_id": cat["id"],
                "name": expect, "path": expect})
            res["safe"] = True
            res["snapshot_old"] = {"files": list(ofiles.values()),
                                   "dirs": list(odirs)}
            res["snapshot_canonical_files"] = len(cfiles)
        elif kind == "delete_empty_dir" and provider == "115":
            files, dirs = collect_tree(adapter, fid, expect)
            if files:
                _block(res, "目录非空，拒绝删除", file_count=len(files))
                plans.append(res)
                continue
            for d in sorted(dirs, key=lambda x: x["rel"].count("/"), reverse=True):
                res["actions"].append({
                    "kind": "delete_dir", "id": d["id"], "parent_id": d["parent_id"],
                    "name": d["name"], "path": d["path"]})
            res["actions"].append({
                "kind": "delete_dir", "id": fid, "parent_id": cat["id"],
                "name": expect, "path": expect})
            res["safe"] = True
        else:
            _block(res, "不支持的动作或 provider 不匹配", kind=kind, provider=provider)
        plans.append(res)
    return plans


# ---------------------------------------------------------------------------
# Apply / verify
# ---------------------------------------------------------------------------
def _verify_rename(adapter, plan):
    cat_items = adapter.list(plan["category_id"])
    act = plan["actions"][0]
    hit = _find_entry(cat_items, fid=act["id"])
    old_hit = _find_entry(cat_items, name=act["from"])
    return bool(hit and hit.get("dir") and hit.get("name") == act["to"]) and old_hit is None


def _apply_action(adapter, plan, a):
    kind = a["kind"]
    parent_id = str(a.get("parent_id") or "")
    cur = adapter.list(parent_id)
    exists = _find_entry(cur, fid=a["id"])
    if not exists:
        return {"status": "skipped", "reason": "条目已不存在（幂等跳过）", "action": a}
    if kind == "rename_dir":
        to = a["to"]
        if _find_entry(cur, name=to) and str(_find_entry(cur, name=to).get("id")) != str(a["id"]):
            return {"status": "skipped", "reason": "目标名称已存在", "action": a}
        adapter.rename(a["id"], to)
        ok = _verify_rename(adapter, plan)
        if not ok:
            return {"status": "failed", "reason": "改名后回读不一致", "action": a}
        return {"status": "applied", "action": a, "verified": True,
                "readback": "renamed"}
    if kind == "delete_dir":
        children = adapter.list(a["id"])
        if children:
            return {"status": "skipped", "reason": "目录非空，保留 %d 项" % len(children),
                    "action": a}
        adapter.delete(a["id"])
    elif kind == "delete_file":
        adapter.delete(a["id"])
    else:
        return {"status": "failed", "reason": "未知动作类型", "action": a}
    after = adapter.list(parent_id)
    if _find_entry(after, fid=a["id"]):
        return {"status": "failed", "reason": "删除后回读仍存在", "action": a}
    return {"status": "applied", "action": a, "verified": True, "readback": "id_absent"}


def _verify_strm(meta_upper, quark_adapter, category, affected_quark_fids):
    refs, errors = scan_strm(meta_upper)
    # Build current quark category file fid set.
    fids = set()
    cat = find_category(quark_adapter, category)
    if cat:
        stack = [cat["id"]]
        seen = set()
        while stack:
            cid = stack.pop()
            if cid in seen:
                continue
            seen.add(cid)
            for x in quark_adapter.list(cid):
                if x.get("dir"):
                    stack.append(x["id"])
                else:
                    fids.add(str(x["id"]))
    unresolved = []
    affected = set(affected_quark_fids)
    affected_refs = 0
    for r in refs:
        if r["provider"] != "quark":
            continue
        if "/" + category + "/" not in r["file"]:
            continue
        if r["fid"] not in fids:
            unresolved.append({"file": r["file"], "fid": r["fid"], "name": r["name"]})
        if r["fid"] in affected:
            affected_refs += 1
    return {"checked_refs": len(refs), "parse_errors": errors,
            "quark_category_fids": len(fids),
            "unresolved_quark_refs": unresolved,
            "affected_refs_verified": affected_refs,
            "ok": not errors and not unresolved}


def apply_plans(adapters, plans, backup_dir, meta_upper):
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(os.path.expanduser(backup_dir or "~/.cache/anifin-repair"))
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / ("cleanup-cloud-legacy-%s-before.json" % ts)
    safe_plans = [p for p in plans if p.get("safe")]
    backup = {"schema": 1, "kind": "before_apply",
              "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
              "plans": safe_plans,
              "trees": {}}
    for p in safe_plans:
        prov = p["provider"]
        ad = adapters[prov]
        snap = {}
        try:
            files, dirs = collect_tree(ad, p["fid"], p["expect_name"])
            snap["files"] = list(files.values())
            snap["dirs"] = list(dirs)
        except Exception as exc:  # noqa: BLE001
            snap["error"] = str(exc)[:140]
        backup["trees"][p["fid"]] = snap
    backup_path.write_text(json.dumps(backup, ensure_ascii=False, indent=2), encoding="utf-8")

    applied, failed, skipped = [], [], []
    order = {"rename_dir": 0, "delete_file": 1, "delete_dir": 2}
    for plan in safe_plans:
        ad = adapters[plan["provider"]]
        actions = sorted(plan.get("actions") or [],
                         key=lambda a: (order.get(a["kind"], 9),
                                        -str(a.get("path") or "").count("/")))
        for a in actions:
            try:
                r = _apply_action(ad, plan, a)
            except Exception as exc:  # noqa: BLE001
                r = {"status": "failed", "reason": str(exc)[:160], "action": a}
            if r["status"] == "applied":
                applied.append(r)
            elif r["status"] == "failed":
                failed.append(r)
            else:
                skipped.append(r)
    return {"applied": applied, "failed": failed, "skipped": skipped,
            "verified": not failed, "backup": str(backup_path)}


def _fresh_adapters(config_path, delay):
    try:
        import cloud_gate
        cloud_gate.invalidate("quark")
        cloud_gate.invalidate("115")
    except Exception:  # noqa: BLE001
        pass
    return {"quark": DirectQuarkAdapter(config_path, delay=delay),
            "115": Direct115Adapter(config_path, delay=delay)}


def run(config_path, plan_path, meta_upper="/data/.anifin-overlay/upper",
        apply=False, backup_dir="", delay=0.25):
    plan_data = json.loads(Path(plan_path).expanduser().read_text(encoding="utf-8"))
    adapters = {"quark": DirectQuarkAdapter(config_path, delay=delay),
                "115": Direct115Adapter(config_path, delay=delay)}
    refs, strm_errors = scan_strm(meta_upper)
    plans = []
    for provider in ("quark", "115"):
        spec = plan_data.get(provider)
        if not spec:
            continue
        plans.extend(build_provider_plans(adapters[provider], provider, spec, refs,
                                          strm_errors=strm_errors))
    report = {
        "schema": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if apply else "dry-run",
        "meta_upper": str(meta_upper),
        "plans": plans,
        "summary": {
            "total": len(plans),
            "safe": sum(1 for p in plans if p.get("safe")),
            "blocked": sum(1 for p in plans if not p.get("safe")),
            "actions": sum(len(p.get("actions") or []) for p in plans if p.get("safe")),
        },
        "strm_precheck": {"checked_refs": len(refs), "parse_errors": strm_errors},
    }
    if apply:
        report["apply_result"] = apply_plans(adapters, plans, backup_dir, meta_upper)
        fresh = _fresh_adapters(config_path, delay)
        checks = []
        affected_fids = set()
        for p in plans:
            if not p.get("safe"):
                continue
            ad = fresh[p["provider"]]
            row = {"provider": p["provider"], "kind": p.get("kind"),
                   "fid": p["fid"], "expect_name": p.get("expect_name")}
            if p.get("kind") == "rename_dir":
                row["ok"] = _verify_rename(ad, p)
                # Collect fids under renamed dir for strm check.
                try:
                    nfiles, _ = collect_tree(ad, p["fid"], p.get("to") or "")
                    affected_fids.update(rel_f["id"] for rel_f in nfiles.values())
                except Exception as exc:  # noqa: BLE001
                    row["error"] = str(exc)[:120]
            else:
                cat = find_category(ad, p.get("category") or "动漫")
                items = ad.list(cat["id"]) if cat else []
                row["ok"] = _find_entry(items, fid=p["fid"]) is None
                if not row["ok"]:
                    row["reason"] = "目录在分类中仍存在"
            checks.append(row)
        merged_fids = set(affected_fids)
        for p in plans:
            if p.get("safe") and p.get("kind") == "rename_dir":
                # Also include fids from pre-apply snapshot for strm reference verification.
                try:
                    tr = json.loads(Path(report["apply_result"]["backup"]).read_text(encoding="utf-8"))
                    for f in (tr.get("trees", {}).get(p["fid"], {}).get("files") or []):
                        merged_fids.add(str(f.get("id") or ""))
                except Exception:  # noqa: BLE001
                    pass
        strm_cat = str((plan_data.get("quark") or {}).get("category") or "动漫")
        strm_check = _verify_strm(meta_upper, fresh["quark"], strm_cat, merged_fids)
        report["post_verify"] = {
            "checks": checks,
            "strm": strm_check,
            "verified": bool(report["apply_result"]["verified"]
                             and all(c.get("ok") for c in checks)
                             and strm_check.get("ok")),
        }
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description="清理夸克/115 遗留旧作品目录（默认只读 dry-run）")
    ap.add_argument("--config", default="/data/config.json")
    ap.add_argument("--plan", required=True, help="显式清理计划 JSON")
    ap.add_argument("--meta-upper", default="/data/.anifin-overlay/upper")
    ap.add_argument("--report", default="")
    ap.add_argument("--backup-dir", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--delay", type=float, default=0.25)
    args = ap.parse_args(argv)
    try:
        report = run(args.config, args.plan, meta_upper=args.meta_upper,
                     apply=args.apply, backup_dir=args.backup_dir, delay=args.delay)
    except AdapterError as exc:
        raise SystemExit(str(exc))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
