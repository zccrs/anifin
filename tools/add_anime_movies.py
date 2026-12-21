#!/usr/bin/env python3
"""把本地电影库里的动画电影（剧场版）补进 builtin_meta 目录。"""
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import date

from PIL import Image

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META = os.path.join(BASE, "builtin_meta")
LOCAL_MOVIES = "/lzcapp/document/小龙猫放文件/媒体库/电影"
PLACEHOLDER_BASE = os.environ.get("ANIFIN_PLACEHOLDER_BASE", "http://127.0.0.1:8787") + "/v/placeholder"

SEASONS = [(1, "冬季番"), (4, "春季番"), (7, "夏季番"), (10, "秋季番")]


def season_of(year, month):
    s = "夏季番"
    for m, name in SEASONS:
        if month >= m:
            s = name
    return f"{year}年-{s}"


def tag(s, t):
    m = re.search(rf"<{t}>(.*?)</{t}>", s, re.S)
    return m.group(1).strip() if m else ""


def safe_name(s):
    return re.sub(r"[\\/:*?\"<>|]+", " ", s).strip()


def main():
    with gzip.open(os.path.join(META, "catalog.json.gz"), "rb") as f:
        data = json.load(f)
    works = data.get("works") or []
    by_title = {}
    for w in works:
        by_title.setdefault((w.get("title") or "").strip(), []).append(w)
    ids = {w.get("id") for w in works}

    added, skipped, moved = [], [], []
    for d in sorted(os.listdir(LOCAL_MOVIES)):
        ydir = os.path.join(LOCAL_MOVIES, d)
        if not os.path.isdir(ydir):
            continue
        for name in sorted(os.listdir(ydir)):
            src = os.path.join(ydir, name)
            nfo = os.path.join(src, "movie.nfo")
            if not os.path.isfile(nfo):
                continue
            txt = open(nfo, encoding="utf-8", errors="ignore").read()
            genres = re.findall(r"<genre>(.*?)</genre>", txt)
            if "动画" not in genres:
                continue
            title = tag(txt, "title") or name
            year = tag(txt, "year") or d
            tmdb = tag(txt, "tmdbid")
            imdb = tag(txt, "imdbid")
            rating = tag(txt, "rating")
            plot = tag(txt, "plot")
            premiered = tag(txt, "premiered")
            m = re.search(r"(\d{4})-(\d{2})-(\d{2})", premiered)
            month = int(m.group(2)) if m else 7
            q = season_of(year, month)

            # 已存在：只把老「电影/...」路径迁到动漫
            exists = by_title.get(title) or []
            if exists:
                w = exists[0]
                if (w.get("path") or "").startswith("电影/"):
                    old = os.path.join(META, w["path"])
                    newpath = f"动漫/{q}/{title} ({year})"
                    newdir = os.path.join(META, newpath)
                    if os.path.isdir(old):
                        os.makedirs(os.path.dirname(newdir), exist_ok=True)
                        shutil.move(old, newdir)
                        w["path"] = newpath
                        w["library"] = "动漫"
                        w["quarters"] = [q]
                        moved.append((title, newpath))
                else:
                    skipped.append((title, "exists"))
                continue

            path = f"动漫/{q}/{title} ({year})"
            wid = hashlib.sha1(path.encode("utf-8")).hexdigest()[:12]
            while wid in ids:
                wid = hashlib.sha1((wid + path).encode("utf-8")).hexdigest()[:12]
            ids.add(wid)
            outdir = os.path.join(META, path)
            os.makedirs(os.path.join(outdir, "Season 01"), exist_ok=True)

            # poster
            psrc = None
            for cand in ("poster.jpg", "poster.png", "poster.webp"):
                p = os.path.join(src, cand)
                if os.path.isfile(p):
                    psrc = p
                    break
            if psrc:
                with Image.open(psrc) as im:
                    im = im.convert("RGB")
                    im.save(os.path.join(outdir, "poster.webp"), "WEBP", quality=88, method=6)
            # fanart
            for cand in ("fanart.jpg", "fanart.png", "backdrop.jpg"):
                p = os.path.join(src, cand)
                if os.path.isfile(p):
                    ext = os.path.splitext(p)[1].lower()
                    shutil.copyfile(p, os.path.join(outdir, "fanart" + ext))
                    break

            nfo_lines = [
                '<?xml version="1.0" encoding="utf-8"?>',
                "<tv>",
                f"  <title>{title}</title>",
                f"  <originaltitle>{tag(txt, 'originaltitle') or title}</originaltitle>",
                f"  <year>{year}</year>",
                f"  <plot>{plot}</plot>",
                f"  <rating>{rating}</rating>",
            ]
            for g in genres:
                nfo_lines.append(f"  <genre>{g}</genre>")
            if tmdb:
                nfo_lines.append(f"  <tmdbid>{tmdb}</tmdbid>")
            if imdb:
                nfo_lines.append(f"  <imdbid>{imdb}</imdbid>")
            if premiered:
                nfo_lines.append(f"  <premiered>{premiered}</premiered>")
            nfo_lines.append("</tv>")
            with open(os.path.join(outdir, "tvshow.nfo"), "w", encoding="utf-8") as f:
                f.write("\n".join(nfo_lines) + "\n")

            epn = f"{safe_name(title)} - S01E01"
            sdir = os.path.join(outdir, "Season 01")
            with open(os.path.join(sdir, epn + ".strm"), "w", encoding="utf-8") as f:
                f.write(f"{PLACEHOLDER_BASE}/{wid}/S01E01")
            with open(os.path.join(sdir, epn + ".nfo"), "w", encoding="utf-8") as f:
                f.write(
                    '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
                    "<episodedetails>\n"
                    f"  <title>正片</title>\n  <showtitle>{title}</showtitle>\n"
                    "  <season>1</season>\n  <episode>1</episode>\n"
                    f"  <plot>{plot}</plot>\n"
                    "</episodedetails>\n"
                )

            item = {
                "id": wid,
                "title": title,
                "year": year,
                "rating": rating,
                "plot": plot,
                "tmdb": tmdb,
                "imdb": imdb,
                "episodes": 1,
                "library": "动漫",
                "groups": [],
                "quality": [],
                "genres": genres,
                "seasons": [
                    {
                        "season": 1,
                        "episodes": [
                            {
                                "ep": 1,
                                "name": "正片",
                                "plot": "",
                                "aired": premiered,
                                "rating": "",
                                "thumb": "",
                            }
                        ],
                    }
                ],
                "path": path,
                "quarters": [q],
            }
            works.append(item)
            added.append((title, path, wid))
            print("ADD", title, path, wid, flush=True)

    data["works"] = works
    with gzip.open(os.path.join(META, "catalog.json.gz"), "wb") as f:
        f.write(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    print("DONE added", len(added), "moved", len(moved), "skipped", len(skipped), "total", len(works))


if __name__ == "__main__":
    main()
