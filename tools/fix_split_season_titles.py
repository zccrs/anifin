#!/usr/bin/env python3
"""统一同系列拆分作品的季标题（元数据修复，不依赖前端拼接）。

背景：catalog 里部分同系列作品按季拆成多条 work（如 ``胆大党`` 与
``胆大党 第二季``），第一季原始标题不带季号，导致详情页季度下拉命名不一致。
本工具在元数据层把这类标题统一为「作品名 第一季 / 第二季 ...」，并同步
``tvshow.nfo`` 的 ``<title>``；原始目录路径与 originaltitle 不变。

默认 dry-run，``--apply`` 才写入 ``catalog.json.gz``、``tvshow.nfo`` 与
``provenance/season_titles.json``。
"""
import argparse
import gzip
import json
import re
from pathlib import Path

CN_DIGITS = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九"]


def cn_num(n):
    n = int(n)
    if n < 10:
        return CN_DIGITS[n]
    if n < 20:
        return "十" + (CN_DIGITS[n % 10] if n % 10 else "")
    if n < 100:
        tens, ones = divmod(n, 10)
        return CN_DIGITS[tens] + "十" + (CN_DIGITS[ones] if ones else "")
    return str(n)


def cn_val(s):
    if s.isdigit():
        return int(s)
    digits = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
    if s == "十":
        return 10
    if "十" not in s:
        return digits.get(s) if len(s) == 1 else None
    a, _, b = s.partition("十")
    tens = digits.get(a, 1) if a else 1
    ones = digits.get(b, 0) if b else 0
    return tens * 10 + ones


def franchise_base(title):
    t = str(title or "")
    t = re.sub(r"[～〜~][^～〜~]*[～〜~]", " ", t)
    t = re.sub(r"第\s*[0-9一二三四五六七八九十百]+\s*部分?", " ", t)
    t = re.sub(r"第\s*[0-9一二三四五六七八九十百]+\s*[季期]", " ", t)
    t = re.sub(r"\bSeason\s*\d+", " ", t, flags=re.I)
    t = re.sub(r"\bPart\s*\d+", " ", t, flags=re.I)
    return re.sub(r"\s+", "", t).lower()


def season_marker(title):
    """Return (kind, number, matched_text) for a season marker in title."""
    t = str(title or "")
    m = re.search(r"第\s*([0-9一二三四五六七八九十百]+)\s*[季期]", t)
    if m:
        n = cn_val(m.group(1))
        if n:
            return "cn", n, m.group(0)
    m = re.search(r"\b(?:Season|Part)\s*(\d+)", t, re.I)
    if m:
        return "en", int(m.group(1)), m.group(0)
    m = re.search(r"\bS(\d{1,2})\b", t, re.I)
    if m:
        return "s", int(m.group(1)), m.group(0)
    return None


def compute_renames(works):
    """Return list of (work, old_title, new_title, rule)."""
    groups = {}
    for w in works:
        groups.setdefault(franchise_base(w.get("title")), []).append(w)
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        if not any(season_marker(m.get("title")) for m in members):
            continue
        for w in members:
            old = str(w.get("title") or "")
            marker = season_marker(old)
            if marker is None:
                out.append((w, old, old + " 第一季", "append-first-season"))
            elif marker[0] != "cn":
                new = old[:old.index(marker[2])] + f"第{cn_num(marker[1])}季" + old[old.index(marker[2]) + len(marker[2]):]
                if new != old:
                    out.append((w, old, new, "normalize-season-marker"))
    return out


def update_tvshow_nfo(root, work, old, new):
    rel = str(work.get("path") or "")
    if not rel:
        return False
    fp = root / rel / "tvshow.nfo"
    if not fp.is_file():
        return False
    text = fp.read_text(encoding="utf-8")
    if f"<title>{old}</title>" not in text:
        return False
    fp.write_text(text.replace(f"<title>{old}</title>", f"<title>{new}</title>", 1), encoding="utf-8")
    return True


def apply_renames(root, catalog, renames, apply=False):
    if apply:
        for w, old, new, _ in renames:
            w["title"] = new
            update_tvshow_nfo(root, w, old, new)
        raw = json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        (root / "catalog.json.gz").write_bytes(gzip.compress(raw, mtime=0))
        prov_path = root / "provenance" / "season_titles.json"
        existing = []
        if prov_path.is_file():
            try:
                existing = json.loads(prov_path.read_text(encoding="utf-8"))
            except Exception:
                existing = []
        seen = {str(x.get("path")) for x in existing if isinstance(x, dict)}
        for w, old, new, rule in renames:
            key = f"{w.get('id')}:{old}"
            if key in seen:
                continue
            seen.add(key)
            existing.append({"id": w.get("id"), "path": w.get("path"), "old": old,
                             "new": new, "rule": rule, "source": "catalog-title-normalization"})
        prov_path.parent.mkdir(parents=True, exist_ok=True)
        prov_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(renames)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default="builtin_meta")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    catalog = json.loads(gzip.decompress((root / "catalog.json.gz").read_bytes()).decode("utf-8"))
    renames = compute_renames(catalog.get("works") or [])
    print(f"待统一季标题 {len(renames)} 部（dry-run{' 未写入' if not args.apply else ''}）")
    for w, old, new, rule in renames[:20]:
        print(f"  {old} -> {new} [{rule}]")
    if len(renames) > 20:
        print(f"  ... 其余 {len(renames) - 20} 部")
    if args.apply:
        n = apply_renames(root, catalog, renames, apply=True)
        print(f"已写入 catalog/NFO/provenance：{n} 部")


if __name__ == "__main__":
    main()
