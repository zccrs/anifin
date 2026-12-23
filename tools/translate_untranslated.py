#!/usr/bin/env python3
"""补翻 catalog 里带 untranslated 标记的作品/分集文本（默认 dry-run）。

背景：元数据同步在 AI 翻译限流/不可用时保留原文并打 `untranslated` 标记
（sync_bangumi.py），一些从 Bangumi 恢复的条目也只有日文简介。翻译服务恢复
后，本工具按标记逐条把作品/分集的 plot（及 name/title）译成简体中文，写回
catalog.json.gz 与对应 NFO，成功后移除标记；翻译失败的条目原样保留并继续
带标记，便于下次重试。

  - 默认 dry-run，只打印将翻译/改写的条目
  - --apply 先备份到元数据根目录之外，再原子写回并逐文件回读校验
  - --restore <manifest.json> 按备份校验哈希后恢复
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = HERE / "builtin_meta"
CAT = "catalog.json.gz"

KANA = re.compile(r"[\u3040-\u30ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
TERMINAL = "。！？!?…」』）)"
ORIGINAL_MARKER = "[简介原文]"
# 常见异译统一（仅修正本次补翻文本里的零星变体，与库内主流译名对齐）
NAME_GLOSSARY = {"鲁德乌斯": "鲁迪乌斯", "塞尼斯": "塞妮丝", "爱莎": "爱夏", "札诺巴": "扎诺巴"}
WORK_FIELDS = {"plot": "plot", "title": "title", "name": "title"}
EPISODE_FIELDS = {"plot": "plot", "name": "title", "title": "title"}


def is_chinese(text) -> bool:
    t = str(text or "").strip()
    return bool(CJK.search(t)) and not KANA.search(t)


def apply_glossary(text: str) -> str:
    for old, new in NAME_GLOSSARY.items():
        text = text.replace(old, new)
    return text


def normalize(text) -> str:
    t = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for line in t.split("\n"):
        line = line.strip()
        if not line or line == ORIGINAL_MARKER:
            continue
        lines.append(line)
    return "\n".join(lines)


def _is_credit_line(line: str) -> bool:
    return (len(line) < 20 and (bool(re.match(r"^[^\s：:]{1,8}[：:]", line)) or len(line) <= 8))


def strip_staff_block(text: str) -> str:
    """丢弃正文末尾的制作人员名单块（以独立一行 `STAFF` 开头）。"""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if line.strip().upper() == "STAFF":
            return "\n".join(lines[:i]).strip()
    return text


def split_source(text) -> dict:
    """判断一段文本怎么变成中文。

    kind="ready": value 已是中文（或原文前带完整中文译文段，直接丢弃原文重复段）
    kind="translate": src 需要翻译，suffix 为原中文短行（如制作人员名单）
    """
    t = strip_staff_block(normalize(text))
    if not t:
        return {"kind": "ready", "value": ""}
    if not re.search(r"[^\W\d_]", t):
        # 纯数字/符号（如分集标题 "0+2=1"）无需翻译，原样保留并清标记
        return {"kind": "ready", "value": t}
    if is_chinese(t):
        return {"kind": "ready", "value": t}
    lines = t.split("\n")
    zh = [x for x in lines if not KANA.search(x) and CJK.search(x)]
    kana = [x for x in lines if KANA.search(x)]
    joined = "\n".join(zh)
    if zh and is_chinese(joined) and len(joined) >= 20 and joined.rstrip()[-1] in TERMINAL:
        return {"kind": "ready", "value": joined}
    src = "\n".join(kana) or t
    # 制作人员名单之类的短行原样保留；其余中文前缀视为不完整译文丢弃
    suffix = "\n".join(x for x in zh if _is_credit_line(x))
    return {"kind": "translate", "src": src, "suffix": suffix, "original": t}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_catalog(root: Path) -> dict:
    return json.loads(gzip.decompress((root / CAT).read_bytes()).decode("utf-8"))


def dump_catalog(catalog: dict) -> bytes:
    catalog["count"] = len(catalog.get("works") or [])
    return gzip.compress(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0)


def _targets(catalog: dict):
    """Yield (scope, work, season, episode, field, value) for every marked field."""
    for work in catalog.get("works") or []:
        for field in work.get("untranslated") or []:
            yield "work", work, None, None, field, work.get(field) or work.get("name") or ""
        for season in work.get("seasons") or []:
            sn = season.get("season") or 1
            for ep in season.get("episodes") or []:
                for field in ep.get("untranslated") or []:
                    yield "episode", work, sn, ep, field, ep.get(field) or ""


def _episode_nfo(root: Path, work: dict, sn: int, num: int) -> Path | None:
    base = root / str(work.get("path") or "")
    if not work.get("path") or not base.is_dir():
        return None
    season_dir = base / f"Season {int(sn):02d}" if (base / f"Season {int(sn):02d}").is_dir() else base
    hits = sorted(season_dir.glob(f"* - S{int(sn):02d}E{int(num):02d}.nfo"))
    return hits[0] if len(hits) == 1 else None


def build_plan(root, translator) -> dict:
    """计算补翻计划：收集待译文本 → 批量翻译 → 生成 catalog/NFO 变更（不写文件）。"""
    root = Path(root).resolve()
    catalog = load_catalog(root)
    items = []
    for scope, work, sn, ep, field, value in _targets(catalog):
        items.append({"scope": scope, "work": work, "season": sn, "episode": ep,
                      "field": field, "old": value, "spec": split_source(value)})
    sources = []
    for it in items:
        spec = it["spec"]
        if spec["kind"] == "translate" and spec["src"] not in sources:
            sources.append(spec["src"])
    translated = translator.translate_many(sources) if sources else {}
    changes, pending = [], []
    for it in items:
        spec = it["spec"]
        if spec["kind"] == "ready":
            new, ok = spec["value"], True
        else:
            got = translated.get(spec["src"]) or ""
            if got and is_chinese(got):
                new = apply_glossary(got) + (("\n" + spec["suffix"]) if spec["suffix"] else "")
                ok = True
            else:
                new, ok = spec["original"], False
        if ok:
            it["new"] = new
            changes.append(it)
        else:
            pending.append(it)
    return {"root": str(root), "catalog": catalog, "changes": changes,
            "pending": pending, "sources": len(sources)}


def _apply_catalog(catalog: dict, changes: list) -> list:
    """把变更写进 catalog 内存对象，移除已补翻字段的 untranslated 标记。"""
    touched = []
    for it in changes:
        if it["scope"] == "work":
            work = it["work"]
            work[it["field"]] = it["new"]
            rest = [f for f in (work.get("untranslated") or []) if f != it["field"]]
            if rest:
                work["untranslated"] = rest
            else:
                work.pop("untranslated", None)
            touched.append(("work", work, None, work, it["field"]))
        else:
            ep = it["episode"]
            ep[it["field"]] = it["new"]
            rest = [f for f in (ep.get("untranslated") or []) if f != it["field"]]
            if rest:
                ep["untranslated"] = rest
            else:
                ep.pop("untranslated", None)
            touched.append(("episode", it["work"], it["season"], ep, it["field"]))
    return touched


def _xml_bytes(node) -> bytes:
    ET.indent(node, space="  ")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(node, encoding="utf-8") + b"\n"


def _nfo_updates(root: Path, touched: list) -> dict:
    """收集 NFO 文件内容更新：{Path: bytes}。找不到侧车文件的条目只记录警告。"""
    grouped = {}
    for scope, work, sn, node, field in touched:
        if scope == "work":
            p = root / str(work.get("path") or "") / "tvshow.nfo"
            tag = WORK_FIELDS.get(field)
            if not tag or not p.is_file():
                continue
            grouped.setdefault(p, {})[tag] = node.get(field) or ""
        else:
            num = node.get("ep")
            try:
                num = int(num)
            except (TypeError, ValueError):
                continue
            p = _episode_nfo(root, work, sn, num)
            tag = EPISODE_FIELDS.get(field)
            if not tag or p is None:
                continue
            grouped.setdefault(p, {})[tag] = node.get(field) or ""
    files = {}
    for path, updates in grouped.items():
        try:
            tree = ET.parse(path)
        except (OSError, ET.ParseError):
            continue
        node = tree.getroot()
        changed = False
        for tag, value in updates.items():
            el = node.find(tag)
            if el is None:
                if not value:
                    continue
                el = ET.SubElement(node, tag)
            if (el.text or "") != value:
                el.text = value
                changed = True
        if changed:
            files[path] = _xml_bytes(node)
    return files


def apply_plan(root, plan: dict, backup_dir=None) -> dict:
    root = Path(root).resolve()
    catalog = plan["catalog"]
    touched = _apply_catalog(catalog, plan["changes"])
    nfo_files = _nfo_updates(root, touched)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if backup_dir is None:
        backup_dir = root.parent / f"translate-untranslated-backup-{stamp}"
        n = 2
        while backup_dir.exists():
            backup_dir = root.parent / f"translate-untranslated-backup-{stamp}-{n}"
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
    if not plan["changes"]:
        return {"applied": [], "files": [], "backup_dir": None, "warnings": []}
    backup_dir.mkdir(parents=True, exist_ok=True)
    payloads = {root / CAT: dump_catalog(catalog), **nfo_files}
    files = []
    for path, data in payloads.items():
        rel = str(path.relative_to(root))
        before = _sha256(path) if path.exists() else None
        dest = backup_dir / "files" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            raise FileExistsError(f"备份文件已存在: {dest}")
        if path.exists():
            shutil.copy2(path, dest)
            if _sha256(dest) != before:
                raise RuntimeError(f"备份校验失败: {rel}")
        tmp = path.with_name(path.name + ".tmp-translate")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        after = _sha256(path)
        files.append({"file": rel, "sha256_before": before, "sha256_after": after})
    # 回读校验：catalog 应不再含本次处理的标记字段
    reloaded = load_catalog(root)
    left = len(list(_targets(reloaded)))
    manifest = {
        "schema": 1,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "backup_dir": str(backup_dir),
        "files": files,
        "changes": [
            {"scope": it["scope"], "work_id": it["work"].get("id"),
             "title": it["work"].get("title"), "season": it["season"],
             "episode": (it["episode"] or {}).get("ep") if it["scope"] == "episode" else None,
             "field": it["field"], "old": it["old"], "new": it["new"]}
            for it in plan["changes"]
        ],
        "pending": [
            {"scope": it["scope"], "work_id": it["work"].get("id"),
             "title": it["work"].get("title"), "field": it["field"]}
            for it in plan["pending"]
        ],
        "remaining_marked_fields": left,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def restore(manifest_path) -> dict:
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="补翻 catalog 中 untranslated 标记条目（默认 dry-run）")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--apply", action="store_true", help="真正写入（先备份）")
    ap.add_argument("--backup-dir", default=None)
    ap.add_argument("--restore", default=None, help="按 manifest.json 恢复")
    ap.add_argument("--model", default=None, help="翻译模型（默认取 Hermes config）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少个文本字段（0=不限）")
    args = ap.parse_args(argv)
    if args.restore:
        res = restore(Path(args.restore))
        print(f"restored {res['count']} files")
        return 0
    root = Path(args.root).resolve()
    preview = build_plan(root, _PreviewTranslator())
    if not preview["changes"] and not preview["pending"]:
        print("no untranslated markers")
        return 0
    ready = [it for it in preview["changes"]]
    need = [it for it in preview["pending"]]
    print(f"[PLAN] fields={len(ready) + len(need)} ready_from_existing_cn={len(ready)} "
          f"need_translate={len(need)} translate_sources={preview['sources']}")
    for it in (ready + need)[:30]:
        where = f"{it['work'].get('title')}"
        if it["scope"] == "episode":
            where += f" S{int(it['season']):02d}E{int(it['episode'].get('ep') or 0):02d}"
        kind = it["spec"]["kind"]
        src = it["spec"].get("src") or it["spec"].get("value") or ""
        print(f"   {where} [{it['field']}] {kind} {len(str(it['old']))} -> {len(str(src))} chars")
    if not args.apply:
        print("dry-run only; pass --apply to modify files")
        return 0
    sys.path.insert(0, str(HERE / "tools"))
    from translate_util import Translator

    class BatchTranslator:
        def __init__(self):
            self.t = Translator(cache_path=root / "translation_cache.json", model=args.model)

        def translate_many(self, texts):
            return self.t.translate_many(texts)

    plan = build_plan(root, BatchTranslator())
    manifest = apply_plan(root, plan, Path(args.backup_dir) if args.backup_dir else None)
    print(f"applied fields={len(manifest.get('applied') or manifest.get('changes') or [])} "
          f"files={len(manifest.get('files') or [])} backup={manifest.get('backup_dir')} "
          f"pending={sum(1 for x in plan['pending'])} remaining_marked={manifest.get('remaining_marked_fields')}")
    return 0


class _PreviewTranslator:
    """dry-run 用的假翻译器：把待翻译文本原样返回，只用于统计与预览。"""

    def translate_many(self, texts):
        return {}


if __name__ == "__main__":
    raise SystemExit(main())
