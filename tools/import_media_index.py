#!/usr/bin/env python3
"""Fill missing episode metadata from the public media-index dataset.

The script is deliberately conservative: it only fills empty fields and missing
thumbnail files, never overwrites existing Chinese titles/plots. Candidate
matching is title + year + episode-count based and refuses ambiguous matches.

Usage:
  python3 tools/import_media_index.py \
      --meta-root builtin_meta \
      --media-index /path/to/media-index/data \
      [--apply] [--download-thumbs] [--limit N]
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import tmdb_http

MAX_THUMB_BYTES = 15 * 1024 * 1024

SEASON_RE = re.compile(r"(?:第\s*([0-9一二三四五六七八九十]+)\s*季|season\s*(\d+)|(\d+)(?:st|nd|rd|th)\s*season)", re.I)


def norm_title(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").lower()
    s = re.sub(r"[\s\W_]+", "", s)
    return s


def strip_season(s: str) -> str:
    return SEASON_RE.sub("", s or "").strip(" -_—:：()（）")


def season_no(title: str) -> int:
    m = SEASON_RE.search(title or "")
    if not m:
        return 1
    raw = next((x for x in m.groups() if x), "1")
    if raw.isdigit():
        return int(raw)
    zh = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if raw == "十":
        return 10
    if raw.startswith("十"):
        return 10 + zh.get(raw[1:], 0)
    if "十" in raw:
        a, _, b = raw.partition("十")
        return zh.get(a, 1) * 10 + zh.get(b, 0)
    return zh.get(raw, 1)


def load_catalog(meta_root: Path):
    with gzip.open(meta_root / "catalog.json.gz", "rt", encoding="utf-8") as f:
        return json.load(f)


def save_catalog(meta_root: Path, data):
    tmp = meta_root / "catalog.json.gz.tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(meta_root / "catalog.json.gz")


def build_candidate_index(media_index: Path):
    """Return normalized title -> list of (anilist_id, detail dict)."""
    by_name: dict[str, list[tuple[int, dict]]] = defaultdict(list)
    anime_dir = media_index / "anime"
    for p in anime_dir.glob("*/*/index.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        aid = (d.get("ids") or {}).get("anilist") or (d.get("anilist") or {}).get("id")
        if not aid:
            continue
        names = []
        t = d.get("titles") or {}
        names += [t.get("romaji"), t.get("english"), t.get("native")]
        b = d.get("bangumi") or {}
        names += [b.get("name_cn"), b.get("name")]
        names += b.get("search_names") or []
        for n in names:
            if n:
                for key in {norm_title(n), norm_title(strip_season(n))} - {""}:
                    by_name[key].append((int(aid), d))
    # dedupe candidates per name
    for k in list(by_name):
        seen = set()
        out = []
        for aid, d in by_name[k]:
            if aid in seen:
                continue
            seen.add(aid)
            out.append((aid, d))
        by_name[k] = out
    return by_name


def plot_is_missing(plot: str) -> bool:
    p = (plot or "").strip()
    return (not p) or ("暂无" in p)


def choose_candidate(work: dict, candidates: list[tuple[int, dict]], season: dict, media_index: Path):
    if not candidates:
        return None
    want_eps = len(season.get("episodes") or [])
    want_year = str(work.get("year") or "")
    want_sn = int(season.get("season") or 1)
    scored = []
    for aid, d in candidates:
        # reject explicit conflicting season number
        ds = season_no(" ".join(str((d.get("titles") or {}).get(k) or "") for k in ("romaji", "english", "native")))
        if want_sn > 1 and ds != want_sn:
            continue
        if want_sn == 1 and ds > 1:
            continue
        cnt = int(d.get("episodes") or 0)
        score = 0
        if cnt == want_eps:
            score += 10
        elif cnt and want_eps:
            score -= min(abs(cnt - want_eps), 8)
        sy = str(d.get("season_year") or "")
        if sy and want_year:
            if sy == want_year:
                score += 6
            elif sy.isdigit() and want_year.isdigit() and abs(int(sy) - int(want_year)) <= 1:
                score += 2
        b = d.get("bangumi") or {}
        if b.get("name_cn") and norm_title(b["name_cn"]) == norm_title(work.get("title") or ""):
            score += 4
        if d.get("format") == "TV":
            score += 2
        ep_path = media_index / "anime" / str(aid // 1000) / str(aid) / "episodes.json"
        if ep_path.exists():
            score += 3
        scored.append((score, aid, d, ep_path))
    if not scored:
        return None
    scored.sort(key=lambda x: (-x[0], x[1]))
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        # Equal scores do not establish identity, even when both are high.
        return None
    return scored[0]


def find_episode_file(work_dir: Path, sn: int, ep: int):
    pat = re.compile(r"S%02dE%02d" % (sn, ep), re.I)
    for ext in (".strm", ".nfo"):
        for p in sorted((work_dir / ("Season %02d" % sn)).glob("*")):
            if p.suffix.lower() == ext and pat.search(p.name):
                return p
    return None


def update_nfo_plot(nfo: Path, plot: str):
    if not nfo.exists() or not plot:
        return False
    text = nfo.read_text(encoding="utf-8", errors="replace")
    if re.search(r"<plot>\s*(?!</plot>)", text, re.S):
        return False
    esc = plot.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if "<plot>" in text:
        text2 = re.sub(r"<plot>\s*</plot>", "<plot>%s</plot>" % esc, text, count=1)
    else:
        text2 = re.sub(r"(</episodedetails>)", "  <plot>%s</plot>\n\\1" % esc, text, count=1)
    if text2 != text:
        nfo.write_text(text2, encoding="utf-8")
        return True
    return False


def download_thumb(url: str, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    data = tmdb_http.get_bytes(url, timeout=30, attempts=3,
                               ua="Anifin-Metadata/1.0", max_bytes=MAX_THUMB_BYTES,
                               label="MediaIndex")
    # Pillow is available when run via `uv run --with pillow`
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(data)).convert("RGB")
        img.save(dest, "WEBP", quality=80, method=4)
    except Exception as exc:
        raise ValueError("无法转换剧照为 WebP") from exc
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--meta-root", type=Path, default=Path("builtin_meta"))
    ap.add_argument("--media-index", type=Path, required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--download-thumbs", action="store_true")
    ap.add_argument("--fill-plots", action="store_true")
    ap.add_argument("--translate", action="store_true",
                    help="translate newly imported English plots to Chinese before writing")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    meta = args.meta_root
    data = load_catalog(meta)
    by_name = build_candidate_index(args.media_index)
    stats = {"works": 0, "matched": 0, "multi_skipped": 0, "ambig_skipped": 0,
             "plots": 0, "plot_skips": 0, "thumbs": 0, "thumb_files": 0, "nfo": 0}
    matched_works = []
    pending_plots = []
    pending_thumbs = []
    translator = None
    if args.translate:
        from translate_util import Translator
        translator = Translator(cache_path=meta / "translation_cache.json")
    for w in data["works"]:
        if args.limit and stats["works"] >= args.limit:
            break
        stats["works"] += 1
        seasons = w.get("seasons") or []
        if len(seasons) != 1:
            stats["multi_skipped"] += 1
            continue
        season = seasons[0]
        sn = int(season.get("season") or 1)
        key = norm_title(strip_season(w.get("title") or ""))
        cands = by_name.get(key) or []
        chosen = choose_candidate(w, cands, season, args.media_index)
        if not chosen:
            if len(cands) > 1:
                stats["ambig_skipped"] += 1
            continue
        score, aid, detail, ep_path = chosen
        if not ep_path.exists():
            continue
        try:
            media_eps = json.loads(ep_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not media_eps:
            continue
        by_num = {}
        ambiguous = set()
        for me in media_eps:
            if not isinstance(me, dict):
                continue
            try:
                number = float(me.get("number"))
                if not number.is_integer() or number < 1:
                    continue
                n = int(number)
            except (TypeError, ValueError, OverflowError):
                continue
            if n in by_num:
                ambiguous.add(n)
            by_num[n] = me
        for n in ambiguous:
            by_num.pop(n, None)
        stats["matched"] += 1
        matched_works.append({"title": w["title"], "aid": aid, "score": score,
                              "eps": len(season.get("episodes") or [])})
        work_dir = meta / w["path"]
        for ep in season.get("episodes") or []:
            try:
                en = int(ep.get("ep"))
            except Exception:
                continue
            me = by_num.get(en)
            if not me:
                continue
            plot = (me.get("overview") or "").strip()
            if args.fill_plots and plot and plot_is_missing(ep.get("plot")):
                if args.translate:
                    if args.apply:
                        pending_plots.append((work_dir, sn, en, ep, plot))
                else:
                    stats["plots"] += 1
                    if args.apply:
                        ep["plot"] = plot
                        nfo = find_episode_file(work_dir, sn, en)
                        if nfo and nfo.suffix.lower() == ".nfo" and update_nfo_plot(nfo, plot):
                            stats["nfo"] += 1
            still = (me.get("still") or "").strip()
            thumb = (ep.get("thumb") or "").strip()
            thumb_ok = bool(thumb) and (work_dir / thumb).exists()
            if still and not thumb_ok:
                f = find_episode_file(work_dir, sn, en)
                if f:
                    stem = f.name
                    for ext in (".strm", ".nfo"):
                        if stem.lower().endswith(ext):
                            stem = stem[: -len(ext)]
                            break
                    rel = f"Season {sn:02d}/{stem}-thumb.webp"
                    stats["thumbs"] += 1
                    if args.apply:
                        dest = work_dir / rel
                        if not args.download_thumbs and not dest.exists():
                            continue
                        if args.download_thumbs and not dest.exists():
                            pending_thumbs.append((still, dest, ep, rel))
                        else:
                            ep["thumb"] = rel
    if pending_thumbs and args.apply and args.download_thumbs:
        # TMDB image requests are IO-bound; fetch a few concurrently so a
        # backfill of hundreds of episode stills finishes in reasonable time.
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {
                pool.submit(download_thumb, still, dest): (dest, ep, rel)
                for still, dest, ep, rel in pending_thumbs
            }
            for fut in as_completed(futures):
                dest, ep, rel = futures[fut]
                try:
                    ok = fut.result()
                except Exception:
                    ok = False
                if ok:
                    stats["thumb_files"] += 1
                    ep["thumb"] = rel
    if pending_plots and translator is not None:
        translations = translator.translate_many([x[4] for x in pending_plots])
        for work_dir, sn, en, ep, raw in pending_plots:
            zh = (translations.get(raw) or "").strip()
            if not zh:
                stats["plot_skips"] += 1
                continue
            ep["plot"] = zh
            stats["plots"] += 1
            nfo = find_episode_file(work_dir, sn, en)
            if nfo and nfo.suffix.lower() == ".nfo" and update_nfo_plot(nfo, zh):
                stats["nfo"] += 1
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if args.apply:
        save_catalog(meta, data)


if __name__ == "__main__":
    main()
