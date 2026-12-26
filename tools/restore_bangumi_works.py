#!/usr/bin/env python3
"""按 Bangumi subject id 恢复缺失作品条目（目录/NFO/占位 strm/catalog/state）。"""
import argparse, gzip, hashlib, json, os, re, sys, time, urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

UA = "AnifinMetadataRestore/1.0"
SEASONS = ["冬季番", "春季番", "夏季番", "秋季番"]

def get(url, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            return data if binary else json.loads(data)
        except Exception:
            if i == 2: raise
            time.sleep(2)

def chinese(v):
    v = str(v or "")
    return bool(re.search(r"[\u3400-\u9fff]", v)) and not re.search(r"[\u3040-\u30ff]", v)

def qname(date):
    y, m = int(date[:4]), int(date[5:7])
    return "%d年-%s" % (y, SEASONS[(m - 1) // 3])

def safe(s):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(s or "")).strip(" .")[:120] or "未命名"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[1] / "builtin_meta"))
    ap.add_argument("--subjects", required=True, help="逗号分隔 Bangumi subject id")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    cat_path = root / "catalog.json.gz"
    cat = json.loads(gzip.decompress(cat_path.read_bytes()).decode("utf-8"))
    works = cat.setdefault("works", [])
    byid = {str(w.get("id")): w for w in works}
    state_path = root / "automation" / "bangumi-state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"subjects": {}}
    state.setdefault("subjects", {})
    tmdb_path = root / "tmdb_ids.json"
    tmdb = json.loads(tmdb_path.read_text()) if tmdb_path.exists() else {}
    bg_path = root / "bangumi_tmdb.json"
    bgmap = json.loads(bg_path.read_text()) if bg_path.exists() else {}
    for sid in [x.strip() for x in a.subjects.split(",") if x.strip()]:
        subj = get("https://api.bgm.tv/v0/subjects/" + sid)
        date = str(subj.get("date") or "")
        if not date:
            print("SKIP no date", sid); continue
        q = qname(date); year = date[:4]
        title = safe(subj.get("name_cn") or subj.get("name") or ("bgm-" + sid))
        path = "动漫/%s/%s (%s)" % (q, title, year)
        wid = hashlib.sha1(path.encode()).hexdigest()[:12]
        existing = next((w for w in works if w.get("path") == path or str(w.get("id")) == wid), None)
        if existing:
            print("EXISTS", sid, existing.get("id"), existing.get("title")); continue
        eps_raw = []
        off = 0
        while True:
            page = get("https://api.bgm.tv/v0/episodes?subject_id=%s&type=0&limit=100&offset=%d" % (sid, off))
            rows = page.get("data") or []
            eps_raw += rows
            total = int(page.get("total") or 0)
            off += len(rows)
            if not rows or off >= total or off > 1000: break
        eps = []
        for raw in eps_raw:
            num = raw.get("ep") if raw.get("ep") not in (None, 0, "0") else raw.get("sort")
            try: n = int(num)
            except Exception: continue
            if n < 1 or n > 9999: continue
            name = str(raw.get("name_cn") or raw.get("name") or ("第 %d 集" % n))
            plot = str(raw.get("desc") or "")
            ep = {"ep": n, "name": name, "plot": plot,
                  "aired": str(raw.get("airdate") or ""),
                  "rating": str(((raw.get("rating") or {}).get("score") if isinstance(raw.get("rating"), dict) else "") or ""),
                  "thumb": ""}
            bad = []
            if name and not chinese(name): bad.append("name")
            if plot and not chinese(plot): bad.append("plot")
            if bad: ep["untranslated"] = bad
            eps.append(ep)
        eps.sort(key=lambda e: e["ep"])
        tags = [t.get("name") for t in (subj.get("tags") or [])[:6] if t.get("name")]
        plot = str(subj.get("summary") or "").strip()
        mapped = bgmap.get(str(sid)) or {}
        mt = None
        for t in (mapped.get("targets") or []):
            if str(t.get("type") or "tv") == "tv" and t.get("id"):
                mt = t
                break
        tmdb_id = str((mt or {}).get("id") or "")
        sn = int((mt or {}).get("season") or 1) or 1
        series_base = re.sub(r"\s*第\s*[0-9一二三四五六七八九十]+\s*[季期].*$", "", title).strip() or title
        for known in works:
            if str(known.get("tmdb") or "") == tmdb_id and known.get("series_title"):
                series_base = str(known.get("series_title") or series_base)
                break
        if tmdb_id == "85937" and series_base.startswith("鬼灭之刃"):
            series_base = "鬼灭之刃"
        elif " " in series_base and not re.search(r"[\u3400-\u9fff]$", series_base.split(" ")[0]):
            pass
        series_title = series_base
        cn = {1: "第一季", 2: "第二季", 3: "第三季", 4: "第四季", 5: "第五季",
              6: "第六季", 7: "第七季", 8: "第八季", 9: "第九季", 10: "第十季"}
        season_label = cn.get(sn, "第%d季" % sn) if sn > 1 else ""
        work = {"id": wid, "title": title, "year": year,
                "rating": str(((subj.get("rating") or {}).get("score") if isinstance(subj.get("rating"), dict) else "") or ""),
                "plot": plot, "tmdb": tmdb_id, "imdb": "", "episodes": max([e["ep"] for e in eps] or [0]),
                "library": "动漫", "groups": [], "quality": [], "genres": tags,
                "seasons": [{"season": 1, "episodes": eps}], "path": path, "quarters": [q],
                "series_title": series_title}
        if tmdb_id:
            work["series_id"] = "tmdb:" + tmdb_id
        if sn > 1:
            work["season_number"] = sn
            work["season_label"] = season_label
        bad = []
        if plot and not chinese(plot): bad.append("plot")
        if bad: work["untranslated"] = bad
        print("ADD", sid, wid, path, "eps", len(eps))
        if not a.apply: continue
        wdir = root / path
        sdir = wdir / "Season 01"
        sdir.mkdir(parents=True, exist_ok=True)
        # tvshow.nfo
        nfo_fields = [("title", title), ("originaltitle", subj.get("name") or ""),
                      ("year", year), ("plot", plot), ("rating", work["rating"]),
                      ("bangumiid", sid), ("tmdbid", work.get("tmdb") or ""),
                      ("series_id", work.get("series_id") or ""),
                      ("season_number", work.get("season_number") or ""),
                      ("season_label", work.get("season_label") or ""),
                      ("series_title", work.get("series_title") or "")]
        nfo_fields += [("genre", g) for g in tags]
        body = ["<?xml version=\"1.0\" encoding=\"utf-8\"?>", "<tv>"]
        for k, v in nfo_fields:
            if v not in ("", None):
                body.append("  <%s>%s</%s>" % (k, escape(str(v)), k))
        body.append("</tv>")
        (wdir / "tvshow.nfo").write_text("\n".join(body) + "\n", encoding="utf-8")
        # poster
        imgs = subj.get("images") or {}
        purl = imgs.get("large") or imgs.get("common") or imgs.get("medium")
        if purl:
            try:
                data = get(purl, binary=True)
                if data[:8] == b"\x89PNG\r\n\x1a\n": (wdir / "poster.png").write_bytes(data)
                elif data[8:12] == b"WEBP": (wdir / "poster.webp").write_bytes(data)
                else: (wdir / "poster.jpg").write_bytes(data)
            except Exception as exc:
                print("  poster failed", exc)
        for ep in eps:
            stem = "%s - S01E%02d" % (title, ep["ep"])
            ebody = ["<?xml version=\"1.0\" encoding=\"utf-8\"?>", "<episodedetails>"]
            for k, v in [("title", ep["name"]), ("plot", ep["plot"]), ("rating", ep["rating"]),
                         ("year", year), ("showtitle", title), ("episode", ep["ep"]),
                         ("season", 1), ("aired", ep["aired"])]:
                if v not in ("", None): ebody.append("  <%s>%s</%s>" % (k, escape(str(v)), k))
            ebody.append("</episodedetails>")
            (sdir / (stem + ".nfo")).write_text("\n".join(ebody) + "\n", encoding="utf-8")
            (sdir / (stem + ".strm")).write_text("http://anifin-placeholder.invalid:8787/v/placeholder/%s/S01E%02d\n" % (wid, ep["ep"]), encoding="utf-8")
        works.append(work); byid[wid] = work
        state["subjects"][sid] = {"work_id": wid}
        tmdb[wid] = {"tmdb": work.get("tmdb") or "", "title": title, "year": year, "source": "restore"}
    if a.apply:
        cat["count"] = len(works)
        payload = gzip.compress(json.dumps(cat, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0)
        cat_path.write_bytes(payload)
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmdb_path.write_text(json.dumps(tmdb, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("APPLIED count", len(works))
    else:
        print("dry-run only")

if __name__ == "__main__":
    main()
