#!/usr/bin/env python3
"""为内置元数据中每个缺失视频的分集生成占位 .strm（指向 Anifin 动态占位流）。"""
import gzip, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META = os.path.join(ROOT, "builtin_meta")
BASE = os.environ.get("ANIFIN_PLACEHOLDER_BASE", "http://anifin.cloud.lazycat.app.anifin.lzcapp:8787").rstrip("/")

def main():
    cat = __import__("json").loads(gzip.open(os.path.join(META, "catalog.json.gz"), "rb").read())
    made = 0
    skipped = 0
    for w in cat.get("works") or []:
        wid, rel = str(w.get("id") or ""), str(w.get("path") or "")
        if not wid or not rel:
            continue
        wd = os.path.join(META, rel)
        if not os.path.isdir(wd):
            continue
        for dirpath, dirs, files in os.walk(wd):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            season = 0
            b = os.path.basename(dirpath)
            m = re.match(r"Season\s+(\d+)$", b)
            if m:
                season = int(m.group(1))
            for f in files:
                if not f.lower().endswith(".nfo"):
                    continue
                em = re.search(r"S(\d+)E(\d+)", f, re.I)
                if not em:
                    continue
                with open(os.path.join(dirpath, f), encoding="utf-8", errors="ignore") as fh:
                    head = fh.read(2048)
                m2 = re.search(r"<season>(\d+)</season>", head)
                m3 = re.search(r"<episode>(\d+)</episode>", head)
                sn = int(m2.group(1)) if m2 else (season or int(em.group(1)))
                ep = int(m3.group(1)) if m3 else int(em.group(2))
                if sn < 1 or ep < 1:
                    continue
                dst = os.path.join(dirpath, os.path.splitext(f)[0] + ".strm")
                if os.path.exists(dst):
                    skipped += 1
                    continue
                url = "%s/v/placeholder/%s/S%02dE%02d" % (BASE, wid, sn, ep)
                with open(dst, "w", encoding="utf-8") as out:
                    out.write(url)
                made += 1
    print("made", made, "skipped", skipped)
    return 0

if __name__ == "__main__":
    sys.exit(main())
