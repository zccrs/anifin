#!/usr/bin/env python3
"""构建应用内置只读元数据目录树（打进镜像 /app/builtin_meta）：
  动漫/电影/电视剧  三分类；每部作品一个目录，含 tvshow.nfo/movie.nfo + poster.jpg。
"""
import argparse
import gzip
import json
import os
import shutil
from xml.sax.saxutils import escape


def nfo_common(w, root_tag):
    title = escape(str(w.get("title") or ""))
    plot = escape(str(w.get("plot") or ""))
    year = escape(str(w.get("year") or ""))
    rating = escape(str(w.get("rating") or ""))
    tmdb = escape(str(w.get("tmdb") or ""))
    imdb = escape(str(w.get("imdb") or ""))
    genres = w.get("genres") or []
    if isinstance(genres, str):
        try:
            genres = json.loads(genres)
        except Exception:
            genres = []
    gl = "".join(f"  <genre>{escape(str(g))}</genre>\n" for g in genres[:8])
    extra = ""
    if tmdb:
        extra += f'  <uniqueid type="tmdb" default="true">{tmdb}</uniqueid>\n  <tmdbid>{tmdb}</tmdbid>\n'
    if imdb:
        extra += f'  <uniqueid type="imdb">{imdb}</uniqueid>\n  <imdbid>{imdb}</imdbid>\n'
    return (f"<?xml version=\"1.0\" encoding=\"utf-8\"?>\n<{root_tag}>\n"
            f"  <title>{title}</title>\n  <originaltitle>{title}</originaltitle>\n"
            f"  <year>{year}</year>\n  <plot>{plot}</plot>\n  <rating>{rating}</rating>\n"
            f"{extra}{gl}</{root_tag}>\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalog", default="/app/app/data/catalog.json.gz")
    ap.add_argument("--posters", default="/app/app/data/builtin_posters")
    ap.add_argument("--out", default="/app/builtin_meta")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    for lib in ("动漫", "电影", "电视剧"):
        os.makedirs(os.path.join(a.out, lib), exist_ok=True)
    os.makedirs(os.path.join(a.out, "posters"), exist_ok=True)
    works = json.loads(gzip.open(a.catalog, "rb").read()).get("works") or []
    n = posters = 0
    for w in works:
        path = w.get("path") or ""
        parts = path.split("/", 2)
        if len(parts) < 3:
            continue
        lib, grp, name = parts
        if lib not in ("动漫", "电影", "电视剧"):
            lib = "电影" if str(w.get("library")) == "电影" else "动漫"
        d = os.path.join(a.out, lib, grp, name)
        os.makedirs(d, exist_ok=True)
        is_movie = lib == "电影"
        open(os.path.join(d, "movie.nfo" if is_movie else "tvshow.nfo"), "w", encoding="utf-8").write(
            nfo_common(w, "movie" if is_movie else "tv"))
        src = os.path.join(a.posters, str(w.get("id")) + ".jpg")
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(d, "poster.jpg"))
            shutil.copy2(src, os.path.join(a.out, "posters", str(w.get("id")) + ".jpg"))
            posters += 1
        n += 1
    shutil.copy2(a.catalog, os.path.join(a.out, "catalog.json.gz"))
    print("builtin_meta dirs", n, "posters", posters)


if __name__ == "__main__":
    main()
