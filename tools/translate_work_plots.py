#!/usr/bin/env python3
"""把 catalog 里仍为日文/英文原文的作品简介（work plot）翻译为简体中文（默认 dry-run）。

背景：`translate_untranslated.py` 只处理带 `untranslated` 标记的字段；catalog 里
仍有数百部作品的整部简介保留着 Bangumi 原文（日文）或 TMDB 英文原文，中文界面
直接显示原文。本工具按同样的翻译链路（`translate_util.Translator` +
`translation_cache.json`）批量补译，并同步 `tvshow.nfo` 的 `<plot>`。

判定口径（宁缺毋滥）：
  - 已有中文段（无假名的中文行占全文 >= 30%）视为双语简介，已可读，不动；
  - `chinese`：含汉字且无假名 -> 跳过；
  - `japanese`：平假名 >= 5 个，或片假名/假名 >= 5 且有汉字（纯片假名标题/制作名单类）；
  - `english`：无汉字、拉丁字母 >= 15；
  - 其余（短文本、纯符号等）一律跳过。

译文验收：含中文且 >= 8 个汉字；含汉字数 >= 假名数 * 2（允许零星假名人名）；
非占位文案；长度 >= 原文 15%（中文密度高）；与原文不同。

写盘（--apply）：
  1. 先把将改动的文件备份到元数据根目录之外（`translate-work-plots-backup-<ts>/`）；
  2. catalog.json.gz 只改 `works[].plot` 这一个字段；
  3. 对应作品目录 `tvshow.nfo` 只改 `<plot>` 文本（保留其余标签与缩进）；
  4. 追加 `provenance/translated_work_plots.json`（按 path 去重，记录原文语言/长度）；
  5. 回读校验。`--restore <manifest.json>` 按哈希恢复。

用法：
  python3 tools/translate_work_plots.py [--root builtin_meta] [--limit N] [--apply] [--json]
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
PROV = "provenance/translated_work_plots.json"

HIRA = re.compile(r"[\u3040-\u309f]")
KANA = re.compile(r"[\u3040-\u30ff]")
CJK = re.compile(r"[\u3400-\u9fff]")
LATIN = re.compile(r"[A-Za-z]")
PLACEHOLDER = re.compile(r"^\s*(暂无|无简介|简介待补充|待补充|暂无简介|N/A|TBD)\s*[.。…]*\s*$")
MIN_HIRA = 5
ZH_SECTION_RATIO = 0.3
MIN_ZH_CHARS = 8


def is_placeholder(text: str) -> bool:
    t = str(text or "").strip()
    if not t:
        return True
    if PLACEHOLDER.match(t):
        return True
    return "暂无" in t and len(t) <= 12


def chinese_section_ratio(text: str) -> float:
    """无假名且含 >=4 个汉字的行占非空行字数比例（双语简介里通常很高）。"""
    total = zh = 0
    for line in str(text or "").split("\n"):
        s = line.strip()
        if not s:
            continue
        total += len(s)
        if not HIRA.search(s) and len(CJK.findall(s)) >= 4:
            zh += len(s)
    return zh / total if total else 0.0


def classify_plot(text: str) -> str:
    """工作简介分类：empty / chinese / japanese / english / other。"""
    t = str(text or "").strip()
    if not t or is_placeholder(t):
        return "empty"
    kana = len(KANA.findall(t))
    hira = len(HIRA.findall(t))
    cjk = len(CJK.findall(t))
    latin = len(LATIN.findall(t))
    if cjk and not kana:
        return "chinese"
    # 中文译文里夹着日文专名（如「じょせまる」「なりひら」）时汉字数仍远多于假名
    if cjk >= MIN_ZH_CHARS and kana * 3 <= cjk:
        return "chinese"
    if chinese_section_ratio(t) >= ZH_SECTION_RATIO:
        return "chinese"
    if hira >= MIN_HIRA or (kana >= MIN_HIRA and cjk):
        return "japanese"
    if not cjk and latin >= 15:
        return "english"
    return "other"


def acceptable_translation(source: str, translation: str) -> bool:
    t = str(translation or "").strip()
    s = str(source or "").strip()
    if not t or t == s or is_placeholder(t):
        return False
    cjk = len(CJK.findall(t))
    kana = len(KANA.findall(t))
    if cjk < MIN_ZH_CHARS:
        return False
    if kana * 2 > cjk:
        return False
    # 中文信息密度高于英文/日文，25% 会让英文短译被误杀；低于 15% 视为截断
    if len(s) >= 30 and len(t) < len(s) * 0.15:
        return False
    return True


def load_catalog(root: Path) -> dict:
    return json.loads(gzip.decompress((root / CAT).read_bytes()).decode("utf-8"))


def dump_catalog(catalog: dict) -> bytes:
    catalog["count"] = len(catalog.get("works") or [])
    return gzip.compress(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0)


def select_candidates(catalog: dict) -> list:
    """返回待译作品列表 [{work, path, lang, plot}]（只读）。"""
    out = []
    for work in catalog.get("works") or []:
        plot = str(work.get("plot") or "").strip()
        lang = classify_plot(plot)
        if lang not in ("japanese", "english"):
            continue
        rel = str(work.get("path") or "").strip("/")
        if not rel:
            continue
        out.append({"work": work, "path": rel, "lang": lang, "plot": plot})
    return out


def build_plan(root: Path, translator, limit: int = 0) -> dict:
    root = Path(root).resolve()
    catalog = load_catalog(root)
    cands = select_candidates(catalog)
    if limit and len(cands) > limit:
        cands = cands[:limit]
    sources = [c["plot"] for c in cands]
    translated = translator.translate_many(sources) if sources else {}
    items, pending = [], []
    for c in cands:
        got = translated.get(c["plot"]) or ""
        if acceptable_translation(c["plot"], got):
            items.append({**c, "translation": got.strip()})
        else:
            pending.append({"title": c["work"].get("title"), "lang": c["lang"],
                            "reason": "no_translation" if not got else "rejected"})
    return {"root": str(root), "catalog": catalog, "items": items,
            "pending": pending, "candidates": len(cands)}


def _xml_bytes(node) -> bytes:
    ET.indent(node, space="  ")
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(node, encoding="utf-8") + b"\n"


def _nfo_updates(root: Path, items: list) -> dict:
    files = {}
    for it in items:
        p = root / it["path"] / "tvshow.nfo"
        if not p.is_file():
            continue
        try:
            tree = ET.parse(p)
        except (OSError, ET.ParseError):
            continue
        node = tree.getroot()
        el = node.find("plot")
        if el is None:
            el = ET.SubElement(node, "plot")
        if (el.text or "") == it["translation"]:
            continue
        el.text = it["translation"]
        files[p] = _xml_bytes(node)
    return files


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def merge_provenance(path: Path, items: list) -> int:
    rows = []
    if path.is_file():
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rows = []
    if not isinstance(rows, list):
        rows = []
    seen = {r.get("path") for r in rows if isinstance(r, dict)}
    added = 0
    for it in items:
        if it["path"] in seen:
            continue
        seen.add(it["path"])
        rows.append({
            "path": it["path"],
            "work_id": str(it["work"].get("id") or ""),
            "title": it["work"].get("title"),
            "source_language": it["lang"],
            "source_chars": len(it["plot"]),
            "source": "translation_cache",
        })
        added += 1
    if added:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return added


def apply_plan(root: Path, plan: dict, backup_dir=None) -> dict:
    root = Path(root).resolve()
    items = plan["items"]
    if not items:
        left = len(select_candidates(load_catalog(root)))
        return {"applied": 0, "files": 0, "backup_dir": None,
                "prov_added": 0, "remaining_candidates": left}
    catalog = plan["catalog"]
    by_path = {str(w.get("path") or "").strip("/"): w for w in catalog.get("works") or []}
    applied = 0
    for it in items:
        work = by_path.get(it["path"])
        if work is None:
            continue
        work["plot"] = it["translation"]
        applied += 1
    nfo_files = _nfo_updates(root, items)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if backup_dir is None:
        backup_dir = root.parent / f"translate-work-plots-backup-{stamp}"
        n = 2
        while backup_dir.exists():
            backup_dir = root.parent / f"translate-work-plots-backup-{stamp}-{n}"
            n += 1
    backup_dir = Path(backup_dir).resolve()
    if backup_dir == root or root in backup_dir.parents:
        raise ValueError("backup_dir 不能位于元数据根目录内")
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
    prov_added = merge_provenance(root / PROV, items)
    manifest = {
        "schema": 1,
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": str(root),
        "backup_dir": str(backup_dir),
        "files": files,
        "prov_added": prov_added,
        "changes": [
            {"work_id": str(it["work"].get("id") or ""), "title": it["work"].get("title"),
             "path": it["path"], "source_language": it["lang"],
             "tail": it["translation"][-80:]}
            for it in items
        ],
        "pending": plan["pending"],
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    reloaded = load_catalog(root)
    left = len(select_candidates(reloaded))
    return {"applied": applied, "files": len(files), "backup_dir": str(backup_dir),
            "prov_added": prov_added, "remaining_candidates": left}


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
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--apply", action="store_true", help="真正写入（先备份）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--restore", default=None, help="按 manifest.json 恢复")
    args = ap.parse_args(argv)
    if args.restore:
        res = restore(args.restore)
        print("已恢复 %d 个文件" % res["count"])
        return 0
    root = Path(args.root)
    if not (root / CAT).is_file():
        print("找不到 catalog: %s" % (root / CAT), file=sys.stderr)
        return 2
    catalog = load_catalog(root)
    cands = select_candidates(catalog)
    if args.limit and len(cands) > args.limit:
        cands = cands[:args.limit]
    if not cands:
        print("没有待译作品简介")
        return 0
    if not args.apply:
        langs = {}
        for c in cands:
            langs[c["lang"]] = langs.get(c["lang"], 0) + 1
        print("待译作品简介 %d 部（%s），dry-run 未翻译" % (
            len(cands), ", ".join("%s=%d" % kv for kv in sorted(langs.items()))))
        for c in cands[:8]:
            print("  - [%s] %s (%d 字)" % (c["lang"], c["work"].get("title"), len(c["plot"])))
        return 0
    sys.path.insert(0, str(HERE / "tools"))
    from translate_util import Translator
    translator = Translator(cache_path=root / "translation_cache.json")
    plan = build_plan(root, translator, limit=args.limit)
    if args.json:
        print(json.dumps({"candidates": plan["candidates"], "translated": len(plan["items"]),
                          "pending": plan["pending"][:50],
                          "items": [{"title": it["work"].get("title"), "lang": it["lang"],
                                     "chars": len(it["translation"])} for it in plan["items"][:50]]},
                         ensure_ascii=False, indent=2))
    res = apply_plan(root, plan)
    print("待译 %d 部，已写入 %d 部，文件 %d 个，provenance +%d，剩余待译候选 %s" % (
        plan["candidates"], res["applied"], res["files"],
        res.get("prov_added", 0), res.get("remaining_candidates", "?")))
    if res.get("backup_dir"):
        print("备份: %s" % res["backup_dir"])
    for p in plan["pending"][:10]:
        print("  ! 未采用 %s (%s)" % (p["title"], p["reason"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
