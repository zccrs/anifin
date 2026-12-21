#!/usr/bin/env python3
"""清理 anifin-meta 内置元数据里的重复季条目并规范同名多季标题（默认 dry-run）。

- 复用 app/library 的去重/消歧规则：
  同基础标题且季号重叠、分集内容重合（或同年同简介）→ 保留信息最完整的一条，删除重复目录与 catalog 条目。
  同基础标题但季号不同 → 按实际季号规范标题（基础标题 / 第二季 / 第三季…），标题写入 catalog 与 tvshow.nfo。
- 不重命名目录，避免产生大量 Git 文件 rename；应用通过 catalog 标题展示。
"""
import argparse
import gzip
import json
import os
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "app"))
import library as L  # noqa: E402


def xml_escape(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def update_nfo_title(path, title):
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8-sig")
        new, n = re.subn(r"<title>.*?</title>", "<title>" + xml_escape(title) + "</title>",
                         text, count=1, flags=re.S)
        if n and new != text:
            path.write_bytes(new.encode("utf-8"))
            return True
    except OSError:
        pass
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(HERE / "builtin_meta"))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    root = Path(args.root)
    cat_path = root / "catalog.json.gz"
    catalog = json.loads(gzip.decompress(cat_path.read_bytes()))
    works = catalog.get("works") or []
    by_id = {w["id"]: w for w in works}
    copied = [json.loads(json.dumps(w)) for w in works]
    kept = L._dedupe_and_disambiguate(copied, {"follow": []})
    hidden = dict(L._DUP_ALIAS)
    titles = dict(L._TITLE_MAP)
    kept_ids = {w["id"] for w in kept}
    # Ensure all original ids either kept or hidden
    missing = [w["id"] for w in works if w["id"] not in kept_ids and w["id"] not in hidden]
    print(f"works={len(works)} kept={len(kept)} hidden={len(hidden)} renamed={len(titles)} missing={len(missing)}")
    for hid, cid in hidden.items():
        w = by_id.get(hid) or {}
        print("HIDE", hid, w.get("title"), w.get("year"), w.get("path"), "=>", cid, (by_id.get(cid) or {}).get("title"))
    nfo_updates = 0
    removed_dirs = 0
    removed_links = 0
    if args.apply:
        # 1) 删除重复作品的目录
        for hid in hidden:
            w = by_id.get(hid) or {}
            rel = w.get("path") or ""
            p = root / rel
            if rel and p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
                removed_dirs += 1
            elif rel and p.is_symlink():
                p.unlink()
                removed_links += 1
        # 2) 清理指向已删除/失效目标的季度软链接
        anime = root / "动漫"
        if anime.is_dir():
            for grp in anime.iterdir():
                if not grp.is_dir() or grp.is_symlink():
                    continue
                for ent in list(grp.iterdir()):
                    if ent.is_symlink():
                        try:
                            target = ent.resolve(strict=True)
                        except OSError:
                            ent.unlink()
                            removed_links += 1
                            continue
                        if not target.exists():
                            ent.unlink()
                            removed_links += 1
        # 3) 应用标题修改到 catalog + tvshow.nfo
        for w in kept:
            wid = w["id"]
            tit = titles.get(wid)
            if tit:
                w["title"] = tit
                nfo = root / (w.get("path") or "") / "tvshow.nfo"
                if nfo.is_file() and update_nfo_title(nfo, tit):
                    nfo_updates += 1
        catalog["works"] = kept
        catalog["count"] = len(kept)
        tmp = cat_path.with_name(cat_path.name + ".tmp")
        tmp.write_bytes(gzip.compress(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
        os.replace(tmp, cat_path)
        print(f"applied: removed_dirs={removed_dirs} removed_links={removed_links} nfo_updates={nfo_updates}")
        # 4) sanity: catalog paths exist
        miss = [w["id"] for w in kept if not (root / (w.get("path") or "")).is_dir()]
        print("missing catalog paths:", miss[:20], "count=", len(miss))
    else:
        print("dry-run only; pass --apply to modify files")


if __name__ == "__main__":
    main()
